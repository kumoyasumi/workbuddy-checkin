#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WorkBuddy CN session bootstrap (SMS login), ASCII-only.

Why: the daily check-in no longer needs a token pasted by hand every few
days. Run this once to create an independent sandbox session:

    python3 wb_login.py send   <phone>            # request SMS code
    python3 wb_login.py verify <phone> <sms_code> # exchange code for AT+RT
    python3 wb_login.py status                    # show saved session (masked)

Endpoints (CN site, official plugin-login channel):
    POST /v2/plugin/login/send-sms   {"phone": ...}
    POST /v2/plugin/login/token      {"login_method":"phone","phone":...,"sms_code":...}
    POST /v2/plugin/auth/token/refresh   (used later by checkin.py)

The created session is INDEPENDENT from the desktop client. Keep it that
way: the refresh token rotates on every refresh, so two devices sharing one
refresh token will kick each other out.

The session file is written with mode 0600 and its tokens are masked in
all output.
"""

import base64
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.environ.get("WB_BASE", "https://www.workbuddy.cn")
SESSION_FILE = os.environ.get("WB_SESSION_FILE",
                              "/root/.workbuddy-checkin/session.json")
DOMAIN = "www.workbuddy.cn"
# Optional: refuse tokens that belong to another account (JWT "sub" claim).
EXPECTED_SUB = os.environ.get("WB_EXPECTED_SUB", "").strip()
USER_AGENT = "WorkBuddy-Session/1.8"
TIMEOUT_SEC = 20


def log(msg):
    print(msg, flush=True)


def mask(tok):
    t = str(tok or "").strip()
    if not t:
        return "<empty>"
    if len(t) <= 12:
        return "*" * len(t)
    return "%s...%s (len=%d)" % (t[:4], t[-4:], len(t))


def claims(tok):
    try:
        body = str(tok).split(".")[1]
        body += "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def post_json(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def pick_tokens(obj):
    """Find accessToken / refreshToken in whatever nesting the API uses."""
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


def save_session(access, refresh):
    d = os.path.dirname(SESSION_FILE)
    os.makedirs(d, mode=0o700, exist_ok=True)
    payload = {
        "accessToken": access,
        "refreshToken": refresh,
        "domain": DOMAIN,
        "updatedAt": int(time.time()),
        "exp": int((claims(access) or {}).get("exp") or 0),
    }
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".session-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            json.dump(payload, f)
        os.replace(tmp, SESSION_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    os.chmod(SESSION_FILE, 0o600)


def cmd_send(phone):
    phone = phone.strip()
    if not phone.isdigit() or len(phone) != 11 or not phone.startswith("1"):
        log("[LOGIN] phone looks invalid (expect 11 digits, starts with 1)")
        return 2
    status, raw = post_json("/v2/plugin/login/send-sms", {"phone": phone})
    try:
        j = json.loads(raw)
    except Exception:  # noqa: BLE001
        j = {}
    code = j.get("code")
    msg = str(j.get("msg") or "")[:200]
    log("[LOGIN] send-sms HTTP %s code=%s msg=%s"
        % (status, code, msg or "<none>"))
    if status == 200 and code in (0, None):
        log("[LOGIN] SMS requested for %s****%s"
            % (phone[:3], phone[-4:]))
        log("[LOGIN] next: python3 wb_login.py verify %s <sms_code>"
            % (phone[:3] + "****" + phone[-4:]))
        return 0
    if code == 10001 and "frequently" in msg.lower():
        log("[LOGIN] too frequent, wait a minute and retry")
    return 4


def cmd_verify(phone, sms_code):
    phone = phone.strip()
    sms_code = sms_code.strip()
    status, raw = post_json("/v2/plugin/login/token", {
        "login_method": "phone",
        "phone": phone,
        "sms_code": sms_code,
    })
    try:
        j = json.loads(raw)
    except Exception:  # noqa: BLE001
        j = {}
    msg = str(j.get("msg") or "")[:200]
    log("[LOGIN] login/token HTTP %s code=%s msg=%s"
        % (status, j.get("code"), msg or "<none>"))
    if status != 200:
        log("[LOGIN] login failed; nothing saved")
        return 2
    toks = pick_tokens(j)
    at = toks.get("accessToken", "")
    rt = toks.get("refreshToken", "")
    if not at or not rt:
        log("[LOGIN] response had no token pair (accessToken=%s refreshToken=%s)"
            % (bool(at), bool(rt)))
        return 4

    ac, rc = claims(at), claims(rt)
    if not ac:
        log("[LOGIN] accessToken is not a decodable JWT; refused")
        return 4
    if EXPECTED_SUB and str(ac.get("sub") or "") != EXPECTED_SUB:
        log("[LOGIN] token belongs to sub=%s, expected %s; refused"
            % (ac.get("sub"), EXPECTED_SUB))
        return 4
    if rc and str(rc.get("typ") or "") not in ("Offline", "offline"):
        log("[LOGIN] WARN: refreshToken typ=%s (expected Offline)"
            % rc.get("typ"))
    if not rc:
        log("[LOGIN] refreshToken is not a decodable JWT; refused")
        return 4

    save_session(at, rt)
    exp = int(ac.get("exp") or 0)
    rexp = int(rc.get("exp") or 0)
    log("[LOGIN] session saved: %s (mode 0600)" % SESSION_FILE)
    log("[LOGIN] accessToken  %s exp=%s"
        % (mask(at), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp))
           if exp else "?"))
    log("[LOGIN] refreshToken %s exp=%s"
        % (mask(rt), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rexp))
           if rexp else "?"))
    return 0


def cmd_status():
    if not os.path.exists(SESSION_FILE):
        log("[LOGIN] no session file at %s" % SESSION_FILE)
        return 2
    d = json.loads(open(SESSION_FILE, encoding="ascii").read())
    at = d.get("accessToken", "")
    rt = d.get("refreshToken", "")
    ac = claims(at) or {}
    rc = claims(rt) or {}
    now = time.time()
    log("[LOGIN] file   : %s (mode %o)"
        % (SESSION_FILE, os.stat(SESSION_FILE).st_mode & 0o777))
    log("[LOGIN] access : %s exp=%s (%+.1f days)"
        % (mask(at), time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(ac["exp"]))
           if ac.get("exp") else "?",
           (float(ac["exp"]) - now) / 86400.0 if ac.get("exp") else 0))
    log("[LOGIN] refresh: %s typ=%s exp=%s"
        % (mask(rt), rc.get("typ"),
           time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rc["exp"]))
           if rc.get("exp") else "?"))
    return 0


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    action = sys.argv[1]
    if action == "send" and len(sys.argv) == 3:
        return cmd_send(sys.argv[2])
    if action == "verify" and len(sys.argv) >= 4:
        return cmd_verify(sys.argv[2], sys.argv[3])
    if action == "status":
        return cmd_status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
