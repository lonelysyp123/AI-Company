# 虚拟公司 · 群聊看板

**把 DSH 工作区变成一间「虚拟办公室」：建个群、绑个文件夹，7 个有职责边界的 AI 员工把你的需求拆成任务、干完活、交证据。**

![虚拟公司演示](assets/demo.gif)

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-blue.svg)
![Status: alpha](https://img.shields.io/badge/status-early%20alpha-orange.svg)

仓库：<https://github.com/lonelysyp123/AI-Company>

> 早期实验版。只在 Windows + DeepSeek Harness (DSH) 上验证过，安装还需要折腾。欢迎第一批挑刺的用户。

---

## 为什么做这个

- **一个会话干到底**：聊到后面上下文乱了，它开始忘事、开始重复。
- **AI 说「已完成」**：但没有文件、没有测试、没有截图。
- **多个 Agent 各说各话**：出了问题没人负责。

虚拟公司的解法：**角色边界 + 独立会话 + 任务看板 + 证据验收**。

你是 BOSS，负责出题和验收；**它不是全自动的「AI 公司」**，也不会替你做最终决定。

## 它长什么样

| 群聊 | 角色卡 | 任务板 |
|---|---|---|
| ![群聊](assets/screenshot-chat.png) | ![角色卡](assets/screenshot-role-card.png) | ![任务板](assets/screenshot-task-board.png) |

截图来自本仓库的演示数据。

## 怎么运转

1. **建群，绑一个工作文件夹。** 7 个 AI 员工自动进群：CTO、PM、研发经理、后端、前端、电气、QA（演示数据里还有两个招聘来的角色）。
2. **你用大白话说需求或 bug。** CTO 先追问（一次最多两个问题）或确认理解，再写成需求、拆任务、按角色分派。
3. **每个角色是一个独立的 DSH 会话。** 工作目录绑在同一个工作区，上下文不串味。
4. **角色有硬边界。** CTO 不写业务代码，QA 只写测试，后端不碰前端源码……越界会被拦。
5. **交付必须带证据。** 命令、文件、截图；说「已经完成」但没有东西，不算。
6. **状态看得见。** 空闲 / 思考中 / 工作中 / 等你回答 / 排队 / 卡住。你随时可以插话、催办、暂停、换人。

默认角色里的「电气」来自作者的储能业务线（电气方案、BOM、Modbus / IEC 104 点表等），可以换成你自己的角色。项目还有任务依赖、评审 / 验收 / 合并、文件归属、配额与排队、角色招聘 / 人才池等能力，都在 `app/` 里，也都在打磨中。

## 快速开始 · 零成本看界面

不想配 Key、不想花钱：先用演示数据看看它长什么样。

**前提**：Windows 10 / 11 + Python 3.12。不需要 API Key。

```powershell
git clone https://github.com/lonelysyp123/AI-Company.git
cd AI-Company
python seed.py --data data/demo.json --workspace-root demo-workspace-root --force
python app/server.py --port 8850 --data data/demo.json --root demo-workspace-root
```

然后打开 <http://127.0.0.1:8850>。演示模式只读取本地 JSON，不调用模型、不产生费用。

> `seed.py` 会重建演示数据，不要拿它覆盖你的真实数据文件。

## 真正开始用

除了 Python，还需要：

- 装好 **DeepSeek Harness (DSH)**（本仓库用它的 `headless` profile 跑角色会话）；
- 一个可用的模型 provider 与 API Key（作者自用的 provider 是 `jai` / `opencode-go` / `m4`，代码会读取 `JAI_API_KEY`、`OPENCODE_GO_API_KEY`、`M4_API_KEY`，也可放在 `~/.dsh/.credentials.yaml`）；
- 一个配置好的 DSH `headless` profile，放在本仓库的 `.dsh-home` 下（或通过 `VC_DSH_HOME` 指定）。

**本仓库不包含** API Key、个人工作区数据或作者的 `.dsh-home`。详细说明和环境变量见 [SETUP.md](SETUP.md)。

> 真机安装说明还在补。第一次装不上，欢迎开 issue，贴上报错和系统环境。

## 适合谁 / 不适合谁

| 适合 | 不适合 |
|---|---|
| 已经在用 DSH / AI 编程工具，有一个完整的小项目或小需求 | 只想纯聊天，或者指望它全自动写完整个产品 |
| 需要「拆解 → 分派 → 跟踪 → 验收」，而不是单文件补全 | 很小的改动（自己改更快） |
| 希望数据留在本机，愿意自己配模型 Key | 不想配置 DSH / API Key |

## 隐私与费用

- 数据都在本机 `data/` 目录；服务默认只监听 `127.0.0.1`，**没有账号和鉴权，不要直接暴露到公网**。
- 模型调用产生费用，按你自己的 provider 计费；有额度上限、队列和并发控制。
- 不要把 `data/`、`.dsh-home/`、`.runtime-logs/` 或日志提交到仓库。

## 参与贡献

不需要会写代码也能参与：

- **报一个 bug**：用 Bug 模板，带截图和你点了什么。
- **写一个角色卡**：一个 Markdown 就行，模板见 [ROLE_CARD_TEMPLATE.md](ROLE_CARD_TEMPLATE.md)。
- **交一个真实用例**：你用它做了什么、哪里卡住。
- **提一个想法**：开 issue 或在 Discussion 里说。

开发向：看 `good first issue`、读 [CONTRIBUTING.md](CONTRIBUTING.md)、欢迎 PR。

## Roadmap

- [ ] 一键安装：自动探测 DSH / 路径、自动生成演示数据
- [ ] macOS / Linux 支持（目前有 Windows 专属代码）
- [ ] 脱离作者私有 provider 的通用模型配置
- [ ] 角色卡市场 / 角色模板
- [ ] 更完整的测试与 CI

## License

[MIT](LICENSE) © Virtual Company contributors
