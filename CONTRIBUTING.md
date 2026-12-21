# 参与贡献（CONTRIBUTING）

谢谢你想试试「虚拟公司」。这是一个早期的个人项目，**不需要会写代码也能帮上忙**。

## 最容易的四种参与方式

1. **用它一次**：按 [SETUP.md](SETUP.md) 的演示模式跑起来，随便丢一个真实的小需求。
2. **报一个 bug**：用 Bug 模板，写清楚你点了什么、看到什么、期望什么，带上截图和环境。
3. **写一个角色卡**：一个 Markdown 就行。把你的角色按 [ROLE_CARD_TEMPLATE.md](ROLE_CARD_TEMPLATE.md) 填好发 issue / PR。
4. **说一个真实用例**：你拿它做了什么、哪一步卡住了、哪一步真的帮到你了。

## 提 Issue

- 先搜一下有没有重复的 issue。
- Bug：环境（Windows 版本 / Python / DSH 版本）、复现步骤、期望 / 实际、截图或日志（**先删掉 API Key 和个人路径**）。
- 功能建议：先说你想解决什么问题，再说你建议怎么做。
- 角色卡投稿：直接套模板，说明它适合什么场景、能做什么、不能做什么。

## 提 Pull Request

- 先在 issue 里说一下你要改什么，免得白做。
- 改动尽量小：一个 PR 解决一件事。
- 改了行为就补测试；至少跑一遍相关测试并把结果写进 PR 描述。
- 不要提交：`data/`、`.dsh-home/`、`.runtime-logs/`、`.tmp/`、`.attachments/`、`__pycache__/`、`.bak` 备份、任何 Key 或个人路径。
- 代码风格跟着附近文件走就好；后端只依赖 Python 标准库（不要再引入重依赖，除非有充分理由）。
- 除非特别说明，你的贡献按仓库的 [MIT License](LICENSE) 授权。

## 开发环境

```powershell
# 1. 先跑演示模式（见 SETUP.md §1）
python seed.py --data data/demo.json --workspace-root demo-workspace-root --force
python app/server.py --port 8850 --data data/demo.json --root demo-workspace-root

# 2. 核心回归（不联网、不调用真实模型）
python -m unittest tests.test_v2 -v

# 3. 全量测试（会慢一些）
python -m unittest discover -s tests -t tests -v
```

> 备注：当前全量测试在作者本机的 Windows 沙箱环境里还有一些和临时目录权限相关的失败，不是全部绿；欢迎帮忙修。`tests.test_v2` 是当前最稳的一组。

## 怎么找活干

- 看 `good first issue` 标签；
- 从自己的使用痛点开 issue；
- 写/改一份角色卡；
- 修一个 README 里写得不清楚的地方也算贡献。

## 交流

- 开 issue 或 GitHub Discussion。
- 请对事不对人；每个人都是从「看不懂」开始的。
