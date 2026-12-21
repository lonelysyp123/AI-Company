"""M4 · 人才池：行业 taxonomy、匹配引擎、角色卡校验。

设计原则（见 M4-实施计划 v3 §5/§8）：
- 纯逻辑、不碰文件；输入是「合并后的角色卡字典」，输出是结果或 StoreError。
- 匹配是确定性的：可用性不进分数，只影响排序与提示。
- 校验只做字符串与枚举，不承诺运行时工具级限制。
"""

from __future__ import annotations

import json
import re
from typing import Any

import store
from role_curation import ROLE_UPDATES

# ── taxonomy（唯一数据源） ────────────────────────────────────────────────

INDUSTRIES: dict[str, str] = {
    "internet": "互联网",
    "iot": "物联网",
    "electrical": "电气",
    "manufacturing": "制造/工控",
    "auto": "汽车",
}

# family → {specialty: 中文}
FAMILIES: dict[str, dict[str, str]] = {
    "backend": {
        "internet": "互联网后端",
        "iot": "物联网后端",
        "vision": "视觉后端",
        "automation": "自动化后端",
        "data": "数据/算法",
    },
    "frontend": {
        "web": "网页",
        "desktop": "桌面端",
        "mobile": "移动端",
        "dataviz": "可视化大屏",
    },
    "qa": {
        "functional": "功能测试",
        "automation": "自动化测试",
        "performance": "性能测试",
        "hil": "硬件在环",
    },
    "pm": {"b2b": "B 端产品", "b2c": "C 端产品", "data": "数据产品"},
    "electrical": {
        "storage": "储能电气",
        "distribution": "配电",
        "embedded": "嵌入式硬件",
    },
    "operations": {"shortvideo": "短视频运营"},
    "hr": {"generalist": "综合招聘"},
}

# 中文标签 → id，兼容模型直接写中文的合法请求。
INDUSTRY_ALIASES: dict[str, str] = {label: key for key, label in INDUSTRIES.items()}
FAMILY_ALIASES: dict[str, str] = {"运营": "operations"}

# industry 允许的 family（招聘角色用；内置不受限）
FAMILY_INDUSTRIES: dict[str, tuple[str, ...]] = {
    "backend": ("internet", "iot", "electrical", "manufacturing"),
    "frontend": ("internet", "iot", "electrical", "manufacturing"),
    "qa": ("internet", "iot", "electrical", "manufacturing"),
    "pm": ("internet", "iot", "electrical", "manufacturing"),
    "electrical": ("iot", "electrical", "manufacturing"),
    "operations": ("auto", "internet", "manufacturing"),
}

# tools 词表与 family 白名单（仅字符串校验，不改变运行时权限）。
# 角色说明（卡片 / Markdown）只展示这里登记的「数字工具」——写文档、算数据、看截图、
# 查资料、改代码、跑测试；不能把出镜、实拍、操作剪映/PR、登录平台发布写成岗位职责。
TOOL_LABELS: dict[str, str] = {
    "read": "读文件与资料",
    "write": "写文档或代码",
    "edit": "修改文件",
    "glob": "按文件名查找",
    "grep": "检索文件内容",
    "pwsh": "运行命令、构建与测试",
    "web_fetch": "抓取网页资料",
    "web_search": "联网检索",
    "read_image": "查看图片 / 截图 / 图纸",
    "docx": "产出 Word 文档",
    "xlsx": "产出 Excel 表格",
    "talent_search": "检索人才池",
    "ask_user": "向你提问确认",
    "todo": "维护任务清单",
    "schedule": "设置定时提醒 / 催办",
    "present": "提交可查看的交付物",
}
# 从工具反推「能做什么」时用更自然的口吻；只描述工具真能完成的事。
TOOL_CAPABILITIES: dict[str, str] = {
    **TOOL_LABELS,
    "write": "写文件（文档 / 代码）",
    "pwsh": "运行命令与测试",
    "read_image": "查看图片、截图或图纸",
    "present": "提交可查看的交付物",
}
TOOL_VOCAB = tuple(TOOL_LABELS)
FAMILY_TOOLS: dict[str, tuple[str, ...]] = {
    "backend": ("read", "write", "pwsh", "web_fetch", "grep", "web_search"),
    "frontend": ("read", "write", "pwsh", "web_fetch", "read_image", "grep"),
    "qa": ("read", "write", "pwsh", "read_image", "grep"),
    "pm": ("read", "write", "web_search", "docx", "xlsx"),
    "electrical": ("read", "read_image", "write", "web_search", "xlsx"),
    "hr": ("read", "write", "web_search", "talent_search"),
    "operations": (
        "read", "write", "web_fetch", "web_search", "grep", "read_image", "xlsx", "docx",
    ),
}

