"""汇报链（chain of command）：角色之间谁能直接说话。

公司级组织（`scope: company` 的团队）对所有项目群生效：

    BOSS(user) ── CTO ── PM ── 后端组组长 ── 后端 / 组员
                    │      ├── QA（未建测试组前直接归 PM）
                    │      ├── 前端（未建前端组前直接归 PM）
                    │      └── UI 设计（前端线，直接归 PM）
                    └── HR（人才中心）

规则（BOSS 拍板，所有项目群一致）：
1. 只有「直接上下级」可以互相 @；越级不直接投递，由编排器按链转达并在正文里说明。
2. BOSS 可以和任何人说话（老板不需要走汇报链）。
3. HR 只对 BOSS / CTO：招聘是职能线，不插进业务链。
4. QA、前端、UI 设计在测试组/前端组成立前直接归 PM；QA 与 PM 的验收直连是既定流程。
   组长只带自己的组员，不得给 QA / 前端 / UI 设计派活。

这里的函数只读 doc，不写库；投递/转达由 runtime 负责。
"""

from __future__ import annotations

from typing import Any

import store

BOSS = "user"
CTO = "cto"
PM = "pm"
DEV_MANAGER = "dev-manager"
QUALITY_MANAGER = "quality-manager"
HR = "hr"
QA = "qa"

# 模型爱写中文称呼，这里兜住；顺序有意义：先精确 id，再角色名，最后别名
ALIASES: dict[str, tuple[str, ...]] = {
    "user": ("boss", "老板", "用户"),
    "cto": ("首席技术官", "技术总监", "总工"),
    "pm": ("产品经理", "产品", "产品负责人"),
    "dev-manager": ("研发经理", "开发经理", "技术经理", "研发负责人"),
    "quality-manager": ("质量经理", "质量负责人", "质量"),
    "qa": ("测试", "测试工程师", "QA"),
    "hr": ("招聘官", "人事", "招聘"),
    "backend": ("后端", "服务端", "后端开发"),
    "frontend": ("前端", "前端开发"),
    "electrical": ("电气", "电气工程师"),
}
LEAD_ALIASES = ("组长", "负责人", "lead", "leader")

# 越级转达时的正文前缀（编排器代写，不是角色原话）
REDIRECT_NOTE = "（编排器转达：{sender} 不能越级直接找 @{original}，按汇报链先给 @{hop}，请转达或拆解。）\n"


def _group(doc: dict[str, Any], group_id: str) -> dict[str, Any] | None:
    return next((g for g in doc.get("groups") or [] if g.get("id") == group_id), None)


