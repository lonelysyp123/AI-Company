# 配置与运行（SETUP）

本文说明怎么在本地跑起「虚拟公司」。写得比较细，是因为它现在还不是一键安装的成品。

---

## 0. 两种模式

| 模式 | 要不要 DSH / API Key | 用途 |
|---|---|---|
| **演示模式**（下文 §1） | 不要 | 看界面、看示例群 / 角色卡 / 任务板 |
| **真实模式**（下文 §2） | 要 | 让 AI 员工真的接需求、跑 DSH 会话 |

---

## 1. 演示模式（推荐第一次先跑这个）

**前提**：Windows 10 / 11 + Python 3.12。无需 API Key、无需 DSH、不会产生费用。

在仓库根目录运行：

```powershell
python seed.py --data data/demo.json --workspace-root demo-workspace-root --force
python app/server.py --port 8850 --data data/demo.json --root demo-workspace-root
```

打开 <http://127.0.0.1:8850>。

- `seed.py` 会生成演示用的群聊、角色、示例任务，以及几个演示工作区目录。
- `seed.py` **会清空目标数据文件**。不要拿它覆盖你的真实 `data/groups.json`，除非你已经备份。
- 停止服务：在服务窗口按 `Ctrl+C`。
- 想看空数据：`python app/server.py --port 8850 --data data/empty.json --root demo-workspace-root`（文件不存在会自动创建空库）。

演示数据的角色模型名会显示 `JAI-WORK`，但不会调用模型。

---

## 2. 真实模式

### 2.1 你需要

- Windows 10 / 11（项目目前大量使用 Windows 路径和 `subprocess` 的 Windows 参数，macOS / Linux 还没适配）
- Python 3.12
- 已安装的 **DeepSeek Harness (DSH)**：本工具通过 `dsh --profile headless ...` 启动每个角色的独立会话
- 一个可用的模型 provider 与 API Key
- 一个可用的 DSH `headless` profile（放在 DSH_HOME 下）

### 2.2 环境变量

都在 `app/runtime.py` 顶部读取，可选：

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `VC_DSH_CMD` | DSH CLI 路径（`dsh.cmd` 或等价物） | `shutil.which("dsh")` → `%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd` → `dsh.cmd` |
| `VC_DSH_HOME` | 角色会话使用的 `DSH_HOME` | `<仓库>/.dsh-home` |
| `VC_CREDENTIALS` | 读取 API Key 的凭据文件 | `~/.dsh/.credentials.yaml` |
| `VC_WORKSPACE_ROOT` | 默认工作区根目录（`--root` 优先） | `~/Documents/deepseek-harness/default-workspace` |

模型 API Key（按你用的 provider 给，至少给一个）：

| 环境变量 | 用在哪个 provider |
|---|---|
| `JAI_API_KEY` | `jai` |
| `OPENCODE_GO_API_KEY` | `opencode-go` |
| `M4_API_KEY` | `m4` |

也可以把 Key 写进 `~/.dsh/.credentials.yaml`（`VC_CREDENTIALS` 可改路径），格式示例：

```yaml
JAI_API_KEY: 你的key
OPENCODE_GO_API_KEY: 你的key
```

> 不要把含 Key 的文件提交到仓库。仓库的 `.gitignore` 已忽略 `data/`、`.dsh-home/`、`.runtime-logs/`、`.tmp/`。

### 2.3 DSH headless profile

- 本项目的 `runtime._run_process()` 会以 `dsh --profile headless --json ... -` 的形式调用 DSH，并把 `DSH_HOME` 设为 `VC_DSH_HOME`（默认 `<仓库>/.dsh-home`）。
- 作者本地使用的 `.dsh-home/profiles/headless` 含私人 provider 配置和会话数据，**没有**放进仓库。你需要自己准备一个：至少让 `dsh --profile headless` 能启动并配置好你的模型 provider。
- `app/runtime.py` 中的 `provider_for()` / `MODEL_ALIASES` / `OPENCODE_GO_MODELS` 目前是围绕作者自用 provider 写的（模型名如 `JAI-WORK`、`deepseek-v4.1-flash` 等）。如果你换 provider，可能需要在 profile 与这里同时调整。
- 当前 DSH 版本 / 具体 profile 写法：以你本机的 DSH 为准；装不上可以在 issue 里交流。

### 2.4 启动

```powershell
# 数据文件是真实使用的库（注意：别跑 seed.py 覆盖它）
python app/server.py --port 8850 --data data/groups.json --root "C:\你的\工作区根目录"
```

- `--root` 是允许绑定的工作区根目录；建群时填的工作区必须在这个目录里面。也可以用 `VC_WORKSPACE_ROOT` 设默认值。
- 打开 <http://127.0.0.1:8850>，点「+ 建群」，填名称并绑定一个工作区文件夹。
- 之后直接在输入框用大白话说需求或 bug：CTO 会自动接话。

### 2.5 权限与花费

- 角色会话默认以 `danger-full-access` 权限运行，可以在你的工作区读写、跑命令。**只在你信任并愿意让它操作的目录里用**；也可以按需改群组的 `permissionMode`。
- 调度器有队列、并发与每分钟额度限制（设置在 `data/groups.json` 的 `settings` 中，界面会显示）。第一次跑建议先用一个无关紧要的演示工作区、小需求试。
- 模型调用会用到你自己的额度 / 产生费用。

---

## 3. 常见问题

**启动时提示端口被占用**
换一个 `--port`，比如 8851。

**点发送后没有反应 / 顶部显示「继续」**
调度器被暂停了（重启恢复或手动暂停）。点界面上的「继续」，或在显示「暂停」时不要再操作。

**提示「找不到 JAI_API_KEY」**
看 §2.2：设置环境变量，或在 `~/.dsh/.credentials.yaml` 里写 `JAI_API_KEY: ...`。如果你用的是别的 provider，还需要相应的 Key 与 profile。

**提示工作区不在允许的根目录内**
建群填的路径必须是绝对路径，并且在 `--root`（或 `VC_WORKSPACE_ROOT`）指定的目录下。

**想改默认数据文件位置？**
`--data` 参数。想重置为演示数据：见 §1，并注意 `seed.py` 会清空目标文件。

**测试**
在仓库根目录：

```powershell
python -m unittest tests.test_v2 -v
```

完整测试更多但需要更长时间：`python -m unittest discover -s tests -t tests -v`。目前 CI 还没有配好，某些环境下会有和本机文件权限相关的失败；欢迎一起修。

---

## 4. 数据和日志在哪

| 路径 | 内容 |
|---|---|
| `data/groups.json` | 主要数据（群聊、角色、任务等） |
| `data/audit.jsonl` | 审计日志 |
| `.runtime-logs/` | 角色会话每次运行的输出/错误日志 |
| `.dsh-home/` | DSH profile、会话和缓存 |
| `assets/` | README 使用的截图与 GIF |

`data/`、`.dsh-home/`、`.runtime-logs/`、`.tmp/`、`.attachments/` 都已写进 `.gitignore`。不要把它们提交到公开仓库。
