#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy Library (space) client for the check-in project archive.

Keeps the CODE-ONLY project zip in the user's own WorkBuddy Library:
  node id  : WB_LIB_NODE_ID (cached in lib_node.txt next to session.json)
  download : POST /space/api/agent/v1/get-drive-file  -> short URL
  upload   : get-upload-credential -> PUT -> import-local-file (replace node)

The archive is built from an explicit code whitelist, so docs/ images and
SVG diagrams in this repository are never packed and never downloaded.

Everything authenticates with the ordinary accessToken (Bearer) against
https://www.workbuddy.cn - no desktop client or IPC channel is required.
The file is 100% ASCII so it survives any encoding layer.
"""

import io
import json
import os
import urllib.request
import zipfile

LIB_HOST = os.environ.get("WB_LIB_HOST") or "https://www.workbuddy.cn"
LIB_NODE_ID = os.environ.get("WB_LIB_NODE_ID") or ""
LIB_FILE_NAME = "workbuddy_checkin_public.zip"
LIB_TITLE = "workbuddy_checkin_public"
LIB_TIMEOUT = 45
LIB_UA = "WorkBuddy-Checkin/1.9"

# files packed into the archive (code only, NEVER any credential, no images)
PROJECT_FILES = (
    "checkin.py",
    "resync.py",
    "wb_login.py",
    "wb_lib.py",
    "build_prompt.py",
    "bootstrap.py",
    "README.md",
)
SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp")


def _api(path, body, token, timeout=LIB_TIMEOUT):
    url = LIB_HOST.rstrip("/") + path
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": LIB_UA,
    }
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    out = json.loads(raw)
    code = out.get("code")
    if code not in (0, "0"):
        raise RuntimeError("library api %s failed: code=%s msg=%s"
                           % (path.rsplit("/", 1)[-1], code,
                              str(out.get("msg") or "")[:140]))
    return out.get("data") or {}


def get_download_url(node_id, token):
    """Return the short-lived download URL for the archive node."""
    d = _api("/space/api/agent/v1/get-drive-file",
             {"nodeId": node_id}, token)
    url = str(d.get("downloadUrl") or "").strip()
    if not url:
        raise RuntimeError("no downloadUrl in response")
    return url


def download_project(node_id=None, token=None, timeout=LIB_TIMEOUT):
    """Download the archive bytes."""
    node_id = node_id or LIB_NODE_ID
    url = get_download_url(node_id, token)
    req = urllib.request.Request(url, headers={"User-Agent": LIB_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if len(data) < 100 or data[:2] != b"PK":
        raise RuntimeError("archive body is not a zip (%d bytes)" % len(data))
    return data


def build_zip(project_dir=None):
    """Pack code only into one zip; returns bytes. No session/credential,
    no docs/ and no images."""
    project_dir = project_dir or os.path.dirname(os.path.abspath(__file__))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in PROJECT_FILES:
            if name.lower().endswith(SKIP_EXT):
                continue
            p = os.path.join(project_dir, name)
            if os.path.isfile(p):
                z.write(p, name)
    return buf.getvalue()


def upload_zip(data, token, node_id=None, space_id=None, timeout=LIB_TIMEOUT):
    """Upload bytes; replaces node_id in place when given. Returns node id."""
    body = {"fileName": LIB_FILE_NAME, "fileSize": len(data), "asFile": True}
    if node_id:
        body["nodeBlockId"] = node_id
    if space_id:
        body["spaceId"] = space_id
    cred = _api("/space/api/agent/v1/get-upload-credential", body, token)
    up = str(cred.get("uploadUrl") or "").strip()
    hdrs = cred.get("headers") or {}
    ck = str(cred.get("confirmKey") or "").strip()
    tid = str(cred.get("taskId") or "").strip()
    if not up or not ck:
        raise RuntimeError("bad upload credential")
    req = urllib.request.Request(up, data=data, method="PUT", headers=dict(hdrs))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if getattr(r, "status", 200) not in (200, 201):
            raise RuntimeError("upload PUT returned HTTP %s" % r.status)
    imp = {"fileName": LIB_FILE_NAME, "fileSize": len(data), "asFile": True,
           "confirmKey": ck, "title": LIB_TITLE}
    if tid:
        imp["taskId"] = tid
    if node_id:
        imp["nodeBlockId"] = node_id
    d = _api("/space/api/agent/v1/import-local-file", imp, token)
    nid = str(d.get("nodeBlockId") or node_id or "").strip()
    if not nid:
        raise RuntimeError("import returned no nodeBlockId")
    return nid


def publish_project(token, project_dir=None, node_id=None):
    """Zip the current code and create/overwrite the Library node."""
    node_id = node_id or LIB_NODE_ID
    data = build_zip(project_dir)
    nid = upload_zip(data, token, node_id=node_id)
    return nid, len(data)