# HR 写卡时随提示词下发；校验器仍只做确定性校验，语义约束靠这段提示词 + BOSS 审批。
ROLE_CARD_RULES = (
    "写卡要求（贴合实际，必须遵守）：\n"
    "- 只写 AI 员工用手上的数字工具真正能交付的东西（文档、表格、代码、测试、方案、脚本、复盘等）；"
    "需要真人或线下设备的事（出镜、拍摄、用剪映/PR 出成片、登录平台实际发布、接商单、操作真实设备）"
    "写进 cannot，不要写成 duties 或 skills。\n"
    "- skills 写可验证的专业能力与工作方法，不要拿自己不会操作的软件名（如 Figma、剪映、PR）充当技能。\n"
    "- can 写 2–4 条能独立完成的事项，并且必须能用登记的 tools 做到；"
    "tools 至少登记 1 个、只能从该职能白名单里选，用不上就不列。\n"
    "- title 写一句话岗位定位（如「短视频运营 · 内容与数据」），name 保持 2–8 字岗位名；"
    "duties 写具体交付物或动作，不写空泛口号；quote 保留一句该岗位口吻的话。\n"
    "- 工具白名单：" + "；".join(
        f"{family}=[{', '.join(tools)}]" for family, tools in FAMILY_TOOLS.items() if family != "hr"
    ) + "。"
)

SENIORITY = ("junior", "mid", "senior")
_SENIORITY_RANK = {"junior": 1, "mid": 2, "senior": 3}

TASK_ID = re.compile(r"\b(?:[Tt]|[Mm])-\d{1,4}\b")
TASK_WORDS = ("临时", "本次", "这次", "这个 bug", "这个bug", "当前任务", "一次性")
# 行业-职能-专精（3 段），可带一个序号后缀（-2、-3…-10…）表示同专精的第 N 个角色
ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+){2}(?:-(?:[2-9]|[1-9][0-9]+))?$")


# ── 解析需求 ──────────────────────────────────────────────────────────────

INDUSTRY_WORDS: dict[str, tuple[str, ...]] = {
    "internet": ("互联网", "web", "高并发", "缓存"),
    "iot": ("物联网", "iot", "mqtt", "modbus", "104", "设备接入", "边缘计算", "时序库"),
    "electrical": ("电气", "储能", "配电", "变电站", "接线", "bom", "61850"),
    "manufacturing": ("制造", "工控", "plc", "产线"),
}

FAMILY_WORDS: dict[str, tuple[str, ...]] = {
    "backend": ("后端", "服务端", "backend", "接口"),
    "frontend": ("前端", "页面", "frontend", "web 前端"),
    "qa": ("测试", "qa", "质量"),
    "pm": ("产品", "pm", "需求分析"),
    "electrical": ("电气", "强电", "配电"),
    "hr": ("招聘", "hr", "人才"),
}

