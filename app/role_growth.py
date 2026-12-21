"""角色成长档案（第一阶段）：自动生成草稿 → CTO / BOSS 确认 → 追加进实践手册 → 版本化生效。

边界（BOSS 已确认的 MVP 口径）：
- 只维护「成长层」：已复核采纳的实践条目（playbook）。append-only：确认只新增条目，不改写旧条目；
- 不改角色卡的身份、职责、边界、工具与权限；这些仍归 HR 出卡 / BOSS 批准；
- 草稿由真实工作事件自动沉淀：QA 验收失败、文档评审中被采纳的修改意见；
- 只有 CTO 或 BOSS 可以确认；采纳前可修订标题与正文，确认后生成不可变版本记录；
- 经验原文仍在 governance 的 skills / lessons 里；本模块不改写治理知识库，只负责角色级成长手册。

数据结构（doc["roleGrowth"]）：
    {
      "version": 1,
      "counters": {"proposal": 3, "entry": 2},
      "proposals": [
        {"id": "gp-1", "roleId": "...", "title": "...", "body": "- ...", "tags": [...],
         "source": "qa_failure", "sourceRef": "t-99", "evidence": ["t-99"],
         "fingerprint": "role|source|ref", "status": "pending|accepted|rejected",
         "revision": 1, "createdAt": "...", "updatedAt": "...",
         "decidedAt": null, "decidedBy": null, "decisionNote": "", "entryId": null,
         "finalTitle": null, "finalBody": null}
      ],
      "profiles": {
        "frontend": {
          "roleId": "frontend", "version": 1, "entries": [
            {"id": "pg-1", "roleId": "frontend", "title": "...", "body": "...",
             "tags": [...], "source": "...", "evidence": [...], "proposalId": "gp-1",
             "version": 1, "status": "active", "addedAt": "...", "addedBy": "user"}
          ],
          "history": [{"version": 1, "action": "accept", "proposalId": "gp-1", ...}],
          "createdAt": "...", "updatedAt": "..."
        }
      }
    }
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import store

ROOT = Path(__file__).resolve().parents[1]
GROWTH_VERSION = 1
PROPOSAL_STATUS = ("pending", "accepted", "rejected")
REVIEWER_LABELS = {"user": "BOSS", "cto": "CTO"}
REVIEWER_ALIASES = {"user": "user", "boss": "user", "cto": "cto"}
SOURCE_LABELS = {
    "qa_failure": "QA 验收失败",
    "document_review": "文档评审采纳意见",
    "manual": "手动整理",
}
MAX_TITLE = 120
MAX_BODY = 2000
MAX_TAGS = 12
MAX_EVIDENCE = 30
MAX_NOTE = 400
AUTO_SOURCES = ("qa_failure", "document_review")


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, str) else ""


def _growth(doc: dict[str, Any]) -> dict[str, Any]:
    """取得（必要时初始化）成长档案容器；只操作传入的 doc，不落盘。"""
    growth = doc.get("roleGrowth")
    if not isinstance(growth, dict):
        growth = {}
        doc["roleGrowth"] = growth
    growth.setdefault("version", GROWTH_VERSION)
    if not isinstance(growth.get("profiles"), dict):
        growth["profiles"] = {}
    if not isinstance(growth.get("proposals"), list):
        growth["proposals"] = []
    counters = growth.get("counters")
    if not isinstance(counters, dict):
        counters = {}
        growth["counters"] = counters

    def _max_id(items: list[dict[str, Any]], prefix: str) -> int:
        top = 0
        for item in items:
            raw = str(item.get("id") or "")
            match = re.search(rf"{re.escape(prefix)}-(\d+)$", raw)
            if match:
                top = max(top, int(match.group(1)))
        return top

    entries: list[dict[str, Any]] = []
    for profile in growth["profiles"].values():
        if isinstance(profile, dict) and isinstance(profile.get("entries"), list):
            entries.extend(item for item in profile["entries"] if isinstance(item, dict))
    counters["proposal"] = max(int(counters.get("proposal") or 0),
                              _max_id(growth["proposals"], "gp"))
    counters["entry"] = max(int(counters.get("entry") or 0), _max_id(entries, "pg"))
    return growth


def _next_id(growth: dict[str, Any], kind: str) -> str:
    prefix = {"proposal": "gp", "entry": "pg"}[kind]
    counters = growth["counters"]
    counters[kind] = int(counters.get(kind) or 0) + 1
    return f"{prefix}-{counters[kind]}"


def _clean_title(value: Any) -> str:
    title = " ".join(_text(value).split())
    if not title:
        raise store.StoreError("成长条目标题不能为空", 400, "GROWTH_FIELD_INVALID")
    if len(title) > MAX_TITLE:
        raise store.StoreError(f"成长条目标题不能超过 {MAX_TITLE} 字", 400, "GROWTH_FIELD_INVALID")
    return title


def _clean_body(value: Any) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    lines: list[str] = []
    for line in raw.split("\n"):
        # 旧经验里常见 "- - xxx" 的重复列表符号，归一成一层；有序列表 "1. ..." 原样保留。
        text = re.sub(r"^(?:[-*•]\s*)+", "", line.strip()).strip()
        if text:
            lines.append(f"- {text}")
    if not lines:
        raise store.StoreError("实践内容不能为空", 400, "GROWTH_FIELD_INVALID")
    body = "\n".join(lines)
    if len(body) > MAX_BODY:
        raise store.StoreError(f"实践内容不能超过 {MAX_BODY} 字", 400, "GROWTH_FIELD_INVALID")
    return body


def _clean_simple_list(raw: Any, limit: int, item_limit: int) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and len(text) <= item_limit and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _clean_note(value: Any) -> str:
    note = _text(value)
    if len(note) > MAX_NOTE:
        raise store.StoreError(f"备注不能超过 {MAX_NOTE} 字", 400, "GROWTH_FIELD_INVALID")
    return note


def _role_id(doc: dict[str, Any], value: Any) -> str:
    role_id = _text(value)
    if not role_id or role_id == "user" or not store.is_role(doc, role_id):
        raise store.StoreError(f"角色不存在：{value or '（空）'}", 404, "ROLE_NOT_FOUND")
    return role_id


def _reviewer(by: Any) -> str:
    key = str(by or "").strip().lower()
    normalized = REVIEWER_ALIASES.get(key)
    if not normalized:
        raise store.StoreError(
            "只有 CTO 或 BOSS 可以确认角色成长条目", 403, "REVIEWER_NOT_ALLOWED"
        )
    return normalized


def _merge_bodies(old: str, new: str) -> str:
    merged: list[str] = []
    keys: list[str] = []
    for line in f"{old}\n{new}".splitlines():
        text = re.sub(r"^(?:[-*•]\s*)+", "", line.strip()).strip()
        if text and text not in keys:
            keys.append(text)
            merged.append(f"- {text}")
    body = "\n".join(merged)
    # 超出上限时保留旧内容优先（旧内容已经给人看过），不把半截条目写进草稿。
    return body if len(body) <= MAX_BODY else old


def _card_name(doc: dict[str, Any], role_id: str) -> tuple[str, str]:
    card = store.role_card(doc, role_id) or {}
    return str(card.get("name") or role_id), str(card.get("title") or "")


# ── 草稿：自动沉淀 / 手动登记 ─────────────────────────────────────────────


def propose_from_learning(
    doc: dict[str, Any],
    role_id: str,
    title: str,
    body: str,
    tags: list[str] | None = None,
    source: str = "learning",
    source_ref: str = "",
    evidence: list[str] | None = None,
) -> dict[str, Any] | None:
    """把一次真实工作事件沉淀为待确认提案（幂等）。同一事件不会反复生成提案。"""
    if not role_id or role_id == "user" or not store.is_role(doc, role_id):
        return None
    try:
        clean_title = _clean_title(title)
        clean_body = _clean_body(body)
    except store.StoreError:
        return None
    clean_tags = _clean_simple_list(tags or [], MAX_TAGS, 32)
    clean_evidence = _clean_simple_list(evidence or [], MAX_EVIDENCE, 160)
    source_key = _text(source) or "learning"
    ref = _text(source_ref)
    fingerprint = f"{role_id}|{source_key}|{ref}" if ref else ""
    growth = _growth(doc)
    if fingerprint:
        existing = next(
            (p for p in growth["proposals"] if isinstance(p, dict)
             and p.get("fingerprint") == fingerprint),
            None,
        )
        if existing is not None:
            if existing.get("status") == "pending":
                merged_body = _merge_bodies(str(existing.get("body") or ""), clean_body)
                merged_tags = list(dict.fromkeys(list(existing.get("tags") or []) + clean_tags))[:MAX_TAGS]
                merged_evidence = list(dict.fromkeys(
                    list(existing.get("evidence") or []) + clean_evidence
                ))[:MAX_EVIDENCE]
                changed = (
                    merged_body != existing.get("body")
                    or merged_tags != existing.get("tags")
                    or merged_evidence != existing.get("evidence")
                )
                if changed:
                    existing["body"] = merged_body
                    existing["tags"] = merged_tags
                    existing["evidence"] = merged_evidence
                    existing["revision"] = int(existing.get("revision") or 1) + 1
                    existing["updatedAt"] = store.now_iso()
            return existing
    now = store.now_iso()
    proposal = {
        "id": _next_id(growth, "proposal"),
        "roleId": role_id,
        "title": clean_title,
        "body": clean_body,
        "tags": clean_tags,
        "source": source_key,
        "sourceRef": ref,
        "evidence": clean_evidence,
        "fingerprint": fingerprint,
        "status": "pending",
        "revision": 1,
        "createdAt": now,
        "updatedAt": now,
        "decidedAt": None,
        "decidedBy": None,
        "decisionNote": "",
        "entryId": None,
        "finalTitle": None,
        "finalBody": None,
    }
    growth["proposals"].append(proposal)
    return proposal


def propose_manual(doc: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """CTO / BOSS 手动登记一条成长草稿（同样需要确认才生效）。"""
    role_id = _role_id(doc, payload.get("roleId"))
    growth = _growth(doc)
    now = store.now_iso()
    proposal = {
        "id": _next_id(growth, "proposal"),
        "roleId": role_id,
        "title": _clean_title(payload.get("title")),
        "body": _clean_body(payload.get("body")),
        "tags": _clean_simple_list(payload.get("tags") or [], MAX_TAGS, 32),
        "source": "manual",
        "sourceRef": _text(payload.get("sourceRef")),
        "evidence": _clean_simple_list(payload.get("evidence") or [], MAX_EVIDENCE, 160),
        "fingerprint": "",
        "status": "pending",
        "revision": 1,
        "createdAt": now,
        "updatedAt": now,
        "decidedAt": None,
        "decidedBy": None,
        "decisionNote": "",
        "entryId": None,
        "finalTitle": None,
        "finalBody": None,
    }
    growth["proposals"].append(proposal)
    return proposal


def _find_proposal(growth: dict[str, Any], proposal_id: str) -> dict[str, Any]:
    pid = _text(proposal_id)
    proposal = next(
        (item for item in growth["proposals"]
         if isinstance(item, dict) and item.get("id") == pid),
        None,
    )
    if proposal is None:
        raise store.StoreError(f"成长提案不存在：{proposal_id or '（空）'}", 404, "PROPOSAL_NOT_FOUND")
    return proposal


# ── 审批：只有 CTO / BOSS ────────────────────────────────────────────────


def accept_proposal(
    doc: dict[str, Any],
    proposal_id: str,
    by: str,
    title: Any = None,
    body: Any = None,
    note: Any = "",
) -> dict[str, Any]:
    """确认采纳：可先修订标题/正文，再 append-only 写入角色实践手册并 +1 版本。"""
    reviewer = _reviewer(by)
    growth = _growth(doc)
    proposal = _find_proposal(growth, proposal_id)
    if proposal.get("status") != "pending":
        raise store.StoreError(
            f"这条提案已经处理过（{proposal.get('status')}），不能重复确认",
            409, "PROPOSAL_ALREADY_DECIDED",
        )
    role_id = _role_id(doc, proposal.get("roleId"))
    final_title = proposal["title"] if title is None else _clean_title(title)
    final_body = proposal["body"] if body is None else _clean_body(body)
    clean_note = _clean_note(note)
    profiles = growth["profiles"]
    profile = profiles.get(role_id)
    if not isinstance(profile, dict):
        profile = {
            "roleId": role_id, "version": 0, "entries": [], "history": [],
            "createdAt": store.now_iso(), "updatedAt": None,
        }
        profiles[role_id] = profile
    entries = profile.setdefault("entries", [])
    if any(str(e.get("title") or "").strip().lower() == final_title.lower() for e in entries):
        raise store.StoreError(
            f"「{final_title}」已经在 {role_id} 的实践手册里，不要重复追加；可修改标题或驳回",
            409, "ENTRY_EXISTS",
        )
    now = store.now_iso()
    version = int(profile.get("version") or 0) + 1
    entry = {
        "id": _next_id(growth, "entry"),
        "roleId": role_id,
        "title": final_title,
        "body": final_body,
        "tags": list(proposal.get("tags") or []),
        "source": proposal.get("source") or "manual",
        "sourceRef": proposal.get("sourceRef") or "",
        "evidence": list(proposal.get("evidence") or []),
        "proposalId": proposal["id"],
        "version": version,
        "status": "active",
        "addedAt": now,
        "addedBy": reviewer,
    }
    entries.append(entry)
    profile["version"] = version
    profile["updatedAt"] = now
    profile.setdefault("history", []).append({
        "version": version,
        "action": "accept",
        "entryId": entry["id"],
        "proposalId": proposal["id"],
        "title": final_title,
        "body": final_body,
        "edited": final_title != proposal.get("title") or final_body != proposal.get("body"),
        "by": reviewer,
        "at": now,
        "note": clean_note,
    })
    proposal.update({
        "status": "accepted",
        "decidedAt": now,
        "decidedBy": reviewer,
        "decisionNote": clean_note,
        "entryId": entry["id"],
        "finalTitle": final_title,
        "finalBody": final_body,
        "updatedAt": now,
    })
    return {
        "proposal": proposal,
        "entry": entry,
        "profile": profile,
        "by": reviewer,
        "reviewerLabel": REVIEWER_LABELS[reviewer],
    }


def reject_proposal(
    doc: dict[str, Any],
    proposal_id: str,
    by: str,
    note: Any = "",
) -> dict[str, Any]:
    reviewer = _reviewer(by)
    growth = _growth(doc)
    proposal = _find_proposal(growth, proposal_id)
    if proposal.get("status") != "pending":
        raise store.StoreError(
            f"这条提案已经处理过（{proposal.get('status')}），不能重复确认",
            409, "PROPOSAL_ALREADY_DECIDED",
        )
    now = store.now_iso()
    proposal.update({
        "status": "rejected",
        "decidedAt": now,
        "decidedBy": reviewer,
        "decisionNote": _clean_note(note),
        "updatedAt": now,
    })
    return {"proposal": proposal, "by": reviewer, "reviewerLabel": REVIEWER_LABELS[reviewer]}


# ── 读取视图 / 提示词注入 ────────────────────────────────────────────────


def _proposal_view(doc: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    name, title = _card_name(doc, str(proposal.get("roleId") or ""))
    return {
        **proposal,
        "roleName": name,
        "roleTitle": title,
        "sourceLabel": SOURCE_LABELS.get(str(proposal.get("source") or ""), str(proposal.get("source") or "")),
        "decidedByLabel": REVIEWER_LABELS.get(str(proposal.get("decidedBy") or ""), ""),
    }


def profile_view(doc: dict[str, Any], role_id: str) -> dict[str, Any]:
    growth = _growth(doc)
    profile = growth["profiles"].get(role_id)
    name, title = _card_name(doc, role_id)
    if not isinstance(profile, dict):
        return {
            "roleId": role_id, "roleName": name, "roleTitle": title,
            "version": 0, "entries": [], "history": [], "updatedAt": None,
        }
    return {
        "roleId": role_id,
        "roleName": name,
        "roleTitle": title,
        "version": int(profile.get("version") or 0),
        "entries": [dict(item) for item in profile.get("entries") or []],
        "history": [dict(item) for item in profile.get("history") or []],
        "updatedAt": profile.get("updatedAt"),
    }


def view(doc: dict[str, Any]) -> dict[str, Any]:
    """给界面/API 的只读视图：待审队列、已处理提案、每个角色的当前实践手册。"""
    growth = _growth(doc)
    pending: list[dict[str, Any]] = []
    decided: list[dict[str, Any]] = []
    for item in growth["proposals"]:
        if not isinstance(item, dict):
            continue
        enriched = _proposal_view(doc, item)
        (pending if item.get("status") == "pending" else decided).append(enriched)
    pending.sort(key=lambda p: (str(p.get("createdAt") or ""), str(p.get("id") or "")))
    decided.sort(key=lambda p: (str(p.get("decidedAt") or p.get("updatedAt") or ""), str(p.get("id") or "")),
                 reverse=True)
    profiles: dict[str, Any] = {}
    for role_id in growth["profiles"]:
        entry = profile_view(doc, role_id)
        if entry["version"] or entry["entries"]:
            profiles[role_id] = entry
    return {
        "version": GROWTH_VERSION,
        "counts": {
            "pending": len(pending),
            "accepted": sum(1 for p in decided if p.get("status") == "accepted"),
            "rejected": sum(1 for p in decided if p.get("status") == "rejected"),
            "profiles": len(profiles),
            "entries": sum(len(p.get("entries") or []) for p in profiles.values()),
        },
        "pending": pending,
        "decided": decided[:30],
        "profiles": profiles,
        "reviewers": [{"id": key, "label": label} for key, label in REVIEWER_LABELS.items()],
    }


def active_entries(doc: dict[str, Any], role_id: str) -> list[dict[str, Any]]:
    growth = doc.get("roleGrowth")
    if not isinstance(growth, dict):
        return []
    profile = (growth.get("profiles") or {}).get(role_id)
    if not isinstance(profile, dict):
        return []
    return [
        item for item in profile.get("entries") or []
        if isinstance(item, dict) and item.get("status", "active") == "active"
    ]


def prompt_entries(doc: dict[str, Any], role_id: str, query: str = "", limit: int = 3) -> list[dict[str, Any]]:
    """给角色提示词挑当前最相关的实践条目（与任务匹配优先，其次较新的版本）。"""
    entries = active_entries(doc, role_id)
    if not entries or limit <= 0:
        return []
    q = str(query or "").lower()

    def score(entry: dict[str, Any]) -> int:
        value = 0
        for tag in entry.get("tags") or []:
            text = str(tag or "").lower()
            if text and text in q:
                value += 3
        hay = f"{entry.get('title') or ''} {entry.get('body') or ''}".lower()
        for word in re.findall(r"[a-z0-9_]{2,}", q):
            if word in hay:
                value += 1
        return value

    ranked = sorted(
        entries,
        key=lambda item: (score(item), int(item.get("version") or 0), str(item.get("addedAt") or "")),
        reverse=True,
    )
    return ranked[:limit]


def backfill_from_skills(doc: dict[str, Any]) -> list[str]:
    """把历史已沉淀、但还没有成长提案的技能补成待审草稿（幂等；返回新建的提案 id）。"""
    growth = _growth(doc)
    before = {str(item.get("id")) for item in growth["proposals"] if isinstance(item, dict)}
    for skill in doc.get("skills") or []:
        if not isinstance(skill, dict):
            continue
        source = str(skill.get("source") or "")
        if source not in AUTO_SOURCES:
            continue
        role_id = str(skill.get("roleId") or "")
        if not role_id or role_id == "user" or not store.is_role(doc, role_id):
            continue
        evidence = [str(x) for x in (skill.get("evidence") or []) if str(x).strip()]
        source_ref = evidence[0] if evidence else str(skill.get("id") or skill.get("title") or "")
        propose_from_learning(
            doc, role_id, str(skill.get("title") or ""), str(skill.get("body") or ""),
            list(skill.get("tags") or []), source, source_ref, evidence,
        )
    return [
        str(item.get("id")) for item in growth["proposals"]
        if isinstance(item, dict) and str(item.get("id")) not in before
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="角色成长档案：补历史草稿")
    parser.add_argument("--data", default=str(ROOT / "data" / "groups.json"))
    parser.add_argument("--backfill", action="store_true", help="把已有 skills 中自动沉淀的经验补成待审提案")
    parser.add_argument("--apply", action="store_true", help="真正写回数据文件")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    if not args.backfill:
        parser.print_help()
        return 0
    path = Path(args.data)
    doc = store.load(path)
    created = backfill_from_skills(doc)
    current = view(doc)
    print(f"新增待审提案 {len(created)} 条：{', '.join(created) or '无'}")
    print("当前：待审 %d / 已采纳 %d / 已驳回 %d / 已生效条目 %d" % (
        current["counts"]["pending"], current["counts"]["accepted"],
        current["counts"]["rejected"], current["counts"]["entries"],
    ))
    if not args.apply:
        print("预览模式：未写入。加 --apply 才会写回数据文件。")
        return 0
    if created:
        store.save(path, doc)
        print(f"已写回 → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
