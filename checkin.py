#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WorkBuddy daily check-in (self-contained, ASCII-only).

Reads its token pair from the sandbox session file written by the task
bootstrap / wb_login.py. No external dependency; 100% ASCII.

Usage:
    python3 checkin.py              # query + claim if needed
    python3 checkin.py --dry-run    # query only, never claim
    python3 checkin.py --verbose    # print raw API response (token masked)

Exit codes:
    0  OK       claim succeeded, or already checked in today
    2  AUTH     login state invalid or expired
    3  NETWORK  network error, safe to retry
    4  API      business-level API error
    5  CONFIG   session file missing/invalid or wrong account

Safety:
    - Tokens are always masked in output; full values are never printed.
    - Only the check-in endpoints, the refresh endpoint and (after a
      rotation) the task-prompt write-back are called.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

EXIT_OK = 0
EXIT_AUTH = 2
EXIT_NETWORK = 3
EXIT_API = 4
EXIT_CONFIG = 5

PATH_STATUS = "/v2/billing/meter/checkin-activity-status"
PATH_CHECKIN = "/v2/billing/meter/daily-checkin"

CODE_ALREADY_CHECKED_IN = 10001

# --- Buddy travel (best effort, current buddy only) -------------------------
# One trip per day: claim the gift once the buddy has arrived, then send it
# out again while the daily limit allows. Set WB_TRAVEL=0 to disable.
TRAVEL_STATUS_PATH = "/activity/growth/buddy/travel/status"
TRAVEL_CONFIG_PATH = "/activity/growth/buddy/travel/config"
TRAVEL_DEPART_PATH = "/activity/growth/buddy/travel/depart"
TRAVEL_CLAIM_PATH = "/activity/growth/buddy/travel/claim"
TRAVEL_ENABLE = os.environ.get("WB_TRAVEL", "1") != "0"
TRAVEL_MAX_ROUNDS = 4

USER_AGENT = "WorkBuddy-Checkin/1.9 (ascii-only)"
TIMEOUT_SEC = 20
MAX_RETRY = 3

# Optional: only this account may be checked in (JWT "sub" claim).
# Set WB_EXPECTED_SUB to refuse a session file that belongs to another
# account; empty disables the check.
EXPECTED_SUB = os.environ.get("WB_EXPECTED_SUB", "").strip()

# --- Sandbox-owned session (SMS login + rotate on refresh) ----------------
# Created by wb_login.py / the task bootstrap; holds the accessToken +
# refreshToken pair. After every rotation the new pair is written here
# and back into the task prompt.
SESSION_FILE = os.environ.get("WB_SESSION_FILE") or \
    "/root/.workbuddy-checkin/session.json"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
REFRESH_BEFORE_DAYS = 3.0    # refresh when accessToken is this close to exp
REFRESH_MAX_AGE_DAYS = 10.0  # or when last refresh is older than this

# The scheduled task runs in its own sandbox, so its filesystem may not
# persist between runs. After a refresh we therefore write the new pair
# back into the task prompt itself, so any future run can start from fresh
# credentials even on a blank disk. The prompt is the ONLY persistent
# copy; the Library archive holds code only.
TASK_ID = os.environ.get("WB_TASK_ID", "").strip()
SCHEDULER_BASE = os.environ.get("WB_SCHEDULER_BASE") or \
    "http://auth.proxy/codebuddy"
SYNC_TASK_PROMPT = os.environ.get("WB_SYNC_TASK", "1") != "0"
# A rotated pair is useless until the prompt carries it. Failed write-backs
# are retried in-process (total budget well under the task timeout); if every
# attempt fails, resync.py can replay them later from session.json.
SYNC_ATTEMPTS = int(os.environ.get("WB_SYNC_ATTEMPTS") or "4")
SYNC_DELAYS = tuple(
    int(x) for x in (os.environ.get("WB_SYNC_DELAYS") or "5,15,40").split(",")
    if x.strip().isdigit()) or (5,)

