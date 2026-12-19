#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Replay the task-prompt write-back from this sandbox's session.json.

When a token refresh succeeds but the write-back to the scheduled task
prompt fails, the rotated pair exists only in session.json here. This
script retries that write-back with backoff. It is idempotent: if the
prompt already carries the pair it exits 0 immediately.

Usage:
    python3 resync.py [--attempts 6] [--interval 10]

Environment:
    WB_SESSION_FILE    path to session.json (default /root/.workbuddy-checkin)
    WB_TASK_ID         scheduled task id (required)
    WB_SCHEDULER_BASE  scheduler base (default http://auth.proxy/codebuddy)
    WB_SYNC_TASK       set 0 to disable the write-back

Exit codes:
    0  synced (or already in sync)
    1  still failing after all attempts
    5  no usable session to replay
ASCII only.
"""

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import checkin  # noqa: E402


def log(msg):
    print(msg, flush=True)


def main():
    ap = argparse.ArgumentParser(
        description="Replay the task-prompt token write-back")
    ap.add_argument("--attempts", type=int, default=6,
                    help="total attempts (default 6)")
    ap.add_argument("--interval", type=float, default=10.0,
                    help="seconds between attempts (default 10)")
    a = ap.parse_args()

    log("=" * 58)
    log("WorkBuddy check-in resync  %s"
        % time.strftime("%Y-%m-%d %H:%M:%S"))
    log("=" * 58)

    if not checkin.SYNC_TASK_PROMPT:
        log("[RESYNC] disabled by WB_SYNC_TASK=0")
        return 0
    if not checkin.TASK_ID:
        log("[RESYNC] WB_TASK_ID is not set; nothing to write back to")
        return 5

    sess = checkin.load_session()
    if not sess:
        log("[RESYNC] no session.json at %s; nothing to replay"
            % checkin.SESSION_FILE)
        return 5

    attempts = max(1, a.attempts)
    for i in range(1, attempts + 1):
        if checkin.sync_task_prompt(sess["accessToken"],
                                    sess["refreshToken"]):
            log("[RESYNC] OK on attempt %d/%d" % (i, attempts))
            return 0
        if i < attempts:
            log("[RESYNC] attempt %d/%d failed; next in %.0fs"
                % (i, attempts, a.interval))
            time.sleep(max(0.0, a.interval))

    log("[RESYNC] FAILED after %d attempts" % attempts)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("[RESYNC] interrupted")
        sys.exit(130)