SPECIALTY_WORDS: dict[str, tuple[str, ...]] = {
    "internet": ("互联网", "高并发"),
    "iot": ("物联网", "设备接入"),
    "vision": ("视觉", "图像", "检测模型", "推理"),
    "automation": ("自动化", "rpa", "批处理"),
    "data": ("数据", "算法", "指标", "特征"),
    "web": ("网页", "管理后台", "组件"),
    "desktop": ("桌面端", "electron", "tauri"),
    "mobile": ("移动端", "小程序", "h5"),
    "dataviz": ("大屏", "可视化", "图表"),
    "functional": ("功能测试", "用例", "回归"),
    "performance": ("性能", "压测"),
    "hil": ("硬件在环", "hil", "故障注入"),
    "b2b": ("b 端", "b2b", "流程"),
    "b2c": ("c 端", "b2c", "增长"),
    "storage": ("储能", "电池", "bms"),
    "distribution": ("配电", "负荷", "线缆"),
    "embedded": ("嵌入式", "板级", "传感器"),
    "generalist": ("综合招聘",),
}

SKILL_WORDS: dict[str, str] = {
    "modbus": "iot",
    "mqtt": "iot",
    "设备接入": "iot",
    "时序": "iot",
    "gpu": "iot",
    "plc": "manufacturing",
    "产线": "manufacturing",
    "储能": "electrical",
    "配电": "electrical",
    "bom": "electrical",
    "高并发": "internet",
    "缓存": "internet",
}


def _find(text: str, table: dict[str, tuple[str, ...]]) -> str | None:
    lower = (text or "").lower()
    for value, words in table.items():
        for word in words:
            if word.lower() in lower:
                return value
    return None


