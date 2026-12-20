#!/usr/bin/env python3
"""Minimal Library bootstrap for the WorkBuddy check-in task (ASCII only).
Decodes the prompt pair, refreshes it early if needed (writing the rotated pair
back to the prompt), fetches the code-only zip from the Library node, arms
session.json and runs checkin.py. Exit codes: 0/2/3/5.
"""
import base64, hashlib, io, json, os, re, subprocess, sys, time, urllib.error, urllib.request, zipfile

# Injected in memory by build_prompt.py; blank in the repo on disk.
EMBEDDED_AUTH_B64 = ""
EMBEDDED_TASK_ID = ""
EMBEDDED_LIB_NODE_ID = ""
LIB_HOST = os.environ.get("WB_LIB_HOST") or "https://www.workbuddy.cn"
NODE = (os.environ.get("WB_LIB_NODE_ID") or EMBEDDED_LIB_NODE_ID).strip()
WORK = os.environ.get("WB_WORK_DIR") or "/root/.workbuddy-checkin"
TASK = (os.environ.get("WB_TASK_ID") or EMBEDDED_TASK_ID).strip()
SCHED = os.environ.get("WB_SCHEDULER_BASE") or "http://auth.proxy/codebuddy"
SUB = os.environ.get("WB_EXPECTED_SUB", "").strip()
UA = "WorkBuddy-Checkin/1.9"
IMG = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp")
# The embedded credential is wrapped into short quoted lines (76 chars each)
# so no single line in the prompt is thousands of chars long (long lines get
# drifted when the prompt is written through a UI). Both forms are accepted.
AUTH_RE = r'EMBEDDED_AUTH_B64 = (?:\((?:\s*"[^"]*")+\s*\)|"[^"]*")'

def wrap(enc):
    return "(\n" + "".join('    "%s"\n' % enc[i:i + 76]
                           for i in range(0, len(enc), 76)) + ")"

def log(m):
    print(m, flush=True)

def claims(t):
    try:
        p = str(t).split(".")
        return json.loads(base64.urlsafe_b64decode(p[1] + "=" * (-len(p[1]) % 4)))
    except Exception:
        return None

def cred():
    try:
        a = (json.loads(base64.b64decode(EMBEDDED_AUTH_B64)) or {}).get("auth") or {}
        at = str(a.get("accessToken") or "").strip()
        rt = str(a.get("refreshToken") or "").strip()
        d = str(a.get("domain") or "www.workbuddy.cn").strip()
        d = d if d.startswith("http") else "https://" + d
        if not at:
            raise ValueError("no accessToken")
        return at, rt, d.rstrip("/")
    except Exception as e:
        log("[BOOT] cannot decode prompt credential: %s" % e)
        sys.exit(5)

def toks(o):
    r, st = {}, [o]
    while st:
        c = st.pop()
        for k, v in (c.items() if isinstance(c, dict) else ()):
            if isinstance(v, str) and "." in v:
                if k in ("accessToken", "access_token") and "accessToken" not in r:
                    r["accessToken"] = v
                elif k in ("refreshToken", "refresh_token") and "refreshToken" not in r:
                    r["refreshToken"] = v
            elif isinstance(v, dict):
                st.append(v)
    return r

def refresh(dom, rt):
    try:
        req = urllib.request.Request(
            dom.rstrip("/") + "/v2/plugin/auth/token/refresh", data=b"{}", method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": UA, "X-Refresh-Token": rt,
                     "X-Auth-Refresh-Source": "plugin"})
        with urllib.request.urlopen(req, timeout=20) as r:
            t = toks(json.loads(r.read().decode("utf-8", "replace")))
        at = str(t.get("accessToken") or "")
        rt2 = str(t.get("refreshToken") or rt)
        c = claims(at)
        if not at or not isinstance(c, dict) or (SUB and str(c.get("sub") or "") != SUB):
            log("[BOOT] refresh returned no usable token")
            return None
        return at, rt2
    except urllib.error.HTTPError as e:
        log("[BOOT] refresh HTTP %d" % e.code)
    except Exception as e:
        log("[BOOT] refresh network error: %s" % str(e)[:100])
    return None

def sync_once(at, rt):
    try:
        pl = {"auth": {"accessToken": at, "domain": "www.workbuddy.cn",
                       "tokenType": "Bearer", "refreshToken": rt}}
        enc = base64.b64encode(json.dumps(pl, separators=(",", ":")).encode()).decode()
        url = "%s/v2/as/scheduler/tasks/%s" % (SCHED, TASK)
        hdr = {"Authorization": "Bearer %s" % at, "Accept": "application/json", "User-Agent": UA}
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=20) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))["data"]
        ac = d.get("agentConfig") or {}
        p = ac.get("prompt") or ""
        m = re.search(AUTH_RE, p)
        if not m:
            log("[BOOT] prompt not editable; skipped")
            return False
        if "".join(re.findall(r'"([^"]*)"', m.group(0))) == enc:
            return True
        new = p[:m.start()] + "EMBEDDED_AUTH_B64 = " + wrap(enc) + p[m.end():]
        sha = hashlib.sha256(enc.encode()).hexdigest()
        new = re.sub(r"(b64_len\s*:\s*)\d+", lambda x: x.group(1) + str(len(enc)), new)
        new = re.sub(r"(b64_mod4\s*:\s*)\d+", lambda x: x.group(1) + str(len(enc) % 4), new)
        new = re.sub(r"(sha256\s*:\s*)[0-9a-f]{64}", lambda x: x.group(1) + sha, new)
        body = {k: d.get(k) for k in ("name", "frequencyType", "cronExpr", "timezone",
                                      "timeoutSec", "retryCount", "retryIntervalSec", "status")}
        body["agentConfig"] = dict(ac, prompt=new)
        req = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="PUT",
            headers=dict(hdr, **{"Content-Type": "application/json; charset=utf-8"}))
        with urllib.request.urlopen(req, timeout=30) as r:
            ok = r.status == 200
        log("[BOOT] prompt updated with rotated pair" if ok else "[BOOT] prompt update HTTP %d" % r.status)
        return ok
    except Exception as e:
        log("[BOOT] prompt sync failed: %s" % str(e)[:120])
        return False

