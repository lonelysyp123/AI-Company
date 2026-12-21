"""角色说明 Markdown：从「当前生效的角色卡 + 组织架构」生成，不让文档和实际能力各说各话。

设计口径：
- 唯一事实来源是 store.all_role_cards()（已按 talent.present_card 归一化）与 org / hierarchy；
- 文档只写这个岗位用登记工具真能交付的事；无法执行的真人/线下动作只能出现在「边界」或缺失时省略；
- 可重复生成：内容不变时重复生成的文件字节不变（README 的生成时间除外）。

用法（在 virtual-company 目录）：
    python app/role_docs.py                         # 生成全部在册角色到 docs/company/roles/
    python app/role_docs.py --role internet-operations-shortvideo --print
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

import hierarchy  # noqa: E402
import org  # noqa: E402
import role_growth  # noqa: E402
import store  # noqa: E402
import talent  # noqa: E402

DOC_PREFIX = "角色说明-"
README_NAME = "README.md"

FAMILY_LABELS: dict[str, str] = {
    **talent.FAMILY_TITLES,
    "cto": "技术管理",
    "general": "通用",
}
# 历史遗留的专业值（老卡里曾出现，不在现行 taxonomy 中）；只做中文展示，不改写卡值。
LEGACY_SPECIALTY_LABELS: dict[str, str] = {
    "test-management": "测试管理",
    "general": "通用",
}
SENIORITY_LABELS = {"junior": "初级", "mid": "中级", "senior": "资深"}
STATUS_LABELS = {"active": "在岗", "left": "已离职", "candidate": "未录用", "removed": "已移除"}
MAX_DUTY_CHARS = 160


def _industry_label(value: Any) -> str:
    key = str(value or "")
    if not key or key == "general":
        return ""
    return talent.INDUSTRIES.get(key, key)


def _family_label(value: Any) -> str:
    key = str(value or "")
    return FAMILY_LABELS.get(key, key or "未标注")


def _specialty_label(family: Any, value: Any) -> str:
    key = str(value or "")
    if not key:
        return ""
    known = talent.FAMILIES.get(str(family or ""), {})
    return known.get(key) or LEGACY_SPECIALTY_LABELS.get(key) or key


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", str(text or "").strip())
    cleaned = re.sub(r"\s+", "-", cleaned).strip(".-")
    return cleaned[:60] or "role"


def _memberships(doc: dict[str, Any], role_id: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for group in doc.get("groups") or []:
        if not any(m.get("role") == role_id for m in group.get("members") or []):
            continue
        parent = hierarchy.parent_of(doc, group.get("id"), role_id)
        parent_card = store.role_card(doc, parent) if parent else {}
        rows.append({
            "groupId": group.get("id"),
            "groupTitle": group.get("title") or group.get("id"),
            "parentRole": parent,
            "parentName": parent_card.get("name") or parent or "—",
        })
    return rows


def build_profile(doc: dict[str, Any], role_id: str) -> dict[str, Any]:
    """汇总一个角色的真实档案：角色卡（归一化）+ 在岗状态 + 汇报关系。"""
    card = store.role_card(doc, role_id)
    if not card:
        raise store.StoreError(f"角色不存在：{role_id}", 404, "ROLE_NOT_FOUND")
    view = org.org_view(doc)
    emp = next((e for e in view.get("employees") or [] if e.get("roleId") == role_id), None)
    if emp is None:
        emp = next((e for e in view.get("candidates") or [] if e.get("roleId") == role_id), None)
    emp = emp or {}
    title = card.get("title") or card.get("name") or role_id
    status_key = emp.get("status") or ("active" if card.get("active", True) is not False else "left")
    tools = [str(t) for t in (card.get("tools") or []) if str(t).strip()]
    quote = str(card.get("quote") or "").strip().strip("“”\"")
    duties = [str(d).strip() for d in (card.get("duties") or []) if str(d).strip()]
    duties = [d if len(d) <= MAX_DUTY_CHARS else d[: MAX_DUTY_CHARS - 1] + "…" for d in duties]
    growth = role_growth.profile_view(doc, role_id)
    return {
        "roleId": role_id,
        "name": str(card.get("name") or role_id),
        "title": title,
        "origin": card.get("origin") or "builtin",
        "industry": card.get("industry") or "",
        "family": card.get("family") or "",
        "specialty": card.get("specialty") or "",
        "seniority": card.get("seniority") or "",
        "industryLabel": _industry_label(card.get("industry")),
        "familyLabel": _family_label(card.get("family")),
        "specialtyLabel": _specialty_label(card.get("family"), card.get("specialty")),
        "seniorityLabel": SENIORITY_LABELS.get(str(card.get("seniority") or ""), ""),
        "statusKey": status_key,
        "statusLabel": STATUS_LABELS.get(status_key, status_key or "在册"),
        "positionName": emp.get("positionName") or "",
        "departmentName": emp.get("departmentName") or "",
        "skills": [str(s).strip() for s in (card.get("skills") or []) if str(s).strip()],
        "duties": duties,
        "can": [str(c).strip() for c in (card.get("can") or []) if str(c).strip()],
        "cannot": [str(c).strip() for c in (card.get("cannot") or []) if str(c).strip()],
        "tools": tools,
        "quote": quote,
        "memberships": _memberships(doc, role_id),
        "growthVersion": int(growth.get("version") or 0),
        "playbook": growth.get("entries") or [],
    }


def _meta_line(profile: dict[str, Any]) -> str:
    parts: list[str] = []
    if profile["industryLabel"]:
        parts.append(f"{profile['industryLabel']}行业")
    parts.append(profile["familyLabel"])
    if profile["specialtyLabel"] and profile["specialtyLabel"] != profile["familyLabel"]:
        parts.append(profile["specialtyLabel"])
    if profile["seniorityLabel"]:
        parts.append(profile["seniorityLabel"])
    return " · ".join(parts)


def render_markdown(profile: dict[str, Any]) -> str:
    """把一个角色档案渲染为可直接阅读的 Markdown。"""
    lines: list[str] = [f"# {profile['name']}", ""]
    lines.append(f"> {profile['title']}")
    meta = _meta_line(profile)
    if meta:
        lines.append(f"> {meta}")
    if profile["quote"]:
        lines.append(f"> “{profile['quote']}”")
    lines.append("")

    origin_label = "内置岗位" if profile["origin"] == "builtin" else "招聘岗位"
    seat = " · ".join(p for p in [
        profile["positionName"], profile["departmentName"], profile["statusLabel"],
    ] if p)
    lines += [
        "## 岗位概况",
        "",
        f"- 角色编号：`{profile['roleId']}`（{origin_label}）",
        f"- 当前状态：{seat or profile['statusLabel']}",
    ]
    if profile["skills"]:
        lines.append(f"- 专业方向：{'、'.join(profile['skills'])}")
    lines.append("")

    lines += ["## 职责（要做的事）", ""]
    lines += [f"{i}. {d}" for i, d in enumerate(profile["duties"], 1)] or ["- （角色卡未登记职责）"]
    lines.append("")

    lines += ["## 能做什么", ""]
    lines += [f"- {c}" for c in profile["can"]] or ["- （角色卡未登记）"]
    lines.append("")

    lines += ["## 边界（不做什么）", ""]
    lines += [f"- {c}" for c in profile["cannot"]] or ["- （角色卡未登记）"]
    lines.append("")

    lines += [
        "## 可用的数字工具",
        "",
        "| 工具 | 能干什么 |",
        "| --- | --- |",
    ]
    if profile["tools"]:
        for tool in profile["tools"]:
            lines.append(f"| `{tool}` | {talent.TOOL_LABELS.get(tool, '（未登记说明）')} |")
    else:
        lines.append("| — | 不需要工具（只通过群聊沟通） |")
    lines += [
        "",
        "> 工具是岗位能用的工作手段；能做的是用这些工具交付的东西。"
        "出镜、实拍、成片渲染、替你在平台发布等需要真人或线下设备的事，不在 AI 员工的能力范围内。",
        "",
    ]

    # ── 成长层：经 CTO / BOSS 确认的实践手册（append-only，带版本） ──────────
    version = int(profile.get("growthVersion") or 0)
    playbook = profile.get("playbook") or []
    lines += [f"## 实践手册（v{version}）", ""]
    if playbook:
        lines += [
            "> 以下条目来自真实工作事件（QA 验收失败、评审采纳意见等），经 CTO 或 BOSS 确认后追加。"
            "它只补充这个角色的做法与检查清单，不改岗位职责、边界与工具；新条目只会追加，不回写旧条目。",
            "",
        ]
        for entry in playbook:
            lines.append(f"### {entry.get('id')} · {entry.get('title')}")
            lines.append("")
            lines.append(str(entry.get("body") or ""))
            lines.append("")
            source = role_growth.SOURCE_LABELS.get(
                str(entry.get("source") or ""), str(entry.get("source") or "")
            )
            evidence = "、".join(str(item) for item in entry.get("evidence") or []) or "—"
            decider = role_growth.REVIEWER_LABELS.get(
                str(entry.get("addedBy") or ""), str(entry.get("addedBy") or "—")
            )
            added = str(entry.get("addedAt") or "")[:10] or "—"
            lines += [
                f"> 生效版本：v{entry.get('version')} · 来源：{source} · 证据：{evidence} · 确认人：{decider} · 生效日期：{added}",
                "",
            ]
    else:
        lines += [
            "（暂无经确认的实践条目。QA 验收失败、评审采纳意见会自动生成待审草稿；"
            "CTO 或 BOSS 确认后写入这里。）",
            "",
        ]

    lines += ["## 所在群聊与汇报线", ""]
    if profile["memberships"]:
        lines += ["| 群聊 | 编号 | 直接上级 |", "| --- | --- | --- |"]
        for row in profile["memberships"]:
            lines.append(
                f"| {row['groupTitle']} | `{row['groupId']}` | {row['parentName']} |"
            )
    else:
        lines.append("- 目前没有加入任何群聊；加入群聊后按所在团队的汇报线协作。")
    lines.append("")

    lines += [
        "---",
        "",
        "本说明由看板根据当前角色卡与组织架构自动生成；角色卡、岗位或所在群变化后，以重新生成的版本为准。",
        "",
    ]
    return "\n".join(lines)


def filename_for(profile: dict[str, Any]) -> str:
    return f"{DOC_PREFIX}{_safe_filename(profile['name'])}.md"


def role_document(doc: dict[str, Any], role_id: str) -> dict[str, str]:
    profile = build_profile(doc, role_id)
    return {
        "roleId": role_id,
        "name": profile["name"],
        "title": profile["title"],
        "filename": filename_for(profile),
        "markdown": render_markdown(profile),
    }


def active_role_ids(doc: dict[str, Any]) -> list[str]:
    order = {role_id: index for index, role_id in enumerate(store.ROLE_CARDS)}
    cards = store.all_role_cards(doc)
    ids = [
        role_id for role_id, card in cards.items()
        if role_id != "user" and card.get("active", True) is not False
    ]
    return sorted(ids, key=lambda rid: (0 if cards[rid].get("origin") == "builtin" else 1,
                                        order.get(rid, 999), rid))


def default_out_dir() -> Path:
    """默认输出目录；测试/隔离实例可用环境变量 VC_ROLE_DOCS_DIR 指向临时目录。"""
    override = os.environ.get("VC_ROLE_DOCS_DIR")
    return Path(override) if override else ROOT / "docs" / "company" / "roles"


def export_all(doc: dict[str, Any], out_dir: str | Path) -> list[dict[str, str]]:
    """把全部在册（未停用）的非 BOSS 角色写成 角色说明-<岗位>.md，并更新 README 索引。"""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    written: list[dict[str, str]] = []
    used_names: dict[str, int] = {}
    for role_id in active_role_ids(doc):
        document = role_document(doc, role_id)
        filename = document["filename"]
        # 同名岗位（很少见）追加角色编号，避免互相覆盖。
        if filename in used_names:
            stem = filename[:-3]
            filename = f"{stem}-{_safe_filename(role_id)}.md"
            document["filename"] = filename
        used_names[filename] = used_names.get(filename, 0) + 1
        (target / filename).write_text(document["markdown"], encoding="utf-8")
        profile = build_profile(doc, role_id)
        written.append({
            "roleId": role_id,
            "name": document["name"],
            "title": document["title"],
            "filename": filename,
            "status": profile["statusLabel"],
            "practice": (
                f"v{profile['growthVersion']}（{len(profile['playbook'])} 条）"
                if profile["playbook"] else "—"
            ),
        })
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 角色说明（自动生成）",
        "",
        f"> 生成时间：{stamp}　·　共 {len(written)} 个在册角色",
        "> 这些文档由看板按当前角色卡、组织架构和汇报线自动生成；要改内容，请改角色卡后重新生成，不要手改本目录的自动生成文件。",
        "> 仅以「角色说明-」开头的文件是自动生成的角色说明；`archive/` 里是已撤销 / 已驳回招聘的历史草稿，只供追溯，不代表当前在册角色。",
        "> 「实践手册」是角色成长层：由真实工作事件沉淀草稿，经 CTO 或 BOSS 确认后追加并版本化；只补充做法，不改职责、边界与工具。",
        "",
        "| 角色 | 岗位定位 | 当前状态 | 实践手册 | 说明文档 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in written:
        lines.append(
            f"| {row['name']}（`{row['roleId']}`） | {row['title']} | {row['status']} | {row['practice']} | "
            f"[{row['filename']}]({row['filename']}) |"
        )
    lines.append("")
    (target / README_NAME).write_text("\n".join(lines), encoding="utf-8")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成角色说明 Markdown")
    parser.add_argument("--data", default=str(ROOT / "data" / "groups.json"))
    parser.add_argument("--out", default=str(default_out_dir()))
    parser.add_argument("--role", help="只输出/打印一个角色，不写文件")
    parser.add_argument("--print", dest="do_print", action="store_true", help="把 Markdown 打印到标准输出")
    args = parser.parse_args(argv)
    doc = store.load(args.data)
    if args.role:
        document = role_document(doc, args.role)
        if args.do_print:
            sys.stdout.reconfigure(encoding="utf-8")
            print(document["markdown"])
        else:
            print(document["filename"])
        return 0
    written = export_all(doc, args.out)
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"已生成 {len(written)} 份角色说明 → {args.out}")
    for row in written:
        print(f"  {row['roleId']:40s} {row['filename']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
