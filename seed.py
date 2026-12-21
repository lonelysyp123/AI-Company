"""重建虚拟公司演示数据（会清空目标数据文件，先备份好真的数据）。

只看演示（不调用模型、不花钱）：
    python seed.py --data data/demo.json --workspace-root demo-workspace --force
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))
import store  # noqa: E402
import talent  # noqa: E402

DATA = ROOT / "data" / "groups.json"
WS_ROOT = ROOT / "demo-workspace-root"
DEMO_WS = WS_ROOT / "demo-workspace"
TEMP_WS = WS_ROOT / "demo-temp"


def build(data: str | Path | None = None, workspace_root: str | Path | None = None) -> None:
    """重建演示数据。传参可覆盖模块级默认路径。"""
    global DATA, WS_ROOT, DEMO_WS, TEMP_WS
    if data is not None:
        DATA = Path(data).resolve()
    if workspace_root is not None:
        WS_ROOT = Path(workspace_root).resolve()
        DEMO_WS = WS_ROOT / "demo-workspace"
        TEMP_WS = WS_ROOT / "demo-temp"
    WS_ROOT.mkdir(parents=True, exist_ok=True)
    DATA.parent.mkdir(parents=True, exist_ok=True)
    if DATA.exists():
        DATA.unlink()
    store.save(DATA, store.default_doc())

    group = store.create_group(
        DATA, "示例公司 · 看板 v2", str(DEMO_WS), kind="project", root=str(WS_ROOT)
    )
    gid = group["id"]
    store.append_message(
        DATA, gid, "user", None,
        "我们先把看板升级成虚拟公司：建群时绑定一个工作区，七个角色自动进群；"
        "我说话不 @ 人，CTO 负责听懂、问清楚、拆任务、分配。先做 M1，把办公室和角色墙做出来。",
    )
    store.append_message(
        DATA, gid, "cto", "user",
        "收到。我先把 M1 的验收钉一下：①建群能绑定工作区；②七个人自动进群；"
        "③右栏是头像墙不是下拉框；④点头像能看到职责、规则、工具和一句口头禅。"
        "确认一件事：临时群默认只拉我和你，对吗？",
        tag="ASK",
    )
    store.append_message(
        DATA, gid, "user", None,
        "对，临时群先只拉你。M1 做好我点一遍，再进 M2 拆任务。",
    )
    store.append_message(
        DATA, gid, "cto", "user",
        "明白。M1 交付后我会把「谁在做什么」的状态灯接上；额度 30 次/分钟在 M3 才启用，"
        "现在只显示水位。",
        tag="ACK",
    )

    temp = store.create_group(
        DATA, "临时 · 想聊个方向", str(TEMP_WS), kind="temp", root=str(WS_ROOT)
    )
    store.append_message(
        DATA, temp["id"], "user", None,
        "先随便聊聊：如果给现场运维做一个「今天该检查什么」的页面，值得做吗？",
    )
    store.append_message(
        DATA, temp["id"], "cto", "pm",
        "先让 PM 判断一下使用频次与验收口径，我这边先不动工。",
    )

    # M4：预置人才池（验收剧本 1/5 要用），并建人才中心
    def hire(name, industry, family, specialty, skills, duties):
        card = talent.validate_card(
            store.all_role_cards(store.load(DATA)),
            {
                "name": name, "industry": industry, "family": family,
                "specialty": specialty, "seniority": "senior", "skills": skills,
                "duties": duties, "cannot": ["改需求", "越权动其他模块"],
                "quote": "先把问题问对，再动手。", "tools": ["read", "write"],
            },
        )
        store.add_hired_role(DATA, card, gid)
        return card["id"]

    device = hire(
        "物联网后端", "iot", "backend", "iot",
        ["Modbus", "MQTT", "设备接入"], ["设备接入与协议适配", "时序数据建模"],
    )
    hil = hire(
        "硬件在环QA", "iot", "qa", "hil",
        ["硬件在环", "故障注入"], ["台架联调", "故障注入与回归"],
    )
    center = store.ensure_hr_group(DATA, str(DEMO_WS / "docs" / "company" / "roles"))
    store.append_message(
        DATA, center["id"], "cto", "hr",
        f"人才池预置：{device}、{hil}。有人提缺人，先搜这两个再考虑造新人。",
        tag="ACK",
    )

    store.set_active(DATA, gid)
    doc = store.load(DATA)
    for item in doc["groups"]:
        print(f"{item['id']} {item['title']} [{item['kind']}] members={len(item['members'])} "
              f"messages={len(item['messages'])} ws={item['workspace']}")
    print("settings:", store.merge_settings(doc))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="重建虚拟公司演示数据")
    ap.add_argument("--data", default=str(DATA), help="数据文件路径（默认 data/groups.json）")
    ap.add_argument("--workspace-root", default=None,
                    help="演示群的绑定根目录（默认仓库内的 demo-workspace-root）")
    ap.add_argument("--force", action="store_true", help="目标数据文件已存在时也覆盖")
    ns = ap.parse_args()
    target = Path(ns.data).resolve()
    if target.exists() and not ns.force:
        raise SystemExit(f"{target} 已存在。确认要覆盖就加 --force（现有数据会丢）。")
    build(ns.data, ns.workspace_root)