def parse_need(brief: str, need: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """把自然语言 + 结构化字段合成 need；识别不了的不猜，列进 missing。"""
    explicit = {k: v for k, v in (need or {}).items() if v not in (None, "", [])}
    text = brief or ""
    result: dict[str, Any] = dict(explicit)

    if not result.get("industry"):
        found = _find(text, INDUSTRY_WORDS)
        if not found:
            # 技能反推行业（Modbus→iot 等）；反推出来的不算 missing，但标记 inferred
            for word, industry in SKILL_WORDS.items():
                if word in text.lower():
                    found = industry
                    result.setdefault("inferred", []).append("industry")
                    break
        if found:
            result["industry"] = found

    if not result.get("family"):
        found = _find(text, FAMILY_WORDS)
        if found:
            result["family"] = found

    if result.get("family") and not result.get("specialty"):
        found = _find(text, SPECIALTY_WORDS)
        if found and found in FAMILIES.get(result["family"], {}):
            result["specialty"] = found

    if not result.get("specialty"):
        found = _find(text, SPECIALTY_WORDS)
        if found and not result.get("family"):
            result["specialty"] = found

    skills = result.get("skills")
    if not isinstance(skills, list):
        skills = []
    skills = [str(s) for s in skills if str(s).strip()]
    for word in SKILL_WORDS:
        if word in text.lower() and word not in [s.lower() for s in skills]:
            skills.append(word)
    if skills:
        result["skills"] = skills

    missing = [] if result.get("industry") else ["industry"]
    return result, missing


# ── 计分 ──────────────────────────────────────────────────────────────────


def _skill_hits(need_skills: list[str], role_skills: list[str]) -> list[str]:
    hits: list[str] = []
    role_lower = [str(s).lower() for s in role_skills]
    for need in need_skills:
        target = str(need).lower()
        if any(target in role or role in target for role in role_lower):
            hits.append(str(need))
    return hits


def score_role(card: dict[str, Any], need: dict[str, Any]) -> tuple[int, list[str]]:
    """返回 (0–100, 理由列表)。专精不匹配时封顶 69。"""
    dims: list[tuple[int, int]] = []
    reasons: list[str] = []

    if need.get("industry"):
        if card.get("industry") == need["industry"]:
            dims.append((35, 35))
            reasons.append(f"行业命中 {INDUSTRIES.get(need['industry'], need['industry'])}")
        elif card.get("industry") == "general":
            dims.append((35, 25))
            reasons.append("通用角色（行业不限）")
        else:
            return 0, ["行业不匹配"]

    if need.get("family"):
        dims.append((20, 20))
        reasons.append(f"职能命中 {need['family']}")

    if need.get("specialty"):
        if card.get("specialty") == need["specialty"]:
            dims.append((25, 25))
            reasons.append(f"专精命中 {need['specialty']}")
        else:
            dims.append((25, 0))
            reasons.append(f"专精不匹配（他是 {card.get('specialty') or '未标注'}）")

    need_skills = [str(s) for s in (need.get("skills") or []) if str(s).strip()]
    skill_hits: list[str] = []
    if need_skills:
        skill_hits = _skill_hits(need_skills, card.get("skills") or [])
        ratio = min(1.0, len(skill_hits) / min(3, len(need_skills)))
        dims.append((15, int(round(15 * ratio))))
        if skill_hits:
            reasons.append("技能命中 " + "、".join(skill_hits))
        else:
            reasons.append("技能未命中")

    if need.get("seniority"):
        rank = _SENIORITY_RANK.get(str(card.get("seniority") or "mid"), 2)
        if rank >= _SENIORITY_RANK.get(str(need["seniority"]), 2):
            dims.append((5, 5))
            reasons.append("资历满足")
        else:
            dims.append((5, 0))
            reasons.append("资历偏低")

    if not dims:
        return 0, ["需求信息不足"]

    total = round(100 * sum(score for _, score in dims) / sum(weight for weight, _ in dims))
    if need.get("specialty") and card.get("specialty") != need["specialty"]:
        total = min(total, 69)
    if need_skills and not skill_hits:
        total = min(total, 69)
    return max(0, min(100, total)), reasons[:4]


def search(
    roles: dict[str, dict[str, Any]],
    need: dict[str, Any],
    limit: int = 5,
) -> list[dict[str, Any]]:
    """按 gate → 计分 → 排序返回候选；不含 user / 停用 / 不可检索角色。"""
    matches: list[dict[str, Any]] = []
    for role_id, card in roles.items():
        if role_id == "user" or card.get("searchable") is False or card.get("active") is False:
            continue
        if need.get("family") and card.get("family") != need["family"]:
            continue
        if need.get("industry") and card.get("industry") not in (need["industry"], "general"):
            continue
        score, reasons = score_role(card, need)
        if score < 50:
            continue
        matches.append({
            "roleId": role_id,
            "name": card.get("name") or role_id,
            "score": score,
            "reasons": reasons,
            "usedIn": card.get("usedIn") or [],
            "busy": bool(card.get("busy")),
            "origin": card.get("origin") or "builtin",
        })
    matches.sort(key=lambda m: (-m["score"], m["busy"], 0 if m["origin"] == "builtin" else 1, m["roleId"]))
    return matches[: max(1, int(limit or 5))]


# ── 角色卡校验 ────────────────────────────────────────────────────────────


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, str) else ""


def _tool_token(raw: Any) -> str:
    """把 `write(tests)` / `pwsh(test)` 这类旧写法归一成工具名 `write` / `pwsh`。"""
    text = _text(raw)
    if not text:
        return ""
    return re.split(r"[\s(（/]", text, maxsplit=1)[0].strip().lower()


def _canonical_tools(raw_tools: Any, allowed: set[str] | None = None) -> list[str]:
    """只保留认识（且在白名单内）的工具，去重保序。allowed=None 表示只按词表校验。"""
    if not isinstance(raw_tools, (list, tuple)):
        return []
    result: list[str] = []
    for raw in raw_tools:
        token = _tool_token(raw)
        if token not in TOOL_LABELS:
            continue
        if allowed is not None and token not in allowed:
            continue
        if token not in result:
            result.append(token)
    return result


def capabilities_from_tools(tools: list[str]) -> list[str]:
    """从登记的 tools 生成诚实的 `can` 描述（只用于缺省补齐）。"""
    result: list[str] = []
    for tool in tools:
        phrase = TOOL_CAPABILITIES.get(tool)
        if phrase and phrase not in result:
            result.append(phrase)
    return result


