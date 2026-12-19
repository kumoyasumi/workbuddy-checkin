#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scheduled-task bootstrap: pull the project zip (Library first, GitHub fallback).

The task prompt is the ONLY persistent holder of the credential; the
public GitHub repo holds code only. Runs in a fresh sandbox on every
scheduled run:
  1. decode the embedded pair (accessToken + refreshToken) from the prompt
  2. if this sandbox kept a session newer than the prompt (a write-back
     failed last time), adopt it and retry the prompt sync
  3. make sure accessToken is usable (refresh it first when it is about
     to expire, and write the rotated pair back into the task prompt;
     the write-back is retried with backoff)
  4. fetch the code-only project zip: the user's WorkBuddy Library node
     when LIB_NODE_ID is configured, otherwise (or on any failure) GitHub;
     unzip into WORK_DIR
  5. write session.json (0600) from the settled pair
  6. run checkin.py and propagate its exit code

Environment:
  WB_TASK_ID        scheduled task id (needed for prompt write-back)
  WB_LIB_NODE_ID    Library node holding the project zip (empty = GitHub only)
  WB_LIB_HOST       Library host, default https://www.workbuddy.cn
  WB_GH_REPO        GitHub repo, default <owner>/workbuddy-checkin
  WB_GH_REF         branch/tag to fetch, default main
  WB_WORK_DIR       working directory, default /root/.workbuddy-checkin
  WB_EXPECTED_SUB   optional account sub to refuse other accounts
  WB_SCHEDULER_BASE scheduler base, default http://auth.proxy/codebuddy

ASCII only, standard library only. Exit codes follow checkin.py:
  0 OK / 2 AUTH / 3 NETWORK / 4 API / 5 CONFIG
