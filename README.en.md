# WorkBuddy Daily Auto Check-in

![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![dependencies](https://img.shields.io/badge/dependencies-0-22c55e)
![platform](https://img.shields.io/badge/WorkBuddy-cloud%20scheduled%20task-2563eb)

[中文](README.md) | English

> Use a WorkBuddy cloud scheduled task to complete the daily "Buddy加油站" check-in and claim credits automatically. Pure Python standard library, no client modification, no permission bypass, and no secrets in this repository.

## Highlights

- **Zero dependencies** – Python standard library only, no `pip install`.
- **No desktop client needed** – sign in once via SMS; the cloud task runs every day afterwards.
- **Automatic token renewal** – when the accessToken is close to expiry it refreshes with the refreshToken, then writes the rotated pair back into the task prompt.
- **No secrets in the repo** – the token pair lives only in the task prompt (single persistent copy) and in a 0600 `session.json` inside the sandbox at runtime.
- **Buddy travel included** – after check-in it settles the "Cat Travel" task: claims the gift when the buddy is back, then sends the same buddy out again (one trip per day; failures never affect the exit code; disable with `WB_TRAVEL=0`).
- **Code archive in your own Library** – the project zip is uploaded to your WorkBuddy Library and downloaded from there on every run (no GitHub fetch); the zip holds 7 code files only, so `docs/` images and SVGs are never packed or downloaded.
- **Self-healing sandbox** – failed prompt write-backs are retried in-run, on the next run, or manually via `resync.py`.

## How it works

A small bootstrap script is embedded in the scheduled task prompt. On each run it decodes the token pair, refreshes it early when needed (writing the rotated pair back to the prompt), downloads the code-only zip from your WorkBuddy Library node, writes `session.json`, and runs `checkin.py` (which also advances the Buddy travel task for the currently selected buddy).

![flow](docs/flow.svg)

## Three-step deploy

Requirements: WorkBuddy installed, plus one automation task you can use (or create a new one).

```bash
# 1. Get the code
git clone https://github.com/kumoyasumi/workbuddy-checkin.git ~/.workbuddy-checkin
cd ~/.workbuddy-checkin

# 2. SMS login to create an independent session (enter phone + code as prompted)
python3 wb_login.py send   <phone>
python3 wb_login.py verify <phone> <sms-code>
python3 wb_login.py status

# 3. Render the task prompt and store the code zip in your Library
#    (WB_TASK_ID = your automation task id, used for write-back)
WB_TASK_ID=<task-id> python3 build_prompt.py ~/.workbuddy-checkin/session.json /tmp/task-prompt.txt --publish
```

Paste the **entire** `/tmp/task-prompt.txt` into the WorkBuddy automation task prompt and schedule it daily at 05:00 (or any fixed time). The first `--publish` creates a `workbuddy_checkin_public.zip` node in your Library and caches its id in `lib_node.txt` next to the session file; later runs of the same command overwrite that node in place. After the first manual run, check that `[RESULT]` is `CHECKIN_SUCCESS` or `ALREADY_CHECKED_IN`.

> The embedded token is split into short quoted chunks (76 chars per line, joined implicitly by Python), so the prompt has no multi-thousand-character single line. Keep the line breaks when writing or pasting it - long single lines can drift in a UI; the sha256 fingerprint in the prompt catches any corruption before execution.

> The task id is visible in the WorkBuddy automation UI. It is optional for check-in itself; without it the rotated token cannot be written back to the prompt. Set `WB_EXPECTED_SUB` to pin check-in to one account.

## Files

| File | Purpose |
|---|---|
| `checkin.py` | Main check-in script: query status → claim if needed → verify → Buddy travel (claim gift / depart again); renews the token before expiry and writes it back to the task prompt |
| `bootstrap.py` | Bootstrap embedded in the task prompt: decode tokens → renew/write back if needed → download the code-only zip from the Library node → write `session.json` → run `checkin.py` |
| `resync.py` | Idempotent replay script that retries the prompt write-back from `session.json` |
| `wb_login.py` | SMS login helper: `send` / `verify` / `status` |
| `build_prompt.py` | Renders the task prompt (injects tokens, task id, Library node id and fingerprints); `--publish` uploads the code zip too |
| `wb_lib.py` | Library client: builds the code-only zip (skips `docs/` and images), uploads/overwrites the node, resolves download URLs |
| `task-prompt-template.txt` | Prompt template (no secrets) |
| `docs/*.svg` | Diagrams for this README (not used at runtime) |

## Exit codes

| Code | `[RESULT]` marker | Meaning | Action |
|---|---|---|---|
| 0 | `CHECKIN_SUCCESS` / `ALREADY_CHECKED_IN` / `DRY_RUN` | claimed / already claimed / query only | none |
| 2 | `AUTH_FAIL` | login state invalid or rejected | redo `wb_login.py send/verify`, rebuild prompt |
| 3 | `NETWORK_FAIL` / `INTERRUPTED` | network issue (already retried 3×) / interrupted | retry later |
| 4 | `API_FAIL` | business API error | read the business code in the log |
| 5 | `CONFIG_ERROR` | missing session / account mismatch / decode error | redo login |

## Security notes

- Tokens are always masked in output; `session.json` is 0600 with atomic replacement; `.gitignore` excludes all session/zip/prompt artifacts.
- Only the task prompt and the runtime sandbox session hold the tokens – never this repository.
- Suspected leak: run `wb_login.py send/verify` again (the old refreshToken is rotated out immediately) and rebuild the prompt.
- This project calls official WorkBuddy endpoints only and does not modify the client or bypass any permission control. Use it for your own account and follow WorkBuddy's terms of service.