def mask_token(token):
    if not token:
        return "<empty>"
    t = str(token).strip()
    if len(t) <= 10:
        return "*" * len(t)
    return "%s...%s (len=%d)" % (t[:4], t[-4:], len(t))


def sanitize_text(text, token=None):
    if text is None:
        return ""
    s = str(text)
    if token and len(str(token)) > 10:
        s = s.replace(str(token), mask_token(token))
    s = re.sub(
        r'("(?:accessToken|access_token|refreshToken|refresh_token|token)"\s*:\s*")([^"]{11,})(")',
        lambda m: m.group(1) + mask_token(m.group(2)) + m.group(3),
        s, flags=re.IGNORECASE)
    # last line of defence: any bare JWT-shaped string (three dot-joined parts)
    s = re.sub(
        r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}',
        lambda m: mask_token(m.group(0)), s)
    return s


def log(msg):
    print(msg, flush=True)


def jwt_claims(token):
    """Decode the JWT payload without verifying the signature.

    Used only for local pre-flight checks (expiry, account id). The
    server is still the only authority on whether the token works.
    Returns None when the token is not a well-formed JWT.
    """
    try:
        parts = str(token).split(".")
        if len(parts) < 2:
            return None
        body = parts[1]
        body += "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:  # noqa: BLE001
        return str(ts)


def is_expired(claims, skew_sec=60):
    if not isinstance(claims, dict):
        return None
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        return None
    return float(exp) <= time.time() + skew_sec


def guard_claims(claims, expected_sub):
    """Refuse to run when the credential belongs to another account.

    A wrong-token mix-up would otherwise silently check in someone else,
    so this is a hard stop with EXIT_CONFIG.
    """
    if not isinstance(claims, dict):
        log("[CONFIG] WARN: could not parse JWT claims; skipping account check.")
        return
    sub = str(claims.get("sub") or "")
    if expected_sub and sub != expected_sub:
        log("[CONFIG] Credential belongs to a different account.")
        log("[CONFIG] expected sub: %s" % expected_sub)
        log("[CONFIG] actual   sub: %s" % (sub or "<empty>"))
        log("[RESULT] CONFIG_ERROR (account mismatch, refused to check in)")
        sys.exit(EXIT_CONFIG)


def _pick_tokens(obj):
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


def load_session():
    """Read the sandbox-owned session file. None when absent/invalid."""
    try:
        if not os.path.exists(SESSION_FILE):
            return None
        with open(SESSION_FILE, "r", encoding="ascii") as f:
            d = json.load(f)
        at = str(d.get("accessToken") or "").strip()
        rt = str(d.get("refreshToken") or "").strip()
        if not at or not rt:
            return None
        dom = str(d.get("domain") or "www.workbuddy.cn")
        if not dom.startswith("http"):
            dom = "https://" + dom
        return {"accessToken": at, "refreshToken": rt,
                "domain": dom.rstrip("/"),
                "updatedAt": float(d.get("updatedAt") or 0)}
    except Exception as e:  # noqa: BLE001
        log("[SESSION] unreadable: %s" % e)
        return None


def save_session(access, refresh, domain):
    """Atomic 0600 write. Never raises: a failed save is only logged."""
    try:
        d = os.path.dirname(SESSION_FILE)
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
        payload = {
            "accessToken": access,
            "refreshToken": refresh,
            "domain": domain.replace("https://", ""),
            "updatedAt": int(time.time()),
            "exp": int((jwt_claims(access) or {}).get("exp") or 0),
        }
        tmp = SESSION_FILE + ".tmp.%d" % os.getpid()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            json.dump(payload, f)
        os.replace(tmp, SESSION_FILE)
        os.chmod(SESSION_FILE, 0o600)
        return True
    except Exception as e:  # noqa: BLE001
        log("[SESSION] save failed: %s" % e)
        return False