def present_card(card: dict[str, Any]) -> dict[str, Any]:
    """给角色卡补上对外的「实际能力」字段（只读归一化，不改原始数据）。

    - 历史遗留的招聘卡先套用 role_curation 的内容纠偏（已落库的卡结果相同）；
    - title 缺失时退回岗位名，不再显示空白；
    - tools 归一成真实工具名；老卡漏登时用该职能白名单补齐，避免出现「不需要工具」；
    - can 缺失或为空时，只按真实登记的 tools 反推能做事项，不再留空。
    """
    out = dict(card or {})
    patch = ROLE_UPDATES.get(str(out.get("id") or ""))
    legacy_shape = not _text(out.get("title")) or not out.get("can") or not out.get("tools")
    if patch and legacy_shape and out.get("origin") != "builtin":
        for key, value in patch.items():
            out[key] = list(value) if isinstance(value, (list, tuple)) else value
    family = _text(out.get("family"))
    # 内置角色的工具描述是人工维护的完整集合，不受招聘白名单裁剪；招聘角色严格按 family 白名单。
    allowed: set[str] | None = None
    if out.get("origin") != "builtin":
        whitelist = FAMILY_TOOLS.get(family)
        allowed = set(whitelist) if whitelist is not None else None
    tools = _canonical_tools(out.get("tools"), allowed)
    if not tools and allowed:
        tools = list(FAMILY_TOOLS.get(family, ()))
    out["tools"] = tools

    name = _text(out.get("name")) or _text(out.get("id"))
    out["title"] = _text(out.get("title")) or name
    can = out.get("can") if isinstance(out.get("can"), list) else []
    can = [_text(item) for item in can if _text(item)]
    if not can:
        can = capabilities_from_tools(tools)
    out["can"] = can
    return out


def next_role_id(roles: dict[str, Any], base_id: str) -> str:
    """同专精多角色：base id 空闲就用它；被占用就取最小空闲序号（-2、-3…）。

    角色 id 仍然由「行业-职能-专精」决定，序号只用来区分同专精的第几个人，
    这样 HR 不需要为了绕开 ROLE_EXISTS 而自造专精。
    """
    if base_id not in roles:
        return base_id
    n = 2
    while f"{base_id}-{n}" in roles:
        n += 1
    return f"{base_id}-{n}"


