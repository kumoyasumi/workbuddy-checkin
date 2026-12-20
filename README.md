# WorkBuddy 每日自动签到

![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![dependencies](https://img.shields.io/badge/dependencies-0-22c55e)
![platform](https://img.shields.io/badge/WorkBuddy-%E6%AF%8F%E6%97%A5%E8%87%AA%E5%8A%A8%E7%AD%BE%E5%88%B0-2563eb)
![stars](https://img.shields.io/github/stars/kumoyasumi/workbuddy-checkin?style=flat&color=0b1220)

[English](README.en.md) | 中文

![WorkBuddy 每日自动签到](docs/banner.svg)

> 用 WorkBuddy 云端定时任务，每天自动完成「Buddy加油站」签到领积分。纯 Python 标准库，不改客户端、不绕过权限，仓库里只有代码。

`WorkBuddy 自动签到` · `Buddy加油站` · `每日签到` · `云端定时任务` · `令牌自动续期` · `Python 标准库`

## 特点

- **零依赖**：只用 Python 标准库，无需 `pip install`。
- **不用桌面客户端**：短信登录一次，换到云端定时任务天天自动跑。
- **令牌自动续期**：accessToken 临期自动用 refreshToken 刷新，并把轮换后的新令牌写回任务提示词，不用反复登录。
- **仓库不含任何密钥**：令牌只存在于任务提示词（唯一持久副本）和运行时沙箱内 0600 的 `session.json`。
- **顺手做猫猫旅行**：签到后自动结算成长计划「猫猫旅行」——到达就领积分礼物，领完再把当前选中的 Buddy 派出去；每天一趟，失败只记日志，`WB_TRAVEL=0` 可关闭。
- **代码包放自己的资料库**：项目压缩包上传到你的 WorkBuddy 资料库，每天直接从资料库下载，不再每次从 GitHub 拉取；压缩包只含 7 个代码文件，`docs/` 图片、SVG 等一律不打进包。
- **沙箱漂移自愈**：写回失败有三层兜底（本轮重试 / 下次补写 / 手动重放 `resync.py`）。

## 运行流程

任务提示词里内嵌一段 bootstrap 脚本：每次运行先解码提示词里的令牌，需要时续期并把新令牌回写，然后用当前令牌从你的 WorkBuddy 资料库节点下载纯代码 zip，解压到沙箱执行签到。

![运行流程](docs/flow.svg)

## 三步部署

前提：已安装 WorkBuddy，并且有一个可以使用的自动化任务（或准备新建一个）。

```bash
# 1. 取代码
git clone https://github.com/kumoyasumi/workbuddy-checkin.git ~/.workbuddy-checkin
cd ~/.workbuddy-checkin

# 2. 短信登录，生成独立会话（按提示输入手机号和收到的验证码）
python3 wb_login.py send   <手机号>
python3 wb_login.py verify <手机号> <短信验证码>
python3 wb_login.py status

# 3. 生成任务提示词并把代码包存进自己的资料库
#    （WB_TASK_ID 填自动化任务 ID，用于令牌轮换后回写）
WB_TASK_ID=<任务ID> python3 build_prompt.py ~/.workbuddy-checkin/session.json /tmp/task-prompt.txt --publish
```

把 `/tmp/task-prompt.txt` 的**全文**填进 WorkBuddy 自动化任务的提示词，调度设为每天 05:00（或其他固定时间）即可。首次 `--publish` 会在资料库新建一个 `workbuddy_checkin_public.zip` 节点，并把节点 id 记在同目录的 `lib_node.txt`；以后改完代码再跑同一条命令会原地覆盖该节点，不会重复创建。

> 提示词里的令牌按每行 76 字符折成多行短块（Python 隐式字符串拼接），整份提示词没有超长单行。写入或粘贴时请保持多行原样，不要合并成一行——超长单行在界面写入时容易出现字符漂移；提示词里的 sha256 指纹会在执行前拦截任何损坏。

> 任务 ID：在 WorkBuddy 自动化任务里能看到。不填也能签到，只是令牌续期后无法自动写回提示词；想绑定到特定账号可再设置 `WB_EXPECTED_SUB`（见环境变量）。

首次部署后建议手动触发一次，确认输出里的 `[RESULT]` 为 `CHECKIN_SUCCESS` 或 `ALREADY_CHECKED_IN`。

## 文件一览

| 文件 | 作用 |
|---|---|
| `checkin.py` | 签到主程序：查状态 → 需要时领取 → 复核 → 猫猫旅行（到达领奖 / 空闲派出）；到期前自动续期并回写任务提示词 |
| `bootstrap.py` | 任务提示词内嵌的引导脚本：解码提示词里的令牌 → 必要时续期/回写 → 从资料库节点下载纯代码 zip → 写 `session.json` → 跑 `checkin.py` |
| `resync.py` | 写回失败后的独立重放脚本（幂等），读 `session.json` 重试写回提示词 |
| `wb_login.py` | 短信登录工具：`send` 要验证码、`verify` 换令牌、`status` 查看会话 |
| `build_prompt.py` | 生成任务提示词（注入令牌、任务 ID、资料库节点与指纹）；`--publish` 同时把代码包上传到资料库 |
| `wb_lib.py` | 资料库客户端：打包纯代码 zip（跳过 `docs/` 与图片）、上传/覆盖节点、解析下载链接 |
| `task-prompt-template.txt` | 任务提示词模板（不含任何密钥） |
| `docs/` | README 用图（`banner.svg`、`flow.svg`）与小红书竖版分享图 `docs/xiaohongshu/`（可删，不参与运行） |

全部为标准库实现，脚本纯 ASCII（`README.md` 除外）。

## 凭据边界（令牌只存一处）

| 位置 | 令牌 | 说明 |
|---|---|---|
| 任务提示词（调度服务端） | **是** | 唯一持久副本：内嵌在提示词里的 bootstrap 常量 `EMBEDDED_AUTH_B64`（76 字符一行折成多行），另附三个令牌指纹 |
| GitHub 仓库 | 否 | 仅代码；`bootstrap.py` 的 `EMBEDDED_AUTH_B64` 在源码中为空 |
| 沙箱 `WORK_DIR/session.json` | 是（运行时） | bootstrap 写入，0600；沙箱空盘时自动重建 |
| 本机 `~/.workbuddy-checkin/session.json` | 是（构建输入） | `wb_login.py` 产出，`build_prompt.py` 读取；已 gitignore |
| 资料库节点 `workbuddy_checkin_public.zip` | 否 | `--publish` 上传的纯代码包（无密钥、无图片）；节点 id 记在本机 `lib_node.txt`（非密钥，已 gitignore） |

> `agentConfig.prompt` 会被任务接口明文返回，提示词内的密钥对能读取该任务配置的人可见。这是云端自动化的前提。

## 每日运行流程

```
bootstrap（提示词内嵌副本，执行器按要求写到 /tmp/wb_bootstrap.py 后运行）
  1. 解码提示词里的 AT/RT
  2. 若沙箱残留 session.json 的 AT 比提示词新（上次轮换后写回失败）
     -> 采用本地令牌并重试写回（prefer_local）
  3. AT 已过期或 1 小时内过期 -> 先用 RT 续期，成功即重试写回
  4. 用当前 AT 调资料库接口取下载短链，下载纯代码 zip（不含 docs/ 与图片），
     解压到 WORK_DIR（默认 /root/.workbuddy-checkin）
  5. 写 session.json（0600；令牌对未变才保留旧 updatedAt，否则重置为当前时间）
  6. 运行 checkin.py，原样透传退出码
checkin.py
  7. 读 session.json；续期判断：
     AT 距到期 < 3 天，或距上次续期 > 10 天，且 RT 未过期 -> 调刷新接口
     刷新会轮换 RT（旧 RT 立即失效）-> 写 session.json
     -> sync_with_retry 写回任务提示词（新 AT/RT + 指纹）
  8. 查今日状态；已签则结束；否则领取并复核
  9. 猫猫旅行（默认开启，只处理当前选中的那只）：arrived 先领礼物，
     回到 idle 且未达每日上限则派出，traveling 只记剩余时间；
     任何失败只记日志、不影响退出码；WB_TRAVEL=0 关闭
```

续期接口：`POST https://www.workbuddy.cn/v2/plugin/auth/token/refresh`，头 `X-Refresh-Token`、`X-Auth-Refresh-Source: plugin`。
令牌寿命实测：accessToken 约 28 天，refreshToken 约 30 天（`typ=Offline`）。

## 写回失败的兜底

1. **本轮重试**：`checkin.py` 默认 4 次、退避 5/15/40 秒；bootstrap 默认 3 次、退避 3/8/20 秒；失败只记日志，不改变签到退出码。
2. **下次运行自动补写**：bootstrap 启动时比较沙箱 `session.json` 与提示词的令牌到期时间，本地更新就采用并重跑写回。
3. **手动重放**：同一沙箱内运行 `python3 resync.py`。

剩余边界：写回彻底失败且沙箱被回收 → 新 RT 随沙箱丢失，需要重做短信登录并重建提示词。

## 常用命令

```bash
# 日常签到（需要已有 session）
python3 checkin.py
python3 checkin.py --dry-run     # 只查不领
python3 checkin.py --verbose     # 打印接口原始响应（令牌掩码）
WB_TRAVEL=0 python3 checkin.py   # 关闭猫猫旅行，只签到

# 查看 / 重建登录会话
python3 wb_login.py status
python3 wb_login.py send   <手机号>
python3 wb_login.py verify <手机号> <验证码>

# 重建任务提示词并同步资料库代码包（首次会新建节点，之后原地覆盖）
WB_TASK_ID=<任务ID> python3 build_prompt.py ~/.workbuddy-checkin/session.json /tmp/task-prompt.txt --publish

# 写回失败后重放
python3 resync.py [--attempts 6] [--interval 10]

# 模拟任务启动（需要线上任务提示词里 <<<BOOTSTRAP>>> 与 <<<END_BOOTSTRAP>>> 之间的内容）
WB_TASK_ID=<任务ID> WB_WORK_DIR=/tmp/sim python3 /tmp/wb_bootstrap.py
```

## 退出码与结果标记

| 退出码 | `[RESULT]` 标记 | 含义 | 处理 |
|---|---|---|---|
| 0 | `CHECKIN_SUCCESS` / `ALREADY_CHECKED_IN` / `DRY_RUN` | 签到成功 / 今日已签 / 仅查询 | 无需处理 |
| 2 | `AUTH_FAIL` | 登录态失效 | 重做 `wb_login.py send/verify` + `build_prompt.py` + 更新提示词 |
| 3 | `NETWORK_FAIL` / `INTERRUPTED` | 网络问题（接口内已重试 3 次）/ 中断 | 可重试 |
| 4 | `API_FAIL` | 业务错误 | 看日志里的业务码 |
| 5 | `CONFIG_ERROR` | 缺 session / 账户不匹配 / 解码失败 | 重做登录 |

`resync.py` 退出码：0 已同步（含本身就一致） / 1 全部重试失败 / 5 无 session 或未配置任务 ID。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `WB_SESSION_FILE` | `/root/.workbuddy-checkin/session.json` | 会话文件 |
| `WB_WORK_DIR` | `/root/.workbuddy-checkin` | bootstrap 解压目录 |
| `WB_TASK_ID` | 空（构建时写入提示词） | 自动化任务 ID |
| `WB_SCHEDULER_BASE` | `http://auth.proxy/codebuddy` | 调度接口前缀 |
| `WB_EXPECTED_SUB` | 空（不校验） | 绑定账号的 JWT `sub`，不符则拒绝签到 |
| `WB_SYNC_TASK` | `1` | 设 `0` 关闭提示词写回 |
| `WB_TRAVEL` | `1` | 设 `0` 关闭猫猫旅行 |
| `WB_SYNC_ATTEMPTS` / `WB_SYNC_DELAYS` | `4` / `5,15,40` | checkin 写回重试次数 / 退避秒数 |
| `WB_LIB_NODE_ID` | 空（通常由 `--publish` 写入提示词） | 资料库节点 id；构建时也可用环境变量指定 |
| `WB_LIB_HOST` | `https://www.workbuddy.cn` | 资料库接口域名 |
| `WB_BASE` | `https://www.workbuddy.cn` | `wb_login.py` 基地址 |

## 接口说明

- 签到接口：`/v2/billing/meter/checkin-activity-status`、`/v2/billing/meter/daily-checkin`（域 `https://www.workbuddy.cn`）；已签业务码 `10001`。
- 资料库接口：`POST /space/api/agent/v1/get-upload-credential` → PUT → `POST /space/api/agent/v1/import-local-file`（上传）；`POST /space/api/agent/v1/get-drive-file`（取下载短链）。
- 猫猫旅行：`GET /activity/growth/buddy/travel/status`、`GET /activity/growth/buddy/travel/config`、`POST /activity/growth/buddy/travel/depart`（`{"location_id": N}`）、`POST /activity/growth/buddy/travel/claim`（`{"record_id": N}`）。
- 短信登录：`POST /v2/plugin/login/send-sms`、`POST /v2/plugin/login/token`（`login_method=phone`）。
- 调度任务：`GET/PUT <WB_SCHEDULER_BASE>/v2/as/scheduler/tasks/<taskId>`，`Authorization: Bearer <accessToken>`。
- 任务与交互不在同一沙箱，任务沙箱不保证持久；因此需要跨天保存的状态都落在提示词里。

## 安全要点

- 令牌在所有输出中只出现掩码（如 `eyJh...abcd (len=1523)`）；`sanitize_text` 对响应体做二次打码（字段名 + 裸 JWT 兜底）。
- `session.json` 始终 0600、目录 0700、原子替换；不写任何其他令牌文件。
- `.gitignore` 排除 `session.json`、`*.info`、生成物 `task-prompt.txt`、`lib_node.txt`、`*.zip` 等（模板 `task-prompt-template.txt` 已跟踪）。
- 怀疑泄露：`wb_login.py send/verify` 重新登录会得到新令牌（旧 RT 轮换失效），再重建提示词。
- `build_prompt.py` 会拒绝发布带密钥的 `bootstrap.py`、含非 ASCII 的脚本。

## 说明

本项目通过 WorkBuddy 官方接口完成签到、成长计划「猫猫旅行」与令牌续期，不修改客户端、不绕过任何权限控制。请遵守 WorkBuddy 的服务条款，仅用于你自己的账号。