def refresh_session(domain, refresh):
    """POST /v2/plugin/auth/token/refresh. Returns (at, rt) or None.

    The server rotates the refresh token on every call: the old one is dead
    afterwards. Callers MUST persist the returned pair.
    """
    url = domain.rstrip("/") + REFRESH_PATH
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "X-Refresh-Token": refresh,
        "X-Auth-Refresh-Source": "plugin",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        log("[REFRESH] HTTP %d: %s" % (e.code, sanitize_text(body, refresh)))
        return None
    except Exception as e:  # noqa: BLE001
        log("[REFRESH] network error: %s" % e)
        return None
    try:
        j = json.loads(raw)
    except Exception:  # noqa: BLE001
        log("[REFRESH] non-JSON response")
        return None
    toks = _pick_tokens(j)
    at = toks.get("accessToken") or ""
    rt = toks.get("refreshToken") or refresh
    if not at:
        log("[REFRESH] no accessToken in response: %s"
            % sanitize_text(raw[:200], refresh))
        return None
    ac = jwt_claims(at)
    if not isinstance(ac, dict) or \
            str(ac.get("sub") or "") != EXPECTED_SUB:
        log("[REFRESH] new token belongs to another account; refused")
        return None
    return at, rt


# --- Prompt credential block ------------------------------------------------
# EMBEDDED_AUTH_B64 is stored as short quoted chunks joined implicitly by
# Python (one 76-char chunk per line) so the prompt has no super-long line
# that could drift when written through a UI. The single-line legacy form is
# still accepted when reading/updating.
AUTH_RE = r'EMBEDDED_AUTH_B64 = (?:\((?:\s*"[^"]*")+\s*\)|"[^"]*")'


def wrap_b64(enc):
    return "(\n" + "".join('    "%s"\n' % enc[i:i + 76]
                           for i in range(0, len(enc), 76)) + ")"


def sync_task_prompt(access, refresh):
    """Persist the rotated pair into the scheduled task's own prompt.

    Best-effort: failure is logged and never changes the exit code. This is
    what keeps the setup alive when the task's sandbox is recreated between
    runs (its local session file would be gone in that case).
    """
    if not SYNC_TASK_PROMPT:
        log("[SYNC] disabled by WB_SYNC_TASK=0")
        return False
    if not TASK_ID:
        log("[SYNC] no WB_TASK_ID configured; skipping prompt write-back")
        return False
    try:
        payload = {"auth": {"accessToken": access, "domain": "www.workbuddy.cn",
                            "tokenType": "Bearer", "refreshToken": refresh}}
        enc = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode()).decode()
        url = "%s/v2/as/scheduler/tasks/%s" % (SCHEDULER_BASE, TASK_ID)
        hdr = {"Authorization": "Bearer %s" % access,
               "Accept": "application/json", "User-Agent": USER_AGENT}
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))["data"]
        ac = d.get("agentConfig") or {}
        prompt = ac.get("prompt") or ""
        m = re.search(AUTH_RE, prompt)
        if not m:
            log("[SYNC] task prompt not editable; skipped")
            return False
        if "".join(re.findall(r'"([^"]*)"', m.group(0))) == enc:
            log("[SYNC] task prompt already carries this pair")
            return True
        new = prompt[:m.start()] + "EMBEDDED_AUTH_B64 = " + wrap_b64(enc) \
            + prompt[m.end():]
        new = re.sub(r"(b64_len\s*:\s*)\d+",
                     lambda m: m.group(1) + str(len(enc)), new)
        new = re.sub(r"(b64_mod4\s*:\s*)\d+",
                     lambda m: m.group(1) + str(len(enc) % 4), new)
        sha = hashlib.sha256(enc.encode()).hexdigest()
        new = re.sub(r"(sha256\s*:\s*)[0-9a-f]{64}",
                     lambda m: m.group(1) + sha, new)
        body = {k: d.get(k) for k in (
            "name", "frequencyType", "cronExpr", "timezone",
            "timeoutSec", "retryCount", "retryIntervalSec", "status")}
        body["agentConfig"] = dict(ac, prompt=new)
        req2 = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="PUT",
            headers=dict(hdr, **{"Content-Type":
                                 "application/json; charset=utf-8"}))
        with urllib.request.urlopen(req2, timeout=30) as r:
            ok = r.status == 200
        log("[SYNC] task prompt updated with the rotated pair"
            if ok else "[SYNC] update returned HTTP %d" % r.status)
        return ok
    except Exception as e:  # noqa: BLE001
        log("[SYNC] task prompt update failed: %s"
            % sanitize_text(str(e)[:140], access))
        return False


