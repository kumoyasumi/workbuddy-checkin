#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rebuild the check-in task prompt (Library bootstrap flavour).

Usage:
    python3 build_prompt.py <session.json> [--dry] [--publish] [out-prompt]

What it does:
  1. reads accessToken + refreshToken from the session file
  2. refuses tokens belonging to another account (when WB_EXPECTED_SUB is
     set) or tokens that are already expired
  3. with --publish, uploads a code-only zip (no docs/ images) into the
     user's WorkBuddy Library and caches the node id in lib_node.txt next
     to the session file; later builds reuse it and overwrite in place
  4. embeds BOTH tokens (Base64) plus the Library node id into the
     bootstrap copy inside the task prompt (the prompt is the ONLY
     persistent credential holder; the Library archive stays code-only)
  5. renders the prompt from task-prompt-template.txt
  6. prints the transport fingerprints to compare after deployment

ASCII-only output so nothing can be mangled in transit.
"""

import base64
import hashlib
import json
import os
import re
import sys
import time

EXPECTED_SUB = os.environ.get("WB_EXPECTED_SUB", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
CHECKIN = os.path.join(HERE, "checkin.py")
BOOTSTRAP = os.path.join(HERE, "bootstrap.py")
TEMPLATE = os.path.join(HERE, "task-prompt-template.txt")
PROMPT = os.path.join(HERE, "task-prompt.txt")

# EMBEDDED_AUTH_B64 is rendered as short quoted chunks (76 chars per line)
# joined implicitly by Python, so the prompt has no single multi-thousand-char
# line that can drift when it is written through a UI. Reading accepts the
# legacy single-line form too.
AUTH_RE = r'EMBEDDED_AUTH_B64 = (?:\((?:\s*"[^"]*")+\s*\)|"[^"]*")'


def wrap_b64(enc):
    return "(\n" + "".join('    "%s"\n' % enc[i:i + 76]
                           for i in range(0, len(enc), 76)) + ")"


def die(msg):
    print("[BUILD] FAIL: %s" % msg)
    sys.exit(1)


def claims(tok):
    try:
        body = tok.split(".")[1]
        body += "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body).decode("utf-8"))
    except Exception:
        return None


def fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


def main():
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry" in sys.argv
    publish = "--publish" in sys.argv
    if not argv:
        die("usage: build_prompt.py <session.json> [--dry] [--publish]"
            " [out-prompt]")
    info_path = argv[0]
    out_prompt = argv[1] if len(argv) > 1 else PROMPT

    raw = open(info_path, "rb").read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        die("session file is not valid JSON: %s" % e)
    node = data.get("auth") if isinstance(data.get("auth"), dict) else data

    access = str(node.get("accessToken") or node.get("access_token") or "").strip()
    refresh = str(node.get("refreshToken") or node.get("refresh_token") or "").strip()
    domain = str(node.get("domain") or "www.workbuddy.cn").strip()
    if not access:
        die("no accessToken in %s" % info_path)
    if not domain.startswith("http"):
        domain = "https://" + domain
    domain_clean = domain.replace("https://", "").replace("http://", "").rstrip("/")

    ac = claims(access)
    if not ac:
        die("accessToken is not a decodable JWT - aborted")
    if EXPECTED_SUB and str(ac.get("sub") or "") != EXPECTED_SUB:
        die("accessToken belongs to sub=%s, expected %s"
            % (ac.get("sub"), EXPECTED_SUB))
    now = time.time()
    if float(ac.get("exp", 0)) <= now:
        die("accessToken already expired at %s" % fmt(ac["exp"]))
    rc = claims(refresh) if refresh else None
    if rc is not None and float(rc.get("exp", 0)) <= now:
        print("[BUILD] WARN: refreshToken already expired at %s - dropping it"
              % fmt(rc["exp"]))
        refresh = ""

    print("[BUILD] accessToken  exp=%s (%.1f days left)"
          % (fmt(ac["exp"]), (float(ac["exp"]) - now) / 86400.0))
    if refresh:
        print("[BUILD] refreshToken exp=%s (%.1f days left)  typ=%s"
              % (fmt(rc["exp"]), (float(rc["exp"]) - now) / 86400.0, rc.get("typ")))

    payload = {"auth": {"accessToken": access, "domain": domain_clean,
                        "tokenType": node.get("tokenType") or "Bearer"}}
    if refresh:
        payload["auth"]["refreshToken"] = refresh
    enc = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()

    # --- Library node: publish the code-only zip and reuse the cached id --
    node_file = os.path.join(os.path.dirname(os.path.abspath(info_path)),
                             "lib_node.txt")
    node_id = os.environ.get("WB_LIB_NODE_ID", "").strip()
    if not node_id and os.path.isfile(node_file):
        try:
            node_id = open(node_file, "r", encoding="ascii").read().strip()
        except Exception:
            node_id = ""
    if publish and not dry:
        sys.path.insert(0, HERE)
        import wb_lib
        try:
            node_id, zsize = wb_lib.publish_project(
                access, project_dir=HERE, node_id=node_id or None)
            with open(node_file, "w", encoding="ascii") as f:
                f.write(node_id + "\n")
            os.chmod(node_file, 0o600)
            print("[BUILD] library  : uploaded %d bytes -> node %s"
                  % (zsize, node_id))
        except Exception as e:  # noqa: BLE001
            die("library publish failed: %s" % str(e)[:160])
    elif publish:
        print("[BUILD] library  : skipped (dry)")
    if not node_id and not dry:
        die("no Library node id: run once with --publish"
            " (or set WB_LIB_NODE_ID)")
    if node_id and not re.match(r"^[A-Za-z0-9_-]+$", node_id):
        die("library node id has unexpected characters: %r" % node_id)

    # checkin.py carries no secrets and must stay pure ASCII. The token goes
    # only into the bootstrap copy embedded in the generated prompt.
    src = open(CHECKIN, "r", encoding="ascii", errors="strict").read()
    if sum(1 for ch in src if ord(ch) > 127):
        die("checkin.py contains non-ASCII chars - refusing to ship")

    # --- embed the token block into bootstrap in MEMORY only ---------------
    boot = open(BOOTSTRAP, "r", encoding="ascii", errors="strict").read()
    mb = re.search(AUTH_RE, boot)
    if not mb:
        die("could not locate EMBEDDED_AUTH_B64 in bootstrap.py")
    if "".join(re.findall(r'"([^"]*)"', mb.group(0))):
        die("bootstrap.py on disk still carries a credential - blank it")
    boot = boot[:mb.start()] + "EMBEDDED_AUTH_B64 = " + wrap_b64(enc) \
        + boot[mb.end():]
    task_id = os.environ.get("WB_TASK_ID", "").strip()
    mt = re.search(r'EMBEDDED_TASK_ID = "([^"]*)"', boot)
    if not mt:
        die("could not locate EMBEDDED_TASK_ID in bootstrap.py")
    if task_id and not task_id.isdigit():
        die("WB_TASK_ID must be numeric")
    boot, n = re.subn(r'EMBEDDED_TASK_ID = "[^"]*"',
                      lambda m: 'EMBEDDED_TASK_ID = "%s"' % task_id, boot, count=1)
    if n != 1:
        die("could not inject task id into bootstrap copy")
    mn = re.search(r'EMBEDDED_LIB_NODE_ID = "([^"]*)"', boot)
    if not mn:
        die("could not locate EMBEDDED_LIB_NODE_ID in bootstrap.py")
    if mn.group(1):
        die("bootstrap.py on disk still carries a library node id - blank it")
    boot, n = re.subn(r'EMBEDDED_LIB_NODE_ID = "[^"]*"',
                      lambda m: 'EMBEDDED_LIB_NODE_ID = "%s"' % node_id,
                      boot, count=1)
    if n != 1:
        die("could not inject library node id into bootstrap copy")
    if sum(1 for ch in boot if ord(ch) > 127):
        die("bootstrap.py contains non-ASCII chars - refusing to ship")

    b64_len = len(enc)
    sha = hashlib.sha256(enc.encode()).hexdigest()
    expiry = fmt(ac["exp"])[:10]

    # --- render prompt from template ---------------------------------------
    prompt = open(TEMPLATE, "r", encoding="ascii").read()
    if "<<<BOOTSTRAP>>>" not in prompt or "<<<END_BOOTSTRAP>>>" not in prompt:
        die("template is missing the BOOTSTRAP markers")
    body = boot.rstrip("\n")
    prompt, n = re.subn(r"(<<<BOOTSTRAP>>>\n).*?(\n<<<END_BOOTSTRAP>>>)",
                        lambda m: m.group(1) + body + m.group(2),
                        prompt, count=1, flags=re.S)
    if n != 1:
        die("could not inject bootstrap body")
    prompt = prompt.replace("__B64_LEN__", str(b64_len))
    prompt = prompt.replace("__B64_MOD4__", str(b64_len % 4))
    prompt = prompt.replace("__SHA256__", sha)
    prompt = prompt.replace("__EXPIRY__", expiry)
    if sum(1 for ch in prompt if ord(ch) > 127):
        die("task prompt contains non-ASCII chars - refusing to ship")
    if not dry:
        open(out_prompt, "w", encoding="ascii", newline="\n").write(prompt)
        os.chmod(out_prompt, 0o600)

    print("[BUILD] non_ascii: 0")
    print("[BUILD] b64_len  : %d" % b64_len)
    print("[BUILD] b64_mod4 : %d" % (b64_len % 4))
    print("[BUILD] sha256   : %s" % sha)
    print("[BUILD] bootstrap: %d bytes" % len(boot.encode()))
    print("[BUILD] prompt   : %s (%d bytes)" % (out_prompt, len(prompt.encode())))
    print("[BUILD] refresh embedded: %s" % ("yes" if refresh else "no"))
    print("[BUILD] task id embedded: %s" % (task_id or "(none: write-back off)"))
    print("[BUILD] library node: %s"
          % (node_id or "(none: run --publish)"))


if __name__ == "__main__":
    main()