def validate_card(roles: dict[str, dict[str, Any]], card: Any) -> dict[str, Any]:
    """校验并归一化招聘角色卡；不合法抛 store.StoreError。"""
    if not isinstance(card, dict):
        raise store.StoreError("角色卡必须是 JSON 对象", 400, "ROLE_CARD_INVALID")

    industry = _text(card.get("industry"))
    industry = INDUSTRY_ALIASES.get(industry, industry)
    if not industry:
        raise store.StoreError("招聘角色必须写行业（industry）", 400, "INDUSTRY_REQUIRED")
    if industry == "general":
        raise store.StoreError("招聘角色不能用 general 行业（通用只给内置角色）", 400, "INDUSTRY_REQUIRED")
    if industry not in INDUSTRIES:
        raise store.StoreError(f"未知行业：{industry}", 400, "TAXONOMY_UNKNOWN")

    family = _text(card.get("family"))
    family = FAMILY_ALIASES.get(family, family)
    if family not in FAMILIES or family in ("hr",):
        raise store.StoreError(f"未知职能：{family or '（空）'}", 400, "TAXONOMY_UNKNOWN")

    specialty = _text(card.get("specialty"))
    if specialty not in FAMILIES[family]:
        if specialty in {s for table in FAMILIES.values() for s in table}:
            raise store.StoreError(
                f"专业 {specialty} 不属于 {family}", 400, "SPECIALTY_FAMILY_MISMATCH"
            )
        raise store.StoreError(f"未知专业：{specialty or '（空）'}", 400, "TAXONOMY_UNKNOWN")
    if industry not in FAMILY_INDUSTRIES.get(family, ()):
        raise store.StoreError(
            f"{industry} 行业不允许 {family} 职能", 400, "SPECIALTY_FAMILY_MISMATCH"
        )

    base_id = f"{industry}-{family}-{specialty}"
    if not ID_PATTERN.match(base_id):
        raise store.StoreError(f"角色 id 不合规：{base_id}", 400, "ROLE_ID_INVALID")
    # 同一个行业/职能/专精可以有多个角色（第二个后端、第三个测试…）：
    # base id 已被占用就自动加序号，不再判 ROLE_EXISTS。
    role_id = next_role_id(roles, base_id)
    if not ID_PATTERN.match(role_id):
        raise store.StoreError(f"角色 id 不合规：{role_id}", 400, "ROLE_ID_INVALID")

    name = _text(card.get("name"))
    if not name:
        raise store.StoreError("角色卡必须有名字", 400, "ROLE_FIELD_INVALID")
    if len(name) > 12:
        raise store.StoreError("角色名不能超过 12 字", 400, "ROLE_FIELD_INVALID")
    if TASK_ID.search(name) or any(word in name for word in TASK_WORDS):
        raise store.StoreError("角色名太任务级：请用品能级描述", 400, "ROLE_TOO_TASK_SPECIFIC")

    duties = card.get("duties")
    if not isinstance(duties, list) or len([d for d in duties if _text(d)]) < 2:
        raise store.StoreError("职责（duties）至少 2 条", 400, "ROLE_FIELD_INVALID")
    duties = [_text(d) for d in duties if _text(d)]
    if any(TASK_ID.search(d) for d in duties):
        raise store.StoreError("职责里出现了任务号", 400, "ROLE_TOO_TASK_SPECIFIC")

    cannot = card.get("cannot")
    if not isinstance(cannot, list) or len([c for c in cannot if _text(c)]) < 2:
        raise store.StoreError("边界（cannot）至少 2 条", 400, "ROLE_FIELD_INVALID")
    cannot = [_text(c) for c in cannot if _text(c)]

    quote = _text(card.get("quote"))
    if not quote:
        raise store.StoreError("角色卡必须有一句口头禅（quote）", 400, "ROLE_FIELD_INVALID")

    skills = card.get("skills")
    if skills is None:
        skills = []
    if not isinstance(skills, list):
        raise store.StoreError("skills 必须是数组", 400, "ROLE_FIELD_INVALID")
    skills = [_text(s) for s in skills if _text(s)]

    tools = card.get("tools")
    if tools is None:
        tools = []
    if not isinstance(tools, list) or any(not _text(t) for t in tools):
        raise store.StoreError("tools 必须是字符串数组", 400, "TOOLS_FORBIDDEN")
    allowed = set(FAMILY_TOOLS.get(family, ()))
    canonical: list[str] = []
    for tool in tools:
        token = _tool_token(tool)
        if token not in TOOL_VOCAB or token not in allowed:
            raise store.StoreError(f"工具 {tool} 不在 {family} 白名单", 400, "TOOLS_FORBIDDEN")
        if token not in canonical:
            canonical.append(token)
    if not canonical:
        raise store.StoreError(
            "角色卡必须至少登记 1 个 tools（从该职能白名单选），不能写一个不用任何工具的 AI 员工",
            400, "TOOLS_FORBIDDEN",
        )
    tools = canonical

    title = _text(card.get("title"))[:40]
    if not title:
        title = name
    raw_can = card.get("can")
    if raw_can is None:
        raw_can = []
    if not isinstance(raw_can, list):
        raise store.StoreError("can 必须是数组", 400, "ROLE_FIELD_INVALID")
    can = [_text(c) for c in raw_can if _text(c)]
    if not can:
        # 兼容旧格式：HR 没写 can 时，只按登记的 tools 反推它真能做的事，不编造能力。
        can = capabilities_from_tools(tools)

    seniority = _text(card.get("seniority")) or "mid"
    if seniority not in SENIORITY:
        raise store.StoreError("资历只能是 junior/mid/senior", 400, "ROLE_FIELD_INVALID")

    return {
        "id": role_id,
        "baseId": base_id,
        "name": name,
        "title": title,
        "industry": industry,
        "family": family,
        "specialty": specialty,
        "seniority": seniority,
        "skills": skills,
        "duties": duties,
        "can": can,
        "cannot": cannot,
        "tools": tools,
        "quote": quote,
        "model": _text(card.get("model")) or store.DEFAULT_MODEL,
        "origin": "hired",
        "active": True,
        "searchable": True,
        "createdBy": "hr",
        "approvedBy": "user",
    }