def sync(at, rt):
    if not TASK:
        log("[BOOT] no WB_TASK_ID configured; skipping prompt write-back")
        return False
    for i in range(1, 4):
        if sync_once(at, rt):
            if i > 1:
                log("[BOOT] prompt sync succeeded on attempt %d/3" % i)
            return True
        if i < 3:
            w = (3, 8, 20)[i - 1]
            log("[BOOT] prompt sync attempt %d/3 failed; retrying in %ds" % (i, w))
            time.sleep(w)
    log("[BOOT] prompt sync gave up after 3 attempts")
    return False

def fetch(at):
    req = urllib.request.Request(
        LIB_HOST.rstrip("/") + "/space/api/agent/v1/get-drive-file",
        data=json.dumps({"nodeId": NODE}).encode("utf-8"), method="POST",
        headers={"Authorization": "Bearer " + at, "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        out = json.loads(r.read().decode("utf-8", "replace"))
    if out.get("code") not in (0, "0"):
        raise RuntimeError("get-drive-file code=%s msg=%s"
                           % (out.get("code"), str(out.get("msg"))[:120]))
    url = str((out.get("data") or {}).get("downloadUrl") or "").strip()
    if not url:
        raise RuntimeError("library returned no downloadUrl")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
        data = r.read()
    if len(data) < 100 or data[:2] != b"PK":
        raise RuntimeError("not a zip (%d bytes)" % len(data))
    return data

def extract(data):
    os.makedirs(WORK, mode=0o700, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for i in z.infolist():
            n = i.filename
            if not n or "/" in n or "\\" in n or ".." in n or n.startswith(".") \
                    or n.lower().endswith(IMG):
                continue
            with z.open(i) as s, open(os.path.join(WORK, n), "wb") as d:
                d.write(s.read())
    return os.path.join(WORK, "checkin.py")

def local():
    fp = os.path.join(WORK, "session.json")
    if not os.path.isfile(fp):
        return None
    try:
        with open(fp, "r", encoding="ascii") as f:
            d = json.load(f)
        at = str(d.get("accessToken") or "").strip()
        rt = str(d.get("refreshToken") or "").strip()
        if at and rt:
            return at, rt, int(d.get("updatedAt") or 0)
    except Exception as e:
        log("[BOOT] local session unreadable: %s" % str(e)[:100])
    return None

def prefer(at, rt):
    loc = local()
    if loc and int((claims(loc[0]) or {}).get("exp") or 0) > int((claims(at) or {}).get("exp") or 0):
        log("[BOOT] local session is fresher than the prompt; adopting it and re-syncing")
        sync(loc[0], loc[1])
        return loc[0], loc[1]
    return at, rt

def arm(at, rt, dom):
    fp = os.path.join(WORK, "session.json")
    loc = local()
    same = bool(loc and loc[0] == at and loc[1] == rt)
    upd = loc[2] if (same and loc[2]) else int(time.time())
    pl = {"accessToken": at, "refreshToken": rt, "domain": dom.replace("https://", ""),
          "updatedAt": upd, "exp": int((claims(at) or {}).get("exp") or 0)}
    tmp = fp + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        json.dump(pl, f)
    os.replace(tmp, fp)
    os.chmod(fp, 0o600)

def main():
    log("=" * 58)
    log("WorkBuddy check-in bootstrap (Library)  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    log("=" * 58)
    at, rt, dom = cred()
    at, rt = prefer(at, rt)
    exp = int((claims(at) or {}).get("exp") or 0)
    if rt and (exp == 0 or exp - time.time() < 3600):
        if int((claims(rt) or {}).get("exp") or 0) > time.time():
            log("[BOOT] access token near/after expiry -> refreshing first")
            got = refresh(dom, rt)
            if got:
                at, rt = got
                ac = claims(at) or {}
                log("[BOOT] refreshed, new expiry %s"
                    % time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ac.get("exp") or 0))))
                sync(at, rt)
    if not NODE:
        log("[BOOT] no Library node id in this prompt")
        log("[BOOT] rebuild the prompt with --publish (see README)")
        return 5
    log("[BOOT] fetching project archive from Library ...")
    try:
        data = fetch(at)
    except urllib.error.HTTPError as e:
        log("[BOOT] download failed: HTTP %d" % e.code)
        return 2 if e.code in (401, 403) else 3
    except Exception as e:
        log("[BOOT] download failed: %s" % str(e)[:140])
        return 3
    try:
        script = extract(data)
    except Exception as e:
        log("[BOOT] unzip failed: %s" % str(e)[:140])
        return 3
    log("[BOOT] archive %d bytes from Library unpacked -> %s" % (len(data), WORK))
    arm(at, rt, dom)
    log("[BOOT] session armed with %s...%s" % (at[:4], at[-4:]))
    log("")
    env = dict(os.environ)
    env["WB_SESSION_FILE"] = os.path.join(WORK, "session.json")
    return subprocess.call([sys.executable, script] + sys.argv[1:], cwd=WORK, env=env)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        log("[BOOT] unexpected error: %s" % str(exc)[:160])
        sys.exit(3)