def _ordered_teams(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """公司级团队优先匹配，其次才是本群团队。"""
    teams = list(doc.get("teams") or [])
    teams.sort(key=lambda team: 0 if team.get("scope") == "company" else 1)
    return teams


def _team_applies(team: dict[str, Any], group_id: str) -> bool:
    return team.get("scope") == "company" or team.get("groupId") in (group_id, None, "", "*")


def member_roles(doc: dict[str, Any], group_id: str) -> set[str]:
    group = _group(doc, group_id)
    return {str(m.get("role")) for m in (group or {}).get("members") or []}


def team_of(doc: dict[str, Any], group_id: str, role: str) -> dict[str, Any] | None:
    """角色所在的团队（含「他是组长」的情况）。

    `scope: company` 的团队是公司级组织，对所有项目群生效；其余团队仍按群隔离。
    """
    for team in _ordered_teams(doc):
        if not _team_applies(team, group_id):
            continue
        if team.get("leadId") == role or role in (team.get("members") or []):
            return team
    return None


def is_lead(doc: dict[str, Any], group_id: str, role: str) -> bool:
    return any(
        _team_applies(team, group_id) and team.get("leadId") == role
        for team in _ordered_teams(doc)
    )


def resolve_target(doc: dict[str, Any], group_id: str, token: str | None) -> str | None:
    """把 @ 后面的字符串解析成角色 id：id → 角色名 → 中文别名 → 「组长」。"""
    token = (token or "").strip().strip("「」\"'【】[]")
    if not token:
        return None
    roles = member_roles(doc, group_id)
    cards = store.all_role_cards(doc)
    for candidate in (token, token.lower()):
        if candidate in cards:
            return candidate
    for role_id, card in cards.items():
        if (card.get("name") or "").strip() == token:
            return role_id
    for role_id, aliases in ALIASES.items():
        if token in aliases and role_id in cards:
            return role_id
    if token.lower() in LEAD_ALIASES:
        leads = [
            team.get("leadId") for team in _ordered_teams(doc)
            if _team_applies(team, group_id) and team.get("leadId") in roles
        ]
        if len(set(leads)) == 1:
            return leads[0]
    return None


def parent_of(doc: dict[str, Any], group_id: str, role: str | None) -> str | None:
    """直接上级。BOSS 没有上级；找不到上级时返回 None。"""
    if not role or role == BOSS:
        return None
    roles = member_roles(doc, group_id)
    if role == CTO:
        return BOSS if BOSS in roles else None
    if role == HR:
        return CTO if CTO in roles else BOSS
    if role == PM:
        return CTO if CTO in roles else BOSS
    if role == DEV_MANAGER:
        return PM if PM in roles else (CTO if CTO in roles else BOSS)
    if role == QUALITY_MANAGER:
        return CTO if CTO in roles else BOSS

    team = team_of(doc, group_id, role)
    if team:
        lead = team.get("leadId")
        if lead and lead != role:
            return lead
        # 他本人就是这个组的组长：往上一层
        return PM if PM in roles else (CTO if CTO in roles else BOSS)
    # 不在团队里：QA 直接归 PM；开发类角色归研发经理；否则有 PM 归 PM，否则归 CTO
    if role == QA and QUALITY_MANAGER in roles:
        return QUALITY_MANAGER
    if role == QA and PM in roles:
        return PM
    if DEV_MANAGER in roles:
        return DEV_MANAGER
    return PM if PM in roles else (CTO if CTO in roles else BOSS)


def depth_of(doc: dict[str, Any], group_id: str, role: str | None) -> int:
    """离 BOSS 的层数（BOSS=0）。用于判断消息是往下走还是往上走。"""
    if not role:
        return -1
    depth = 0
    cursor = role
    seen: set[str] = set()
    while cursor and cursor not in seen:
        seen.add(cursor)
        up = parent_of(doc, group_id, cursor)
        if not up:
            break
        depth += 1
        cursor = up
    return depth


def is_direct(doc: dict[str, Any], group_id: str, src: str | None, dst: str | None) -> bool:
    """src 能不能直接把话递给 dst。"""
    if not src or not dst:
        return False
    if src == dst:
        return True
    if BOSS in (src, dst):
        return True
    if {src, dst} == {PM, QA}:
        return True
    # 三位经理同级：PM / 研发经理 / 质量经理可以直接横向沟通。
    managers = {PM, DEV_MANAGER, QUALITY_MANAGER}
    if src in managers and dst in managers:
        return True
    # QA 与开发可以直接沟通缺陷复现/修复细节；fix 分支合并仍由研发经理执行。
    if QA in (src, dst):
        other = dst if src == QA else src
        card = store.role_card(doc, other or "") or {}
        if other in ("backend", "frontend", "electrical") or card.get("family") in (
            "backend", "frontend", "electrical",
        ):
            return True
    return (parent_of(doc, group_id, dst) == src
            or parent_of(doc, group_id, src) == dst)


def next_hop(doc: dict[str, Any], group_id: str, src: str, dst: str) -> str | None:
    """src 想直接找 dst 但不相邻：返回按汇报链该先找的人。"""
    if is_direct(doc, group_id, src, dst):
        return dst
    if depth_of(doc, group_id, dst) > depth_of(doc, group_id, src):
        # 往下：从 dst 沿上级往上找，碰到 src 的直接下级就停
        cursor = dst
        seen: set[str] = set()
        while cursor and cursor not in seen:
            seen.add(cursor)
            up = parent_of(doc, group_id, cursor)
            if not up:
                break
            if is_direct(doc, group_id, src, up):
                return up
            cursor = up
        return None
    # 往上（或平级）：先交给直接上级，由上一级继续往上转，一次只升一层
    return parent_of(doc, group_id, src)


def assigner_of(doc: dict[str, Any], group_id: str, role: str) -> str:
    """派活给 role 的人：正常是他的直接上级；没有上级时退回 CTO（编排器身份）。"""
    up = parent_of(doc, group_id, role)
    if up and up != BOSS:
        return up
    return CTO


def route_segments(
    doc: dict[str, Any], group_id: str, sender: str, segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把越级的段落改成「先发给直接上级」，并在正文里标明原目标。

    返回新列表；原 dict 不改。找不到路径的段落降级成 CLARIFY，不静默丢。
    """
    routed: list[dict[str, Any]] = []
    for segment in segments:
        target = segment.get("to")
        if not target or target == sender or is_direct(doc, group_id, sender, target):
            routed.append(segment)
            continue
        hop = next_hop(doc, group_id, sender, target)
        if not hop:
            routed.append({
                "tag": "CLARIFY",
                "to": BOSS,
                "text": f"（编排器）{sender} 想直接找 @{target}，但汇报链上没有可达路径，请 BOSS 指定负责人。",
            })
            continue
        note = REDIRECT_NOTE.format(sender=sender, original=target, hop=hop)
        routed.append({
            **segment,
            "to": hop,
            "text": note + (segment.get("text") or ""),
            "redirectedFrom": target,
        })
    return routed