"""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

# Injected into this copy in memory by build_prompt.py when the task prompt
# is generated; blank in the repo on disk.
EMBEDDED_AUTH_B64 = ""
EMBEDDED_TASK_ID = ""
EMBEDDED_LIB_NODE_ID = ""
LIB_HOST = os.environ.get("WB_LIB_HOST") or "https://www.workbuddy.cn"
LIB_NODE_ID = (os.environ.get("WB_LIB_NODE_ID") or EMBEDDED_LIB_NODE_ID).strip()
GH_REPO = os.environ.get("WB_GH_REPO") or "kumoyasumi/workbuddy-checkin"
GH_REF = os.environ.get("WB_GH_REF") or "main"
GH_HOST = os.environ.get("WB_GH_HOST") or "https://codeload.github.com"
WORK_DIR = os.environ.get("WB_WORK_DIR") or "/root/.workbuddy-checkin"
TASK_ID = (os.environ.get("WB_TASK_ID") or EMBEDDED_TASK_ID).strip()
SCHEDULER_BASE = os.environ.get("WB_SCHEDULER_BASE") or \
    "http://auth.proxy/codebuddy"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
EXPECTED_SUB = os.environ.get("WB_EXPECTED_SUB", "").strip()
UA = "WorkBuddy-Checkin/1.6"
EXIT_AUTH = 2
EXIT_NETWORK = 3
EXIT_CONFIG = 5
SYNC_ATTEMPTS = 3
SYNC_DELAYS = (3, 8, 20)


def log(msg):
    print(msg, flush=True)


def jwt_claims(token):
    try:
        parts = str(token).split(".")
        if len(parts) < 2:
            return None
        body = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def load_embedded():
    try:
        d = json.loads(base64.b64decode(EMBEDDED_AUTH_B64).decode("utf-8"))
        a = d.get("auth") or {}
        at = str(a.get("accessToken") or "").strip()
        rt = str(a.get("refreshToken") or "").strip()
        dom = str(a.get("domain") or "www.workbuddy.cn").strip()
        if not dom.startswith("http"):
            dom = "https://" + dom
        if not at:
            raise ValueError("no accessToken")
        return at, rt, dom.rstrip("/")
    except Exception as e:  # noqa: BLE001
        log("[BOOT] cannot decode prompt credential: %s" % e)
        sys.exit(EXIT_CONFIG)


def pick_tokens(obj):
    found = {}
    stack = [obj]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, dict):
            continue
        for k, v in cur.items():
            if k in ("accessToken", "access_token") and isinstance(v, str) \
                    and "." in v and "accessToken" not in found:
                found["accessToken"] = v
            elif k in ("refreshToken", "refresh_token") and isinstance(v, str) \
                    and "." in v and "refreshToken" not in found:
                found["refreshToken"] = v
            elif isinstance(v, dict):
                stack.append(v)
    return found


def refresh_pair(domain, rt):
    url = domain.rstrip("/") + REFRESH_PATH
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": UA,
        "X-Refresh-Token": rt,
        "X-Auth-Refresh-Source": "plugin",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", "replace")
        toks = pick_tokens(json.loads(raw))
        at = str(toks.get("accessToken") or "")
        rt2 = str(toks.get("refreshToken") or rt)
        ac = jwt_claims(at)
        if not at or not isinstance(ac, dict) or \
                (EXPECTED_SUB and
                 str(ac.get("sub") or "") != EXPECTED_SUB):
            log("[BOOT] refresh returned no usable token")
            return None
        return at, rt2
    except urllib.error.HTTPError as e:
        log("[BOOT] refresh HTTP %d" % e.code)
        return None
    except Exception as e:  # noqa: BLE001
        log("[BOOT] refresh network error: %s" % str(e)[:100])
        return None


def sync_prompt_once(access, refresh):
    """One attempt to write the rotated pair into the scheduled task prompt."""
    try:
        payload = {"auth": {"accessToken": access, "domain": "www.workbuddy.cn",
                            "tokenType": "Bearer", "refreshToken": refresh}}
        enc = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode()).decode()
        url = "%s/v2/as/scheduler/tasks/%s" % (SCHEDULER_BASE, TASK_ID)
        hdr = {"Authorization": "Bearer %s" % access,
               "Accept": "application/json", "User-Agent": UA}
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))["data"]
        ac = d.get("agentConfig") or {}
        prompt = ac.get("prompt") or ""
        cur = re.search(r'EMBEDDED_AUTH_B64 = "([^"]*)"', prompt)
        if not cur:
            log("[BOOT] prompt not editable; skipped")
            return False
        if cur.group(1) == enc:
            return True
        new = re.sub(r'EMBEDDED_AUTH_B64 = "[^"]*"',
                     lambda m: 'EMBEDDED_AUTH_B64 = "%s"' % enc, prompt, 1)
        new = re.sub(r"(b64_len\s*:\s*)\d+", lambda m: m.group(1) + str(len(enc)), new)
        new = re.sub(r"(b64_mod4\s*:\s*)\d+", lambda m: m.group(1) + str(len(enc) % 4), new)
        sha = hashlib.sha256(enc.encode()).hexdigest()
        new = re.sub(r"(sha256\s*:\s*)[0-9a-f]{64}", lambda m: m.group(1) + sha, new)
        body = {k: d.get(k) for k in (
            "name", "frequencyType", "cronExpr", "timezone",
            "timeoutSec", "retryCount", "retryIntervalSec", "status")}
        body["agentConfig"] = dict(ac, prompt=new)
        req2 = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="PUT",
            headers=dict(hdr, **{"Content-Type": "application/json; charset=utf-8"}))
        with urllib.request.urlopen(req2, timeout=30) as r:
            ok = r.status == 200
        log("[BOOT] prompt updated with rotated pair" if ok
            else "[BOOT] prompt update HTTP %d" % r.status)
        return ok
    except Exception as e:  # noqa: BLE001
        log("[BOOT] prompt sync failed: %s" % str(e)[:120])
        return False


def sync_prompt(access, refresh, attempts=None, delays=None):
    """Retry the prompt write-back with backoff."""
    if not TASK_ID:
        log("[BOOT] no WB_TASK_ID configured; skipping prompt write-back")
        return False
    attempts = max(1, int(attempts or SYNC_ATTEMPTS))
    delays = tuple(delays) if delays is not None else SYNC_DELAYS
    for i in range(1, attempts + 1):
        if sync_prompt_once(access, refresh):
            if i > 1:
                log("[BOOT] prompt sync succeeded on attempt %d/%d"
                    % (i, attempts))
            return True
        if i < attempts:
            wait = delays[min(i - 1, len(delays) - 1)] if delays else 0
            log("[BOOT] prompt sync attempt %d/%d failed; retrying in %ds"
                % (i, attempts, wait))
            time.sleep(max(0, wait))
    log("[BOOT] prompt sync gave up after %d attempts" % attempts)
    return False


def fetch_zip_library(access):
    """Download the project zip from the user's Library node."""
    body = json.dumps({"nodeId": LIB_NODE_ID}).encode()
    req = urllib.request.Request(
        LIB_HOST.rstrip("/") + "/space/api/agent/v1/get-drive-file",
        data=body, method="POST",
        headers={"Authorization": "Bearer " + access,
                 "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError("get-drive-file HTTP %d" % e.code)
    if out.get("code") not in (0, "0"):
        raise RuntimeError("get-drive-file code=%s msg=%s"
                           % (out.get("code"), str(out.get("msg"))[:120]))
    url = str((out.get("data") or {}).get("downloadUrl") or "").strip()
    if not url:
        raise RuntimeError("no downloadUrl")
    req2 = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req2, timeout=60) as r:
        data = r.read()
    if len(data) < 100 or data[:2] != b"PK":
        raise RuntimeError("not a zip (%d bytes)" % len(data))
    return data


def fetch_zip():
    """Download the repo zip (a branch or tag archive) from GitHub."""
    url = "%s/%s/zip/refs/heads/%s" % (GH_HOST.rstrip("/"), GH_REPO, GH_REF)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    if len(data) < 100 or data[:2] != b"PK":
        raise RuntimeError("not a zip (%d bytes)" % len(data))
    return data


def extract(data):
    if not os.path.isdir(WORK_DIR):
        os.makedirs(WORK_DIR, mode=0o700, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            name = info.filename
            if "/" in name:
                # GitHub archives wrap everything in "<repo>-<ref>/"
                parts = name.split("/", 1)
                name = parts[1]
                if "/" in name or ".." in name:
                    continue
            if not name or name.startswith(".") or "\\" in name:
                continue
            dest = os.path.join(WORK_DIR, name)
            with z.open(info) as src, open(dest, "wb") as dst:
                dst.write(src.read())
    return os.path.join(WORK_DIR, "checkin.py")


def read_local_pair():
    """Return (accessToken, refreshToken, updatedAt) from the sandbox
    session, or None. Used to detect a write-back that failed last time."""
    path = os.path.join(WORK_DIR, "session.json")
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="ascii") as f:
            d = json.load(f)
        at = str(d.get("accessToken") or "").strip()
        rt = str(d.get("refreshToken") or "").strip()
        if at and rt:
            return at, rt, int(d.get("updatedAt") or 0)
    except Exception as e:  # noqa: BLE001
        log("[BOOT] local session unreadable: %s" % str(e)[:100])
    return None


def prefer_local(at, rt):
    """If the sandbox kept a newer pair than the prompt, adopt it.

    This is the automatic replay path for a write-back that failed on a
    previous run: the local pair is fresher, so we take it and sync again.
    """
    local = read_local_pair()
    if not local:
        return at, rt
    la, lr, _ = local
    ce = int((jwt_claims(at) or {}).get("exp") or 0)
    le = int((jwt_claims(la) or {}).get("exp") or 0)
    if le > ce:
        log("[BOOT] local session is fresher than the prompt; adopting it"
            " and re-syncing")
        sync_prompt(la, lr)
        return la, lr
    return at, rt


def patch_session(at, rt, domain):
    """Arm session.json from the pair the prompt/bootstrap settled on."""
    path = os.path.join(WORK_DIR, "session.json")
    local = read_local_pair()
    same = bool(local and local[0] == at and local[1] == rt)
    # Keep updatedAt only when the pair is unchanged; a fresh pair counts
    # from now, otherwise checkin.py would immediately refresh again.
    updated = local[2] if (same and local[2]) else int(time.time())
    if not updated:
        updated = int(time.time())
    ca = jwt_claims(at) or {}
    payload = {"accessToken": at, "refreshToken": rt,
               "domain": domain.replace("https://", ""),
               "updatedAt": updated,
               "exp": int(ca.get("exp") or 0)}
    tmp = path + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        json.dump(payload, f)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return at


def main():
    log("=" * 58)
    log("WorkBuddy check-in bootstrap (Library first, GitHub fallback)  %s"
        % time.strftime("%Y-%m-%d %H:%M:%S"))
    log("=" * 58)
    at, rt, domain = load_embedded()

    # ---- replay a prompt write-back that failed on an earlier run ---------
    at, rt = prefer_local(at, rt)

    # ---- make sure the access token is usable before asking GitHub ------
    ac = jwt_claims(at) or {}
    exp = int(ac.get("exp") or 0)
    if rt and (exp == 0 or exp - time.time() < 3600):
        rc = jwt_claims(rt) or {}
        if int(rc.get("exp") or 0) > time.time():
            log("[BOOT] access token near/after expiry -> refreshing first")
            got = refresh_pair(domain, rt)
            if got:
                at, rt = got
                ac = jwt_claims(at) or {}
                log("[BOOT] refreshed, new expiry %s"
                    % time.strftime("%Y-%m-%d %H:%M",
                                    time.localtime(int(ac.get("exp") or 0))))
                sync_prompt(at, rt)

    # ---- download the project archive: Library first, GitHub fallback -----
    data = None
    source = ""
    if LIB_NODE_ID:
        log("[BOOT] fetching project archive from Library ...")
        try:
            data = fetch_zip_library(at)
            source = "Library"
        except Exception as e:  # noqa: BLE001
            log("[BOOT] Library download failed: %s" % str(e)[:140])
            log("[BOOT] falling back to GitHub ...")
    if data is None:
        log("[BOOT] fetching project archive from GitHub ...")
        try:
            data = fetch_zip()
            source = "GitHub"
        except urllib.error.HTTPError as e:
            code = EXIT_AUTH if e.code in (401, 403) else EXIT_NETWORK
            log("[BOOT] download failed: HTTP %d" % e.code)
            return code
        except Exception as e:  # noqa: BLE001
            log("[BOOT] download failed: %s" % str(e)[:140])
            return EXIT_NETWORK

    try:
        script = extract(data)
    except Exception as e:  # noqa: BLE001
        log("[BOOT] unzip failed: %s" % str(e)[:140])
        return EXIT_NETWORK
    log("[BOOT] archive %d bytes from %s unpacked -> %s"
        % (len(data), source, WORK_DIR))

    kept_at = patch_session(at, rt, domain)
    log("[BOOT] session armed with %s...%s" % (kept_at[:4], kept_at[-4:]))
    log("")

    # ---- hand over to checkin.py -----------------------------------------
    env = dict(os.environ)
    env["WB_SESSION_FILE"] = os.path.join(WORK_DIR, "session.json")
    rc = subprocess.call([sys.executable, script] + sys.argv[1:],
                         cwd=WORK_DIR, env=env)
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        log("[BOOT] unexpected error: %s" % str(exc)[:160])
        sys.exit(EXIT_NETWORK)