def sync_with_retry(access, refresh, attempts=None, delays=None):
    """Call sync_task_prompt with backoff. Alerts WeChat on final failure.

    The alert is informational only: the check-in itself may still succeed,
    and the rotated pair remains in this sandbox's session.json so a later
    run (same sandbox) or resync.py can replay the write-back.
    """
    if not SYNC_TASK_PROMPT:
        log("[SYNC] disabled by WB_SYNC_TASK=0")
        return False
    attempts = max(1, int(attempts or SYNC_ATTEMPTS))
    delays = tuple(delays) if delays is not None else SYNC_DELAYS
    for i in range(1, attempts + 1):
        if sync_task_prompt(access, refresh):
            if i > 1:
                log("[SYNC] succeeded on attempt %d/%d" % (i, attempts))
            return True
        if i < attempts:
            wait = delays[min(i - 1, len(delays) - 1)] if delays else 0
            log("[SYNC] attempt %d/%d failed; retrying in %ds"
                % (i, attempts, wait))
            time.sleep(max(0, wait))
    log("[SYNC] gave up after %d attempts; run resync.py in this sandbox"
        " to replay the write-back" % attempts)
    return False


def api_request(domain, path, token, method="GET", payload=None,
                retry=MAX_RETRY):
    url = domain + path
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    last_err = None
    for attempt in range(1, retry + 1):
        req = urllib.request.Request(url, data=body, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return "ok", resp.getcode(), json.loads(raw), raw
                except json.JSONDecodeError:
                    return "ok", resp.getcode(), {"_raw": raw}, raw
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read().decode("utf-8", errors="replace")
            except Exception:
                raw = ""
            if status in (401, 403):
                return "auth", status, _try_json(raw), raw
            if status >= 500:
                last_err = "HTTP %d" % status
                if attempt < retry:
                    time.sleep(1.5 * attempt)
                    continue
                return "network", status, _try_json(raw), raw
            return "api", status, _try_json(raw), raw
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = str(e)
            if attempt < retry:
                time.sleep(1.5 * attempt)
                continue
            return "network", 0, None, last_err
        except Exception as e:  # noqa: BLE001
            return "api", 0, None, "unexpected: %s" % e
    return "network", 0, None, last_err or "unknown"


def api_post(domain, path, token, retry=MAX_RETRY):
    return api_request(domain, path, token, "POST", {}, retry=retry)


def _try_json(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"_raw": raw}


def pick(data, *keys, default=None):
    if not isinstance(data, dict):
        return default
    cands = [data]
    for w in ("data", "result", "payload"):
        if isinstance(data.get(w), dict):
            cands.append(data[w])
    for c in cands:
        for k in keys:
            if k in c and c[k] is not None:
                return c[k]
    return default


def response_code(data):
    if not isinstance(data, dict):
        return None
    for k in ("code", "errCode", "errcode", "errorCode", "retCode"):
        v = data.get(k)
        if v is None:
            continue
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return None


def describe_status(data):
    done = pick(data, "today_checked_in", "todayCheckedIn", "checkedIn",
                "checked_in", "isCheckedIn", "signed", "isSigned")
    if done is None:
        st = pick(data, "status", "checkinStatus")
        if isinstance(st, bool):
            done = st
        elif isinstance(st, (int, str)):
            done = str(st) in ("1", "true", "True", "CHECKED", "DONE")
    if isinstance(done, str):
        done = done.strip().lower() in ("1", "true", "yes", "y", "checked")
    return done


def extract_points(data):
    v = pick(data, "today_credit", "todayCredit", "points", "rewardPoints",
             "reward", "obtainPoints", "credit")
    if isinstance(v, dict):
        v = v.get("value") or v.get("points")
    return v


def extract_streak(data):
    return pick(data, "streak_days", "streakDays", "continuousDays",
                "continuous_days", "streak")


def extract_balance(data):
    return pick(data, "total_credits", "totalCredits", "balance",
                "totalPoints", "pointsBalance")


def extract_activity(data):
    return pick(data, "activity_name", "activityName", "theme_name")


def travel_get_status(domain, token):
    """Return (status_dict, error_text); error_text is empty on success."""
    kind, status, data, raw = api_request(domain, TRAVEL_STATUS_PATH, token,
                                          "GET")
    if kind == "auth":
        return None, "auth rejected (HTTP %s)" % status
    if kind == "network":
        return None, "network error: %s" % sanitize_text(raw, token)
    code = response_code(data)
    if kind == "api" or (code is not None and code != 0):
        msg = pick(data, "msg", "message", "error", default="")
        return None, "status API error (HTTP %s, code %s) %s" % (
            status, code, sanitize_text(str(msg), token))
    inner = pick(data, "data")
    return (inner if isinstance(inner, dict) else {}), ""


def travel_pick_location(domain, token):
    """Pick today's destination; every location shares the same reward band."""
    kind, status, data, raw = api_request(domain, TRAVEL_CONFIG_PATH, token,
                                          "GET")
    if kind != "ok":
        raise RuntimeError("config query failed (HTTP %s)" % status)
    locs = pick(data, "locations")
    if not isinstance(locs, list) or not locs:
        raise RuntimeError("config returned no locations")
    loc = locs[int(time.time() // 86400) % len(locs)]
    return loc.get("id"), str(loc.get("code") or "?")


def run_travel(domain, token, dry_run=False):
    """Advance Buddy travel for the currently selected buddy. Never raises.

    One trip per day: claim the gift once the buddy has arrived, then send it
    out again while the daily limit allows. Never changes the check-in exit
    code.
    """
    if not TRAVEL_ENABLE:
        log("[TRAVEL] disabled (WB_TRAVEL=0)")
        return
    try:
        _travel(domain, token, dry_run)
    except Exception as e:  # noqa: BLE001
        log("[TRAVEL] stopped after unexpected error: %s"
            % sanitize_text(str(e), token)[:140])


def _travel(domain, token, dry_run):
    log("")
    log("[TRAVEL] Buddy travel (current buddy only) ...")
    claimed = 0
    departed = 0
    for _ in range(TRAVEL_MAX_ROUNDS):
        st, err = travel_get_status(domain, token)
        if st is None:
            log("      FAIL %s" % err)
            return
        state = str(st.get("state") or "")
        limited = bool(st.get("daily_limit_reached"))
        loc = st.get("location") or {}
        loc_code = str(loc.get("code") or "?")
        arrive = st.get("arrive_at") or 0
        reward = st.get("reward_credit")
        log("      state=%s  limit=%s  location=%s%s"
            % (state or "?", limited, loc_code,
               "  arrive=%s" % fmt_ts(arrive)
               if arrive and state in ("traveling", "arrived") else ""))

        if state == "traveling":
            now = st.get("server_now") or time.time()
            if arrive:
                left = max(0, int((float(arrive) - float(now)) // 60))
                log("[TRAVEL] trip in progress, about %d min left; the gift"
                    " is claimed on a later run" % left)
            else:
                log("[TRAVEL] trip in progress; the gift is claimed on a"
                    " later run")
            return

        if state == "arrived":
            if claimed:
                log("[TRAVEL] gift claimed already; state not synced yet")
                return
            if dry_run:
                log("[TRAVEL] --dry-run: would claim the travel gift")
                return
            payload = ({"record_id": st["record_id"]}
                       if st.get("record_id") else {})
            kind, status, data, raw = api_request(
                domain, TRAVEL_CLAIM_PATH, token, "POST", payload)
            code = response_code(data)
            if kind != "ok" or (code is not None and code != 0):
                msg = pick(data, "msg", "message", "error", default="")
                log("      claim refused (HTTP %s, code %s) %s"
                    % (status, code, sanitize_text(str(msg), token)))
                return
            got = pick(data, "reward_credit", default=reward)
            log("[TRAVEL] claimed travel gift: %s credits"
                % (got if got is not None else "?"))
            claimed += 1
            continue

        if state == "idle":
            if limited:
                log("[TRAVEL] daily limit reached; nothing to depart today")
                return
            if departed:
                log("[TRAVEL] departed already; state not synced yet")
                return
            if dry_run:
                log("[TRAVEL] --dry-run: would depart")
                return
            loc_id, loc_code = travel_pick_location(domain, token)
            kind, status, data, raw = api_request(
                domain, TRAVEL_DEPART_PATH, token, "POST",
                {"location_id": loc_id})
            code = response_code(data)
            if kind != "ok" or (code is not None and code != 0):
                msg = pick(data, "msg", "message", "error", default="")
                log("      depart refused (HTTP %s, code %s) %s"
                    % (status, code, sanitize_text(str(msg), token)))
                return
            nloc = pick(data, "location", default={}) or {}
            narrive = pick(data, "arrive_at", default=0) or 0
            ncode = nloc.get("code") if isinstance(nloc, dict) else "?"
            log("[TRAVEL] departed to %s%s"
                % (ncode or loc_code,
                   ", arrive=%s" % fmt_ts(narrive) if narrive else ""))
            departed += 1
            continue

        log("[TRAVEL] unknown state %r; skipped" % state)
        return
    log("[TRAVEL] round limit reached; stopping")


def run(dry_run=False, verbose=False):
    log("=" * 58)
    log("WorkBuddy daily check-in (ascii-only)  %s"
        % time.strftime("%Y-%m-%d %H:%M:%S"))
    log("=" * 58)

    sess = load_session()
    if not sess:
        log("[CONFIG] no usable session file at %s" % SESSION_FILE)
        log("[CONFIG] create one via wb_login.py (SMS) or run the task"
            " bootstrap")
        log("[RESULT] CONFIG_ERROR (missing session)")
        return EXIT_CONFIG

    token = sess["accessToken"]
    refresh = sess["refreshToken"]
    domain = sess["domain"]
    claims = jwt_claims(token)
    age_days = ((time.time() - sess["updatedAt"]) / 86400.0
                if sess["updatedAt"] else None)

    log("[CONFIG] source  : sandbox session")
    log("[CONFIG] token   : %s (accessToken)" % mask_token(token))
    log("[CONFIG] refresh : %s" % mask_token(refresh))
    log("[CONFIG] domain  : %s" % domain)

    guard_claims(claims, EXPECTED_SUB)

    # --- auto renew through the refresh token ------------------------------
    r_claims = jwt_claims(refresh)
    r_exp = r_claims.get("exp") if isinstance(r_claims, dict) else None
    t_exp0 = claims.get("exp") if isinstance(claims, dict) else None
    due = False
    why = ""
    if r_exp is not None and float(r_exp) <= time.time():
        why = "refreshToken has expired"
    elif t_exp0 is not None and \
            float(t_exp0) - time.time() < REFRESH_BEFORE_DAYS * 86400:
        due, why = True, ("accessToken is within %.0f days of expiry"
                          % REFRESH_BEFORE_DAYS)
    elif age_days is not None and age_days > REFRESH_MAX_AGE_DAYS:
        due, why = True, "last refresh was %.1f days ago" % age_days
    if due:
        log("[REFRESH] %s -> requesting a new pair" % why)
        got = refresh_session(domain, refresh)
        if got:
            token, refresh = got
            claims = jwt_claims(token)
            saved = save_session(token, refresh, domain)
            log("[REFRESH] ok, new token %s%s"
                % (mask_token(token),
                   " (session saved)" if saved else ""))
            sync_with_retry(token, refresh)
        else:
            log("[REFRESH] failed; keeping the current token")
    elif why:
        log("[REFRESH] skipped: %s" % why)

    # Pre-flight expiry check: fail fast with a precise reason instead of
    # spending a round trip and reporting a vague 401.
    tok_exp = claims.get("exp") if isinstance(claims, dict) else None
    ref_claims = jwt_claims(refresh)
    ref_exp = ref_claims.get("exp") if isinstance(ref_claims, dict) else None
    if tok_exp is not None:
        log("[CONFIG] accessToken expires: %s" % fmt_ts(tok_exp))
    if ref_exp is not None:
        log("[CONFIG] refreshToken expires: %s" % fmt_ts(ref_exp))

    tok_dead = is_expired(claims)
    ref_dead = is_expired(ref_claims)

    # Last-resort fallback: the gateway accepts a valid refreshToken as a
    # Bearer when the accessToken is already dead and refresh was refused.
    if tok_dead is True:
        log("")
        log("[CONFIG] accessToken EXPIRED at %s (local clock)."
            % fmt_ts(tok_exp))
        if ref_dead is False:
            log("[FALLBACK] refreshToken still valid until %s; using it"
                " instead." % fmt_ts(ref_exp))
            rc = _run_with(refresh, domain, dry_run, verbose, "refreshToken")
            if rc == EXIT_OK:
                log("")
                log("[NOTE] Succeeded via refreshToken; run wb_login.py soon.")
            return rc
        if ref_dead is True:
            log("[CONFIG] refreshToken also EXPIRED at %s." % fmt_ts(ref_exp))
        log("")
        log("[RESULT] AUTH_FAIL (both tokens expired)")
        log("[ACTION] Re-login via wb_login.py (SMS) and rebuild the prompt.")
        return EXIT_AUTH

    rc = _run_with(token, domain, dry_run, verbose, "accessToken")
    if rc == EXIT_AUTH and ref_dead is not True:
        log("")
        log("[FALLBACK] accessToken rejected by server; retrying with"
            " refreshToken ...")
        rc2 = _run_with(refresh, domain, dry_run, verbose, "refreshToken")
        if rc2 == EXIT_OK:
            log("")
            log("[NOTE] Succeeded via refreshToken; run wb_login.py soon.")
            return EXIT_OK
        log("")
        log("[RESULT] AUTH_FAIL (both accessToken and refreshToken rejected)")
        return EXIT_AUTH
    return rc


def _run_with(token, domain, dry_run, verbose, label):

    log("")
    log("[1/2] Querying today's check-in status ...")
    kind, status, data, raw = api_post(domain, PATH_STATUS, token)

    if kind == "auth":
        log("      FAIL login state invalid (HTTP %d)" % status)
        log("")
        log("[RESULT] AUTH_FAIL")
        log("[ACTION] Token expired or revoked. Re-login via wb_login.py"
            " (SMS) and rebuild the prompt.")
        return EXIT_AUTH
    if kind == "network":
        log("      FAIL network error: %s" % sanitize_text(raw, token))
        log("")
        log("[RESULT] NETWORK_FAIL")
        log("[ACTION] Transient network issue. Safe to retry later.")
        return EXIT_NETWORK

    biz = response_code(data) if isinstance(data, dict) and "_raw" not in data else None

    if kind == "api" or (biz is not None and biz not in (0, CODE_ALREADY_CHECKED_IN)):
        msg = pick(data, "msg", "message", "error", default="")
        log("      FAIL status API error (HTTP %s, code %s) %s"
            % (status, biz, sanitize_text(msg, token)))
        log("      body: %s" % sanitize_text(raw, token)[:400])
        log("")
        log("[RESULT] API_FAIL  code=%s  (phase: status query, aborted)" % biz)
        return EXIT_API

    already = describe_status(data)
    if biz == CODE_ALREADY_CHECKED_IN:
        already = True
    if verbose and raw:
        log("      raw response: %s" % sanitize_text(raw, token)[:800])

    log("      HTTP %s  code %s  already_checked_in: %s"
        % (status, biz, already))
    act = extract_activity(data)
    if act:
        log("      activity: %s" % act)
    bal = extract_balance(data)
    streak = extract_streak(data)
    pts = extract_points(data)
    if bal is not None:
        log("      total_credits: %s" % bal)
    if pts is not None:
        log("      today_credit: %s" % pts)
    if streak is not None:
        log("      streak_days: %s" % streak)

    if already is True:
        log("")
        log("[2/2] Already checked in today. Nothing to claim.")
        log("")
        log("[RESULT] ALREADY_CHECKED_IN")
        if pts is not None:
            log("[INFO]   today_credit: %s" % pts)
        if streak is not None:
            log("[INFO]   streak_days: %s" % streak)
        if bal is not None:
            log("[INFO]   total_credits: %s" % bal)
        run_travel(domain, token, dry_run)
        return EXIT_OK

    if dry_run:
        log("")
        log("[2/2] --dry-run: skipping claim.")
        log("")
        log("[RESULT] DRY_RUN")
        run_travel(domain, token, dry_run=True)
        return EXIT_OK

    log("")
    log("[2/2] Claiming daily check-in ...")
    kind, status, data, raw = api_post(domain, PATH_CHECKIN, token)

    if kind == "auth":
        log("      FAIL login state invalid (HTTP %d)" % status)
        log("")
        log("[RESULT] AUTH_FAIL")
        log("[ACTION] Token expired. Re-login via wb_login.py (SMS).")
        return EXIT_AUTH
    if kind == "network":
        log("      FAIL network error: %s" % sanitize_text(raw, token))
        log("")
        log("[RESULT] NETWORK_FAIL")
        return EXIT_NETWORK

    biz2 = response_code(data)
    if verbose and raw:
        log("      raw response: %s" % sanitize_text(raw, token)[:800])

    # Idempotent: already checked in (HTTP 400 + code 10001) is a normal state
    if biz2 == CODE_ALREADY_CHECKED_IN:
        log("      HTTP %s  code %s (already checked in)" % (status, biz2))
        log("")
        log("[RESULT] ALREADY_CHECKED_IN")
        return EXIT_OK

    if kind == "api" or (biz2 is not None and biz2 != 0):
        msg = pick(data, "msg", "message", "error", default="")
        log("      FAIL business error (HTTP %s, code %s) %s"
            % (status, biz2, sanitize_text(msg, token)))
        log("      body: %s" % sanitize_text(raw, token)[:400])
        log("")
        log("[RESULT] API_FAIL  code=%s" % biz2)
        return EXIT_API

    log("      OK HTTP %s  code %s" % (status, biz2))
    log("")
    log("[RESULT] CHECKIN_SUCCESS")

    # Post-claim verification: re-query to confirm the claim actually landed
    try:
        k2, s2, d2, _ = api_post(domain, PATH_STATUS, token)
        if k2 == "ok":
            vdone = describe_status(d2)
            vstreak = extract_streak(d2)
            vbal = extract_balance(d2)
            log("[VERIFY]  re-check today_checked_in: %s" % vdone)
            if vdone is False:
                log("[WARN]    Claim API reported success but re-check shows"
                    " not checked in. Please investigate.")
            if vstreak is not None:
                log("[INFO]    streak_days: %s" % vstreak)
            if vbal is not None:
                log("[INFO]    total_credits: %s" % vbal)
    except Exception as e:  # noqa: BLE001
        log("[VERIFY]  skipped: %s" % e)

    run_travel(domain, token)
    return EXIT_OK


def main():
    ap = argparse.ArgumentParser(
        description="WorkBuddy daily check-in (self-contained, ASCII-only)")
    ap.add_argument("--dry-run", action="store_true",
                    help="query only, never claim")
    ap.add_argument("--verbose", action="store_true",
                    help="print raw API response (token masked)")
    a = ap.parse_args()
    try:
        rc = run(dry_run=a.dry_run, verbose=a.verbose)
    except KeyboardInterrupt:
        log("[RESULT] INTERRUPTED")
        rc = EXIT_NETWORK
    sys.exit(rc)


if __name__ == "__main__":
    main()