# Changelog

## v0.1.0 — 2026-12-21

首个公开预览（早期实验版）。

- 公开源码（MIT License）：7 个角色的虚拟公司工作台，基于 DSH 的独立 `headless` 会话
- 补了 README、SETUP、CONTRIBUTING、角色卡模板、issue / PR 模板
- 去掉硬编码的个人路径：`VC_DSH_CMD` / `VC_DSH_HOME` / `VC_CREDENTIALS` / `VC_WORKSPACE_ROOT` 可配置，DSH CLI 自动探测
- 新建立群对话框的工作区默认值改用服务端返回的 `workspaceRoot`
- `seed.py` 支持 `--data` / `--workspace-root` / `--force`，可生成干净的演示数据
- 截图 3 张 + 演示 GIF
