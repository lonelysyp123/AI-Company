"""虚拟公司 v2 · 数据层（M1：办公室）。

一次群聊 = 一个公司部门：绑定一个工作区文件夹，七名成员自动进群。
M1 只做「在场」：角色卡、状态、消息、群聊与工作区绑定；
编排（CTO 拆任务）与调度（30 次/分钟）在 M2/M3 接入。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROLES = ("user", "cto", "pm", "dev-manager", "backend", "frontend", "electrical", "qa")
HR_ROLES = ("user", "cto", "hr")
BUILTIN_ROLES = ROLES + ("hr",)      # 注册表里的内置角色（项目群仍只用 ROLES）
AUTHORS = ROLES                      # 谁都能发言，但页面只让 user / cto 写
SENDABLE = ("user", "cto")           # 页面可写入的身份（其余由调度器驱动）
TAGS = (
    None, "ASK", "ESCALATE", "USER", "ROUND", "RESULT", "ACK",
    "UNDERSTAND", "CLARIFY", "PLAN", "ASSIGN", "ACTION", "OBJECT", "AGREE",
    "HIRE", "RECOMMEND", "ROLE_CARD", "ONBOARD", "TASK", "REVIEW", "ACCEPT",
    "PRD", "HANDOFF", "ACCEPTANCE", "CONFIRM", "OWNERSHIP", "BLOCKED", "CHANGE", "ETA",
    "OWNERSHIP_GRANT", "ANSWER", "MEETING",
)
STATUSES = ("active", "closed")
MEMBER_STATES = ("idle", "thinking", "working", "in_meeting", "waiting", "queued", "blocked")
DRIVERS = ("headless", "subagent", "relay")
KINDS = ("project", "temp", "hr")
MAX_TEXT = 4000

DEFAULT_SETTINGS = {
    "limit": 60, "keep": 12, "quotaPerMinute": 200, "quotaSafety": 200,
    "schedulerPaused": False, "maxHiredRoles": 12, "maxRequestsPerTask": 40,
    "modelRouting": {"enabled": False, "cheapModel": "JAI-WORK", "exemptRoles": []},
    "delegation": {"enabled": True, "maxPerTask": 3},
}

# 每个角色用哪个模型：角色卡里的 model 是出厂值，settings.roleModels 是 BOSS 的覆盖
DEFAULT_MODEL = "JAI-WORK"
DEFAULT_REASONING_EFFORT = "off"
DEFAULT_MODEL_ROUTING = {"enabled": False, "cheapModel": "JAI-WORK", "exemptRoles": []}
DEFAULT_DELEGATION = {"enabled": True, "maxPerTask": 3}
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._:/-]{2,64}$")


def card_model(role: str) -> str:
    """角色卡上写的模型（没写就用默认）。"""
    return str(ROLE_CARDS.get(role, {}).get("model") or DEFAULT_MODEL)


def role_model(doc: dict[str, Any], role: str) -> str:
    """运行时真正用的模型：BOSS 覆盖优先，其次角色卡，最后默认。"""
    card = role_card(doc, role)
    if not card or role == "user":
        return ""
    overrides = (doc.get("settings") or {}).get("roleModels") or {}
    if isinstance(overrides, dict) and isinstance(overrides.get(role), str) and overrides[role]:
        return overrides[role]
    return str(card.get("model") or DEFAULT_MODEL)


def model_routing(doc: dict[str, Any]) -> dict[str, Any]:
    """模型分级路由：付费角色的简单活是否交给免费模型，以及免费模型是谁。

    exemptRoles 里的角色不走降级（关键角色始终用自己配的付费模型）。
    """
    raw = (doc.get("settings") or {}).get("modelRouting")
    out = dict(DEFAULT_MODEL_ROUTING)
    out["exemptRoles"] = []
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            out["enabled"] = raw["enabled"]
        cheap = raw.get("cheapModel")
        if isinstance(cheap, str) and MODEL_PATTERN.match(cheap):
            out["cheapModel"] = cheap
        exempt = raw.get("exemptRoles")
        if isinstance(exempt, list):
            out["exemptRoles"] = [str(x) for x in exempt if isinstance(x, str)]
    return out


def delegation_settings(doc: dict[str, Any]) -> dict[str, Any]:
    """委派设置：角色能否把机械步骤交给免费执行助手，以及每个任务最多几次。"""
    raw = (doc.get("settings") or {}).get("delegation")
    out = dict(DEFAULT_DELEGATION)
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            out["enabled"] = raw["enabled"]
        try:
            out["maxPerTask"] = max(1, min(10, int(raw.get("maxPerTask", out["maxPerTask"]))))
        except (TypeError, ValueError):
            pass
    return out


def use_delegation(path: str | Path, group_id: str, task_key: str | None, limit: int) -> dict[str, Any]:
    """占用一次委派额度；返回 {allowed, used, limit}。"""
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        bucket = doc.setdefault("delegations", {})
        key = f"{group_id}:{task_key or 'manual'}"
        used = int(bucket.get(key, 0) or 0)
        if used >= limit:
            return {"allowed": False, "used": used, "limit": limit}
        bucket[key] = used + 1
        return {"allowed": True, "used": used + 1, "limit": limit}

    return mutate(path, fn)


def delegation_used(doc: dict[str, Any], group_id: str, task_key: str | None) -> int:
    bucket = doc.get("delegations") or {}
    return int(bucket.get(f"{group_id}:{task_key or 'manual'}", 0) or 0)


# ── 角色注册表（M4）：内置卡 + doc["roles"] 合并 ──────────────────────────


def all_role_cards(doc: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """内置 + 招聘角色的合并视图；招聘角色带 origin=hired。

    对外展示与提示词统一走 talent.present_card 的归一化视图：老卡缺的 title / can /
    tools 会按真实能力补齐，原始数据不被修改。这样角色说明、抽屉和角色卡校验三处一致。
    """
    import talent as _talent  # 延迟导入：talent 模块顶层依赖 store

    merged: dict[str, dict[str, Any]] = {}
    for role_id, card in ROLE_CARDS.items():
        merged[role_id] = _talent.present_card({
            **card, "id": role_id, "origin": "builtin",
            "active": True, "searchable": bool(card.get("searchable", True)),
        })
    hired = (doc or {}).get("roles") or {}
    if isinstance(hired, dict):
        for role_id, card in hired.items():
            if not isinstance(card, dict):
                continue
            merged[role_id] = _talent.present_card({
                **card,
                "id": role_id,
                "origin": card.get("origin") or "hired",
                "active": card.get("active", True) is not False,
                "searchable": card.get("searchable", True) is not False,
            })
    return merged


def role_card(doc: dict[str, Any] | None, role: str) -> dict[str, Any]:
    return all_role_cards(doc).get(role, {})


def is_role(doc: dict[str, Any] | None, role: str) -> bool:
    return role in all_role_cards(doc)


def hired_roles(doc: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return dict((doc or {}).get("roles") or {})


def active_hired_count(doc: dict[str, Any]) -> int:
    return sum(1 for card in hired_roles(doc).values() if card.get("active", True) is not False)


def max_hired_roles(doc: dict[str, Any]) -> int:
    return int(merge_settings(doc).get("maxHiredRoles", 12))


def role_reasoning_effort(doc: dict[str, Any], role: str) -> str:
    overrides = (doc.get("settings") or {}).get("roleReasoning") or {}
    if isinstance(overrides, dict) and isinstance(overrides.get(role), str) and overrides[role]:
        return overrides[role]
    return DEFAULT_REASONING_EFFORT

# ── 角色卡（前端抽屉与调度器共用同一份数据） ──────────────────────────────

ROLE_CARDS: dict[str, dict[str, Any]] = {
    "user": {
        "name": "BOSS",
        "title": "出题人 · 验收人",
        "color": "#E8833A",
        "icon": "crown",
        "quote": "先能用，再好看。",
        "duties": ["用大白话描述需求与 bug", "给优先级", "做最终验收与拍板"],
        "can": ["随时插话", "打断、改需求", "批准危险操作"],
        "cannot": [],
        "tools": [],
        "industry": "general",
        "family": "user",
        "specialty": "general",
        "skills": [],
        "searchable": False,
    },
    "cto": {
        "name": "CTO",
        "title": "首席技术官 · 总协调",
        "model": "JAI-WORK",
        "color": "#7C5CFF",
        "icon": "compass",
        "quote": "先把问题问对，再动手。",
        "duties": [
            "听懂 BOSS 的真实意图，翻译成专业的目标 / 约束 / 验收方向",
            "跨项目保持同一份公司记忆，统一口径",
            "把活交给 PM：PM 出 PRD/技术方案再转给研发经理（不越级直接找研发经理/组员）",
            "约束每个角色只做本职，跟踪、仲裁、复验、向 BOSS 汇报",
            "缺人时联系 HR：先把 BOSS 的话翻译成专业招聘需求",
        ],
        "can": ["读全部文件（只读）", "写 docs/company/", "问 BOSS", "派 PM（无 PM 时派研发经理）", "发 HIRE 给 HR"],
        "cannot": ["写业务代码", "替 PM 写 PRD", "越级沟通（直接找研发经理/组员/QA）", "改需求而不记录", "替角色产出"],
        "tools": ["read", "grep", "todo", "ask_user", "schedule", "present"],
        "industry": "general",
        "family": "cto",
        "specialty": "general",
        "skills": [],
        "searchable": False,
    },
    "pm": {
        "name": "PM",
        "title": "产品经理",
        "model": "JAI-WORK",
        "color": "#F5A623",
        "icon": "note",
        "quote": "没有验收标准的需求，都是许愿。",
        "duties": [
            "把 CTO 的需求简报打磨成可落地 PRD（目标/范围/不做/流程）",
            "给出基础技术方案（架构/接口/数据/依赖/风险）",
            "把方案 HANDOFF 给研发经理，由研发经理拆解并派给组员",
            "确认 QA 起草的验收标准",
            "维护变更记录",
        ],
        "can": ["读代码与文档", "写 docs/", "组织需求评审", "提验收方向", "给研发经理派活", "给 QA 派活"],
        "cannot": ["写代码", "跑构建", "拍最终技术方案", "越级直接给组员派实现任务", "不确认就改验收标准"],
        "tools": ["read", "write", "web_search", "docx", "xlsx"],
        "industry": "general",
        "family": "pm",
        "specialty": "b2b",
        "skills": ["需求基线", "验收标准", "流程"],
        "searchable": True,
    },
    "dev-manager": {
        "name": "研发经理",
        "title": "研发经理 · 开发团队负责人",
        "model": "JAI-WORK",
        "color": "#0EA5E9",
        "icon": "compass",
        "quote": "先把活拆清楚，再让人动手。",
        "duties": [
            "接收 PM 的 PRD 与技术方案，拆成可执行任务并派给后端 / 前端 / 电气",
            "管理整个开发团队（前后端不再设独立组长）",
            "评审交付 diff，决定是否合并，主持解决合并冲突",
            "跟踪任务进度、处理 BLOCKED，向 PM / CTO 汇报",
        ],
        "can": ["读全部文件（只读）", "写 docs/company/", "拆任务派工（TASK）", "评审 diff（REVIEW）", "决定合并", "解决合并冲突"],
        "cannot": ["写业务代码", "改需求", "跳过评审或 QA 直接合并", "替角色产出"],
        "tools": ["read", "write", "grep", "pwsh", "todo"],
        "industry": "general",
        "family": "pm",
        "specialty": "dev",
        "skills": ["任务拆解", "代码评审", "合并", "进度管理"],
        "searchable": False,
    },
    "backend": {
        "name": "后端",
        "title": "后端研发",
        "model": "JAI-WORK",
        "color": "#2D7FF9",
        "icon": "gear",
        "quote": "边界没写清的接口，迟早会炸。",
        "duties": [
            "接口与数据模型", "服务实现与迁移", "性能与稳定性", "单测与接口文档",
        ],
        "can": ["写服务端代码", "跑构建与测试", "改自己目录"],
        "cannot": ["改需求", "碰前端源码", "动生产数据"],
        "tools": ["read", "write", "pwsh", "grep", "web_fetch", "web_search"],
        "industry": "general",
        "family": "backend",
        "specialty": "internet",
        "skills": ["API", "数据库", "服务端", "单测"],
        "searchable": True,
    },
    "frontend": {
        "name": "前端",
        "title": "前端研发",
        "model": "JAI-WORK",
        "color": "#14B8A6",
        "icon": "brush",
        "quote": "用户看不见的地方，也要能用。",
        "duties": [
            "页面与组件", "交互与状态（空/错/加载）", "样式与可访问性", "自测记录",
        ],
        "can": ["写前端代码", "跑 dev/build/lint", "看截图"],
        "cannot": ["改后端契约", "引外链字体/图标库"],
        "tools": ["read", "write", "pwsh", "grep", "read_image", "web_fetch"],
        "industry": "general",
        "family": "frontend",
        "specialty": "web",
        "skills": ["组件", "交互", "样式", "性能"],
        "searchable": True,
    },
    "electrical": {
        "name": "电气",
        "title": "电气 · 现场",
        "model": "JAI-WORK",
        "color": "#EB5757",
        "icon": "bolt",
        "quote": "图纸上少一根线，现场多跑一趟。",
        "duties": ["BOM 与接线表", "点表与协议映射（Modbus/104/61850/CAN）", "储能设备接口边界", "EHS 检查表"],
        "can": ["看图纸/照片", "写文档与表格", "算负荷与选型", "查标准与手册"],
        "cannot": ["真实设备/带电操作", "改应用代码", "无依据下结论"],
        "tools": ["read", "read_image", "write", "web_search", "xlsx", "pwsh"],
        "industry": "general",
        "family": "electrical",
        "specialty": "storage",
        "skills": ["BOM", "接线表", "Modbus", "104"],
        "searchable": True,
    },
    "qa": {
        "name": "QA",
        "title": "测试工程师",
        "model": "JAI-WORK",
        "color": "#6B7280",
        "icon": "search",
        "quote": "没复现步骤的 bug，不算 bug。",
        "duties": [
            "按质量经理分配的测试任务执行测试",
            "记录测试证据、复现步骤与缺陷单",
            "按验收基线做任务验收并给出 ACCEPT 结论",
            "回归失败用例；测试计划/用例/报告归质量经理",
        ],
        "can": ["读全部", "写 tests/", "跑测试", "记录证据与缺陷", "执行验收"],
        "cannot": ["改产品代码", "迁就实现改期望", "把未验证写成通过", "自行改需求或测试基线"],
        "tools": ["read", "write", "pwsh", "grep", "read_image"],
        "industry": "general",
        "family": "qa",
        "specialty": "functional",
        "skills": ["用例执行", "回归", "缺陷单"],
        "searchable": True,
    },
    "hr": {
        "name": "HR",
        "title": "招聘官 · 人才中心",
        "model": "JAI-WORK",
        "color": "#8E44AD",
        "icon": "note",
        "quote": "招错人比没人更贵。",
        "duties": [
            "把 BOSS / CTO 的缺人需求问清楚",
            "先检索人才池，再决定推荐还是造人",
            "出受控的角色卡，走 BOSS 批准",
            "办理入职、拉群、交接给 CTO",
        ],
        "can": ["读人才池与角色卡", "写 docs/company/roles/", "提招聘建议", "办入职"],
        "cannot": ["做业务", "写代码", "跑测试", "越权配工具", "跳过 BOSS 批准"],
        "tools": ["read", "write", "web_search", "talent_search"],
        "industry": "general",
        "family": "hr",
        "specialty": "generalist",
        "skills": ["需求澄清", "角色卡", "入职"],
        "searchable": False,
    },
}

_LOCK = threading.RLock()


class StoreError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "BAD_REQUEST"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_doc() -> dict[str, Any]:
    return {
        "version": 2,
        "settings": dict(DEFAULT_SETTINGS),
        "activeGroupId": None,
        "groups": [],
        "queue": [],
        "roles": {},
        "hires": [],
        "recommend": None,
        "tasks": [],
        "teams": [],
        "appointments": {},
        "documents": [],
        "skills": [],
        "rules": [],
        "lessons": [],
        "roleGrowth": {"version": 1, "profiles": {}, "proposals": [], "counters": {}},
        "projectBrain": {},
        "mergeTokens": [],
        "runs": [],
        "runStats": {},
        "guardrailOverrides": {},
        "guardrailSamples": {},
        "attachments": [],
        "ctoMemory": [],
        "fileOwnership": {},
        "bossTodos": [],
    }


def load(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    text: str | None = None
    last: OSError | None = None
    # Windows 上另一个线程正在 os.replace 这个文件时，读端会瞬间撞上 PermissionError：
    # 重试几次再报错，免得看板轮询状态时偶发 500。
    for delay in (0.0, 0.02, 0.05, 0.1, 0.2):
        if delay:
            time.sleep(delay)
        try:
            text = p.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return default_doc()
        except PermissionError as exc:
            last = exc
        except OSError as exc:
            raise StoreError(f"读取数据失败：{exc}", 500, "STORE_READ_FAILED") from exc
    if text is None:
        raise StoreError(f"读取数据失败：{last}", 500, "STORE_READ_FAILED") from last
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise StoreError(f"读取数据失败：{exc}", 500, "STORE_READ_FAILED") from exc
    doc.setdefault("version", 2)
    doc.setdefault("settings", dict(DEFAULT_SETTINGS))
    doc.setdefault("queue", [])
    doc.setdefault("roles", {})
    doc.setdefault("hires", [])
    doc.setdefault("recommend", None)
    doc.setdefault("tasks", [])
    doc.setdefault("teams", [])
    doc.setdefault("appointments", {})
    doc.setdefault("documents", [])
    doc.setdefault("skills", [])
    doc.setdefault("rules", [])
    doc.setdefault("lessons", [])
    doc.setdefault("roleGrowth", {"version": 1, "profiles": {}, "proposals": [], "counters": {}})
    doc.setdefault("projectBrain", {})
    doc.setdefault("mergeTokens", [])
    doc.setdefault("runs", [])
    doc.setdefault("runStats", {})
    doc.setdefault("guardrailOverrides", {})
    doc.setdefault("guardrailSamples", {})
    doc.setdefault("attachments", [])
    doc.setdefault("ctoMemory", [])
    doc.setdefault("fileOwnership", {})
    doc.setdefault("activeGroupId", doc["groups"][0]["id"] if doc.get("groups") else None)
    for group in doc.get("groups", []):
        group.setdefault("messages", [])
        group.setdefault("tasks", [])
        group.setdefault("prd", [])
        group.setdefault("members", [])
        group.setdefault("status", "active")
        group.setdefault("kind", "project")
        group.setdefault("workspace", None)
        group.setdefault("lifecycle", "active")
        group.setdefault("recon", None)
    return doc


def save(path: str | Path, doc: dict[str, Any]) -> None:
    import time

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    last: OSError | None = None
    for delay in (0.0, 0.03, 0.1, 0.25):
        if delay:
            time.sleep(delay)
        try:
            os.replace(tmp, p)
            return
        except OSError as exc:
            last = exc
    tmp.unlink(missing_ok=True)
    raise StoreError(f"写入数据失败：{last}", 500, "STORE_WRITE_FAILED") from last


def mutate(path: str | Path, fn) -> Any:
    with _LOCK:
        doc = load(path)
        result = fn(doc)
        save(path, doc)
        return result


# ── 文件归属（后台配置，不展示在前端） ──────────────────────────────────────


def normalize_owner_path(raw: Any) -> str:
    """统一归属路径：去 ./、反斜杠、尾部 /** 和 /。"""
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.endswith("/**"):
        text = text[:-3]
    return text.rstrip("/")


def ownership_table(doc: dict[str, Any], group_id: str) -> dict[str, Any]:
    return (doc.get("fileOwnership") or {}).get(group_id) or {}


def owner_for_path(doc: dict[str, Any], group_id: str,
                   file_path: str) -> tuple[str | None, str | None]:
    """最长前缀匹配，返回 (owner, 命中的路径规则)。目录 owner 自动被其子文件继承。"""
    path = normalize_owner_path(file_path)
    best: tuple[str | None, str | None] = (None, None)
    best_len = -1
    for pattern, record in ownership_table(doc, group_id).items():
        base = normalize_owner_path(pattern)
        if not base:
            continue
        if path == base or path.startswith(base + "/"):
            if len(base) > best_len:
                best_len = len(base)
                best = (str((record or {}).get("owner") or "") or None, pattern)
    return best


def set_file_owner(path: str | Path, group_id: str, file_path: str,
                   owner: str, by: str = "user", source: str = "grant") -> dict[str, Any]:
    key = normalize_owner_path(file_path)
    if not key:
        raise StoreError("归属路径不能为空", 400, "FILE_OWNER_PATH_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        table = doc.setdefault("fileOwnership", {}).setdefault(group_id, {})
        record = {
            "owner": str(owner),
            "createdBy": str(by),
            "at": now_iso(),
            "source": str(source),
        }
        table[key] = record
        return record

    result = mutate(path, fn)
    append_audit(path, {
        "event": "file_owner.set", "group": group_id, "path": key,
        "owner": owner, "by": by, "source": source,
    })
    return result


def register_file_owners(path: str | Path, group_id: str, role: str,
                         files: list[str]) -> list[str]:
    """创建者登记：只登记当前还没有 owner 的路径。"""
    created: list[str] = []

    def fn(doc: dict[str, Any]) -> list[str]:
        table = doc.setdefault("fileOwnership", {}).setdefault(group_id, {})
        for raw in files:
            key = normalize_owner_path(raw)
            if not key:
                continue
            current, _ = owner_for_path(doc, group_id, key)
            if current:
                continue
            table[key] = {
                "owner": str(role),
                "createdBy": str(role),
                "at": now_iso(),
                "source": "creator",
            }
            created.append(key)
        return created

    done = mutate(path, fn)
    if done:
        append_audit(path, {
            "event": "file_owner.create", "group": group_id,
            "role": role, "paths": done,
        })
    return done


def remove_file_owner(path: str | Path, group_id: str, file_path: str,
                      by: str = "user") -> dict[str, Any]:
    key = normalize_owner_path(file_path)
    removed: dict[str, Any] = {}

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        table = (doc.get("fileOwnership") or {}).get(group_id) or {}
        removed.update(table.pop(key, {}) or {})
        return removed

    result = mutate(path, fn)
    append_audit(path, {
        "event": "file_owner.remove", "group": group_id,
        "path": key, "by": by,
    })
    return result


# ── 查询 ────────────────────────────────────────────────────────────────────


def find_group(doc: dict[str, Any], group_id: str | None) -> dict[str, Any]:
    if not group_id:
        raise StoreError("缺少 groupId", 400, "GROUP_ID_REQUIRED")
    for group in doc["groups"]:
        if group.get("id") == group_id:
            return group
    raise StoreError(f"群聊不存在：{group_id}", 404, "GROUP_NOT_FOUND")


def merge_settings(doc: dict[str, Any]) -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    raw = doc.get("settings") or {}
    for key in ("limit", "keep", "quotaPerMinute", "quotaSafety", "maxHiredRoles",
                "maxRequestsPerTask"):
        if key in raw:
            try:
                settings[key] = int(raw[key])
            except (TypeError, ValueError):
                pass
    settings["maxHiredRoles"] = max(0, min(50, int(settings.get("maxHiredRoles", 12))))
    settings["maxRequestsPerTask"] = max(
        10, min(500, int(settings.get("maxRequestsPerTask", 40)))
    )
    for key in ("enforce", "autoDecompose", "schedulerPaused"):
        if key in raw:
            settings[key] = bool(raw[key])
    # 每个角色的模型覆盖：只接受合法角色（内置或招聘）+ 合法模型名
    cards = all_role_cards(doc)
    overrides = raw.get("roleModels")
    if isinstance(overrides, dict):
        clean = {}
        for role, model in overrides.items():
            if role in cards and role != "user" and isinstance(model, str) and MODEL_PATTERN.match(model):
                clean[role] = model
        settings["roleModels"] = clean
    else:
        settings["roleModels"] = {}
    efforts = raw.get("roleReasoning")
    if isinstance(efforts, dict):
        settings["roleReasoning"] = {
            role: effort for role, effort in efforts.items()
            if role in cards and role != "user" and effort in ("off", "low", "medium", "high")
        }
    else:
        settings["roleReasoning"] = {}
    settings["modelRouting"] = model_routing(doc)
    settings["delegation"] = delegation_settings(doc)
    return settings


def last_seq(group: dict[str, Any]) -> int:
    return max((m.get("seq", 0) for m in group["messages"]), default=0)


def member_view(member: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
    role = member.get("role")
    card = role_card(doc or {}, role)
    return {
        **card,
        "role": role,
        "model": role_model(doc or {}, role),
        "state": member.get("state", "idle"),
        "currentTask": member.get("currentTask"),
        "step": member.get("step"),
        "maxSteps": member.get("maxSteps"),
        "lastActiveAt": member.get("lastActiveAt"),
        "note": member.get("note"),
        "sessionId": member.get("sessionId"),
        "driver": member.get("driver"),
    }


def group_view(group: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
    last = group["messages"][-1] if group["messages"] else None
    return {
        "id": group["id"],
        "title": group["title"],
        "kind": group.get("kind", "project"),
        "stage": group.get("stage"),
        "workspace": group.get("workspace"),
        "status": group.get("status", "active"),
        "createdAt": group.get("createdAt"),
        "updatedAt": group.get("updatedAt"),
        "messageCount": len(group["messages"]),
        "taskCount": len(group.get("tasks", [])),
        "lastMessage": (
            {"from": last.get("from"), "text": (last.get("text") or "")[:80], "ts": last.get("ts")}
            if last
            else None
        ),
        "members": [member_view(m, doc) for m in group["members"]],
    }


# ── 调度队列（M3.1） ──────────────────────────────────────────────────────

QUEUE_KINDS = ("chain", "role")


def enqueue(
    path: str | Path,
    group_id: str,
    role: str,
    kind: str,
    payload: dict[str, Any],
    priority: int = 2,
    not_before: float | None = None,
    attempts: int = 0,
) -> dict[str, Any]:
    """把一次角色任务放进队列；由调度器按优先级出队。

    not_before：最早可执行时间（epoch 秒），用于 429 退避。
    """
    if kind not in QUEUE_KINDS:
        raise StoreError(f"未知队列类型：{kind}", 400, "KIND_INVALID")
    if not isinstance(payload, dict) or not (payload.get("text") or payload.get("instruction")):
        raise StoreError("队列项缺少 text/instruction", 400, "PAYLOAD_REQUIRED")
    if priority not in (0, 1, 2, 3):
        raise StoreError("priority 必须是 0–3", 400, "PRIORITY_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if role == "user" or not is_role(doc, role):
            raise StoreError(f"未知角色：{role}", 400, "ROLE_INVALID")
        find_group(doc, group_id)
        n = len(doc["queue"]) + 1
        existing = {item["id"] for item in doc["queue"]}
        while f"q-{n}" in existing:
            n += 1
        item = {
            "id": f"q-{n}",
            "groupId": group_id,
            "role": role,
            "kind": kind,
            "payload": payload,
            "priority": priority,
            "enqueuedAt": now_iso(),
            "attempts": int(attempts),
            "notBefore": float(not_before or 0.0),
        }
        doc["queue"].append(item)
        return item

    return mutate(path, fn)


def dequeue_next(path: str | Path) -> dict[str, Any] | None:
    """取出「已到可执行时间」中优先级最高、最早入队的一项；没有则返回 None。"""
    import time as _time

    def fn(doc: dict[str, Any]) -> dict[str, Any] | None:
        ready = [x for x in doc["queue"] if float(x.get("notBefore") or 0) <= _time.time()]
        if not ready:
            return None
        item = min(ready, key=lambda x: (x["priority"], x["id"]))
        doc["queue"] = [x for x in doc["queue"] if x["id"] != item["id"]]
        item["attempts"] = int(item.get("attempts", 0)) + 1
        return item

    return mutate(path, fn)


def set_paused(path: str | Path, paused: bool) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        doc["settings"]["schedulerPaused"] = bool(paused)
        return merge_settings(doc)

    return mutate(path, fn)


def bump_queue(path: str | Path, item_id: str) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        item = next((x for x in doc["queue"] if x["id"] == item_id), None)
        if item is None:
            raise StoreError(f"队列项不存在：{item_id}", 404, "QUEUE_ITEM_NOT_FOUND")
        item["priority"] = 0
        return item

    return mutate(path, fn)


def cancel_queue(path: str | Path, item_id: str) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        item = next((x for x in doc["queue"] if x["id"] == item_id), None)
        if item is None:
            raise StoreError(f"队列项不存在：{item_id}", 404, "QUEUE_ITEM_NOT_FOUND")
        doc["queue"] = [x for x in doc["queue"] if x["id"] != item_id]
        return {"id": item_id, "cancelled": True}

    return mutate(path, fn)


# ── 审计与回放（M3.4） ────────────────────────────────────────────────────


def audit_file(path: str | Path) -> Path:
    return Path(path).with_name("audit.jsonl")


def append_audit(path: str | Path, event: dict[str, Any]) -> None:
    """追加一行审计（JSONL）；失败不阻塞主流程。"""
    try:
        record = {"ts": now_iso(), **event}
        with _LOCK:
            with open(audit_file(path), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_audit(path: str | Path, limit: int = 100, role: str | None = None) -> list[dict]:
    target = audit_file(path)
    if not target.is_file():
        return []
    rows: list[dict] = []
    try:
        with open(target, encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if role and item.get("role") != role:
                    continue
                rows.append(item)
    except OSError:
        return []
    return rows[-max(1, int(limit)):]


def task_display_name(doc: dict[str, Any], key: str) -> str:
    task = next(
        (
            item for item in doc.get("tasks", [])
            if item.get("id") == key or item.get("assignMessageId") == key
        ),
        None,
    )
    if task is None:
        return "任务记录"
    return str(task.get("name") or task.get("title") or task.get("id") or "任务记录")


def localize_task_refs(doc: dict[str, Any], text: Any) -> str:
    names = {
        str(item.get("id")): str(item.get("name") or item.get("title") or item.get("id"))
        for item in doc.get("tasks", [])
    }
    pattern = re.compile(r"(?<![A-Za-z0-9])t-\d+(?![0-9])")
    value = str(text or "")
    for _ in range(3):
        new = pattern.sub(lambda match: names.get(match.group(0), match.group(0)), value)
        if new == value:
            break
        value = new
    return pattern.sub("相关任务", value)


def task_markdown(doc: dict[str, Any], group_id: str, task_id: str) -> str:
    group = find_group(doc, group_id)
    items = [m for m in group["messages"] if m.get("id") == task_id or m.get("task") == task_id]
    items.sort(key=lambda m: m.get("seq", 0))
    if not items:
        raise StoreError(f"任务不存在或没有记录：{task_id}", 404, "TASK_NOT_FOUND")
    head = next((m for m in items if m.get("id") == task_id), items[0])
    lines = [
        f"# 任务「{task_display_name(doc, task_id)}」回放",
        "",
        f"- 群聊：{group['title']}（{group['id']}）",
        f"- 工作区：`{group.get('workspace')}`",
        f"- 派给：{head.get('to') or '—'}",
        f"- 记录数：{len(items)}",
        "",
        f"**任务原文**：{localize_task_refs(doc, head.get('text', ''))}",
        "",
        "## 时间线",
        "",
    ]
    for m in items:
        tag = f" [{m.get('tag')}]" if m.get("tag") else ""
        via = f"（会话 {str(m.get('via'))[:10]}…）" if m.get("via") else ""
        lines.append(f"### [{m.get('seq')}] {m.get('from')} → {m.get('to') or '—'}{tag}{via}")
        lines.append("")
        lines.append(localize_task_refs(doc, m.get("text") or "").replace("\n", "\n\n"))
        lines.append("")
    return "\n".join(lines)


def state_view(doc: dict[str, Any]) -> dict[str, Any]:
    # groups 里也带上补齐后的成员卡（前端团队墙/抽屉直接用，避免两套数据）
    settings = merge_settings(doc)
    groups = []
    for group in doc["groups"]:
        enriched = dict(group)
        enriched["members"] = [member_view(m, doc) for m in group["members"]]
        groups.append(enriched)
    return {
        "version": doc.get("version", 2),
        "settings": settings,
        "activeGroupId": doc.get("activeGroupId"),
        "groups": groups,
        "groupCards": [group_view(g, doc) for g in doc["groups"]],
        "queue": doc.get("queue", []),
        "paused": bool((doc.get("settings") or {}).get("schedulerPaused", False)),
        "pool": pool_view(doc),
        "hires": list(doc.get("hires") or []),
        "recommend": doc.get("recommend"),
        "serverTime": now_iso(),
    }


# ── 写入 ────────────────────────────────────────────────────────────────────


def validate_workspace(workspace: str, root: str | None) -> str:
    if not workspace or not workspace.strip():
        raise StoreError("必须为群聊绑定一个工作区文件夹", 400, "WORKSPACE_REQUIRED")
    path = Path(workspace).expanduser()
    if not path.is_absolute():
        raise StoreError("工作区必须是绝对路径", 400, "WORKSPACE_NOT_ABSOLUTE")
    resolved = path.resolve()
    if root:
        root_path = Path(root).resolve()
        try:
            common = Path(os.path.commonpath([str(root_path), str(resolved)]))
        except ValueError:
            common = None
        if common != root_path:
            raise StoreError(
                f"工作区必须在 {root_path} 之内（当前设置）", 400, "WORKSPACE_OUT_OF_ROOT"
            )
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StoreError(f"无法创建或访问工作区：{exc}", 400, "WORKSPACE_UNWRITABLE")
    if not resolved.is_dir():
        raise StoreError("工作区不是文件夹", 400, "WORKSPACE_NOT_DIR")
    return str(resolved)


def _pick_members(doc: dict[str, Any], roles: list[str], kind: str = "project") -> tuple[str, ...]:
    """按 BOSS 勾选的角色组人：BOSS/CTO 必在，非法/停用的跳过，去重保序。"""
    cards = all_role_cards(doc)
    chosen: list[str] = []
    for role_id in ("user", "cto") + tuple(roles or ()):
        role_id = str(role_id)
        if role_id in chosen:
            continue
        card = cards.get(role_id)
        if not card or card.get("active", True) is False:
            continue
        chosen.append(role_id)
    if kind == "hr" and "hr" in cards and "hr" not in chosen:
        chosen.append("hr")
    return tuple(chosen)


def create_group(
    path: str | Path,
    title: str,
    workspace: str,
    kind: str = "project",
    root: str | None = None,
    roles: list[str] | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    title = (title or "").strip()
    if not title:
        raise StoreError("群聊名称不能为空", 400, "TITLE_REQUIRED")
    if len(title) > 40:
        raise StoreError("群聊名称过长（上限 40 字）", 400, "TITLE_TOO_LONG")
    if kind not in KINDS:
        raise StoreError(f"未知群聊类型：{kind}", 400, "KIND_INVALID")
    resolved = validate_workspace(workspace, root)

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if kind == "hr" and find_hr_group(doc) is not None:
            raise StoreError("人才中心已经存在，不用重复创建", 409, "CENTER_EXISTS")
        n = 1
        existing = {g["id"] for g in doc["groups"]}
        while f"g-{n}" in existing:
            n += 1
        if kind == "project":
            if roles is not None:
                members_roles = _pick_members(doc, roles, kind)
            else:
                members_roles = ROLES          # 项目群：内置 7 人，不含 HR
                # 公司级组织的组长要在每个项目群里（否则他的组员没有可汇报的上级）
                extra_leads = []
                for team in doc.get("teams") or []:
                    lead = team.get("leadId")
                    if team.get("scope") == "company" and lead and lead not in members_roles and lead not in extra_leads:
                        extra_leads.append(lead)
                members_roles = tuple(members_roles) + tuple(extra_leads)
                # 质量经理是公司级管理岗位：已入职时默认进项目群。
                qm = all_role_cards(doc).get("quality-manager")
                if qm and qm.get("active", True) is not False and "quality-manager" not in members_roles:
                    members_roles = tuple(members_roles) + ("quality-manager",)
        elif kind == "hr":
            members_roles = _pick_members(doc, roles, "hr") if roles is not None else HR_ROLES
        else:
            members_roles = _pick_members(doc, roles, kind) if roles is not None else ("user", "cto")
        left_roles = {
            role_id for role_id, appointment in (doc.get("appointments") or {}).items()
            if isinstance(appointment, dict) and appointment.get("status") in ("left", "removed")
        }
        if left_roles:
            members_roles = tuple(role for role in members_roles if role not in left_roles)
        group = {
            "id": f"g-{n}",
            "title": title,
            "kind": kind,
            "stage": stage or None,
            "lifecycle": "active",
            "recon": None,
            "workspace": resolved,
            "status": "active",
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
            "messages": [],
            "tasks": [],
            "prd": [],
            "members": [
                {
                    "role": role,
                    "state": "idle",
                    "currentTask": None,
                    "lastActiveAt": None,
                    "sessionId": None,
                    "driver": None,
                }
                for role in members_roles
            ],
        }
        doc["groups"].append(group)
        doc["activeGroupId"] = group["id"]
        return group

    return mutate(path, fn)


def _member_entry(role: str) -> dict[str, Any]:
    return {
        "role": role,
        "state": "idle",
        "currentTask": None,
        "lastActiveAt": None,
        "sessionId": None,
        "driver": None,
    }


def add_member(path: str | Path, group_id: str, role_id: str) -> dict[str, Any]:
    """手动拉人进群。"""
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        if group.get("status") == "closed":
            raise StoreError("这个群已归档，重开后才能拉人", 409, "GROUP_CLOSED")
        card = all_role_cards(doc).get(role_id)
        if not card or role_id == "user":
            raise StoreError("角色不存在", 404, "ROLE_NOT_FOUND")
        if card.get("active", True) is False:
            raise StoreError("该角色已停用，先恢复再拉进群", 400, "ROLE_RETIRED")
        appointment = (doc.get("appointments") or {}).get(role_id) or {}
        if isinstance(appointment, dict) and appointment.get("status") in ("left", "removed"):
            raise StoreError("该员工已离职，先由 BOSS 重新任命再拉进群", 400, "EMPLOYEE_LEFT")
        if any(m.get("role") == role_id for m in group["members"]):
            raise StoreError("他已经在群里了", 409, "ALREADY_MEMBER")
        group["members"].append(_member_entry(role_id))
        group["updatedAt"] = now_iso()
        return {"role": role_id}

    return mutate(path, fn)


def remove_member(path: str | Path, group_id: str, role_id: str) -> dict[str, Any]:
    """手动踢人出群：BOSS/CTO 不能踢；正在干活的等这一轮结束。"""
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        if role_id in ("user", "cto"):
            raise StoreError("BOSS 和 CTO 不能移出群聊", 400, "MEMBER_PROTECTED")
        member = next((m for m in group["members"] if m.get("role") == role_id), None)
        if member is None:
            raise StoreError("他不在这个群里", 404, "MEMBER_NOT_FOUND")
        if member.get("state") in ("working", "thinking", "queued"):
            raise StoreError("他正在干活，等这一轮结束再移出", 409, "MEMBER_BUSY")
        open_tasks = [
            task for task in doc.get("tasks") or []
            if task.get("groupId") == group_id
            and task.get("owner") == role_id
            and task.get("status") not in ("done", "cancelled")
        ]
        if open_tasks:
            ids = "、".join(str(task.get("id")) for task in open_tasks[:3])
            raise StoreError(f"他还有未完成的任务（{ids}），先转派或关闭再移出", 409, "MEMBER_HAS_TASKS")
        group["members"] = [m for m in group["members"] if m.get("role") != role_id]
        group["updatedAt"] = now_iso()
        return {"role": role_id}

    return mutate(path, fn)


def set_active(path: str | Path, group_id: str) -> str:
    def fn(doc: dict[str, Any]) -> str:
        find_group(doc, group_id)
        doc["activeGroupId"] = group_id
        return group_id

    return mutate(path, fn)


def set_group_status(path: str | Path, group_id: str, status: str) -> dict[str, Any]:
    if status not in STATUSES:
        raise StoreError(f"未知状态：{status}", 400, "STATUS_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        group["status"] = status
        group["updatedAt"] = now_iso()
        return {"id": group["id"], "status": status}

    return mutate(path, fn)


def set_group_worktree_mode(path: str | Path, group_id: str, enabled: bool | str) -> dict[str, Any]:
    """开关 worktree：True=旧的角色级，\"task\"=任务级；关掉只是不再用。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        mode: bool | str = "task" if enabled == "task" else bool(enabled)
        group["worktreeMode"] = mode
        group["updatedAt"] = now_iso()
        return {"id": group["id"], "worktreeMode": mode}

    return mutate(path, fn)


def delete_group(path: str | Path, group_id: str) -> dict[str, Any]:
    """删除群聊记录。只删看板里这条，不碰工作区文件夹与任何文件。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        title = group["title"]
        doc["groups"] = [g for g in doc["groups"] if g.get("id") != group_id]
        if doc.get("activeGroupId") == group_id:
            doc["activeGroupId"] = doc["groups"][0]["id"] if doc["groups"] else None
        return {
            "id": group_id,
            "title": title,
            "workspace": group.get("workspace"),
            "activeGroupId": doc["activeGroupId"],
            "remaining": len(doc["groups"]),
        }

    return mutate(path, fn)


def set_member_state(
    path: str | Path, group_id: str, role: str, state: str,
    current_task: str | None = None,
    step: int | None = None,
    max_steps: int | None = None,
) -> dict[str, Any]:
    if state not in MEMBER_STATES:
        raise StoreError(f"未知状态：{state}", 400, "STATE_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if not is_role(doc, role):
            raise StoreError(f"未知角色：{role}", 400, "ROLE_INVALID")
        group = find_group(doc, group_id)
        member = next((m for m in group["members"] if m["role"] == role), None)
        if member is None:
            raise StoreError("该角色不在这个群聊里", 404, "MEMBER_NOT_FOUND")
        member["state"] = state
        member["currentTask"] = current_task
        member["note"] = None  # 备注只属于上一次异常（如重启恢复），状态一变就作废
        if step is not None:
            member["step"] = int(step)
        if max_steps is not None:
            member["maxSteps"] = int(max_steps)
        if state in ("idle", "blocked"):
            member["step"] = None if state == "idle" else member.get("step")
        member["lastActiveAt"] = now_iso()
        return member_view(member, doc)

    return mutate(path, fn)


def set_member_chain(
    path: str | Path, group_id: str, role: str, chain: dict[str, Any] | None
) -> None:
    """记下角色当前在跑的链路上下文（text/source/taskId/step）。

    服务重启时进程没了、内存里的链路也丢了；靠这条记录把中断的活重新排进队列，
    BOSS 点「继续」就能续跑。chain 传 None 表示链路已结束，清掉。
    """

    def fn(doc: dict[str, Any]) -> None:
        group = find_group(doc, group_id)
        member = next((m for m in group["members"] if m["role"] == role), None)
        if member is None:
            raise StoreError("该角色不在这个群聊里", 404, "MEMBER_NOT_FOUND")
        if chain is None:
            member.pop("chain", None)
        else:
            member["chain"] = dict(chain)
        return None

    return mutate(path, fn)


def bind_role_session(
    path: str | Path,
    group_id: str,
    role: str,
    session_id: str | None,
    driver: str | None = None,
    workdir: str | None = None,
) -> dict[str, Any]:
    """把角色绑定到它自己的 DSH 会话；解绑传 None。

    DSH 会话绑定创建时的目录：同一个角色在 worktree 里跑，就不能沿用主工作区建的会话
    （dsh 会报 ``session ... was recorded in ..., not ...``）。所以按工作目录各记一份：
    ``member["sessions"][工作目录] = 会话 id``，``sessionDir`` 记当前 sessionId 属于哪个目录。
    """
    if role == "user":
        raise StoreError("BOSS 没有独立会话", 400, "ROLE_INVALID")
    if session_id and driver not in DRIVERS:
        raise StoreError(f"driver 必须是 {DRIVERS} 之一", 400, "DRIVER_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = find_group(doc, group_id)
        member = next((m for m in group["members"] if m["role"] == role), None)
        if member is None:
            raise StoreError("该角色不在这个群聊里", 404, "MEMBER_NOT_FOUND")
        member["sessionId"] = session_id or None
        member["driver"] = (driver or "headless") if session_id else None
        member["sessionDir"] = str(workdir) if (session_id and workdir) else None
        if session_id and workdir:
            sessions = dict(member.get("sessions") or {})
            sessions[str(workdir)] = session_id
            member["sessions"] = sessions
        elif not workdir:
            # 手工绑定（UI/接口）不知道是哪个目录的会话：按主工作区处理，清掉按目录的记录
            member.pop("sessions", None)
        member["lastActiveAt"] = now_iso()
        return member_view(member, doc)

    return mutate(path, fn)


def append_message(
    path: str | Path,
    group_id: str,
    sender: str,
    target: str | None,
    text: str,
    tag: str | None = None,
    via: str | None = None,
    task: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    system: bool = False,
    origin: str | None = None,
) -> dict[str, Any]:
    text = (text or "").strip()
    if not text and not attachments:
        raise StoreError("消息内容不能为空", 400, "TEXT_REQUIRED")
    if len(text) > MAX_TEXT:
        raise StoreError(f"消息过长（上限 {MAX_TEXT} 字）", 400, "TEXT_TOO_LONG")
    if tag is not None and tag not in TAGS:
        raise StoreError(f"未知标记：{tag}", 400, "TAG_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if not is_role(doc, sender):
            raise StoreError(f"未知角色：{sender}", 400, "ROLE_INVALID")
        if target is not None and not is_role(doc, target):
            raise StoreError(f"未知接收者：{target}", 400, "TARGET_INVALID")
        group = find_group(doc, group_id)
        if group.get("status") == "closed":
            raise StoreError("这个群聊已归档，重开后才能发言", 409, "GROUP_CLOSED")
        member = next((m for m in group["members"] if m["role"] == sender), None)
        if member is None and sender not in ("user", "cto"):
            raise StoreError("该角色不在这个群聊里", 404, "MEMBER_NOT_FOUND")
        if sender not in ("user", "cto") and not system:
            # 独立性硬规则：角色只能用「自己绑定的会话」发言，协调人不得代写。
            # 过渡期豁免 CTO：M1 的 CTO 由 Lead 亲自担任，M2 接上 CTO 会话后取消豁免。
            if not member.get("sessionId"):
                raise StoreError(
                    f"{role_card(doc, sender).get('name', sender)} 还没有独立会话，不能发言",
                    409,
                    "NO_ROLE_SESSION",
                )
            if not via:
                raise StoreError("角色发言必须带 via（会话 id）", 400, "VIA_REQUIRED")
            if via != member["sessionId"]:
                raise StoreError("via 与该角色绑定的会话不一致", 403, "SESSION_MISMATCH")
            # M3.4 签名：角色发言必须挂在一个派给自己的 ASSIGN 任务上
            if not task:
                raise StoreError("角色发言必须带任务号（task）", 400, "TASK_REQUIRED")
            assign = next((m for m in group["messages"] if m.get("id") == task), None)
            if assign is None:
                raise StoreError(f"任务不存在：{task}", 404, "TASK_NOT_FOUND")
            if assign.get("tag") != "ASSIGN" or assign.get("to") != sender:
                raise StoreError(
                    f"{sender} 没有被派过任务 {task}", 403, "TASK_NOT_ASSIGNED"
                )
        seq = last_seq(group) + 1
        message = {
            "id": f"m-{seq}",
            "seq": seq,
            "from": sender,
            "to": target,
            "text": text,
            "tag": tag,
            "ts": now_iso(),
            "via": via if sender != "user" else None,
            "task": task,
        }
        if attachments:
            message["attachments"] = attachments
        if system:
            # 编排器代发（按汇报链派活/转达）：内容由编排器落库，不是角色会话原文。
            # 前端会显示「编排器代发」，不冒充角色说话。
            message["system"] = True
        if origin:
            message["origin"] = origin
        if sender == "user" and target is None:
            # BOSS 不 @ 时：项目群默认转给 CTO，人才中心默认转给 HR
            message["assignedTo"] = "hr" if group.get("kind") == "hr" else "cto"
        group["messages"].append(message)
        group["updatedAt"] = message["ts"]
        if member is not None:
            member["lastActiveAt"] = message["ts"]
        return message

    return mutate(path, fn)


# ── 每个角色的模型（M6） ──────────────────────────────────────────────────


def set_role_model(
    path: str | Path, role: str, model: str | None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """设置/清除某个角色的模型覆盖；model 为空表示恢复角色卡默认值。"""
    if role == "user":
        raise StoreError(f"未知角色：{role}", 400, "ROLE_INVALID")
    if model is not None and (not isinstance(model, str) or not MODEL_PATTERN.match(model)):
        raise StoreError(
            "模型名只能是 2–64 位的字母、数字、点、下划线、冒号、斜杠和连字符",
            400, "MODEL_INVALID",
        )
    if reasoning_effort is not None and reasoning_effort not in ("off", "low", "medium", "high"):
        raise StoreError("reasoningEffort 只能是 off/low/medium/high", 400, "EFFORT_INVALID")

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        if not is_role(doc, role):
            raise StoreError(f"未知角色：{role}", 400, "ROLE_INVALID")
        settings = doc.setdefault("settings", {})
        models = dict(settings.get("roleModels") or {})
        if model:
            models[role] = model
        else:
            models.pop(role, None)
        settings["roleModels"] = models
        if reasoning_effort is not None:
            efforts = dict(settings.get("roleReasoning") or {})
            efforts[role] = reasoning_effort
            settings["roleReasoning"] = efforts
        return {
            "role": role,
            "model": role_model(doc, role),
            "reasoningEffort": role_reasoning_effort(doc, role),
            "cardModel": str(role_card(doc, role).get("model") or DEFAULT_MODEL),
            "settings": merge_settings(doc),
        }

    return mutate(path, fn)


def update_settings(path: str | Path, limit: int | None, keep: int | None,
                    routing: dict[str, Any] | None = None,
                    delegation: dict[str, Any] | None = None,
                    max_requests_per_task: int | None = None) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        settings = merge_settings(doc)
        if limit is not None:
            if not isinstance(limit, int) or not 5 <= limit <= 500:
                raise StoreError("limit 必须是 5–500 的整数", 400, "LIMIT_INVALID")
            settings["limit"] = limit
        if keep is not None:
            if not isinstance(keep, int) or not 0 <= keep <= 499:
                raise StoreError("keep 必须是 0–499 的整数", 400, "KEEP_INVALID")
            settings["keep"] = keep
        if routing is not None:
            if not isinstance(routing, dict):
                raise StoreError("modelRouting 必须是对象", 400, "SETTINGS_INVALID")
            current = model_routing(doc)
            enabled = routing.get("enabled", current["enabled"])
            cheap = routing.get("cheapModel", current["cheapModel"])
            exempt = routing.get("exemptRoles", current["exemptRoles"])
            if not isinstance(enabled, bool):
                raise StoreError("modelRouting.enabled 必须是 true/false", 400, "SETTINGS_INVALID")
            if not isinstance(cheap, str) or not MODEL_PATTERN.match(cheap):
                raise StoreError("modelRouting.cheapModel 不是合法模型名", 400, "SETTINGS_INVALID")
            if not isinstance(exempt, list) or not all(isinstance(x, str) for x in exempt):
                raise StoreError("modelRouting.exemptRoles 必须是角色 id 数组", 400, "SETTINGS_INVALID")
            settings["modelRouting"] = {
                "enabled": enabled, "cheapModel": cheap, "exemptRoles": exempt,
            }
        if delegation is not None:
            if not isinstance(delegation, dict):
                raise StoreError("delegation 必须是对象", 400, "SETTINGS_INVALID")
            current = delegation_settings(doc)
            enabled = delegation.get("enabled", current["enabled"])
            max_per_task = delegation.get("maxPerTask", current["maxPerTask"])
            if not isinstance(enabled, bool):
                raise StoreError("delegation.enabled 必须是 true/false", 400, "SETTINGS_INVALID")
            try:
                max_per_task = int(max_per_task)
            except (TypeError, ValueError) as exc:
                raise StoreError("delegation.maxPerTask 必须是 1–10 的整数", 400, "SETTINGS_INVALID") from exc
            if not 1 <= max_per_task <= 10:
                raise StoreError("delegation.maxPerTask 必须是 1–10 的整数", 400, "SETTINGS_INVALID")
            settings["delegation"] = {"enabled": enabled, "maxPerTask": max_per_task}
        if max_requests_per_task is not None:
            if (not isinstance(max_requests_per_task, int)
                    or not 10 <= max_requests_per_task <= 500):
                raise StoreError("maxRequestsPerTask 必须是 10–500 的整数", 400, "SETTINGS_INVALID")
            settings["maxRequestsPerTask"] = max_requests_per_task
        if settings["keep"] >= settings["limit"]:
            raise StoreError("keep 必须小于 limit", 400, "KEEP_INVALID")
        doc["settings"] = settings
        return settings

    return mutate(path, fn)


# ── 人才池与招聘（M4） ────────────────────────────────────────────────────


def pool_view(doc: dict[str, Any]) -> dict[str, Any]:
    """合并内置 + 招聘角色，并补齐 usedIn / busy（都从 groups 现算）。"""
    used: dict[str, list[str]] = {}
    busy: set[str] = set()
    for group in doc.get("groups", []):
        for member in group.get("members", []):
            role_id = member.get("role")
            if not role_id:
                continue
            bucket = used.setdefault(role_id, [])
            if group["id"] not in bucket:
                bucket.append(group["id"])
            if member.get("state") in ("working", "thinking"):
                busy.add(role_id)
    rows = []
    for role_id, card in all_role_cards(doc).items():
        if role_id == "user":
            continue
        rows.append({
            **card,
            "roleId": role_id,
            "usedIn": used.get(role_id, []),
            "busy": role_id in busy,
        })
    rows.sort(key=lambda row: (0 if row.get("origin") == "builtin" else 1, row["roleId"]))
    return {
        "roles": rows,
        "counts": {
            "builtin": sum(1 for row in rows if row.get("origin") == "builtin"),
            "hired": sum(1 for row in rows if row.get("origin") == "hired"),
            "activeHired": active_hired_count(doc),
            "limit": max_hired_roles(doc),
        },
    }


def find_hr_group(doc: dict[str, Any]) -> dict[str, Any] | None:
    return next((group for group in doc.get("groups", []) if group.get("kind") == "hr"), None)


def ensure_hr_group(path: str | Path, workspace: str) -> dict[str, Any]:
    """人才中心全局唯一：有就返回，没有才建；建完恢复原来的当前群。"""
    doc = load(path)
    existing = find_hr_group(doc)
    if existing is not None:
        return existing
    previous = doc.get("activeGroupId")
    group = create_group(path, "人才中心", workspace, kind="hr", root=None)
    if previous:
        try:
            set_active(path, previous)
        except StoreError:
            pass
    return group


def _ensure_member(doc: dict[str, Any], group: dict[str, Any], role_id: str) -> bool:
    if any(member.get("role") == role_id for member in group["members"]):
        return False
    group["members"].append({
        "role": role_id,
        "state": "idle",
        "currentTask": None,
        "lastActiveAt": None,
        "sessionId": None,
        "driver": None,
    })
    return True


def _install_hired_role(doc: dict[str, Any], card: dict[str, Any], target_group_id: str) -> dict[str, Any]:
    role_id = card["id"]
    if role_id in all_role_cards(doc):
        raise StoreError(f"角色已存在：{role_id}", 409, "ROLE_EXISTS")
    if active_hired_count(doc) >= max_hired_roles(doc):
        raise StoreError(
            f"招聘角色已达上限 {max_hired_roles(doc)} 个；先停用一个再招",
            409,
            "HIRE_LIMIT",
        )
    group = find_group(doc, target_group_id)
    doc.setdefault("roles", {})[role_id] = {
        **card,
        "origin": "hired",
        "active": True,
        "searchable": True,
        "createdAt": card.get("createdAt") or now_iso(),
    }
    _ensure_member(doc, group, role_id)
    return role_card(doc, role_id)


def add_hired_role(path: str | Path, card: dict[str, Any], target_group_id: str) -> dict[str, Any]:
    """直接入册（主要给 seed / 测试用；正式流程走 decide_hire）。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        role = _install_hired_role(doc, card, target_group_id)
        return {"role": role, "groupId": target_group_id}

    return mutate(path, fn)


def record_hire(
    path: str | Path,
    group_id: str,
    brief: str,
    card: dict[str, Any],
) -> dict[str, Any]:
    """HR 出了一张合规角色卡：先挂起，等 BOSS 批准。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        used = {hire["id"] for hire in doc.get("hires", [])}
        n = 1
        while f"h-{n}" in used:
            n += 1
        hire = {
            "id": f"h-{n}",
            "groupId": group_id,
            "brief": (brief or "")[:1000],
            "card": card,
            "state": "pending",
            "createdAt": now_iso(),
            "decidedAt": None,
            "decidedBy": None,
            "targetGroupId": None,
            "note": "",
        }
        doc.setdefault("hires", []).append(hire)
        doc["recommend"] = None
        return hire

    return mutate(path, fn)


def decide_hire(
    path: str | Path,
    hire_id: str,
    approve: bool,
    target_group_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """批准/拒绝。同向重复调用是幂等的；反向调用 409。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        hire = next((item for item in doc.get("hires", []) if item.get("id") == hire_id), None)
        if hire is None:
            raise StoreError(f"招聘记录不存在：{hire_id}", 404, "HIRE_NOT_FOUND")
        wanted = "approved" if approve else "rejected"
        if hire.get("state") == wanted:
            return {"hire": hire, "idempotent": True,
                    "role": role_card(doc, (hire.get("card") or {}).get("id", "")) or None,
                    "groupId": hire.get("targetGroupId")}
        if hire.get("state") != "pending":
            raise StoreError(
                f"这条招聘已经是 {hire.get('state')}，不能再改成 {wanted}",
                409,
                "HIRE_NOT_PENDING",
            )
        hire["decidedAt"] = now_iso()
        hire["decidedBy"] = "user"
        hire["note"] = (note or "")[:500]
        if not approve:
            hire["state"] = "rejected"
            return {"hire": hire, "role": None, "groupId": None}
        target = target_group_id or hire.get("targetGroupId")
        if not target:
            raise StoreError("批准入职必须指定目标群", 400, "TARGET_GROUP_REQUIRED")
        hire["targetGroupId"] = target
        role = _install_hired_role(doc, hire["card"], target)
        hire["state"] = "approved"
        doc["recommend"] = None
        return {"hire": hire, "role": role, "groupId": target}

    return mutate(path, fn)


def accept_recommendation(
    path: str | Path,
    role_id: str,
    target_group_id: str,
) -> dict[str, Any]:
    """采纳推荐：不新增名册，只把已有角色拉进目标群。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        card = role_card(doc, role_id)
        if not card or role_id == "user":
            raise StoreError(f"角色不存在：{role_id}", 404, "ROLE_NOT_FOUND")
        if card.get("active", True) is False:
            raise StoreError(f"{role_id} 已停用", 400, "ROLE_RETIRED")
        group = find_group(doc, target_group_id)
        added = _ensure_member(doc, group, role_id)
        doc["recommend"] = None
        return {"role": card, "groupId": group["id"], "added": added}

    return mutate(path, fn)


def set_role_active(path: str | Path, role_id: str, active: bool) -> dict[str, Any]:
    """停用/恢复招聘角色；停用不删除，不占上限，历史消息保留。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        hired = doc.setdefault("roles", {})
        if role_id not in hired:
            raise StoreError("只能停用招聘角色（内置角色不能停用）", 404, "ROLE_NOT_FOUND")
        if not active:
            for group in doc.get("groups", []):
                for member in group.get("members", []):
                    if member.get("role") == role_id and member.get("state") in ("working", "thinking"):
                        raise StoreError(f"{role_id} 正在干活，等它停下再停用", 409, "ROLE_IN_USE")
        elif hired[role_id].get("active", True) is False and active_hired_count(doc) >= max_hired_roles(doc):
            raise StoreError(
                f"招聘角色已达上限 {max_hired_roles(doc)} 个，先停用一个再恢复",
                409,
                "HIRE_LIMIT",
            )
        hired[role_id]["active"] = bool(active)
        return role_card(doc, role_id)

    return mutate(path, fn)


def set_recommendation(
    path: str | Path,
    group_id: str,
    role_id: str,
    score: int,
    reasons: list[str] | None = None,
) -> dict[str, Any]:
    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        doc["recommend"] = {
            "groupId": group_id,
            "roleId": role_id,
            "score": int(score),
            "reasons": list(reasons or [])[:4],
            "at": now_iso(),
        }
        return doc["recommend"]

    return mutate(path, fn)


# ── CTO 跨项目记忆（M6） ──────────────────────────────────────────────────


def cto_memory(doc: dict[str, Any], limit: int = 12) -> list[dict[str, Any]]:
    return list((doc.get("ctoMemory") or [])[-max(1, int(limit)):])


def add_cto_memory(path: str | Path, entry: dict[str, Any]) -> dict[str, Any]:
    """把 CTO 的一次关键结论写入公司级记忆，供所有群共享。"""

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        row = {
            "ts": now_iso(),
            "group": str(entry.get("group") or ""),
            "groupTitle": str(entry.get("groupTitle") or ""),
            "task": str(entry.get("task") or ""),
            "text": str(entry.get("text") or "")[:800],
        }
        memory = doc.setdefault("ctoMemory", [])
        memory.append(row)
        doc["ctoMemory"] = memory[-200:]
        return row

    return mutate(path, fn)