# ── 协议解析 ──────────────────────────────────────────────────────────────


def parse_hire_line(text: str) -> dict[str, Any]:
    """解析 CTO 的 HIRE 行；未知键忽略。

    兼容两种输入：带 `HIRE:` 前缀的整行，或 `_parse_segments` 去掉标签后的键值串。
    """
    match = re.search(r"HIRE\s*[:：]\s*(.+)", text or "", re.IGNORECASE)
    if match:
        body = match.group(1).split("\n")[0]
    elif "=" in (text or "") and re.search(r"(industry|family)\s*=", text or "", re.IGNORECASE):
        body = (text or "").split("\n")[0]
    else:
        return {}
    result: dict[str, Any] = {}
    for part in re.split(r"[;；]", body):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if key in ("industry", "family", "specialty", "seniority", "need", "for"):
            result[key] = value
    return result


def parse_role_card(text: str) -> dict[str, Any] | None:
    """从 HR 输出里提取 ROLE_CARD: {...} 的 JSON。"""
    if not text or "ROLE_CARD" not in text.upper():
        return None
    start = text.upper().find("ROLE_CARD")
    brace = text.find("{", start)
    if brace < 0:
        raise store.StoreError("ROLE_CARD 后面没有 JSON", 400, "ROLE_CARD_INVALID")
    depth = 0
    in_string = False
    escaped = False
    for index in range(brace, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                raw = text[brace:index + 1]
                try:
                    payload = json.loads(raw)
                except ValueError as exc:
                    raise store.StoreError("ROLE_CARD 的 JSON 不合法", 400, "ROLE_CARD_INVALID") from exc
                if not isinstance(payload, dict):
                    raise store.StoreError("ROLE_CARD 必须是对象", 400, "ROLE_CARD_INVALID")
                return payload
    raise store.StoreError("ROLE_CARD 的 JSON 没有闭合", 400, "ROLE_CARD_INVALID")


def parse_recommend(text: str) -> dict[str, Any]:
    """解析 HR 的 RECOMMEND 行：roleId=...; score=...。"""
    match = re.search(r"RECOMMEND\s*[:：]\s*(.+)", text or "", re.IGNORECASE)
    if not match:
        return {}
    result: dict[str, Any] = {}
    for part in re.split(r"[;；]", match.group(1)):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        value = value.strip()
        if key in ("roleId", "roleid", "role"):
            result["roleId"] = value
        elif key == "score":
            try:
                result["score"] = int(value)
            except ValueError:
                pass
        elif key == "reasons":
            result["reasons"] = value
    return result


FAMILY_TITLES: dict[str, str] = {
    "backend": "后端",
    "frontend": "前端",
    "qa": "测试",
    "pm": "产品",
    "electrical": "电气",
    "operations": "运营",
    "hr": "招聘",
}


def taxonomy() -> dict[str, Any]:
    """给前端筛选用：行业 + family + specialty。"""
    return {
        "industries": dict(INDUSTRIES),
        "families": {
            family: {"title": store.ROLE_CARDS.get(family, {}).get("name")
                              or FAMILY_TITLES.get(family)
                              or family,
                     "specialties": dict(table)}
            for family, table in FAMILIES.items()
            if family != "hr"
        },
    }
