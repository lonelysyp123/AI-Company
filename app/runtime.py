"""虚拟公司 · 角色运行时（真实独立会话）。

每个角色 = 一个 DSH headless 会话：cwd 固定为该群绑定的工作区，
用 --session-id 续聊，输出以角色身份写回看板（带 via=会话 id）。

本模块只做一件事：把「一句指令」交给某个角色的会话，把它说的话落回群聊。
额度：只统计免费模型（默认 JAI-WORK）的请求，全公司共享 200 次/分钟；
付费模型（deepseek-* / MiniMax-*）不占这个额度，统一走 OpenCode Go（BOSS 新接入的 key）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import store
import org
import talent
import evidence
import runs
import tasks
import projects
import worktrees
import reconcile
import hierarchy
import status
import merge
import governance
import todos
import closure
import attachments

HERE = Path(__file__).resolve().parent
VC_ROOT = HERE.parent


def _env_path(name: str, default: Path) -> Path:
    """Read an optional path from the environment, falling back to default."""
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser().resolve() if raw else default


def _default_dsh_cmd() -> Path:
    """Locate the DSH CLI. Override with VC_DSH_CMD when auto-detection misses."""
    explicit = os.environ.get("VC_DSH_CMD", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    found = shutil.which("dsh") or shutil.which("dsh.cmd")
    if found:
        return Path(found)
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidate = (Path(local) / "Programs" / "DeepSeek Harness" / "resources"
                     / "runtime" / "cli" / "bin" / "dsh.cmd")
        if candidate.exists():
            return candidate
    return Path("dsh.cmd")


# 可以用环境变量覆盖，方便把数据 / DSH 安装放到别处：
#   VC_DSH_CMD          DSH CLI 路径
#   VC_DSH_HOME         角色会话使用的 DSH_HOME（默认本仓库的 .dsh-home）
#   VC_CREDENTIALS      API Key 凭据文件（默认 ~/.dsh/.credentials.yaml）
#   VC_WORKSPACE_ROOT   默认工作区根目录
DSH_CMD = _default_dsh_cmd()
DSH_HOME = _env_path("VC_DSH_HOME", VC_ROOT / ".dsh-home")
CREDENTIALS = _env_path("VC_CREDENTIALS", Path.home() / ".dsh" / ".credentials.yaml")
WORKSPACE_ROOT = _env_path(
    "VC_WORKSPACE_ROOT", Path.home() / "Documents" / "deepseek-harness" / "default-workspace"
)

QUOTA_PER_MINUTE = 200
MAX_CONCURRENT = 5
RUN_TIMEOUT = 3600      # 员工角色的单次运行上限（BOSS：大任务可以慢慢做）
STEP_TIMEOUT = 3600     # 员工分步链每步的上限（同理）
CTO_TIMEOUT = 600       # CTO/HR 的协议类调用：大上下文 + 结构化输出，3 分钟不够
MAX_STEPS = 14
CTO_MAX_STEPS = 3
MAX_REQUESTS_PER_TASK = 40
BACKOFF_BASE = 30
CONTEXT_MESSAGES = 12
CONTEXT_CHARS = 200
ANSWER_LIMIT = 900
STRUCTURED_LIMIT = 4000   # TASK / OWNERSHIP 是 JSON，不能被 900 字截断
AUTO_RESUME_MAX = 2       # 角色名下有未收尾任务时，自动续跑的最大次数
AUTO_RESUME_DELAY = 60    # 未写 ETA 时的默认续跑延迟（秒）
STALL_IDLE_SECONDS = 600  # 群完全空闲且队列为空超过这么久，巡检提醒负责人
STALL_NUDGE_COOLDOWN = 1800
_last_stall_scan = 0.0
ACCEPTANCE_TIMEOUT = 120   # 委派工单的验收命令上限
DELEGATE_MAX_FILES = 3     # 一份工单最多涉及几个文件
DELEGATE_FREE_TIMEOUT = 900

_TAGS = (
    "UNDERSTAND", "CLARIFY", "OBJECT", "RESULT", "ACTION", "AGREE", "ASK", "ESCALATE",
    "HIRE", "RECOMMEND", "ROLE_CARD", "ONBOARD", "TASK", "REVIEW", "ACCEPT",
    "PRD", "HANDOFF", "ACCEPTANCE", "CONFIRM", "ANSWER",
)

_lock = threading.Lock()
_running: set[str] = set()          # (group:role)
_workspace_epochs: dict[str, int] = {}  # 群内启动/结束计数，用于判断快照是否有并发干扰
_stamps: deque[float] = deque()     # 已消耗的请求时间戳（按 run 计 1 次）
_live: dict[str, subprocess.Popen] = {}
_watchdog_started = False
_stopping = False                   # 服务收到 Ctrl+C 后置位：不再起新活


class RuntimeErrorBusy(Exception):
    pass


# 每个 provider 用哪把 key：模型给哪个 provider，就注入对应的 key
PROVIDER_KEYS = {
    "jai": "JAI_API_KEY",
    "m4": "M4_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
}
M4_MODEL_PREFIXES = ("minimax",)
DEEPSEEK_MODEL_PREFIXES = ("deepseek",)

# 付费模型统一走 OpenCode Go（BOSS 新接入的 key）。ID 以 OpenCode Go 的规范 ID 为准
# （GET https://opencode.ai/inference/go/openai/v1/models）；不在这里的模型才按老规则分流。
OPENCODE_GO_MODELS = frozenset({
    "deepseek-v4.1-flash",
    "deepseek-v4-pro",
    "minimax-m4",
    "minimax-m3.1-flash",
    "minimax-m3",
})

# 老模型名 -> OpenCode Go 规范 ID：历史数据、角色卡、UI 手填的旧名字都能直接复用。
# deepseek-flash 就是 DeepSeek-V4.1-Flash（见 headless profile 注释），MiniMax-* 同理。
MODEL_ALIASES = {
    "deepseek-flash": "deepseek-v4.1-flash",
    "MiniMax-M4": "minimax-m4",
    "MiniMax-M3.1-Flash": "minimax-m3.1-flash",
    "MiniMax-M3": "minimax-m3",
}


def served_model(model: str | None) -> str:
    """配置里写的模型名 -> 真正发给 provider 的模型 ID（只做别名，不改大小写）。"""
    name = (model or "").strip()
    return MODEL_ALIASES.get(name) or MODEL_ALIASES.get(name.lower(), name)


def _credential(name: str) -> str:
    env = os.environ.get(name)
    if env:
        return env
    if CREDENTIALS.is_file():
        text = CREDENTIALS.read_text(encoding="utf-8", errors="ignore")
        match = re.search(rf"{name}:\s*(\S+)", text)
        if match:
            return match.group(1)
    raise RuntimeError(f"找不到 {name}（环境变量与 ~/.dsh/.credentials.yaml 都没有）")


def _api_key() -> str:
    return _credential("JAI_API_KEY")


def provider_for(model: str | None) -> str:
    """模型归属哪个 provider：OpenCode Go 规范 ID 走新 key，其余按老规则分流。"""
    name = served_model(model)
    key = name.lower()
    if key in OPENCODE_GO_MODELS:
        return "opencode-go"
    if key.startswith(M4_MODEL_PREFIXES):
        return "m4"
    if key.startswith(DEEPSEEK_MODEL_PREFIXES):
        return "deepseek-account"
    return "jai"


def effective_reasoning_effort(provider: str, effort: str | None) -> str:
    """OpenCode Go 的 deepseek 系模型不支持 off（会报 UNSUPPORTED_REASONING_EFFORT），
    统一按 high 发；其他 provider 保持原档位。"""
    name = (effort or "off").strip().lower()
    if provider == "opencode-go" and name in ("", "off", "none"):
        return "high"
    return name or "off"


# ── 模型分级路由：付费角色的「简单活」交给免费模型（JAI-WORK） ──────────────
# 判定刻意保守：命中复杂词就按复杂算；两边都不命中时也按复杂算（宁可多花钱，不砸质量）。
_FORCE_FREE_RE = re.compile(r"\[(免费|free|jai)\]", re.IGNORECASE)
_FORCE_PAID_RE = re.compile(r"\[(付费|paid|pro)\]", re.IGNORECASE)
_COMPLEX_RE = re.compile(
    r"设计|实现|新增|修复|重构|优化|排查|分析|根因|评审|方案|接口|契约|算法|"
    r"并发|迁移|性能|安全|取舍|决策|逻辑|架构|选型|联调|兼容|重构"
)
_SIMPLE_RE = re.compile(
    r"读一下|读一下|查看|看一下|看一眼|检查|确认|搜索|查找|定位|列出|列一下|清单|"
    r"统计|数一下|跑一下|跑一次|执行一下|运行一下|跑测试|跑一遍|格式化|lint|构建|编译|"
    r"整理|汇总|截图|取一下|拉一下|打印|显示|总结一下"
)


def route_tier(instruction: str) -> tuple[str, str]:
    """这次活该用谁：('free', 原因) 走免费模型，('paid', 原因) 走角色配置的模型。

    显式标记优先（CTO 可以在派活时写 [免费] / [付费]），其次是关键词判定。
    """
    text = instruction or ""
    if _FORCE_FREE_RE.search(text):
        return "free", "forced-free"
    if _FORCE_PAID_RE.search(text):
        return "paid", "forced-paid"
    if _COMPLEX_RE.search(text):
        return "paid", "complex"
    if _SIMPLE_RE.search(text):
        return "free", "simple"
    return "paid", "default"


def _escalation_blocked(exc: Exception) -> bool:
    """这些失败换付费模型也救不了（配置/环境/时间问题），别白白多烧一次付费调用。"""
    text = str(exc)
    return any(
        key in text
        for key in ("服务正在停止", "没有可用的工作区", "worktree 不可用", "超时")
    )


# ── 委派（包工头模式）：角色写工单 → 免费模型执行 → 编排器跑验收 → 结果回灌 ──
_DELEGATE_KEYS = ("goal", "context", "do", "constraints", "acceptance", "files")
_DELEGATE_REQUIRED = ("goal", "do", "acceptance")


def parse_delegate(text: str) -> dict[str, str] | None:
    """从角色输出里解析一份 DELEGATE 工单；没有就返回 None。"""
    lines = (text or "").splitlines()
    start = None
    first = ""
    for i, line in enumerate(lines):
        m = re.match(r"^\s*DELEGATE\s*[:：]\s*(.*)$", line, re.IGNORECASE)
        if m:
            start, first = i, m.group(1).strip()
            break
    if start is None:
        return None
    spec: dict[str, list[str]] = {}
    current: str | None = None
    if first:
        m = re.match(r"^([A-Za-z_]+)\s*[:：]\s*(.*)$", first)
        if m and m.group(1).lower() in _DELEGATE_KEYS:
            current = m.group(1).lower()
            spec.setdefault(current, []).append(m.group(2).strip())
    for raw in lines[start + 1:]:
        m = re.match(r"^\s*([A-Za-z_]+)\s*[:：]\s*(.*)$", raw)
        if m and m.group(1).lower() in _DELEGATE_KEYS:
            current = m.group(1).lower()
            spec.setdefault(current, []).append(m.group(2).strip())
        elif current and raw.strip():
            spec[current].append(raw.strip())
        elif not raw.strip():
            current = None
    out = {key: " ".join(" ".join(value).split()) for key, value in spec.items() if value}
    return out or None


def validate_delegate(spec: dict[str, str]) -> str | None:
    missing = [key for key in _DELEGATE_REQUIRED if not spec.get(key)]
    if missing:
        return "工单缺少字段：" + "、".join(missing)
    files = [f for f in re.split(r"[,，\s]+", spec.get("files") or "") if f]
    if len(files) > DELEGATE_MAX_FILES:
        return f"工单最多涉及 {DELEGATE_MAX_FILES} 个文件（现在 {len(files)} 个），请拆小"
    return None


def delegate_prompt(spec: dict[str, str]) -> str:
    lines = [
        "你是一名执行助手。只完成下面这份工单，不要扩大范围，不要提新需求。",
        "目标：" + spec.get("goal", ""),
    ]
    for key, label in (("context", "背景"), ("constraints", "约束"), ("files", "涉及文件")):
        if spec.get(key):
            lines.append(f"{label}：" + spec[key])
    lines.append("要做：" + spec.get("do", ""))
    lines += [
        "完成规则：最多 4 次工具调用；只改工单涉及的文件；不要输出 DELEGATE；",
        "完成后用一行 RESULT 或 ACTION 汇报：改了什么、跑了什么命令、结果如何。",
    ]
    return "\n".join(lines)


def run_acceptance(command: str, cwd: str) -> dict[str, Any]:
    """编排器亲自跑验收命令（零模型成本），返回 {ok, code, output}。"""
    env = os.environ.copy()
    # 本机 PATH 上的 python 是商店占位符；把看板服务自己的解释器目录放到最前
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            command, shell=True, cwd=cwd, capture_output=True, text=True,
            timeout=ACCEPTANCE_TIMEOUT, env=env,
        )
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {"ok": proc.returncode == 0, "code": proc.returncode, "output": output[-2000:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "output": f"验收命令超时（{ACCEPTANCE_TIMEOUT}s）"}
    except Exception as exc:  # noqa: BLE001 - 验收失败不能把整次运行带崩
        return {"ok": False, "code": None, "output": f"验收命令无法执行：{exc}"}


DELEGATE_RULES = """
【委派免费执行助手】如果任务里有适合交给免费执行助手（JAI-WORK）的机械步骤（读文件、跑命令、批量改格式、
整理清单等），你可以把这一步写成工单交给它执行，然后停下等结果。
注意：DELEGATE 是合法的第一行标签（和 ACTION / RESULT 同级）；委派**不是**派子代理，
它是编排器提供的执行通道，不违反“不要派子代理 / 不要跨角色干活”的硬规则。
格式（一行一个字段）：
DELEGATE:
goal: 这一步要达到什么结果
context: 它需要知道的全部背景（文件、行号、已有结论）
do: 1) 具体动作 2) 具体动作
constraints: 不许做什么
acceptance: 一条可执行的验收命令（编排器会真的跑它）
files: 最多 3 个文件
规则：一次只提交一份工单；工单必须自带全部上下文，不许写“按需实现”；验收命令必须可执行；
每份工单最多 3 个文件；同一任务最多委派 {limit} 次。委派后不要继续输出别的标签，等结果回来再决定。
""".strip()


def _run_delegate(group: dict[str, Any], role: str, spec: dict[str, str],
                  cheap_model: str) -> tuple[str, str | None, int]:
    """用免费模型执行工单。失败不抛异常，返回错误交给角色决定下一步。"""
    if _quota_left() <= 0:
        # 免费模型的分钟额度用完了：不让它起新请求，让角色自己干（付费不占额度）
        return "", "免费模型本分钟额度已用完，这一步请你自己完成", 0
    try:
        result = _run_process(
            group, f"{role}-delegate", delegate_prompt(spec), None,
            DELEGATE_FREE_TIMEOUT, cheap_model, "off",
        )
        return result.get("text") or "", None, int(result.get("requests", 1))
    except Exception as exc:  # noqa: BLE001 - 免费失败要回灌给角色，不打断整次运行
        return "", str(exc)[:300], 0


def _delegate_followup(spec: dict[str, str], free_text: str, free_error: str | None,
                       acceptance: dict[str, Any], allowance: dict[str, Any],
                       saved: int = 0) -> str:
    lines = ["免费执行助手（JAI-WORK）的执行结果："]
    if free_error:
        lines.append("执行失败：" + free_error)
    else:
        lines.append((free_text or "（没有输出）")[:1500])
    lines += [
        "",
        "验收命令：" + (spec.get("acceptance") or ""),
        "验收结果：" + ("PASS" if acceptance.get("ok") else f"FAIL（exit {acceptance.get('code')}）"),
        "验收输出（截断）：",
        (acceptance.get("output") or "")[:1200],
        "",
        f"本任务已用委派 {allowance.get('used')}/{allowance.get('limit')} 次。",
    ]
    if saved > 0 and free_error is None:
        lines.append(
            f"👍 这一步由免费模型完成，省下 {saved} 次你的付费请求——"
            "机械步骤继续这样委派，判断和结论留给自己。"
        )
    lines += [
        "请核对上面的证据：通过就用 RESULT 汇报（做了什么、证据、还差什么）；",
        "不通过或不符合目标就自己修，或再提一次 DELEGATE（如果还有次数）。不要空谈。",
    ]
    return "\n".join(lines)


def _budget_nudge(doc: dict[str, Any], role: str, used: int, budget: int) -> str:
    """每步提醒：已经花掉多少请求；机械步骤请委派给免费助手（付费角色才有）。"""
    routing = store.model_routing(doc)
    cfg = store.delegation_settings(doc)
    model = store.role_model(doc, role)
    if not cfg["enabled"] or not model or model == routing["cheapModel"]:
        return ""
    left = max(0, budget - used)
    return (
        f"\n本任务已用 {used} 次请求（上限 {budget}，还剩 {left}）。"
        "如果这一步只是读文件 / 跑命令 / 改格式 / 整理清单，请用 DELEGATE 交给免费执行助手（JAI-WORK），"
        "判断和结论留给自己；委派不是派子代理。"
    )


_quota_limit = QUOTA_PER_MINUTE


def set_quota_limit(value: int) -> None:
    """由服务端在启动/改设置时调用，覆盖默认 27/分钟。"""
    global _quota_limit
    _quota_limit = max(1, int(value))


def _prune(now: float) -> None:
    while _stamps and now - _stamps[0] > 60:
        _stamps.popleft()


def _consume_quota(limit: int | None = None) -> None:
    """先按「1 次请求」占位；真实请求数在 run 结束后由 _account_requests 补差。"""
    cap = limit or _quota_limit
    now = time.monotonic()
    with _lock:
        _prune(now)
        if len(_stamps) >= cap:
            raise RuntimeErrorBusy(
                f"本分钟额度已用完（{len(_stamps)}/{cap}），等下一分钟再派活"
            )
        _stamps.append(now)


def _account_requests(count: int) -> None:
    """把一次 run 的真实请求数补进额度窗口（已占 1，只补差额）。"""
    now = time.monotonic()
    with _lock:
        for _ in range(max(0, int(count))):
            _stamps.append(now)


def _quota_left(limit: int | None = None) -> int:
    now = time.monotonic()
    with _lock:
        _prune(now)
        return (limit or _quota_limit) - len(_stamps)


def quota_state() -> dict[str, Any]:
    now = time.monotonic()
    with _lock:
        _prune(now)
        used = len(_stamps)
        reset_in = 0
        if _stamps:
            reset_in = max(0, int(60 - (now - _stamps[0])))
        return {
            "used": used,
            "limit": _quota_limit,
            "left": max(0, _quota_limit - used),
            "resetIn": reset_in,
            "running": sorted(_running),
        }


def _is_free_model(doc: dict[str, Any], model: str | None) -> bool:
    """只有免费模型（默认 JAI-WORK）的请求计入每分钟额度；付费模型不占额度。"""
    cheap = str((store.model_routing(doc) or {}).get("cheapModel") or "")
    return bool(model) and bool(cheap) and str(model) == cheap


def _queue_head(doc: dict[str, Any]) -> dict[str, Any] | None:
    """和 store.dequeue_next 同样的排序，只看不取。"""
    ready = [
        item for item in doc.get("queue") or []
        if float(item.get("notBefore") or 0) <= time.time()
    ]
    if not ready:
        return None
    return min(ready, key=lambda item: (item.get("priority", 0), item.get("id", "")))


def _project_hint(group: dict[str, Any]) -> str:
    """告诉角色：项目地图在哪里，别每次都从零扫。"""
    ws = group.get("workspace")
    if not ws:
        return ""
    base = Path(ws)
    doc = base / "docs" / "company" / "项目说明.md"
    if doc.is_file():
        return (
            f"项目说明：docs/company/项目说明.md 已存在（{doc.stat().st_size} 字节）。"
            "先读它；要细节用 codemap_search 按关键词检索，不要 glob **/*。"
        )
    if (base / ".dsh" / "codemap").is_dir():
        return (
            "项目已有代码地图（.dsh/codemap）：先用 codemap_search 检索；"
            "不要 glob **/*，也不要通读源码。"
        )
    return (
        "项目还没有代码地图：先看 docs/company/项目说明.md 是否存在；"
        "不存在就用小范围 glob/read，禁止 glob **/*，需要全貌时请 PM 生成。"
    )


def _role_context(group: dict[str, Any], role: str, limit: int = CONTEXT_MESSAGES,
                  doc: dict[str, Any] | None = None) -> str:
    card = store.role_card(doc or {}, role)
    up = hierarchy.parent_of(doc or {}, group.get("id"), role) if role != "user" else None
    up_name = str(store.role_card(doc or {}, up).get("name") or up) if up else "直接上级"
    lines = [
        f"你是 {card.get('name', role)}（{card.get('title', '')}）。",
        "职责：" + "；".join(card.get("duties", [])),
        "能做：" + "；".join(card.get("can", [])),
        "不能做：" + "；".join(card.get("cannot", [])),
        f"你的口头禅：{card.get('quote', '')}",
        "",
        "你在「虚拟公司」的群聊里，只能通过群聊发言，不能私聊别人。",
        (
            "硬规则（A 方案）：禁止调用 subagent / workflow / agent-team；"
            "禁止自己通读或分析代码库；你的分工只能用 ASSIGN @角色 派给员工，"
            "由员工在自己的会话里分步执行。"
            "\n招聘规则：在人才中心先把 BOSS 的话理解成专业判断，补全行业/岗位/"
            "技能/职责/交付物/验收，再发 HIRE 或派 HR；禁止原样转述。"
            "不是招人就正常对话回答 BOSS，不要转 HR、不要套模板。"
            if role == "cto"
            else (
                "硬规则：不要派子代理，也不要跨角色干活；"
                f"你只 @你的直接上级（{up_name}），禁止越级。"
                "（若文末给了委派规则：把机械步骤写成 DELEGATE 工单交给免费执行助手，不算派子代理。）"
                + ("你归质量经理管理；验收标准/验收结论可直接 @PM；缺陷复现可直接 @开发；"
                   "测试计划与用例归质量经理，fix 分支合并由研发经理执行。"
                   if role == "qa" else "")
            )
        ),
        (
            "RULE-001（角色特性持续迭代，BOSS 已拍板）：每次交付前复盘 BOSS 的反馈"
            "（认可/否决/改写/语气），RESULT 末行必须附「偏好更新：…（无则写无）」；"
            "可复用的偏好写进 docs/company/偏好记录.md 里你自己的条目，CTO 不代写；"
            "只记 BOSS 明确表达或从改写中直接观察到的偏好，不臆测，不把一次性要求记成长期偏好。"
        ),
        (
            "文档命名规则：项目文档文件名一律用中文，例如 产品需求文档.md、技术方案.md、"
            "任务拆解.md、验收清单.md、项目状态.md、评审记录.md、测试基线_v1.0_日期.md、"
            "测试用例_v1.0_日期.md、测试证据_<任务中文名>_日期.md；"
            "禁止 TEST_BASELINE、TEST_CASES、TEST_EVIDENCE、QUALITY_*、EVIDENCE-*、"
            "PRD.md、TECH_DESIGN.md、TASKS.md、STATUS.md 等英文文件名。"
        ),
        (
            "群附件规则（所有人，含 CTO）：要把工作区里的图片或文档作为群附件发到群里，"
            "在带标签的消息正文里另起一行写 `ATTACH: <工作区相对路径>`，每行一个、"
            "每条消息最多 5 个。文件必须已真实存在于当前群工作区；支持 png/jpg/jpeg/webp/gif、"
            "pdf、docx、xlsx、pptx、md、txt、csv，单文件不超过 20MB。"
            "系统会把它转成群附件并显示给所有人；不要把本机路径写成普通文字冒充附件，"
            "也不要用 ATTACH 指代不存在的文件或工作区外的文件。"
        ),
        (
            "合入回执核验（组长/研发经理）：完成合入并回报 PM 时，在消息末尾另起一行附"
            " `MERGE_RECEIPT: {\"task\":\"t-N\",\"main\":\"<main 的 40 位提交>\","
            "\"parent\":\"<父提交>\",\"base\":\"<合入前的 main>\","
            "\"files\":[{\"path\":\"<仓库相对路径>\",\"blob\":\"<main 上的 blob sha>\"}]}`。"
            "系统会自动用 git 核验 main、父提交、base..main 变更文件集合与每个 blob；"
            "核验通过后自动记入收口记录并通知 PM，不需要 PM 再重复手算 hash/blob。"
            "回执必须来自真实 git 结果，不得伪造；没有合并动作的任务不要编造回执。"
        ),
        (
            "卡住规则（所有人）：只要下一步依赖别人（等人 / 等决定 / 等合并 / 等权限），"
            "且你已经试过一次，就必须输出一行 BLOCKED: 卡点；需要谁做什么；已尝试什么；建议下一步。"
            "禁止用 ACTION/CLARIFY 空转；连续两步没进展按阻塞处理，会自动升级给上级/CTO。"
            "判 BLOCKED 前先确认目标不在 working/queued；刚派出的任务至少等一轮再判。"
        ),
        (
            "挂起权限规则（所有人）：只有 BOSS 可以直接挂起任务（suspended）；"
            "暂停（paused）只由系统运行保护自动触发或 BOSS 操作。"
            "任何角色不得把任务改为挂起/暂停，必须按计划完成当前任务；"
            "确实无法推进时用 BLOCKED 说明卡点和所需支持；"
            "如确需挂起，在 BLOCKED 里写明“申请挂起”和理由，系统会生成 BOSS 待办，由 BOSS 决定。"
        ),
        (
            "派活来源规则（所有人）：只接受直属上级的 ASSIGN/TASK；"
            "上级的上级、平级、下级给你的工作安排一律不接，回 CLARIFY 或 BLOCKED 说明来源不对。"
        ),
        (
            "ACTION 规则（所有人）：ACTION 只描述自己刚做完的进度；"
            "只要下一步要别人做/确认，必须用 CONFIRM / HANDOFF / ASSIGN / CLARIFY / BLOCKED，"
            "禁止用 ACTION 代替——ACTION 不会叫醒任何人。"
        ),
        (
            "ETA 规则（所有人）：接到 ASSIGN/TASK 后，第一次回复必须带一行 ETA: <分钟数>（例如 ETA: 20m）；"
            "PM 以这个时间点判断是否阻塞，ETA 未到之前不得判 BLOCKED。"
        ),
        _project_hint(group),
    ]
    try:
        roster = org.public_roster(doc or {}, group)
    except Exception:
        roster = []
    if roster:
        state_labels = {
            "idle": "空闲", "working": "工作中", "thinking": "思考中", "in_meeting": "会议中",
            "waiting": "等待", "queued": "排队中", "blocked": "阻塞",
        }
        lines.append("本群公开名册（群内所有成员都能看到，判断成员/岗位以此为准）：")
        for row in roster:
            skills = "、".join((row.get("skills") or [])[:3]) or row.get("specialty") or "—"
            department = row.get("departmentName") or "公司直属"
            lines.append(
                f"- @{row['roleId']} {row.get('name') or row['roleId']}｜岗位：{row.get('positionName') or '—'}"
                f"（{department}）｜角色卡：{row.get('title') or '—'}｜擅长：{skills}"
                f"｜状态：{state_labels.get(row.get('state'), row.get('state') or '空闲')}"
            )
        lines.append(
            "名册规则：不得在未核对名册的情况下断言“团队为空/缺 PM/缺研发经理”；"
            "岗位已有人在岗时，不得再发起同岗位 HIRE；缺人时以名册空缺为准。"
        )
    if role == "cto":
        memory = store.cto_memory(doc or {}, 12)
        if memory:
            lines.append("公司记忆（跨项目，你之前的关键结论）：")
            for row in memory:
                lines.append(
                    f"- [{row.get('groupTitle') or row.get('group')}] {row.get('text')}"
                )
    lines.append(f"最近群聊（{group.get('title')}）：")
    for message in group["messages"][-limit:]:
        who = message.get("from")
        to = f" -> @{message['to']}" if message.get("to") else ""
        tag = f" [{message.get('tag')}]" if message.get("tag") else ""
        text = (message.get("text") or "").replace("\n", " ")[:CONTEXT_CHARS]
        lines.append(f"[{message.get('seq')}] {who}{to}{tag}: {text}")
        for item in message.get("attachments") or []:
            extra = f"；文本：{item.get('extractedPath')}" if item.get("extractedPath") else ""
            lines.append(
                f"  [附件] {item.get('name')}（{item.get('kind')}）：{item.get('localPath')}{extra}"
            )
    return "\n".join(lines)


def _hr_prompt(group: dict[str, Any], instruction: str, task_id: str | None,
               doc: dict[str, Any] | None = None) -> str:
    head = [
        _role_context(group, "hr", doc=doc),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "HR 的工作指令：",
        instruction,
        "",
        "输出规则（三选一，只输出一种，不要混写）：",
        "1) 有 ≥70 分候选 → 先写一行：RECOMMEND: roleId=…; score=…; reasons=…",
        "   下一行再用一句人话说明为什么合适（必须引用角色卡字段）。",
        "2) 没有合适候选 → 先写一行：ROLE_CARD: {JSON}",
        "   JSON 字段：name / title / industry / family / specialty / seniority / skills / duties / can / cannot / quote / tools。",
        "3) 信息不够 → 只写 CLARIFY: 不超过 2 个具体问题，不要出卡。",
        "",
        "硬规则：",
        "- 先看服务端给的检索结果；需求是「补一个空缺」且有 ≥70 分候选时必须推荐，不许直接造人。",
        "- 只有被 BOSS/CTO 明确拒绝推荐后，或需求明确要「再来一个 / 复制一个 / 第二个 / 新招一个」"
        "同专精的人时，才出 ROLE_CARD。",
        "- 推荐要看岗位：检索结果里的人是组长而需求要组员（或反过来），不算合适候选，按规则 2 出卡。",
        "- 系统支持同专精多角色：行业/职能/专精照实写，id 冲突时自动加序号（如 iot-backend-iot-2）。"
        "**禁止为了绕开 id 冲突自造专精**。",
        "- 一次只办一个人；禁止 ASSIGN / ACTION / RESULT；禁止发明枚举外的行业或专业。",
        "- 角色名 ≤12 字，不能带任务号（T-12）或「临时/本次/这个 bug」。",
        talent.ROLE_CARD_RULES,
    ]
    return "\n".join(line for line in head if line is not None)


def _lead_team(doc: dict[str, Any], group_id: str, role: str) -> dict[str, Any] | None:
    """role 是不是组长；`scope: company` 的团队对所有项目群生效。"""
    teams = list(doc.get("teams") or [])
    teams.sort(key=lambda team: 0 if team.get("scope") == "company" else 1)
    for team in teams:
        if not (team.get("scope") == "company"
                or team.get("groupId") in (group_id, None, "", "*")):
            continue
        if team.get("leadId") == role:
            return team
    return None


def _assigner(doc: dict[str, Any], group_id: str, role: str) -> str:
    """该由谁给 role 派活（编排器代发时的署名）。"""
    return hierarchy.assigner_of(doc, group_id, role)


def _dispatch_down(
    data_path: str | Path, group: dict[str, Any], sender: str,
    messages: list[dict[str, Any]], doc: dict[str, Any],
) -> list[str]:
    """把 sender 的 ASSIGN/HANDOFF 落到直接下级：组长先规划再拆，普通角色直接起链。

    只投给汇报链上的直接下级；越级的已经在 _normalize_chain 里改成先给上级。
    """
    dispatched: list[str] = []
    seen: set[str] = set()
    gate = governance.development_gate(doc, group["id"])
    for message in messages:
        if message.get("tag") not in ("ASSIGN", "HANDOFF", "CHANGE", "CONFIRM"):
            continue
        target = message.get("to")
        if not target or target in ("user", sender) or target in seen:
            continue
        # 只允许「直属上级给直属下级」派活；PM 与 QA 的既定验收直连保留例外
        # （QA 行政上归质量经理时，PM 仍需向 QA 派验收/返工工作）。
        parent = hierarchy.parent_of(doc, group["id"], target)
        managers = {"pm", "dev-manager", "quality-manager"}
        peer_with_qm = (
            "quality-manager" in (sender, target)
            and sender in managers and target in managers
        )
        if parent != sender and not (sender == "pm" and target == "qa") and not peer_with_qm:
            continue
        cards = store.all_role_cards(store.load(data_path))
        if target not in cards or cards[target].get("active", True) is False:
            continue
        if gate.get("enabled") and not gate.get("ready"):
            card = cards.get(target) or {}
            if target in ("backend", "frontend", "electrical") or card.get("family") in (
                "backend", "frontend", "electrical",
            ):
                try:
                    store.append_message(
                        data_path, group["id"], "cto", "user",
                        f"{sender} 不能直接给 @{target} 派开发任务：{gate.get('reason')}",
                        tag="CLARIFY", system=True,
                    )
                except store.StoreError:
                    pass
                continue
        text = message.get("text") or ""
        if message.get("tag") == "CHANGE":
            text = "需求/方案变更，请做影响分析（只改受影响用例，禁止全量重写）：\n" + text
        # 角色发言的签名要求「派给本人的 ASSIGN」。HANDOFF 不是 ASSIGN，
        # 先由编排器补一条正式 ASSIGN 再拿它的 id 起链，否则被派的人一开口就被判
        # TASK_NOT_ASSIGNED（m-241 就是这么把组长卡住的）。
        task_msg = message["id"]
        if message.get("tag") != "ASSIGN":
            try:
                task_msg = store.append_message(
                    data_path, group["id"], sender, target, text, tag="ASSIGN", system=True,
                )["id"]
            except store.StoreError:
                continue
        seen.add(target)
        doc_now = store.load(data_path)
        entity_id = None
        if _lead_team(doc_now, group["id"], target):
            entity_id = _plan_task(data_path, group, target, text, task_msg)
        elif target not in ("user", "cto"):
            # 返工/验收派工常常把任务号写在自由文本里（"接手 t-68 二次终验"、
            # "返工 t-45"）；把任务号带进队列，链收尾/自动续跑/提交才能落到正确任务上。
            entity_id = _referenced_task_id(doc_now, text, target)
        enqueue_chain(data_path, group["id"], target, text, task_msg, task_id=entity_id)
        dispatched.append(target)
    return dispatched


def _role_busy(group_id: str, role: str) -> bool:
    with _lock:
        return f"{group_id}:{role}" in _running


def _waiting_members(doc: dict[str, Any], group_id: str, role: str) -> list[str]:
    """还在跑、或 ETA 未到的其他成员；用于「先不判阻塞」。"""
    try:
        group = store.find_group(doc, group_id)
    except Exception:
        return []
    waiting: list[str] = []
    now = time.time()
    for member in group.get("members") or []:
        other = str(member.get("role") or "")
        if other in (role, "user") or not other:
            continue
        if member.get("state") in ("working", "thinking", "queued", "waiting"):
            if other not in waiting:
                waiting.append(other)
            continue
        at_text = str((member.get("eta") or {}).get("at") or "")
        if not at_text:
            continue
        try:
            at = datetime.fromisoformat(at_text).timestamp()
        except ValueError:
            continue
        if at > now and other not in waiting:
            waiting.append(other)
    return waiting


def _ack_queued(data_path: str | Path, group_id: str, role: str,
                source_msg: str | None) -> None:
    """角色正忙时，给发消息的人回一条“已收到、已排队”的 ACK。"""
    if not source_msg:
        return
    if not _role_busy(group_id, role):
        return
    try:
        doc = store.load(data_path)
        group = store.find_group(doc, group_id)
        source = next((m for m in group.get("messages") or [] if m.get("id") == source_msg), None)
        if not source:
            return
        sender = str(source.get("from") or "")
        if sender in ("", role, "cto"):
            return
        if any(m.get("tag") == "ACK" and m.get("task") == source_msg
               for m in group.get("messages") or []):
            return
        member = next((m for m in group.get("members") or [] if m.get("role") == role), None) or {}
        step = member.get("step")
        max_steps = member.get("maxSteps")
        progress = f"第 {step}/{max_steps} 步" if step and max_steps else "当前任务"
        eta = (member.get("eta") or {}).get("at") or ""
        tail = f"预计 {eta} 处理" if eta else "预计当前任务结束后处理"
        store.append_message(
            data_path, group_id, "cto", sender,
            f"已收到：{role} 正在执行（{progress}），你的消息已排队，{tail}。",
            tag="ACK", system=True,
        )
    except Exception:
        pass


def _max_seq(group: dict[str, Any]) -> int:
    messages = group.get("messages") or []
    try:
        return int(messages[-1].get("seq") or 0) if messages else 0
    except (TypeError, ValueError):
        return 0


def _collect_inbox(data_path: str | Path, group_id: str, role: str,
                   since_seq: int, seen: set[str], limit: int = 3) -> list[dict[str, Any]]:
    """链执行期间新进、且发给本角色的消息，用于下一步先回应。"""
    try:
        group = store.find_group(store.load(data_path), group_id)
    except Exception:
        return []
    found: list[dict[str, Any]] = []
    for message in group.get("messages") or []:
        if int(message.get("seq") or 0) <= since_seq:
            continue
        if message.get("to") != role or message.get("from") == role:
            continue
        if message.get("tag") not in ("ASSIGN", "HANDOFF", "CLARIFY", "ASK"):
            continue
        if message.get("id") in seen:
            continue
        found.append(message)
        if len(found) >= limit:
            break
    return found


def _notify(
    data_path: str | Path, group_id: str, role: str, text: str,
    tag: str = "ESCALATE", doc: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """运行告警/进度按汇报链发给 role 的直接上级，不在群里制造 CTO→组员 的越级声音。"""
    doc = doc or store.load(data_path)
    up = hierarchy.parent_of(doc, group_id, role) or "cto"
    if up == "user":
        up = "cto"
    if up == "cto":
        sender, target = "cto", "user"
    else:
        sender, target = _assigner(doc, group_id, up), up
    try:
        return store.append_message(
            data_path, group_id, sender, target,
            f"[{role}] {text}", tag=tag, system=True,
        )
    except Exception:
        return None


def _escalate(
    data_path: str | Path, group: dict[str, Any], role: str,
    text: str, doc: dict[str, Any] | None = None,
    to: str | None = None,
) -> str | None:
    """角色交付后把下一步交回直接上级；没有上级才找 CTO。"""
    doc = doc or store.load(data_path)
    up = to or hierarchy.parent_of(doc, group["id"], role)
    if not up or up == role:
        return None
    if up == "user":
        up = "cto"
    if up == "cto":
        try:
            start_role(data_path, group["id"], "cto", text)
        except RuntimeErrorBusy:
            try:
                enqueue_role(data_path, group["id"], "cto", text, priority=2)
            except Exception:
                return None
        return "cto"
    try:
        assign = store.append_message(
            data_path, group["id"], _assigner(doc, group["id"], up), up,
            text, tag="ASSIGN", system=True,
        )
        enqueue_role(data_path, group["id"], up, text, assign["id"], priority=1)
    except Exception:
        return None
    return up


def _analysis_escalated_to(data_path: str | Path, task_id: str) -> str | None:
    """该 analysis 任务此前已经转交给过的上级（没转过返回 None）。"""
    try:
        task = tasks.find_task(store.load(data_path), task_id)
    except store.StoreError:
        return None
    if task.get("kind") != "analysis":
        return None
    return str((task.get("meta") or {}).get("escalatedTo") or "") or None


def _mark_analysis_escalated(
    data_path: str | Path, task_id: str, target: str, message_id: str,
) -> None:
    """记下这份 analysis 交付已转交给上级，避免同一交付的后续消息重复入队。"""
    def fn(doc: dict[str, Any]) -> None:
        try:
            task = tasks.find_task(doc, task_id)
        except store.StoreError:
            return None
        if task.get("kind") != "analysis":
            return None
        meta = task.setdefault("meta", {})
        meta["escalatedTo"] = target
        meta["escalatedAt"] = store.now_iso()
        meta["escalatedTs"] = time.time()
        meta["escalatedFromMessage"] = message_id
        meta.pop("escalationAcknowledgedTs", None)
        meta["escalationReminderCount"] = 0
        return None

    try:
        store.mutate(data_path, fn)
    except Exception:
        pass


def _is_new_project(group: dict[str, Any]) -> bool:
    """新建项目：生命周期还是 planned，或工作区里还没有任何文件/提交。"""
    if str(group.get("lifecycle") or "active") == "planned":
        return True
    workspace = str(group.get("workspace") or "")
    if not workspace or not Path(workspace).is_dir():
        return False
    root = Path(workspace)
    if not (root / ".git").exists():
        return not any(p.is_file() for p in root.iterdir())
    code, out, _ = worktrees._git(workspace, ["rev-list", "--count", "--all"])
    return code == 0 and out.strip() in ("", "0")


def _lead_prompt(group: dict[str, Any], role: str, instruction: str,
                 task_id: str | None, doc: dict[str, Any] | None) -> str:
    team = _lead_team(doc or {}, group["id"], role) or {}
    group_roles = {str(m.get("role")) for m in group.get("members") or []}
    member_names = [m for m in (team.get("members") or []) if m in group_roles]
    review = re.search(r"评审\s*(t-\d+)", instruction or "")
    new_project = _is_new_project(group)
    lines = [
        _role_context(group, role, doc=doc),
        "",
        f"你是组长（{team.get('name') or role}），成员：{'、'.join(member_names) or '未配置'}。",
        "文件归属是后台配置，不展示明细；规则：新文件由创建者拥有，目录 owner 自动被子文件继承，老文件归属不明先 CLARIFY、由 PM 协调后台配置（无需 BOSS 亲自审批）。",
        "你不写实现代码，也不改文件。",
        "汇报链：你只对 PM 汇报、只给本组成员派活；不要越级找 CTO，也不要给别组的组员派活。",
        "只给上面成员名单里的人派活；QA、前端、UI 设计直接归 PM，不在你的组里，禁止给它们派活或提要求。",
        "组员报 BLOCKED：不要原样重派；换人 / 缩范围 / 上报 PM 决策，三选一。",
        (
            "发言规则：第一行必须有标签，只用 TASK / REVIEW / HANDOFF: @组员 或 @PM / CLARIFY / OBJECT / BLOCKED / DELEGATE；"
            "禁止以 @ 开头的无标签自由文本（没有标签等于没发出去，会被兜底改判）。"
            "DELEGATE 是把机械步骤交给免费执行助手（见文末规则），不算派子代理，也不算给组员派活。"
        ),
        "返工/改法：HANDOFF: @组员 + 具体改法（不新建 TASK、不释放原认领）；做不到/不该你做 → BLOCKED。",
        (
            "新项目：文件由你规划——TASK 里写全新文件即可，创建者自动持有，不需要再发 OWNERSHIP JSON。"
            if new_project else
            "老项目：只派已有归属的文件；遇到归属不明的文件不要猜，输出 CLARIFY: 列出文件交 PM 协调归属（无需 BOSS 审批）。"
        ),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "编排器给你的指令：",
        instruction,
        "",
    ]
    if review:
        lines += [
            f"评审契约：只评 {review.group(1)} 的交付。",
            "第一行二选一：REVIEW: pass  或  REVIEW: changes",
            "changes 时下一行起写具体原因（越界/缺测试/风格/合并风险），最多 3 条。",
            "不要改代码、不要派活；有疑问用 REVIEW: changes + 原因。",
        ]
    else:
        lines += [
            "拆任务契约：每行一条 TASK: {JSON}，最多 5 条。",
            "TASK 行只写 JSON，行尾不要跟任何说明（说明另起一行），否则整条会被判非法 JSON 丢弃。",
            'JSON 字段：{"owner":"成员 id","title":"≤40字","files":["精确文件"],"acceptance":[{"text":"验收"}],"priority":2,"dependsOn":[],"mergePolicy":"auto 或 none"}',
            "若本任务接替/拆分旧任务，可在 JSON 加 supersedes:[\"旧任务 id\"]；新任务 files 必须覆盖旧任务尚未释放的全部认领文件，系统会自动把旧任务置为已替代并释放认领；返工可加 reworkOf。",
            "mergePolicy: auto=需要把代码提交合回基线的改动（默认）；none=证据/文档/验证/打包/本身就是合并产物，QA 通过后直接 done；不确定就用 none。",
            "先评估 PM 的技术方案能否完成：不能完成就只输出 OBJECT/CLARIFY 说明缺什么；能完成再拆。",
            "能完成时，先确认/创建 git 仓库与任务分支（git init、git checkout -b feature/…），再拆任务。",
            "规则：owner 必须是团队成员；files 必须精确；新文件自动归执行者，老文件必须已有 owner；",
            "组员之间不能同时改同一个文件（文件级认领）；不能给组长自己派实现任务。",
            "代码提交请留在当前任务使用的 worktree 分支，不要另建本地分支或切换分支，否则自动合并找不到提交。",
            "你还要负责后续评审 diff、主持合并；不要输出 ASSIGN / ACTION / RESULT，不要写实现代码。",
        ]
    return "\n".join(line for line in lines if line is not None)


def _dev_manager_prompt(group: dict[str, Any], role: str, instruction: str,
                        task_id: str | None, doc: dict[str, Any] | None) -> str:
    """研发经理：管理整个开发团队（前后端不再设独立组长），负责拆任务、评审与合并决策。"""
    team = _lead_team(doc or {}, group["id"], role) or {}
    group_roles = {str(m.get("role")) for m in group.get("members") or []}
    managed = set(team.get("members") or []) | {"backend", "frontend", "electrical"}
    member_names = [
        str(m.get("role")) for m in group.get("members") or []
        if str(m.get("role")) in managed
        and str(m.get("role")) not in ("user", "cto", "pm", "dev-manager", "qa", "hr")
    ]
    review = re.search(r"评审\s*(t-\d+)", instruction or "")
    new_project = _is_new_project(group)
    lines = [
        _role_context(group, role, doc=doc),
        "",
        f"你是研发经理（开发团队负责人，{team.get('name') or '研发组'}），管理整个开发团队，可派成员：{'、'.join(member_names) or '未配置'}。",
        "前后端与电气不再设独立组长；他们的任务拆解、派工、评审与合并决策全部由你负责。",
        "文件归属是后台配置，不展示明细；规则：新文件由创建者拥有，目录 owner 自动被子文件继承，老文件归属不明先 CLARIFY、由 PM 协调后台配置（无需 BOSS 亲自审批）。",
        "你不写实现代码，也不改文件。",
        "汇报链：你只对 PM 汇报、只给上面成员派活；不要越级找 CTO。",
        "只给上面成员名单里的人派活；QA 直接归 PM，不在你的团队里，禁止给 QA 派活或提要求。",
        "组员报 BLOCKED：不要原样重派；换人 / 缩范围 / 上报 PM 决策，三选一。",
        (
            "发言规则：第一行必须有标签，只用 TASK / REVIEW / HANDOFF: @组员 或 @PM / CLARIFY / OBJECT / BLOCKED / DELEGATE；"
            "禁止以 @ 开头的无标签自由文本（没有标签等于没发出去，会被兜底改判）。"
            "DELEGATE 是把机械步骤交给免费执行助手（见文末规则），不算派子代理，也不算给组员派活。"
        ),
        "返工/改法：HANDOFF: @组员 + 具体改法（不新建 TASK、不释放原认领）；做不到/不该你做 → BLOCKED。",
        "代码合并：合并不需要 BOSS 审批。QA 通过后系统会自动执行合并（mergePolicy=auto）；失败或冲突会自动退回任务并通知你，你用 HANDOFF 派 owner 处理。你的职责是评审 diff、判定是否让 QA 验收、以及处理冲突返工。",
        (
            "新项目：文件由你规划——TASK 里写全新文件即可，创建者自动持有，不需要再发 OWNERSHIP JSON。"
            if new_project else
            "老项目：只派已有归属的文件；遇到归属不明的文件不要猜，输出 CLARIFY: 列出文件交 PM 协调归属（无需 BOSS 审批）。"
        ),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "编排器给你的指令：",
        instruction,
        "",
    ]
    if review:
        lines += [
            f"评审契约：只评 {review.group(1)} 的交付。",
            "第一行二选一：REVIEW: pass  或  REVIEW: changes",
            "changes 时下一行起写具体原因（越界/缺测试/风格/合并风险），最多 3 条。",
            "不要改代码、不要派活；有疑问用 REVIEW: changes + 原因。",
        ]
    else:
        lines += [
            "拆任务契约：每行一条 TASK: {JSON}，最多 5 条。",
            "TASK 行只写 JSON，行尾不要跟任何说明（说明另起一行），否则整条会被判非法 JSON 丢弃。",
            'JSON 字段：{"owner":"成员 id","title":"≤40字","files":["精确文件"],"acceptance":[{"text":"验收"}],"priority":2,"dependsOn":[],"mergePolicy":"auto 或 none"}',
            "若本任务接替/拆分旧任务，可在 JSON 加 supersedes:[\"旧任务 id\"]；新任务 files 必须覆盖旧任务尚未释放的全部认领文件，系统会自动把旧任务置为已替代并释放认领；返工可加 reworkOf。",
            "mergePolicy: auto=需要把代码提交合回基线的改动（默认）；none=证据/文档/验证/打包/本身就是合并产物，QA 通过后直接 done；不确定就用 none。",
            "先评估 PM 的技术方案能否完成：不能完成就只输出 OBJECT/CLARIFY 说明缺什么；能完成再拆。",
            "能完成时，先确认/创建 git 仓库与任务分支（git init、git checkout -b feature/…），再拆任务。",
            "规则：owner 必须是上面的成员；files 必须精确；新文件自动归执行者，老文件必须已有 owner；",
            "组员之间不能同时改同一个文件（文件级认领）；不能给研发经理自己派实现任务。",
            "代码提交请留在当前任务使用的 worktree 分支，不要另建本地分支或切换分支，否则自动合并找不到提交。",
            "你负责后续评审 diff、合并决策与冲突处理；不要输出 ASSIGN / ACTION / RESULT，不要写实现代码。",
        "复验/评审结论必须用 REVIEW: pass 或 REVIEW: changes（即使是你主动复验），不要用 HANDOFF 代替；QA 的验收结论用 ACCEPT。",
        ]
    return "\n".join(line for line in lines if line is not None)


def _qa_prompt(group: dict[str, Any], role: str, instruction: str,
               task_id: str | None, doc: dict[str, Any] | None) -> str:
    group_roles = {str(m.get("role")) for m in group.get("members") or []}
    lines = [
        _role_context(group, role, doc=doc),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "QA 验收指令：",
        instruction,
        "",
        "验收契约：",
        "1) 先看任务证据与验收项；能复跑的命令要复跑，不要只看角色自述。",
        "2) 第一行二选一：ACCEPT: pass  或  ACCEPT: fail（机械步骤可以先 DELEGATE，见文末规则）",
        "3) 下一行写证据（命令/exit code/结果）与未验证项；fail 要写清缺什么。",
        "4) 只要还没完成验收，就不要用 RESULT 收尾；先报计划/ETA 用 ACTION。",
        "5) 不要改产品代码，不要替开发修 bug。",
    ]
    if "quality-manager" in group_roles:
        lines += [
            "6) 你归质量经理管理：测试策略、测试用例和测试报告由质量经理负责；"
            "你按质量经理分配的测试任务执行并回执证据。",
            "7) 发现缺陷可直接 @开发 沟通复现；fix 分支最终合并由研发经理执行，不由你合并。",
            "8) 任务验收结论仍用 ACCEPT；测试报告不再走评审，由质量经理按通过率 100% 收口。",
        ]
    return "\n".join(line for line in lines if line is not None)


def _quality_manager_prompt(group: dict[str, Any], role: str, instruction: str,
                            task_id: str | None, doc: dict[str, Any] | None) -> str:
    return "\n".join([
        _role_context(group, role, doc=doc),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "质量经理指令：",
        instruction,
        "",
        "质量经理职责与输出契约：",
        "1) 你负责测试策略/计划、测试用例编写与评审组织、给 QA 分配测试任务、汇总测试报告与质量门禁；不写产品代码。",
        "2) 测试用例评审评委：PM、研发经理、质量经理（你作为评委参与；如需评审，通知 @pm 和 @dev-manager）。",
        "3) 给 QA 分配测试任务用 ASSIGN/HANDOFF: @qa，写清用例范围、被测基线、取证要求；QA 负责执行。",
        "4) 测试报告不走评审：按测试通过率判定，只有通过率 100% 才可归档/完成；低于 100% 要列缺陷清单并 HANDOFF: @dev-manager 返工。",
        "5) 缺陷修复由开发在 fix 分支完成，最终合并必须由研发经理（@dev-manager）执行；QA 可直接联系开发复现，你也可以参与；你不执行合并。",
        "6) 需求/方案/测试用例变更需走评审与版本留档；已归档测试用例不能私自修改。",
        "7) 不得让未验证项或跳过项算通过；凡是缺陷未修复、未复测，就继续返工循环。",
        "8) 不要越权改产品代码、需求或验收基线。",
    ])


def _pm_prompt(group: dict[str, Any], role: str, instruction: str,
               task_id: str | None, doc: dict[str, Any] | None) -> str:
    group_roles = {str(m.get("role")) for m in group.get("members") or []}
    has_dev_manager = "dev-manager" in group_roles
    has_quality_manager = "quality-manager" in group_roles
    dev_hint = "@dev-manager（研发经理）" if has_dev_manager else "@组长"
    lines = [
        _role_context(group, role, doc=doc),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "CTO 给你的需求简报：",
        instruction,
        "",
        "PM 的输出契约：",
        "0) 你的职责边界：需求、PRD、技术方案与验收判断归你；实现拆解和派工归研发经理，代码评审与合并决策也归研发经理。你不直接给开发组员派任务；",
        "1) 把需求打磨成可落地产品需求文档，写入 docs/company/产品需求文档.md：目标 / 范围 / 明确不做 / 主流程 / 异常 / 验收方向；",
        "2) 给出基础技术方案：架构、接口、数据模型、依赖、风险；只给方向，不写实现代码；",
        "3) 第一行用 PRD: docs/company/产品需求文档.md（一句话摘要）开头；",
        f"4) 开发实现交接给研发经理（{dev_hint}）：PRD / 技术方案确认后用 HANDOFF/ASSIGN 交给他，由他拆 TASK 派给后端/前端/电气；不要直接给开发组员派 TASK；",
        (
            "5) 测试线由质量经理负责：需要测试计划/测试用例/测试报告时，输出 HANDOFF/ASSIGN: @quality-manager；"
            "QA 由质量经理分配测试任务；"
            if has_quality_manager else
            "5) QA 直接归你：需要 QA 起草验收标准 / 验收时，输出 HANDOFF/ASSIGN: @qa 或 TASK: {JSON}（owner/title/files/acceptance/priority）；"
        ),
        (
            "6) 测试用例由质量经理编写；你与研发经理、质量经理共同评审，并确认验收口径；"
            if has_quality_manager else
            "6) 验收标准由 QA 起草，你只做确认（第一行 CONFIRM: 同意/需改）；不要自己改 QA 的标准。"
        ),
        "7) 文件归属不明的文件不要猜：输出 CLARIFY 列出文件，请 BOSS 分配。",
        "8) 收到下属的 BLOCKED 不要原样重派：换人 / 缩小范围 / 转 CTO 决策，三选一；",
        f"9) 顺序：PRD / 技术方案 → {'质量经理的测试基线和用例' if has_quality_manager else 'QA 测试基线'} → 你 CONFIRM → 再 HANDOFF {dev_hint} 开工；基线没确认前不要让研发经理拆实现任务；",
        (
            "10) 需求/方案变更：写进 PRD 变更记录，并输出 CHANGE: @quality-manager + 变更点 / 影响章节；"
            "同时通知研发经理；由质量经理判断哪些用例要改，你只确认，不要要求全量重写；"
            if has_quality_manager else
            "10) 需求/方案变更：写进 PRD 变更记录，并输出 CHANGE: @qa + 变更点 / 影响章节；同时通知研发经理；由 QA 判断哪些用例要改，你只确认，不要要求全量重写；"
        ),
        f"11) 决定必须用标签：确认测试基线用 CONFIRM、要研发经理做事用 HANDOFF: {dev_hint}、要 QA 做事用 HANDOFF/ASSIGN: @qa；ACTION 只是进度，不会派工；",
        "12) 判 BLOCKED 前先看对方的 ETA：ETA 未到不得判阻塞；ETA 过了且无进展才判，并写清已等多久；",
        "13) 不写代码、不跑构建、不直接给开发组员派实现任务。",
    ]
    if re.search(r"评审\s*t-\d+", instruction or ""):
        lines += [
            "",
            "评审契约：只评这个任务的交付。",
            "第一行二选一：REVIEW: pass  或  REVIEW: changes",
            "changes 时下一行起写具体原因（越界/缺测试/合并风险），最多 3 条。",
            "不要改代码、不要派活。",
        ]
    if "评估验收结论" in (instruction or ""):
        lines += [
            "",
            "验收结果评估契约（三选一，只输出一种）：",
            "1) 合理且通过 → RESULT: 交付…（写明交付物与验收结论）；",
            "2) 不合理（证据不足 / 判定口径错 / 复跑不成立）→ HANDOFF: @qa + 哪里不合理、要补什么证据、复验什么；",
            f"3) 合理但未通过 → HANDOFF: {dev_hint} + 测试结果与问题清单，由研发经理理解后给组员改法；",
            "不要写代码、不要直接改任务状态、不要原样重派。",
        ]
    return "\n".join(line for line in lines if line is not None)


def _qa_criteria_prompt(group: dict[str, Any], role: str, instruction: str,
                        task_id: str | None, doc: dict[str, Any] | None) -> str:
    return "\n".join([
        _role_context(group, role, doc=doc),
        "",
        (f"你的任务号：{task_id}" if task_id else ""),
        "需求 / 验收要求：",
        instruction,
        "",
        "QA 起草验收标准的契约：",
        "1) 第一行：ACCEPTANCE: 这份验收标准的主题；",
        "2) 每条包含：前置条件 / 操作 / 期望结果 / 证据（命令或截图），并给用例编号（AC-xx）；",
        "3) 写完交 PM 确认（HANDOFF: @PM），PM 回 CONFIRM 后才生效；",
        "4) 项目开始：先出测试用例基线（tests/验收标准.md），PM CONFIRM 后冻结为 v1，实现才能开工；",
        "5) 收到 CHANGE：只做影响分析，列出受影响的用例编号与改法；未被影响的不改，禁止全量重写；",
        "6) 变更记录写 tests/变更记录.md：变更点 → 受影响用例 → 改动；基线版本 +1 后再交 PM 确认；",
        "7) 不改产品代码，不替开发修 bug。",
    ])


def _prompt_base(group: dict[str, Any], role: str, instruction: str, task_id: str | None,
                 doc: dict[str, Any] | None = None) -> str:
    if role == "hr":
        return _hr_prompt(group, instruction, task_id, doc)
    if role == "dev-manager":
        return _dev_manager_prompt(group, role, instruction, task_id, doc)
    if role == "quality-manager":
        return _quality_manager_prompt(group, role, instruction, task_id, doc)
    if doc and _lead_team(doc, group["id"], role):
        return _lead_prompt(group, role, instruction, task_id, doc)
    if role == "pm":
        return _pm_prompt(group, role, instruction, task_id, doc)
    if role == "qa":
        qa_text = instruction or ""
        if re.search(r"(?:验收|复验|终验)\s*[:：]?\s*t-\d+", qa_text):
            return _qa_prompt(group, role, instruction, task_id, doc)
        if "验收标准" in qa_text or "CHANGE" in qa_text or "变更" in qa_text:
            return _qa_criteria_prompt(group, role, instruction, task_id, doc)
        if (task_id or re.search(r"t-\d+", qa_text)
                or any(word in qa_text for word in ("验收", "复验", "终验", "自检", "ACCEPT"))):
            return _qa_prompt(group, role, instruction, task_id, doc)
    return (
        _role_context(group, role, doc=doc)
        + "\n\n"
        + (f"你的任务号：{task_id}\n" if task_id else "")
        + "CTO 给你的指令：\n"
        + instruction
        + "\n\n"
        + "发言规则（只输出一段，控制在 120 字以内）：\n"
        + "1) 第一行必须是以下标签之一，后面跟一句话结论：\n"
        + "   UNDERSTAND: 我理解了……  | CLARIFY: 我需要确认……  | OBJECT: 我不同意……\n"
        + "   ACTION: 我准备改/跑……  | RESULT: 做完了，证据是……\n"
        + "   DELEGATE: 把机械步骤交给免费执行助手（见文末规则，不算派子代理）\n"
        + "2) 信息不够就只用 CLARIFY，提出不超过 2 个具体问题，不要开工。\n"
        + "3) 不要客套、不要编造没做的结果。\n"
        + "4) 只有真正做完才用 RESULT（附证据）；计划、ETA、下一步安排用 ACTION，不要用 RESULT 收尾。"
    )


def _prompt(group: dict[str, Any], role: str, instruction: str, task_id: str | None,
            doc: dict[str, Any] | None = None) -> str:
    """在原有角色提示词后追加受控的经验/规则（只取相关技能，不灌入原始经验）。"""
    text = _prompt_base(group, role, instruction, task_id, doc)
    if doc:
        try:
            text += governance.learning_context(doc, role, instruction)
        except Exception:
            pass
    try:
        text += governance.policy_context()
    except Exception:
        pass
    return text


def _tool_created_paths(group: dict[str, Any], role: str,
                        raw_paths: list[str]) -> list[str]:
    """把 write 工具写到的绝对路径转成仓库相对路径，只保留创建前不存在的文件。"""
    workspace = str(group.get("workspace") or "")
    if not workspace:
        return []
    roots = [Path(workspace)]
    if group.get("worktreeMode") == True:  # noqa: E712 - 兼容旧的按角色 worktree；任务级模式 workspace 已是任务 worktree
        try:
            repo = worktrees.repo_of(workspace)
            roots.append(Path(worktrees.worktree_path(repo, role)))
        except Exception:
            pass
    created: list[str] = []
    for raw in raw_paths:
        try:
            target = Path(str(raw))
        except (TypeError, ValueError):
            continue
        for root in roots:
            candidate = target if target.is_absolute() else (root / target)
            try:
                rel = candidate.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            rel_text = str(rel).replace("\\", "/")
            if rel_text.startswith(".git/") or "/.git/" in rel_text or ".." in rel.parts:
                break
            code, _, _ = worktrees._git(str(root), ["cat-file", "-e", f"HEAD:{rel_text}"])
            if code != 0:
                created.append(rel_text)
            break
    return list(dict.fromkeys(created))[:30]


def _collect_writes(events: list[dict[str, Any]]) -> list[str]:
    """提取 write 类工具写到的路径，用于“创建者拥有”登记。"""
    paths: list[str] = []
    for event in events:
        if event.get("type") != "tool_call":
            continue
        tool = str(event.get("tool") or "")
        raw_input = event.get("input") if isinstance(event.get("input"), dict) else {}
        if tool in ("write", "create", "multiedit"):
            raw = raw_input.get("file_path") or raw_input.get("path") or raw_input.get("file")
            if raw:
                paths.append(str(raw))
        # apply_patch 等补丁工具的输入是一段文本，解析 Add File 路径。
        # 只记录新增文件；修改既有文件不在这里抢归属。
        for value in raw_input.values():
            if not isinstance(value, str):
                continue
            for line in value.splitlines():
                match = re.match(r"\s*\*\*\* Add File:\s*(.+?)\s*$", line)
                if match:
                    paths.append(match.group(1))
    return list(dict.fromkeys(paths))[:30]


_WORKSPACE_IGNORE_DIRS = {
    ".git", ".dsh", "node_modules", "bin", "obj", "dist", ".vs", ".idea",
    "__pycache__", ".pytest_cache", "tmp",
}


def _workspace_snapshot(group: dict[str, Any]) -> set[str]:
    """当前工作目录的文件快照（相对路径），用于捕获任意方式新建的文件。"""
    root = Path(str(group.get("workspace") or ""))
    if not root.is_dir():
        return set()
    snapshot: set[str] = set()
    for base, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in _WORKSPACE_IGNORE_DIRS]
        for name in files:
            try:
                relative = (Path(base) / name).relative_to(root)
            except ValueError:
                continue
            snapshot.add(str(relative).replace("\\", "/"))
    return snapshot


def _workspace_epoch(group_id: str) -> int:
    with _lock:
        return int(_workspace_epochs.get(str(group_id), 0))


def _reconcile_workspace_created(
    data_path: str | Path, group: dict[str, Any], role: str,
    before: set[str] | None, epoch: int | None,
) -> set[str] | None:
    """运行结束对比快照：新建文件按目录/创建者归属自动登记。

    只有本次运行期间没有其他角色启动/结束时才信任快照，避免共享工作区里
    把别人的新文件记到当前角色名下；并发场景仍由 write/apply_patch 事件和目录归属兜底。
    """
    if before is None or epoch is None:
        return None
    group_id = str(group.get("id") or "")
    if _workspace_epoch(group_id) != int(epoch):
        return None
    try:
        after = _workspace_snapshot(group)
    except Exception:
        return before
    created = sorted(after - before)
    if created:
        try:
            registered = store.register_file_owners(data_path, group_id, role, created)
            if registered:
                store.append_audit(data_path, {
                    "event": "file_owner.run_created", "group": group_id,
                    "role": role, "paths": registered,
                })
        except Exception:
            pass
    return after


def _collect_tool_calls(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 NDJSON 事件里提取命令类工具调用，作为机器证据。"""
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events:
        kind = event.get("type")
        if kind == "tool_call":
            call_id = str(event.get("callId") or "")
            tool = str(event.get("tool") or "")
            raw_input = event.get("input") if isinstance(event.get("input"), dict) else {}
            command = str(raw_input.get("command") or "").strip()
            if not call_id or not command or tool not in ("pwsh", "bash", "shell", "exec"):
                continue
            calls[call_id] = {
                "tool": tool, "command": command[:2000],
                "status": "running", "result": "",
            }
            order.append(call_id)
        elif kind == "tool_result":
            call_id = str(event.get("callId") or "")
            if call_id in calls:
                calls[call_id]["status"] = str(event.get("status") or "completed")
                calls[call_id]["result"] = str(event.get("result") or "")[-2000:]
    return [calls[call_id] for call_id in order][:20]


def _parse_answer(text: str) -> tuple[str | None, str]:
    text = (text or "").strip()
    if not text:
        return None, ""
    first, _, rest = text.partition("\n")
    head = first.strip()
    for tag in _TAGS:
        for sep in (":", "："):
            prefix = f"{tag}{sep}"
            if head.upper().startswith(prefix):
                body = rest.strip() or head[len(prefix):].strip()
                limit = STRUCTURED_LIMIT if tag in ("TASK", "OWNERSHIP") else ANSWER_LIMIT
                return tag, body[:limit]
    return None, text[:ANSWER_LIMIT]


TAG_LINE = re.compile(
    r"^\s*(UNDERSTAND|CLARIFY|PLAN|ASSIGN|RESULT|OBJECT|ACTION|AGREE|ASK|ANSWER"
    r"|HIRE|RECOMMEND|ROLE_CARD|ONBOARD|TASK|REVIEW|ACCEPT|PRD|HANDOFF|ACCEPTANCE|CONFIRM|OWNERSHIP|BLOCKED|CHANGE|ETA)"
    r"\s*(?:@([A-Za-z0-9_\-\u4e00-\u9fff]+))?\s*[:：]\s*",
    re.IGNORECASE,
)

# 模型常把派工写进正文而不是单独起一行：「…偏好更新：无 @iot-backend-iot [ASSIGN]: 请派 @qa …」
INLINE_ASSIGN = re.compile(
    r"@([A-Za-z0-9_\-\u4e00-\u9fff]+)\s*[\[【(（]\s*(ASSIGN|HANDOFF)\s*[\]】)）]\s*[:：]\s*",
    re.IGNORECASE,
)


_RECIPIENT_RE = r"@([A-Za-z0-9_\-\u4e00-\u9fff]+)"
_TAG_NAMES = tuple(tag for tag in store.TAGS if tag)
_TAG_RE = "|".join(sorted((re.escape(tag) for tag in _TAG_NAMES), key=len, reverse=True))
_HEADER_PATTERNS = (
    # 群聊转写格式：pm -> @cto [ACTION]: …
    re.compile(
        rf"^\s*[A-Za-z0-9_\-\u4e00-\u9fff]+\s*->\s*"
        rf"(?P<tos>(?:@[A-Za-z0-9_\-\u4e00-\u9fff]+\s*[,，、]?\s*)+)"
        rf"[\[【(（]?\s*(?P<tag>{_TAG_RE})\s*[\]】)）]?\s*[:：]\s*(?P<body>.*)$",
        re.I,
    ),
    # 收件人开头：@a @b [ASSIGN]: …
    re.compile(
        rf"^\s*(?P<tos>(?:@[A-Za-z0-9_\-\u4e00-\u9fff]+\s*[,，、]?\s*)+)"
        rf"[\[【(（]?\s*(?P<tag>{_TAG_RE})\s*[\]】)）]?\s*[:：]\s*(?P<body>.*)$",
        re.I,
    ),
    # 方括号标签开头：[ACTION]: …
    re.compile(
        rf"^\s*[\[【(（]\s*(?P<tag>{_TAG_RE})\s*[\]】)）]\s*[:：]\s*(?P<body>.*)$",
        re.I,
    ),
    # 标签开头：TAG: … / TAG @a @b: …
    re.compile(
        rf"^\s*(?P<tag>{_TAG_RE})\s*"
        rf"(?P<tos>(?:@[A-Za-z0-9_\-\u4e00-\u9fff]+\s*[,，、]?\s*)*)"
        rf"[:：]\s*(?P<body>.*)$",
        re.I,
    ),
)


def _match_header(raw: str) -> tuple[str, list[str], str] | None:
    for pattern in _HEADER_PATTERNS:
        match = pattern.match(raw)
        if not match:
            continue
        tag = match.group("tag").upper()
        groups = match.groupdict()
        targets = [item.lower() for item in re.findall(_RECIPIENT_RE, groups.get("tos") or "")]
        return tag, targets, match.group("body")
    return None


def _split_inline_assigns(segment: dict[str, Any]) -> list[dict[str, Any]]:
    """把正文里的『@角色 [ASSIGN]: …』拆成真正的 ASSIGN/HANDOFF 段，否则编排器不会派链。"""
    text = segment.get("text") or ""
    marks = list(INLINE_ASSIGN.finditer(text))
    if not marks:
        return [segment]
    out: list[dict[str, Any]] = []
    head = text[: marks[0].start()].strip()
    if head:
        out.append({**segment, "text": head[:ANSWER_LIMIT]})
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        body = text[mark.end():end].strip()
        if not body:
            continue
        out.append({
            "tag": mark.group(2).upper(),
            "to": mark.group(1).lower(),
            "text": body[:ANSWER_LIMIT],
        })
    return out


def _parse_segments(text: str) -> list[dict[str, Any]]:
    """把一次输出拆成多条带标签的发言。

    兼容模型模仿群聊历史的写法（`pm -> @cto [ACTION]: …`），也兼容
    `TAG: …`、`@目标 [TAG]: …`、`TAG @目标1 @目标2: …`，多个收件人拆成多条。
    """
    text = (text or "").strip()
    if not text:
        return []

    current: dict[str, Any] | None = None
    parsed: list[dict[str, Any]] = []

    def flush() -> None:
        nonlocal current
        if not current:
            return
        body = "\n".join(current["lines"]).strip()
        tag = current["tag"]
        targets = current["targets"] or [None]
        if not body:
            current = None
            return
        if tag in ("ASSIGN", "HANDOFF") and targets == [None]:
            found = re.search(r"@([A-Za-z0-9_\-\u4e00-\u9fff]+)", body)
            if found:
                targets = [found.group(1).lower()]
        limit = STRUCTURED_LIMIT if tag in ("TASK", "OWNERSHIP") else ANSWER_LIMIT
        for target in targets:
            parsed.append({"tag": tag, "to": target, "text": body[:limit]})
        current = None

    for raw in text.splitlines():
        header = _match_header(raw)
        if header:
            flush()
            tag, targets, body = header
            current = {"tag": tag, "targets": targets, "lines": [body]}
        elif current is not None:
            current["lines"].append(raw)
    flush()

    result: list[dict[str, Any]] = []
    for segment in parsed:
        result.extend(_split_inline_assigns(segment))
    if result:
        return result
    tag, body = _parse_answer(text)
    return [{"tag": tag, "to": None, "text": body}] if body else []


def model_overlay(model: str, reasoning_effort: str = "off", provider: str = "jai") -> Path:
    """按「模型 + 推理档位」生成一份启动覆盖（--patch），角色卡改模型不用改 profile。"""
    if not model:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{model}-{reasoning_effort}")
    folder = DSH_HOME / "model-overlays"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{safe}.yml"
    body = (
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        f"    provider: {provider}\n"
        f"    model: {model}\n"
        f"    reasoningEffort: {reasoning_effort}\n"
    )
    if not path.is_file() or path.read_text(encoding="utf-8") != body:
        path.write_text(body, encoding="utf-8")
    return path


def _stream_events(out_path: Path, offset: int, buffer: str) -> tuple[int, str, list[dict]]:
    try:
        with open(out_path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return offset, buffer, []
    if not chunk:
        return offset, buffer, []
    offset += len(chunk)
    text = buffer + chunk.decode("utf-8", errors="ignore")
    lines = text.split("\n")
    buffer = lines.pop()
    events: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return offset, buffer, events


def _run_process(group: dict[str, Any], role: str, prompt: str, session_id: str | None,
                 timeout: int = RUN_TIMEOUT, model: str | None = None,
                 reasoning_effort: str = "off", run_id: str | None = None,
                 data_path: str | Path | None = None,
                 beat=None) -> dict:
    workspace = group.get("workspace")
    if not workspace or not Path(workspace).is_dir():
        raise RuntimeError(f"群聊没有可用的工作区：{workspace}")
    if _stopping:
        raise RuntimeError("服务正在停止，不再起新的角色运行")
    # 注意：--patch 是启动器选项，必须排在 --json 等应用参数之前，否则应用会报 unknown option
    args = [str(DSH_CMD), "--profile", "headless"]
    provider = provider_for(model)
    # OpenCode Go 的模型不接受 off：先归一档位，再写覆盖文件
    reasoning_effort = effective_reasoning_effort(provider, reasoning_effort)
    # 传给 DSH 的必须是 provider 认识的 ID：老的 deepseek-flash 先映射成 deepseek-v4.1-flash
    overlay = model_overlay(served_model(model), reasoning_effort, provider) if model else None
    if overlay:
        args += ["--patch", str(overlay)]
    # 群级权限覆盖：默认放开到 danger-full-access（本机单人使用），可用 group.permissionMode 收回
    permission_mode = str(group.get("permissionMode") or "danger-full-access")
    args += ["--json", "--permission-mode", permission_mode]
    if session_id:
        args += ["--session-id", session_id]
    args.append("-")
    env = os.environ.copy()
    env["DSH_HOME"] = str(DSH_HOME)
    # 只注入当前 provider 需要的 key（另一把有就带上，没有不报错）；
    # deepseek-account 不走 API key，令牌由本 DSH_HOME 的凭据存储提供。
    required = PROVIDER_KEYS.get(provider)
    if required:
        env[required] = _credential(required)
    for key_name in PROVIDER_KEYS.values():
        if key_name == required:
            continue
        try:
            env[key_name] = _credential(key_name)
        except RuntimeError:
            pass
    env["PYTHONIOENCODING"] = "utf-8"

    logs = VC_ROOT / ".runtime-logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    out_path = logs / f"{role}-{stamp}.jsonl"
    err_path = logs / f"{role}-{stamp}.err"
    with open(out_path, "w", encoding="utf-8") as out_file, open(
        err_path, "w", encoding="utf-8"
    ) as err_file:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=out_file,
            stderr=err_file,
            cwd=workspace,
            env=env,
            # 角色进程放进独立进程组：BOSS 在服务窗口按 Ctrl+C 时，信号不会广播给它们，
            # 否则 cmd.exe（dsh.cmd 是批处理）会弹出「Terminate batch job (Y/N)?」把控制台卡住，
            # 服务看着就像「杀不掉」。角色的生命周期由超时/看门狗/shutdown 负责。
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        if run_id and data_path:
            try:
                runs.attach_pid(data_path, run_id, process.pid)
            except Exception:
                pass
        _live[run_id or f"pid-{getattr(process, 'pid', 0)}"] = process
        try:
            def _feed_stdin() -> None:
                try:
                    stdin = getattr(process, "stdin", None)
                    if stdin:
                        stdin.write(prompt.encode("utf-8"))
                        stdin.close()
                except Exception:
                    pass

            # 提示词可能超过管道缓冲：单独线程写，避免阻塞心跳轮询（否则会被看门狗判 hung）
            threading.Thread(target=_feed_stdin, daemon=True).start()
            offset = 0
            buffer = ""
            phase = "starting"
            step = 0
            deadline = time.time() + timeout
            last_beat = 0.0
            poll = getattr(process, "poll", None)
            while poll is not None and poll() is None:
                if time.time() > deadline:
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        text=True,
                    )
                    process.kill()
                    raise RuntimeError(f"角色运行超时（{timeout}s），已终止")
                time.sleep(0.8)
                offset, buffer, new_events = _stream_events(out_path, offset, buffer)
                for event in new_events:
                    kind = event.get("type")
                    if kind == "status":
                        phase = str(event.get("phase") or phase)
                        try:
                            step = int(event.get("step") or step or 0)
                        except (TypeError, ValueError):
                            pass
                    elif kind == "tool_call":
                        raw_input = event.get("input") if isinstance(event.get("input"), dict) else {}
                        tool_name = str(event.get("tool") or "")
                        command = str(raw_input.get("command") or "").strip()
                        phase = "tool"
                        if beat:
                            # 只有命令类工具才进循环指纹；read/write/edit 不算「原地打转」
                            shell_tool = tool_name in ("pwsh", "bash", "shell", "exec")
                            beat(phase, step, command if (command and shell_tool) else None, "tool_call")
                            last_beat = time.time()
                        continue
                    elif kind == "tool_result":
                        phase = "thinking"
                    if beat and (time.time() - last_beat > 1.5 or kind in ("status", "thinking", "text")):
                        beat(phase, step, None, kind)
                        last_beat = time.time()
                if beat and time.time() - last_beat > 5:
                    beat(phase, step, None, None)
                    last_beat = time.time()
        finally:
            _live.pop(run_id or f"pid-{getattr(process, 'pid', 0)}", None)

    stdout_text = out_path.read_text(encoding="utf-8", errors="ignore")
    stderr_text = err_path.read_text(encoding="utf-8", errors="ignore")
    events = []
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    final = next((e for e in reversed(events) if e.get("type") == "final"), None)
    session = next((e for e in events if e.get("type") == "session"), None)
    usage = next(
        (e["usage"] for e in reversed(events) if e.get("type") == "status" and e.get("usage")), None
    )
    if process.returncode != 0 or final is None:
        tail = stderr_text.strip().splitlines()[-1:] or [f"exit {process.returncode}"]
        raise RuntimeError(f"角色运行失败：{tail[-1][:300]}")
    return {
        "text": final.get("text") or "",
        "sessionId": (final.get("sessionId") or (session or {}).get("sessionId") or session_id),
        "usage": usage,
        "events": len(events),
        "toolCalls": _collect_tool_calls(events),
        "writes": _collect_writes(events),
        "requests": sum(
            1 for e in events if e.get("type") == "status" and e.get("phase") == "step_start"
        ) or 1,
        "log": str(out_path),
        "model": model or "",
        "provider": provider,
        "reasoningEffort": reasoning_effort,
    }


def _validate(data_path: str | Path, group_id: str, role: str, instruction: str) -> dict[str, Any]:
    instruction = (instruction or "").strip()
    if not instruction:
        raise store.StoreError("指令不能为空", 400, "INSTRUCTION_REQUIRED")
    if role == "user":
        raise store.StoreError("BOSS 没有独立会话", 400, "ROLE_INVALID")
    doc = store.load(data_path)
    card = store.role_card(doc, role)
    if not card:
        raise store.StoreError(f"未知角色：{role}", 400, "ROLE_INVALID")
    if card.get("active", True) is False:
        raise store.StoreError(f"{role} 已停用，先恢复再派活", 400, "ROLE_RETIRED")
    group = store.find_group(doc, group_id)
    member = next((m for m in group["members"] if m["role"] == role), None)
    if member is None:
        raise store.StoreError("该角色不在这个群聊里", 404, "MEMBER_NOT_FOUND")
    return {"group": group, "member": member, "instruction": instruction}


def _reserve(data_path: str | Path, group_id: str, role: str, task_id: str | None) -> str:
    key = f"{group_id}:{role}"
    with _lock:
        if key in _running:
            raise RuntimeErrorBusy(f"{role} 正在忙，等它说完")
        if len(_running) >= MAX_CONCURRENT:
            raise RuntimeErrorBusy(f"同时最多 {MAX_CONCURRENT} 个角色在跑，稍后再派")
    doc = store.load(data_path)
    try:
        member = next(
            (m for m in store.find_group(doc, group_id).get("members") or [] if m.get("role") == role),
            None,
        )
        if member is not None and member.get("state") == "in_meeting":
            raise RuntimeErrorBusy(f"{role} 正在开会，等会议结束再派活")
    except store.StoreError:
        pass
    if _is_free_model(doc, store.role_model(doc, role)):
        _consume_quota()   # 免费模型才占额度；付费模型不限
    with _lock:
        _running.add(key)
        _workspace_epochs[group_id] = _workspace_epochs.get(group_id, 0) + 1
    store.set_member_state(data_path, group_id, role, "working", task_id or "执行 CTO 指令")
    return key


def _finish(data_path: str | Path, group_id: str, role: str, key: str) -> None:
    with _lock:
        _running.discard(key)
        _workspace_epochs[group_id] = _workspace_epochs.get(group_id, 0) + 1
    _forget_chain(data_path, group_id, role)
    try:
        group = store.find_group(store.load(data_path), group_id)
        current = next((m for m in group["members"] if m["role"] == role), None)
        if current and current.get("state") in ("working", "thinking"):
            store.set_member_state(data_path, group_id, role, "idle", None)
    except Exception:
        pass
    try:
        governance.activate_ready_meetings(data_path)
    except Exception:
        pass


def _role_timeout(role: str) -> int:
    """CTO / HR 只做协议，但要写长 JSON、上下文也大，给 10 分钟；员工任务允许长跑。"""
    if role in ("cto", "hr"):
        return CTO_TIMEOUT
    return RUN_TIMEOUT


# ── 链路上下文：重启后靠它把中断的活重新排队 ────────────────────────────

def _remember_chain(
    data_path: str | Path, group_id: str, role: str, kind: str,
    text: str, source: str | None, task_id: str | None,
    step: int, max_steps: int,
) -> None:
    """把「谁在跑什么」落到成员上；进程被杀后 server 重启能据此续跑。"""
    try:
        store.set_member_chain(data_path, group_id, role, {
            "kind": kind, "text": text, "source": source, "taskId": task_id,
            "step": int(step), "maxSteps": int(max_steps), "at": store.now_iso(),
        })
    except Exception:
        pass


def _forget_chain(data_path: str | Path, group_id: str, role: str) -> None:
    try:
        store.set_member_chain(data_path, group_id, role, None)
    except Exception:
        pass


SESSION_ROTATE_TOKENS = 120_000


def _session_pressure(session_id: str) -> int:
    """读取会话当前上下文压力（tokens）；读不到按 0 处理。"""
    path = DSH_HOME / "storages" / "session_projcache" / "sessions" / f"{session_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("record", {}).get("rows", {})
        return int((rows.get("contextPressure", {}).get("val") or {}).get("pressureTokens") or 0)
    except Exception:
        return 0


def _assign_text(task: dict[str, Any]) -> str:
    files = "、".join(task.get("files") or []) or "（未声明）"
    acceptance = "；".join(
        str(item.get("text") or "") for item in task.get("acceptance") or []
    ) or "按任务描述"
    return (
        f"任务 {task['id']}：{task.get('title')}；files={files}；验收：{acceptance}。"
        "只改认领文件，做完用 RESULT 汇报证据。"
    )


def _applicable_teams(doc: dict[str, Any], group_id: str) -> list[dict[str, Any]]:
    """对当前群生效的团队：公司级团队 + 本群团队。"""
    teams = list(doc.get("teams") or [])
    teams.sort(key=lambda team: 0 if team.get("scope") == "company" else 1)
    return [
        team for team in teams
        if team.get("scope") == "company"
        or team.get("groupId") in (group_id, None, "", "*")
    ]


def _team_for_owner(doc: dict[str, Any], group_id: str, owner: str | None) -> dict[str, Any] | None:
    for team in _applicable_teams(doc, group_id):
        if owner and owner in (team.get("members") or []):
            return team
    return None


def _worktree_member(doc: dict[str, Any], group_id: str, role: str | None) -> bool:
    """要写文件的执行角色都该有自己的 worktree（组长/PM/CTO/HR 除外）。"""
    if not role or role in ("user", "cto", "pm", "dev-manager", "hr"):
        return False
    group = next((g for g in doc.get("groups") or [] if g.get("id") == group_id), None)
    if not group or role not in {str(m.get("role")) for m in group.get("members") or []}:
        return False
    return not any(team.get("leadId") == role for team in _applicable_teams(doc, group_id))


def _task_worktree_mode(group: dict[str, Any]) -> bool:
    return group.get("worktreeMode") == "task"


def _resolve_work_task(
    doc: dict[str, Any], entity_task_id: str | None, instruction: str
) -> dict[str, Any] | None:
    """执行串里能找到的任务：优先实体任务号，其次「评审/验收 t-N」引用。"""
    candidates: list[str] = []
    if entity_task_id:
        candidates.append(str(entity_task_id))
    found = re.search(r"(?:评审|验收)\s*(t-\d+)", instruction or "")
    if found:
        candidates.append(found.group(1))
    for task_id in candidates:
        try:
            return tasks.find_task(doc, task_id)
        except store.StoreError:
            continue
    return None


def _task_worktree_info(workspace: str, task: dict[str, Any]) -> dict[str, Any]:
    path = worktrees.ensure_task(workspace, str(task["id"]))
    return {
        "role": task.get("owner"), "taskId": task["id"], "path": str(path),
        "branch": worktrees.task_branch(str(task["id"])), "repo": workspace,
    }


def _workdir(
    data_path: str | Path, group: dict[str, Any], role: str,
    entity_task_id: str | None = None, instruction: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """方案 B：组员在自己的 worktree 里干活。返回 (group 副本, worktree 信息或 None)。

    QA 验收别人的任务时，用任务 owner 的 worktree——这样测到的就是这次改动本身。
    """
    if not group.get("worktreeMode"):
        return group, None
    workspace = str(group.get("workspace") or "")
    doc = store.load(data_path)
    if _task_worktree_mode(group):
        task = _resolve_work_task(doc, entity_task_id, instruction)
        if task is None:
            # 无实体任务的临时工作留在主工作区；有 commit/merge 流程的任务走任务 worktree。
            return group, None
        if role == "qa":
            # QA 直接在目标任务的 worktree 上验收。
            try:
                info = _task_worktree_info(workspace, task)
            except store.StoreError as exc:
                raise RuntimeError(f"worktree 不可用：{exc.message}") from exc
            return {**group, "workspace": info["path"]}, info
        if not _worktree_member(doc, group["id"], role):
            return group, None
        if task.get("owner") != role:
            return group, None
        try:
            info = _task_worktree_info(workspace, task)
        except store.StoreError as exc:
            raise RuntimeError(f"worktree 不可用：{exc.message}") from exc
        return {**group, "workspace": info["path"]}, info
    target = role
    if role == "qa":
        found = re.search(r"验收\s*(t-\d+)", instruction or "")
        task_ref = entity_task_id or (found.group(1) if found else None)
        if task_ref:
            try:
                task = tasks.find_task(doc, task_ref)
                if task.get("owner") and task.get("owner") != "qa":
                    target = task["owner"]
            except store.StoreError:
                pass
    if not _worktree_member(doc, group["id"], target):
        return group, None
    try:
        path = worktrees.ensure(workspace, target)
    except store.StoreError as exc:
        raise RuntimeError(f"worktree 不可用：{exc.message}") from exc
    if role == "qa" and target == "qa":
        _sync_qa_worktree(data_path, group, path)
    info = {
        "role": target, "path": str(path),
        "branch": worktrees.branch_of(target), "repo": workspace,
    }
    return {**group, "workspace": str(path)}, info


def _sync_qa_worktree(data_path: str | Path, group: dict[str, Any], path: Path) -> None:
    """QA 自己的 worktree 要能看到别人已交付、还没合并的改动（写测试、跑验收脚本要用）。

    尽力而为：冲突就放弃这一个提交并在群里说一声，不拦 QA 干活。
    """
    doc = store.load(data_path)
    commits: list[str] = []
    for task in doc.get("tasks", []):
        if task.get("groupId") != group["id"] or task.get("status") not in ("review", "qa", "merge"):
            continue
        branch = task.get("branch") or {}
        if branch.get("role") == "qa":
            continue
        commits.extend(sha for sha in branch.get("commits") or [] if sha)
    if not commits:
        return
    result = worktrees.cherry_pick_into(path, commits)
    if result.get("failed"):
        store.append_message(
            data_path, group["id"], "cto", "user",
            "QA 的 worktree 没能同步这些提交（有冲突，已放弃）："
            + "、".join(sha[:8] for sha in result["failed"]),
            tag="ESCALATE",
        )


def _prepare_worktree(
    data_path: str | Path, group: dict[str, Any], role: str | None,
    task: dict[str, Any] | None = None,
) -> str | None:
    """起任务前把组员的 worktree 备好并同步基线；同步冲突不拦任务，只在群里提醒。"""
    if not group.get("worktreeMode") or not role:
        return None
    doc = store.load(data_path)
    if not _worktree_member(doc, group["id"], role):
        return None
    workspace = str(group.get("workspace") or "")
    if _task_worktree_mode(group):
        if task is None or task.get("owner") != role:
            return None
        try:
            path = worktrees.ensure_task(workspace, str(task["id"]))
        except store.StoreError as exc:
            raise store.StoreError(f"worktree 不可用：{exc.message}", exc.status, exc.code) from exc
        sync = worktrees.sync_task_from_base(workspace, str(task["id"]))
        if not isinstance(task.get("branch"), dict):
            task["branch"] = {}
        try:
            def remember(fresh: dict[str, Any]) -> None:
                current = tasks.find_task(fresh, str(task["id"]))
                data = dict(current.get("branch") or {})
                data.update({
                    "role": role, "taskId": task["id"], "path": str(path),
                    "branch": worktrees.task_branch(str(task["id"])),
                })
                current["branch"] = data
                return None
            store.mutate(data_path, remember)
        except Exception:
            pass
        if not sync["ok"] and sync.get("reason") == "conflict":
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"{role} 的任务分支和基线有冲突，没能同步；这次任务在旧基线上做，合并时可能冲突。",
                tag="ESCALATE",
            )
        return str(path)
    try:
        path = worktrees.ensure(workspace, role)
    except store.StoreError as exc:
        raise store.StoreError(f"worktree 不可用：{exc.message}", exc.status, exc.code) from exc
    sync = worktrees.sync_from_base(workspace, role)
    if not sync["ok"] and sync.get("reason") == "conflict":
        store.append_message(
            data_path, group["id"], "cto", "user",
            f"{role} 的分支和基线有冲突，没能同步；这次任务在旧基线上做，合并时可能冲突。",
            tag="ESCALATE",
        )
    return str(path)


def _commit_task_work(data_path: str | Path, worktree: dict[str, Any] | None, task: dict[str, Any]) -> None:
    """组员 RESULT 后：把认领文件提交到他的分支，任务上记下提交号（合并时 cherry-pick 用）。"""
    task_mode = bool(worktree and worktree.get("taskId"))
    if task_mode:
        if worktree.get("taskId") != task.get("id"):
            return
    elif not worktree or worktree["role"] != task.get("owner"):
        return
    if task.get("kind") not in ("implementation", "resolve"):
        return
    files = task.get("files") or []
    if not files:
        return
    try:
        if task_mode:
            result = worktrees.commit_task_at(
                worktree["repo"], worktree["path"], task["id"], files, task.get("title") or ""
            )
        else:
            result = worktrees.commit_task(
                worktree["repo"], worktree["role"], task["id"], files, task.get("title") or ""
            )
    except store.StoreError as exc:
        store.append_message(
            data_path, task["groupId"], "cto", "user",
            f"{task['id']} 的改动没能提交到 {worktree['branch']}：{exc.message}",
            tag="ESCALATE",
        )
        return
    if not result["sha"]:
        return

    def fn(doc: dict[str, Any]) -> None:
        current = tasks.find_task(doc, task["id"])
        branch = dict(current.get("branch") or {})
        branch["role"] = worktree["role"]
        if task_mode:
            branch["taskId"] = worktree["taskId"]
            branch["path"] = worktree["path"]
            branch["branch"] = worktree["branch"]
        branch["commits"] = list(branch.get("commits") or []) + [result["sha"]]
        current["branch"] = branch
        return None

    store.mutate(data_path, fn)
    store.append_audit(data_path, {
        "event": "worktree.commit", "task": task["id"],
        "role": worktree["role"], "sha": result["sha"],
    })
    if result["dirty"]:
        store.append_message(
            data_path, task["groupId"], "cto", worktree["role"],
            f"{task['id']} 已提交到 {worktree['branch']}（{result['sha'][:8]}）。"
            f"认领之外的改动没有提交：{'、'.join(result['dirty'][:5])}",
            tag="ESCALATE", system=True,
        )


def start_task(data_path: str | Path, task_id: str, instruction: str | None = None) -> dict[str, Any]:
    """把 queued 任务变成一次角色运行（带 t-id，证据/运行会自动挂上）。"""
    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    group = store.find_group(doc, task["groupId"])
    if task.get("kind") in ("implementation", "resolve"):
        governance.require_development_gate(doc, task["groupId"])
    _prepare_worktree(data_path, group, task.get("owner"), task)
    if task.get("status") == "draft":
        tasks.update_task(data_path, task_id, {"status": "queued"})
        task = tasks.find_task(store.load(data_path), task_id)
    if task.get("status") != "queued":
        raise store.StoreError("任务不在可开始状态", 409, "TASK_NOT_QUEUED")
    if task.get("kind") in ("implementation", "resolve") and not task.get("files"):
        raise store.StoreError("任务没有认领文件，先补 files 再开始", 400, "TASK_FILES_REQUIRED")
    text = instruction or _assign_text(task)
    assign = store.append_message(
        data_path, task["groupId"], _assigner(doc, task["groupId"], task["owner"]),
        task["owner"], text, tag="ASSIGN", system=True,
    )
    updated = tasks.update_task(data_path, task_id, {
        "status": "running",
        "assignMessageId": assign["id"],
    })["task"]
    item = enqueue_chain(
        data_path, task["groupId"], task["owner"], text, assign["id"],
        priority=int(task.get("priority") or 2), task_id=task_id,
    )
    store.append_audit(data_path, {
        "event": "task.start", "task": task_id, "role": task["owner"],
        "queue": item["id"],
    })
    return {"task": updated, "assign": assign, "queue": item}


def _plan_task(data_path: str | Path, group: dict[str, Any], lead_role: str,
               text: str, assign_id: str) -> str | None:
    doc = store.load(data_path)
    team = _lead_team(doc, group["id"], lead_role)
    if not team:
        return None
    try:
        task = tasks.create_task(data_path, {
            "groupId": group["id"],
            "kind": "analysis",
            "title": f"规划：{str(text)[:40]}",
            "description": str(text)[:2000],
            "owner": lead_role,
            "leadId": lead_role,
            "teamId": team["id"],
            "status": "queued",
            "priority": 1,
            "assignMessageId": assign_id,
        })["task"]
        tasks.update_task(data_path, task["id"], {"status": "running"})
        return task["id"]
    except store.StoreError:
        return None


def _materialize_lead_tasks(
    data_path: str | Path, group: dict[str, Any], manager_role: str,
    plan_task_id: str | None, messages: list[dict[str, Any]],
    members: set[str] | None = None, team_id: str | None = None,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    doc = store.load(data_path)
    team = _lead_team(doc, group["id"], manager_role) or {}
    group_roles = {str(m.get("role")) for m in group.get("members") or []}
    if members is None:
        members = set(team.get("members") or []) & group_roles
    if team_id is None:
        team_id = team.get("id")
    lead_role = manager_role  # 兼容函数体里的旧变量名
    who = "PM" if manager_role == "pm" else ("研发经理" if manager_role == "dev-manager" else "组长")
    created: list[dict[str, Any]] = []
    saw_task = False

    def note_error(reason: str) -> None:
        if errors is not None:
            errors.append(str(reason)[:300])
    for message in messages:
        if message.get("tag") != "OWNERSHIP":
            continue
        try:
            payload = _json_payload(message.get("text") or "")
        except ValueError:
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"{who} {lead_role} 的 OWNERSHIP 不是合法 JSON，已忽略", tag="CLARIFY",
            )
            continue
        if not isinstance(payload, dict):
            continue
        if not _is_new_project(group):
            store.append_message(
                data_path, group["id"], "cto", "user",
                "老项目的文件归属由 BOSS 分配，已忽略组长给的 OWNERSHIP。",
                tag="CLARIFY",
            )
            continue
        try:
            cleaned = projects.set_ownership(data_path, group["id"], payload, by=lead_role)
            store.append_message(
                data_path, group["id"], lead_role, "pm",
                "本项目文件归属已由组长设定："
                + json.dumps(cleaned, ensure_ascii=False),
                tag="ACTION",
            )
        except store.StoreError as exc:
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"OWNERSHIP 没落库：{exc.message}（{exc.code}）", tag="CLARIFY",
            )
    for message in messages:
        if message.get("tag") != "TASK":
            continue
        saw_task = True
        try:
            payload = _json_payload(message.get("text") or "")
        except ValueError:
            note_error("TASK 不是合法 JSON（可能写得太长被截断/格式错）")
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"{who} {lead_role} 的 TASK 不是合法 JSON，已忽略", tag="ESCALATE",
            )
            continue
        items = payload if isinstance(payload, list) else [payload]
        dicts = [raw for raw in items[:5] if isinstance(raw, dict)]
        if not dicts:
            note_error("TASK 不是合法的任务对象（必须是 JSON 对象或对象数组）")
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"{who} {lead_role} 的 TASK 不是合法的任务对象（必须是 JSON 对象或对象数组），已忽略。"
                "请检查 TASK 行是否有误，或把 TASK 写短一些后重发。",
                tag="ESCALATE",
            )
            continue
        for raw in dicts:
            owner = str(raw.get("owner") or "").strip()
            if owner not in members:
                note_error(f"不能给「{owner}」派活（不在可派范围）")
                store.append_message(
                    data_path, group["id"], "cto", "user",
                    f"{who} {lead_role} 不能给「{owner}」派活（不在可派范围），已跳过",
                    tag="ESCALATE",
                )
                continue
            raw_files = raw.get("files")
            if isinstance(raw_files, str):
                raw_files = [raw_files]
            raw_acceptance = raw.get("acceptance")
            if isinstance(raw_acceptance, str):
                raw_acceptance = [{"text": raw_acceptance}]
            elif isinstance(raw_acceptance, list):
                raw_acceptance = [
                    {"text": item} if isinstance(item, str) else item
                    for item in raw_acceptance
                ]
            raw_priority = raw.get("priority")
            try:
                priority = int(raw_priority or 2)
            except (TypeError, ValueError):
                priority = {"high": 1, "medium": 2, "low": 3}.get(
                    str(raw_priority or "").strip().lower(), 2
                )
            raw_depends = raw.get("dependsOn")
            if isinstance(raw_depends, str):
                raw_depends = [raw_depends]
            try:
                task = tasks.create_task(data_path, {
                    "groupId": group["id"],
                    "kind": "implementation",
                    "title": str(raw.get("title") or "未命名任务")[:80],
                    "owner": owner,
                    "leadId": lead_role,
                    "teamId": team_id,
                    "parentId": plan_task_id,
                    "files": raw_files or [],
                    "acceptance": raw_acceptance or [],
                    "priority": priority,
                    "dependsOn": raw_depends or [],
                    "mergePolicy": str(raw.get("mergePolicy") or "") or None,
                    "supersedes": raw.get("supersedes"),
                    "reworkOf": raw.get("reworkOf") or None,
                    "status": "queued",
                    "createdBy": lead_role,
                })["task"]
                text = _assign_text(task)
                assign = store.append_message(
                    data_path, group["id"], lead_role, owner, text, tag="ASSIGN",
                    system=True, origin=message["id"],
                )
                try:
                    tasks.update_task(data_path, task["id"], {
                        "status": "running", "assignMessageId": assign["id"],
                    })
                except store.StoreError as exc:
                    if exc.code == "TASK_DEPENDENCY_BLOCKED":
                        # 依赖未完成：任务已建成 queued，不是失败；依赖完成后由
                        # _start_ready_dependents 自动启动。
                        try:
                            tasks.update_task(data_path, task["id"], {
                                "assignMessageId": assign["id"],
                            })
                        except store.StoreError:
                            pass
                        created.append({"task": task, "assign": assign,
                                        "queue": None, "deferred": True})
                        continue
                    raise
                item = enqueue_chain(
                    data_path, group["id"], owner, text, assign["id"],
                    priority=int(task.get("priority") or 2), task_id=task["id"],
                )
                created.append({"task": task, "assign": assign, "queue": item})
            except store.StoreError as exc:
                note_error(f"{exc.code}: {exc.message}")
                if exc.code in ("TASK_FILE_UNOWNED", "FILE_OWNED_BY"):
                    try:
                        title = str(raw.get("title") or "未命名任务")[:40]
                    except Exception:
                        title = "未命名任务"
                    store.append_message(
                        data_path, group["id"], "cto", "user",
                        f"任务「{title}」的{exc.message}。"
                        "请向 owner 申请归属，或由 BOSS 分配后再派活。",
                        tag="CLARIFY",
                    )
                else:
                    store.append_message(
                        data_path, group["id"], "cto", "user",
                        f"{who} 拆的任务没落库：{exc.message}（{exc.code}）", tag="ESCALATE",
                    )
    if created:
        if plan_task_id:
            try:
                tasks.finish_analysis(data_path, plan_task_id, f"拆出 {len(created)} 个任务")
            except store.StoreError:
                pass
    else:
        if saw_task and errors is not None and not errors:
            note_error("TASK 未生成可执行任务")
        store.append_message(
            data_path, group["id"], "cto", "user",
            f"{who} {lead_role} 没有拆出可执行任务；请补 TASK 或说明卡点。", tag="CLARIFY",
        )
        if plan_task_id:
            try:
                tasks.finish_analysis(data_path, plan_task_id, "未拆出任务")
            except store.StoreError:
                pass
    return created


def _start_lead_review(data_path: str | Path, group: dict[str, Any], role: str,
                       task: dict[str, Any], result_text: str) -> bool:
    doc = store.load(data_path)
    lead_role = task.get("leadId")
    if not lead_role:
        team = _team_for_owner(doc, task.get("groupId"), task.get("owner"))
        lead_role = team.get("leadId") if team else None
    if not lead_role or lead_role in ("user", "cto"):
        return False
    if task.get("status") == "running":
        tasks.update_task(data_path, task["id"], {"status": "review"})
    text = f"评审 {task['id']}：{role} 交付：{result_text[:400]}"
    branch = task.get("branch") or {}
    if branch.get("commits"):
        owner = branch.get("role") or role
        repo = worktrees.repo_of(str(group.get("workspace") or ""))
        wt_path = branch.get("path") or worktrees.worktree_path(repo, owner)
        branch_name = branch.get("branch") or worktrees.branch_of(owner)
        text += (
            f"\n改动已提交到分支 {branch_name}："
            f"{'、'.join(sha[:8] for sha in branch['commits'])}。"
            f"看 diff：git -C \"{wt_path}\" show {branch['commits'][-1]}（只看，不改文件）"
        )
    assign = store.append_message(
        data_path, task["groupId"], _assigner(doc, task["groupId"], lead_role),
        lead_role, text, tag="ASSIGN", system=True,
    )
    enqueue_role(
        data_path, task["groupId"], lead_role,
        text + "\n请输出 REVIEW: pass 或 REVIEW: changes + 原因。",
        assign["id"], priority=1,
    )
    return True


def request_review(data_path: str | Path, task_id: str) -> dict[str, Any]:
    """BOSS/编排器主动发起组长评审（成员 RESULT 之外的手动入口）。"""
    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    if task.get("status") not in ("running", "review"):
        raise store.StoreError("任务不在可评审状态", 409, "REVIEW_NOT_READY")
    lead_role = task.get("leadId")
    if not lead_role:
        team = _team_for_owner(doc, task["groupId"], task.get("owner"))
        lead_role = team.get("leadId") if team else None
    if not lead_role or lead_role in ("user", "cto"):
        raise store.StoreError("这个任务没有组长可评审", 409, "REVIEW_NO_LEAD")
    if task.get("status") == "running":
        tasks.update_task(data_path, task_id, {"status": "review"})
    text = f"评审 {task_id}：看任务证据与 diff，输出 REVIEW: pass 或 REVIEW: changes + 原因。"
    assign = store.append_message(
        data_path, task["groupId"], _assigner(doc, task["groupId"], lead_role),
        lead_role, text, tag="ASSIGN", system=True,
    )
    item = enqueue_role(
        data_path, task["groupId"], lead_role,
        text + "\n不要改文件；只输出 REVIEW: pass 或 REVIEW: changes + 原因。",
        assign["id"], priority=1,
    )
    store.append_audit(data_path, {
        "event": "review.request", "task": task_id, "by": "user", "lead": lead_role,
    })
    return {"taskId": task_id, "lead": lead_role, "assign": assign, "queue": item}


def request_qa(data_path: str | Path, task_id: str) -> dict[str, Any]:
    """主动发起 QA 验收（评审通过后自动触发，这里是手动/重试入口）。"""
    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    if task.get("status") != "qa":
        raise store.StoreError("任务不在验收阶段", 409, "QA_NOT_READY")
    text = (
        f"验收 {task_id}：读任务证据与验收项，能复跑的命令复跑，"
        "输出 ACCEPT: pass 或 ACCEPT: fail 与证据。"
    )
    assign = store.append_message(
        data_path, task["groupId"], _assigner(doc, task["groupId"], "qa"), "qa",
        text, tag="ASSIGN", system=True,
    )
    item = enqueue_chain(
        data_path, task["groupId"], "qa", text, assign["id"],
        priority=1, task_id=task_id,
    )
    store.append_audit(data_path, {
        "event": "qa.request", "task": task_id, "by": "user",
    })
    return {"taskId": task_id, "assign": assign, "queue": item}


def _handle_lead_review(data_path: str | Path, role: str, instruction: str,
                        messages: list[dict[str, Any]]) -> None:
    found = re.search(r"评审\s*(t-\d+)", instruction or "")
    if not found:
        return
    task_id = found.group(1)
    segment = next((m for m in messages if m.get("tag") == "REVIEW"), None)
    if segment is None:
        return
    text = segment.get("text") or ""
    decision = "pass" if text.strip().lower().startswith(("pass", "通过")) else "changes"
    comments = [line for line in text.splitlines()[1:] if line.strip()][:5]
    try:
        result = tasks.review_task(data_path, task_id, decision, comments, by=role)
    except store.StoreError as exc:
        try:
            group_id = tasks.find_task(store.load(data_path), task_id)["groupId"]
            store.append_message(
                data_path, group_id, "cto", "user",
                f"评审没落库：{exc.message}（{exc.code}）", tag="ESCALATE",
            )
        except Exception:
            pass
        return None
    if decision == "pass":
        doc_now = store.load(data_path)
        task = tasks.find_task(doc_now, task_id)
        if task.get("owner") == "qa":
            # QA 自己的交付物（如验收标准草案）由派活人确认后直接收口，不再让 QA 自验收。
            for nxt in ("merge", "done"):
                try:
                    tasks.update_task(data_path, task_id, {"status": nxt, "by": role})
                except store.StoreError:
                    break
            return result
        assign = store.append_message(
            data_path, task["groupId"],
            _assigner(doc_now, task["groupId"], "qa"), "qa",
            f"验收 {task_id}：读任务证据与验收项，能复跑的命令复跑。", tag="ASSIGN",
            system=True,
        )
        enqueue_chain(
            data_path, task["groupId"], "qa",
            f"验收 {task_id}：读任务证据与验收项，能复跑的命令复跑，输出 ACCEPT: pass|fail 与证据。",
            assign["id"], priority=1, task_id=task_id,
        )
    return result


def _handle_qa_accept(
    data_path: str | Path,
    role: str,
    instruction: str,
    messages: list[dict[str, Any]],
    preferred_task_id: str | None = None,
    group_id: str | None = None,
) -> bool:
    """处理 QA 的 ACCEPT。任务号从 ACCEPT 正文取，其次队列带的任务号，其次指令。

    返回 True 表示确实找到并处理了一条验收结论；没有 ACCEPT 时返回 False。
    """
    segment = next((m for m in messages if m.get("tag") == "ACCEPT"), None)
    if segment is None:
        return False
    text = segment.get("text") or ""
    decision = "pass" if text.strip().lower().startswith(("pass", "通过")) else "fail"
    comments = [line for line in text.splitlines()[1:] if line.strip()][:5]

    doc_before = store.load(data_path)

    def known(tid: str) -> bool:
        try:
            tasks.find_task(doc_before, tid)
            return True
        except store.StoreError:
            return False

    def rank_id(tid: str) -> tuple[int, int, int]:
        try:
            task = tasks.find_task(doc_before, tid)
        except store.StoreError:
            return (3, 3, 3)
        return (
            0 if task.get("owner") == role else 1,
            0 if task.get("status") == "qa" else 1,
            0 if task.get("status") in ("blocked", "failed", "paused", "running", "review") else 1,
        )

    def pick(ids: list[str]) -> str | None:
        if not ids:
            return None
        pairs = sorted(enumerate(ids), key=lambda pair: (rank_id(pair[1]), -pair[0]))
        return pairs[0][1]

    seg_ids = [tid for tid in re.findall(r"t-\d+", text) if known(tid)]
    # QA 经常把任务号写在同一条输出的另一条消息里（ACCEPT 只有 "pass"，ETA/说明里才写
    # "t-82 定向复验通过"）。只看 ACCEPT 正文会把结论错记到别的任务上。
    other_ids: list[str] = []
    for message in messages:
        if message is segment:
            continue
        other_ids += [tid for tid in re.findall(r"t-\d+", message.get("text") or "") if known(tid)]
    inst_ids = [tid for tid in re.findall(r"t-\d+", instruction or "") if known(tid)]
    task_id: str | None = None
    if seg_ids:
        task_id = pick(seg_ids)
    elif other_ids:
        task_id = pick(other_ids)
    elif inst_ids:
        task_id = pick(inst_ids)
    elif preferred_task_id and known(preferred_task_id):
        task_id = preferred_task_id
    if task_id is None:
        if group_id:
            try:
                store.append_message(
                    data_path, group_id, "cto", "user",
                    "QA 回了 ACCEPT，但找不到对应的任务号，结论没落库；请带上 t-N 或由 PM 重新派验收。",
                    tag="ESCALATE",
                )
            except Exception:
                pass
        return False

    auto_note = ""
    try:
        doc_now = store.load(data_path)
        task = tasks.find_task(doc_now, task_id)
        if task.get("status") == "qa":
            evidence.qa_decide(data_path, task_id, decision, comments, by=role)
            if decision == "fail":
                try:
                    store.mutate(
                        data_path,
                        lambda fresh: governance.capture_qa_failure(
                            fresh, tasks.find_task(fresh, task_id), comments, by=role
                        ),
                    )
                except Exception:
                    pass
            if decision == "pass":
                try:
                    finished = _finish_after_qa_pass(data_path, task_id, by=role)
                    if finished and (finished.get("error") or finished.get("conflict")):
                        auto_note = (
                            "\n【编排器】QA 给了 pass，但自动合并未完成："
                            + str(finished.get("error") or ("冲突文件 " + "、".join(finished.get("files") or [])))
                            + "；任务已退回研发经理，不要按交付收口。\n"
                        )
                except Exception as exc:
                    auto_note = f"\n【编排器】QA pass 后的自动收尾失败：{str(exc)[:200]}\n"
        elif task.get("owner") == role:
            # QA 自己的复验任务：ACCEPT 即完成，不再走"QA 自验收"。
            if not _advance_qa_task_to_done(data_path, task_id, by=role):
                raise store.StoreError("复验任务无法推进到完成", 409, "TASK_TRANSITION_INVALID")
            _start_ready_dependents(data_path, task["groupId"])
        # 验收结果交给 PM 评估合理性：通过→交付；不合理→找 QA；合理但失败→找研发经理/组长。
        doc_now = store.load(data_path)
        task = tasks.find_task(doc_now, task_id)
        group = store.find_group(doc_now, task["groupId"])
        members = {str(m.get("role")) for m in group.get("members") or []}
        _escalate(
            data_path, group, "qa",
            f"评估验收结论：QA 对 {task['id']}（{task.get('title')}）给出 {decision}。\n"
            f"QA 原文：{text[:1200]}\n{auto_note}\n"
            "请判断这个验收结论是否合理，并按三选一处理：\n"
            "1) 合理且通过 → RESULT: 交付…（交付物 + 验收结论）；\n"
            "2) 不合理 → HANDOFF: @qa + 哪里不合理 / 要补什么证据 / 复验什么；\n"
            "3) 合理但未通过 → HANDOFF: @研发经理 + 测试结果与问题清单，由研发经理理解后给组员改法（群没有研发经理时发给组长）。\n"
            "不要写代码、不要直接改任务状态。",
            doc_now,
            to="pm" if "pm" in members else None,
        )
    except store.StoreError as exc:
        try:
            group_id = tasks.find_task(store.load(data_path), task_id)["groupId"]
            store.append_message(
                data_path, group_id, "cto", "user",
                f"QA 结论没落库：{exc.message}（{exc.code}）", tag="ESCALATE",
            )
        except Exception:
            pass
        return True
    return True


def _session_for(member: dict[str, Any], workdir: str, is_main: bool) -> str | None:
    """这次运行该续哪个会话：DSH 会话绑定创建时的目录，换目录必须换会话。

    - 这个目录有记录 → 用它；
    - 当前 sessionId 就是这个目录建的 → 用它；
    - 老数据（没记 sessionDir）：只有主工作区的运行敢沿用，worktree 里一律开新会话。
    """
    sessions = member.get("sessions") or {}
    found = sessions.get(workdir)
    if found:
        return str(found)
    current = member.get("sessionId")
    if not current:
        return None
    recorded = member.get("sessionDir")
    if recorded is not None:
        return str(current) if str(recorded) == workdir else None
    return str(current) if is_main else None


def _execute(data_path: str | Path, group: dict[str, Any], role: str, instruction: str,
             task_id: str | None, member: dict[str, Any],
             timeout: int | None = None, entity_task_id: str | None = None,
             force_paid: bool = False) -> dict[str, Any]:
    timeout = timeout or _role_timeout(role)
    doc = store.load(data_path)
    _ensure_watchdog(data_path)
    base_group = group
    original_instruction = instruction
    try:
        status.refresh(str(base_group.get("workspace") or ""), doc, str(base_group.get("id") or ""))
    except Exception:
        pass
    group, worktree = _workdir(data_path, group, role, entity_task_id, instruction)
    if worktree:
        instruction = (
            f"你的工作目录是本次运行的 worktree（分支 {worktree['branch']}）。"
            "只改任务认领的文件；你 RESULT 之后，编排器会把认领文件提交到你的分支。\n"
            + instruction
        )
    snapshot_before: set[str] | None = None
    snapshot_epoch: int | None = None
    try:
        group_id = str(group.get("id") or "")
        try:
            _ack_escalations(data_path, group_id, role)
        except Exception:
            pass
        with _lock:
            peers = any(
                key.startswith(group_id + ":") and key != f"{group_id}:{role}"
                for key in _running
            )
            current_epoch = int(_workspace_epochs.get(group_id, 0))
        if not peers:
            snapshot_before = _workspace_snapshot(group)
            snapshot_epoch = current_epoch
    except Exception:
        snapshot_before = None
        snapshot_epoch = None
    workdir_key = str(group.get("workspace") or "")
    base_model = store.role_model(doc, role)
    effort = store.role_reasoning_effort(doc, role)
    # 模型分级路由：付费角色的简单活交给免费模型，跑不动时自动用付费模型重来一次。
    routing = store.model_routing(doc)
    model, tier, route_reason = base_model, "paid", "base"
    if routing["enabled"] and not force_paid and base_model and base_model != routing["cheapModel"]:
        tier, route_reason = route_tier(instruction)
        if tier == "free" and role in routing.get("exemptRoles", []):
            tier, route_reason = "paid", "exempt"  # 关键角色不降级
        if tier == "free":
            model = routing["cheapModel"]
    session_key = workdir_key if tier == "paid" else f"{workdir_key}|free"
    session_id = _session_for(member, session_key, worktree is None)
    if session_id and _session_pressure(str(session_id)) >= SESSION_ROTATE_TOKENS:
        # 会话过长自动轮换：丢弃旧 sessionId，开新会话，避免每步重放全部历史
        try:
            store.append_audit(data_path, {
                "event": "session.rotate", "group": group["id"], "role": role,
                "from": session_id, "pressureTokens": _session_pressure(str(session_id)),
            })
        except Exception:
            pass
        session_id = None
    run = None
    try:
        run = runs.start_run(
            data_path, group["id"], role, model or "",
            task_id, session_id,
        )
    except Exception:
        run = None

    activity = {"state": "working"}

    def beat(phase: str, step: int, tool: str | None, event: str | None) -> None:
        if not run:
            return
        try:
            runs.heartbeat(data_path, run["id"], phase, step, tool, event)
        except Exception:
            pass
        if event == "tool_call" or phase == "tool":
            target_state = "working"
        elif event == "tool_result" or phase == "thinking":
            target_state = "thinking"
        else:
            target_state = None
        if target_state and target_state != activity["state"]:
            activity["state"] = target_state
            try:
                def set_activity(fresh: dict[str, Any]) -> None:
                    group_now = store.find_group(fresh, group["id"])
                    member_now = next(
                        (m for m in group_now.get("members") or [] if m.get("role") == role),
                        None,
                    )
                    if member_now is not None and member_now.get("state") not in ("idle", "blocked", "in_meeting"):
                        member_now["state"] = target_state
                        member_now["lastActiveAt"] = store.now_iso()
                    return None
                store.mutate(data_path, set_activity)
            except Exception:
                pass

    delegation_cfg = store.delegation_settings(doc)
    cheap_model = routing["cheapModel"]
    # 只有「用付费模型」的角色才配免费帮手；本来就跑免费模型的角色（如后端研发）不再叠一层
    can_delegate = bool(
        delegation_cfg["enabled"] and base_model and base_model != cheap_model
    )
    delegate_hint = ""
    if can_delegate:
        delegate_hint = "\n\n" + DELEGATE_RULES.format(limit=delegation_cfg["maxPerTask"])
    total_requests = 0
    free_requests = 0
    role_is_free = _is_free_model(doc, model)
    result = None
    task_errors: list[str] = []
    prompt_instruction = instruction
    delegations_used = 0
    try:
        for _turn in range(1, delegation_cfg["maxPerTask"] + 2):
            try:
                result = _run_process(
                    group, role,
                    _prompt(group, role, prompt_instruction, task_id, doc) + delegate_hint,
                    session_id, timeout, model, effort,
                    run_id=run["id"] if run else None, data_path=data_path, beat=beat,
                )
            finally:
                snapshot_before = _reconcile_workspace_created(
                    data_path, group, role, snapshot_before, snapshot_epoch
                )
            turn_requests = int(result.get("requests", 1))
            total_requests += turn_requests
            if role_is_free:
                free_requests += turn_requests
            delegation = parse_delegate(result["text"])
            if delegation is None or not can_delegate:
                break
            error = validate_delegate(delegation)
            if error:
                prompt_instruction = (
                    f"你的委派工单不合格：{error}。请补全后重新提交 DELEGATE，"
                    "或者自己直接执行这一步。"
                )
                continue
            allowance = store.use_delegation(
                data_path, group["id"], task_id, delegation_cfg["maxPerTask"]
            )
            if not allowance["allowed"]:
                prompt_instruction = (
                    f"这个任务的委派次数已用完（{allowance['used']}/{allowance['limit']}）。"
                    "请自己完成剩下的工作，不要再输出 DELEGATE。"
                )
                continue
            delegations_used += 1
            store.append_audit(data_path, {
                "event": "delegate.start", "group": group["id"], "role": role,
                "task": task_id, "used": allowance["used"], "limit": allowance["limit"],
                "model": cheap_model, "spec": delegation,
            })
            free_text, free_error, delegate_requests = _run_delegate(group, role, delegation, cheap_model)
            total_requests += delegate_requests
            free_requests += delegate_requests
            acceptance = {"ok": False, "code": None, "output": "免费模型没跑成功，未执行验收"}
            if free_error is None:
                acceptance = run_acceptance(
                    delegation["acceptance"], str(group.get("workspace") or "")
                )
            store.append_audit(data_path, {
                "event": "delegate.end", "group": group["id"], "role": role,
                "task": task_id,
                "ok": free_error is None and acceptance["ok"],
                "acceptance": {
                    "ok": acceptance["ok"], "code": acceptance["code"],
                    "output": (acceptance.get("output") or "")[:800],
                },
                "error": free_error, "requests": free_requests,
            })
            prompt_instruction = _delegate_followup(
                delegation, free_text, free_error, acceptance, allowance,
                saved=delegate_requests,
            )
        else:
            raise RuntimeError("委派次数用尽，角色仍未给出结果")
    except Exception as exc:
        if run:
            try:
                runs.finish_run(
                    data_path, run["id"],
                    "interrupted" if "超时" in str(exc) else "failed",
                    str(exc),
                )
            except Exception:
                pass
        if tier == "free" and not force_paid and not _escalation_blocked(exc):
            try:
                store.append_audit(data_path, {
                    "event": "route.escalate", "group": group["id"], "role": role,
                    "task": task_id, "from": model, "to": base_model,
                    "reason": str(exc)[:200],
                })
            except Exception:
                pass
            return _execute(
                data_path, base_group, role, original_instruction, task_id, member,
                timeout, entity_task_id, force_paid=True,
            )
        raise
    else:
        if run:
            try:
                runs.finish_run(
                    data_path, run["id"], "completed",
                    requests=max(1, total_requests),
                )
            except Exception:
                pass
    # 额度只统计免费模型的请求：免费角色预留时已占 1，这里补差额；付费模型不占额度
    _account_requests(max(0, free_requests - (1 if role_is_free else 0)))
    # 兜底：委派关掉、或者次数用尽时模型仍可能吐 DELEGATE，别把工单原文贴到群里
    if parse_delegate(result.get("text") or "") is not None:
        result = {
            **result,
            "text": "CLARIFY: 这一步我想交给免费执行助手，但当前不能委派（已关闭或次数用尽），需要我自己继续做。",
        }
    segments = _infer_untagged(role, _parse_segments(result["text"]), doc, group["id"])
    segments = _normalize_targets(doc, segments, group["id"])
    # 汇报链：越级的 @ 不直接投递，改成先给直接上级，并在正文里说明（编排器转达）
    segments = hierarchy.route_segments(doc, group["id"], role, segments)
    if not segments:
        raise RuntimeError("角色没有产出可写入的发言")
    if result.get("sessionId") and member.get("sessionId") != result["sessionId"]:
        store.bind_role_session(
            data_path, group["id"], role, result["sessionId"], "headless", workdir=session_key
        )
    if entity_task_id:
        try:
            evidence.capture_run(data_path, entity_task_id, result.get("toolCalls") or [], role)
        except Exception:
            pass
    elif task_id and str(task_id).startswith("t-"):
        try:
            evidence.capture_run(data_path, str(task_id), result.get("toolCalls") or [], role)
        except Exception:
            pass

    try:
        writes = result.get("writes") or []
        if writes:
            created = _tool_created_paths(group, role, writes)
            if created:
                store.register_file_owners(data_path, group["id"], role, created)
                store.append_audit(data_path, {
                    "event": "file_owner.auto", "group": group["id"],
                    "role": role, "paths": created,
                })
    except Exception:
        pass

    messages: list[dict[str, Any]] = []
    hr_error: store.StoreError | None = None
    if role == "hr":
        hr_error = _prepare_hr_result(data_path, group, doc, instruction, result["text"], segments)

    # 协议兜底：模型漏掉 PLAN 时，先补进 segments（保证群里顺序是 PLAN → ASSIGN），
    # 再统一落库；不伪造模型原文，明确标注「编排器补记」。
    if role == "cto" and any(s.get("tag") == "ASSIGN" for s in segments) and not any(
        s.get("tag") == "PLAN" for s in segments
    ):
        targets = sorted({s["to"] for s in segments if s.get("tag") == "ASSIGN" and s.get("to")})
        note = {
            "tag": "PLAN",
            "to": "user",
            "text": "正在安排：" + "、".join("@" + t for t in targets)
            + "（编排器补记：模型这条漏了 PLAN，按协议补齐后再派工）",
        }
        insert_at = 1 if segments and segments[0].get("tag") == "UNDERSTAND" else 0
        segments.insert(insert_at, note)

    redirects: list[dict[str, Any]] = []
    for segment in segments:
        target = segment["to"]
        if not target:
            # 没写收件人：默认交给直接上级，不跨级
            target = ("user" if role == "cto"
                      else (hierarchy.parent_of(doc, group["id"], role) or "cto"))
        attach_views: list[dict[str, Any]] = []
        segment_text = str(segment.get("text") or "")
        if "ATTACH" in segment_text.upper():
            clean_text, attach_views, attach_errors = attachments.prepare_role_attachments(
                data_path, group, segment_text, role,
            )
            segment_text = clean_text
            if attach_errors:
                notes = "\n".join(f"（附件添加失败：{item}）" for item in attach_errors)
                segment_text = f"{segment_text}\n{notes}".strip() if segment_text else notes
            if not segment_text:
                segment_text = "（见附件）" if attach_views else "（没有可发送的附件）"
            segment["text"] = segment_text
        message = store.append_message(
            data_path, group["id"], role, target, segment_text,
            tag=segment["tag"], via=result["sessionId"], task=task_id,
            attachments=attach_views or None,
        )
        if attach_views:
            try:
                attachments.link_message(
                    data_path, message["id"], [item["id"] for item in attach_views],
                )
            except Exception:
                pass
        if segment.get("redirectedFrom"):
            redirects.append({
                "message": message["id"], "from": role,
                "original": segment["redirectedFrom"], "to": target,
            })
        messages.append(message)

    if any("MERGE_RECEIPT" in str(item.get("text") or "") for item in messages):
        try:
            closure.verify_messages(data_path, group, role, messages)
        except Exception:
            pass

    for message in messages:
        if message.get("tag") != "ETA":
            continue
        at = _parse_eta(message.get("text") or "")
        if not at:
            continue
        raw_eta = (message.get("text") or "").strip()[:120]
        at_iso = datetime.fromtimestamp(at, tz=timezone.utc).astimezone().isoformat(timespec="seconds")

        def remember(doc: dict[str, Any], at_iso=at_iso, raw_eta=raw_eta) -> None:
            group_doc = store.find_group(doc, group["id"])
            for item in group_doc.get("members") or []:
                if item.get("role") == role:
                    item["eta"] = {"at": at_iso, "task": task_id, "raw": raw_eta}
                    break

        try:
            store.mutate(data_path, remember)
            store.append_audit(data_path, {
                "event": "eta", "group": group["id"], "role": role,
                "task": task_id, "at": at_iso,
            })
        except Exception:
            pass
        break

    grant_message = next(
        (m for m in messages if m.get("tag") == "OWNERSHIP_GRANT"), None
    )
    if grant_message is not None:
        raw_text = (grant_message.get("text") or "").strip()
        grant = re.search(
            r"([^\s:：]+?)\s*(?:->|=>|=|归)\s*@?([A-Za-z0-9_\-\u4e00-\u9fff]+)",
            raw_text,
        )
        if not grant:
            store.append_message(
                data_path, group["id"], "cto", "user",
                "OWNERSHIP_GRANT 格式不对，应为：<路径> -> <角色>", tag="CLARIFY",
            )
        else:
            target_path, target_owner = grant.group(1), grant.group(2)
            current, _ = store.owner_for_path(doc, group["id"], target_path)
            if role not in (current, "cto"):
                store.append_message(
                    data_path, group["id"], "cto", "user",
                    f"{role} 不是 {target_path} 的 owner（当前 {current or '无'}），无权授予。",
                    tag="CLARIFY",
                )
            else:
                try:
                    store.set_file_owner(
                        data_path, group["id"], target_path, target_owner,
                        by=role, source="grant",
                    )
                    store.append_message(
                        data_path, group["id"], role, target_owner,
                        f"{target_path} 的归属已由 {role} 授予 {target_owner}。",
                        tag="ACTION",
                    )
                except store.StoreError as exc:
                    store.append_message(
                        data_path, group["id"], "cto", "user",
                        f"OWNERSHIP_GRANT 没落库：{exc.message}", tag="CLARIFY",
                    )

    def _resolve_group(token: str) -> str | None:
        """把「群:id / 群:标题」解析成 group id；解析不到返回 None。"""
        token = (token or "").strip().strip("「」\"'【】[]")
        for item in doc.get("groups") or []:
            if item.get("id") == token or (item.get("title") or "").strip() == token:
                return item.get("id")
        return None

    dispatched: list[str] = []
    if role == "cto":
        # 自动派工：CTO 的 ASSIGN 拉起直接下级的独立会话（最多同时 3 个）。
        # 兜底：模型把 ASSIGN @角色 写进正文时，仍按正文里的 @角色 派工；
        # 但正文点名的角色若不在汇报链的直接下级里，按链改投，不越级。
        for message in messages:
            target_role = message.get("to")
            task_msg = message["id"]
            synthetic = message.get("tag") != "ASSIGN"
            if synthetic:
                found = re.search(
                    r"(?:ASSIGN|HIRE)\s*@([a-z][a-z0-9-]*)",
                    message.get("text") or "", re.I,
                )
                if not found:
                    continue
                target_role = found.group(1).lower()
            cards = store.all_role_cards(doc)
            if target_role not in cards or target_role in ("user", "cto"):
                continue
            if cards[target_role].get("active", True) is False:
                continue
            if not hierarchy.is_direct(doc, group["id"], "cto", target_role):
                hop = hierarchy.next_hop(doc, group["id"], "cto", target_role)
                if not hop:
                    continue
                note = hierarchy.REDIRECT_NOTE.format(
                    sender="cto", original=target_role, hop=hop,
                )
                message = store.append_message(
                    data_path, group["id"], "cto", hop, note + (message.get("text") or ""),
                    tag="ASSIGN",
                )
                redirects.append({
                    "message": message["id"], "from": "cto",
                    "original": target_role, "to": hop,
                })
                target_role = hop
                task_msg = message["id"]
                synthetic = False
            elif synthetic:
                # 角色发言签名要求任务必须是派给本人的 ASSIGN；正文兜底先补一条正式 ASSIGN。
                task_msg = store.append_message(
                    data_path, group["id"], "cto", target_role,
                    message["text"], tag="ASSIGN",
                )["id"]
            try:
                dispatch_group = group["id"]
                token = parse_group_target(message.get("text") or "")
                if token:
                    dispatch_group = _resolve_group(token) or group["id"]
                if dispatch_group != group["id"]:
                    # 角色发言签名要求在目标群存在派给本人的 ASSIGN，先落到目标群再拉链路。
                    task_msg = store.append_message(
                        data_path, dispatch_group, "cto", target_role,
                        message["text"], tag="ASSIGN",
                    )["id"]
                if dispatch_group == group["id"] and group.get("kind") == "hr" and target_role == "hr":
                    # CTO 已经写好招聘要求，不能再走 start_hire（那是解析 BOSS 原话的，解析失败会
                    # 把 CTO 再排一遍，HR 永远收不到）。这里补上服务端检索结果，直接派 HR（单次角色 run）。
                    try:
                        enriched = _hire_instruction(doc, message.get("text") or "")
                        assign_id = store.append_message(
                            data_path, group["id"], "cto", "hr", enriched, tag="ASSIGN"
                        )["id"]
                        enqueue_role(data_path, group["id"], "hr", enriched, assign_id, priority=1)
                        store.append_audit(data_path, {
                            "event": "hire.dispatch", "group": group["id"],
                            "task": assign_id, "by": "cto",
                        })
                        dispatched.append("hr")
                        continue
                    except store.StoreError:
                        pass
                entity_id = None
                if dispatch_group == group["id"] and _lead_team(doc, group["id"], target_role):
                    entity_id = _plan_task(
                        data_path, group, target_role, message.get("text") or "", task_msg
                    )
                _start_chain(
                    data_path, dispatch_group, target_role, message["text"], task_msg,
                    entity_task_id=entity_id,
                )
                dispatched.append(target_role)
                # 重启恢复会把调度器暂停；新派工成功即解除，避免队列只进不出。
                if (store.load(data_path).get("settings") or {}).get("schedulerPaused"):
                    store.set_paused(data_path, False)
            except RuntimeErrorBusy:
                try:
                    store.set_member_state(
                        data_path, group["id"], target_role, "queued",
                        f"{message['id']} 排队中",
                    )
                except Exception:
                    pass
    else:
        orchestrated = False
        up_notified = False
        if role in ("pm", "quality-manager") or _lead_team(doc, group["id"], role):
            # PM 和组长都能把 HANDOFF/ASSIGN 落到直接下级；组长返工走这里。
            dispatched.extend(_dispatch_down(data_path, group, role, messages, doc))
            orchestrated = bool(dispatched)
        pm_tasks_handled = False
        pm_review_handled = False
        if role == "pm" and any(m.get("tag") in ("TASK", "OWNERSHIP") for m in messages):
            doc_now = store.load(data_path)
            group_roles = {str(m.get("role")) for m in group.get("members") or []}
            direct = {
                item for item in group_roles
                if item not in ("user", "cto", "pm", "hr")
                and hierarchy.parent_of(doc_now, group["id"], item) == "pm"
            }
            teams = _applicable_teams(doc_now, group["id"])
            plan_id = None
            if entity_task_id:
                try:
                    plan_task = tasks.find_task(doc_now, entity_task_id)
                    if plan_task.get("kind") == "analysis":
                        plan_id = entity_task_id
                except store.StoreError:
                    plan_id = None
            _materialize_lead_tasks(
                data_path, group, "pm", plan_id, messages,
                members=direct, team_id=(teams[0].get("id") if teams else None),
                errors=task_errors,
            )
            pm_tasks_handled = True
            orchestrated = True
        if role == "pm" and re.search(r"评审\s*t-\d+", instruction or ""):
            _handle_lead_review(data_path, role, instruction, messages)
            pm_review_handled = True
            orchestrated = True
        if _lead_team(doc, group["id"], role):
            # PM 若同时兼任团队 lead，上面的 PM 分支已经处理过，别再重复落库/重复评审。
            if not pm_tasks_handled and any(m.get("tag") in ("TASK", "OWNERSHIP") for m in messages):
                _materialize_lead_tasks(data_path, group, role, entity_task_id, messages,
                                        errors=task_errors)
                orchestrated = True
            if not pm_review_handled and re.search(r"评审\s*t-\d+", instruction or ""):
                _handle_lead_review(data_path, role, instruction, messages)
                orchestrated = True
        if not orchestrated and role == "qa" and (
            entity_task_id or re.search(r"t-\d+", instruction or "")
        ):
            if _handle_qa_accept(
                data_path, role, instruction, messages, entity_task_id, group["id"]
            ):
                orchestrated = True
                up_notified = True
        # 规划任务（analysis）只要本轮派了活/回了实质内容就算收尾：
        # 以前用 HANDOFF/ASSIGN 回复时不会 finish，任务永远停在 running。
        if entity_task_id and orchestrated:
            try:
                plan_task = tasks.find_task(store.load(data_path), entity_task_id)
                if (plan_task.get("kind") == "analysis"
                        and plan_task.get("status") in ("queued", "running", "review")):
                    tasks.finish_analysis(data_path, entity_task_id, "分析完成（已派工）")
            except store.StoreError:
                pass
        if not orchestrated and entity_task_id:
            task = tasks.find_task(doc, entity_task_id)
            if task.get("kind") == "analysis":
                try:
                    tasks.finish_analysis(data_path, entity_task_id, "分析完成")
                except store.StoreError:
                    pass
                # 注意：收尾 analysis 任务 ≠ 本轮不需要向上转交。
                # 组长常被派成 analysis 任务；如果这里把 orchestrated 设 True，
                # 下面把 RESULT/HANDOFF 交给直接上级的分支就会被吞掉，PM 永远不会被唤醒。
            else:
                result_message = next(
                    (m for m in reversed(messages) if m.get("tag") == "RESULT"), None
                )
                if result_message and task.get("status") in ("running", "review"):
                    _commit_task_work(data_path, worktree, task)
                    task = tasks.find_task(store.load(data_path), entity_task_id)
                    orchestrated = _start_lead_review(
                        data_path, group, role, task, result_message.get("text") or ""
                    )
                    if orchestrated:
                        up_notified = True
        # 员工交付后交给直接上级复验（组员→组长→PM→CTO）；HR 的任何实质回复
        # （ROLE_CARD/HIRE/ASK…）也要交给 CTO，否则只有 BOSS 再说话才会触发。
        triggers = {"RESULT", "HANDOFF", "ACCEPTANCE", "CLARIFY", "OBJECT"}
        if role == "qa" and _is_qa_protocol_text(instruction, entity_task_id):
            # QA 的 RESULT 可能是验收过程中的阶段汇报（协议链会继续跑），
            # 不要每次都转给 PM；真正的验收结论走 ACCEPT，由 _handle_qa_accept 处理。
            triggers.discard("RESULT")
        if role == "hr":
            triggers |= {"ROLE_CARD", "HIRE", "ASK", "CLARIFY", "ACTION"}

        def _escalate_once(message: dict[str, Any]) -> bool:
            """把本轮交付转交直属上级；同一份 analysis 交付只转交一次。"""
            if (entity_task_id
                    and _analysis_escalated_to(data_path, entity_task_id)):
                return False
            prompt = (
                f"{role} 回复了 {message['id']}（{message.get('tag')}）：{message['text']}\n"
                "请复验并接手下一步：该派工就派 ASSIGN，该给 BOSS 结论就回 RESULT。"
            )
            target = _escalate(data_path, group, role, prompt, doc)
            if target and entity_task_id:
                _mark_analysis_escalated(
                    data_path, entity_task_id, target, str(message.get("id") or "")
                )
            return bool(target)

        if not orchestrated:
            for message in messages:
                if message.get("tag") not in triggers:
                    continue
                _escalate_once(message)
                break
        elif not up_notified:
            # 本轮已经向下派了活（orchestrated=True），但同时又明确给直接上级回了
            # RESULT/HANDOFF：两件事互不冲突，不能因为向下派活就吞掉向上回执。
            up = hierarchy.parent_of(doc, group["id"], role)
            for message in messages:
                if message.get("to") != up or message.get("tag") not in triggers:
                    continue
                _escalate_once(message)
                break

    blocked_message = next(
        (m for m in messages if m.get("tag") == "BLOCKED"), None
    )
    if blocked_message is not None:
        note = (blocked_message.get("text") or "").strip()[:200]
        doc_now = store.load(data_path)
        busy = _waiting_members(doc_now, group["id"], role)
        if busy:
            # 目标还在跑：不能判阻塞，等它完成后再核。
            store.set_member_state(
                data_path, group["id"], role, "working",
                f"等待 {'、'.join(busy)} 完成",
            )
            store.append_message(
                data_path, group["id"], "cto", "user",
                f"（编排器）{role} 报告阻塞，但 {'、'.join(busy)} 正在执行，"
                "先不判阻塞，等其完成后再核。",
                tag="ACTION",
            )
            store.append_audit(data_path, {
                "event": "blocked_deferred", "group": group["id"],
                "role": role, "busy": busy,
            })
            blocked_message = None
    if blocked_message is not None:
        note = (blocked_message.get("text") or "").strip()[:200]
        try:
            store.set_member_state(data_path, group["id"], role, "blocked", note)
        except Exception:
            pass
        if entity_task_id:
            try:
                tasks.update_task(data_path, entity_task_id, {"status": "blocked", "by": role})
            except store.StoreError:
                pass
            if "申请挂起" in (blocked_message.get("text") or ""):
                try:
                    todo = store.mutate(
                        data_path,
                        lambda fresh: todos.request_suspend_in_doc(
                            fresh, entity_task_id, note, role
                        ),
                    )
                    store.append_audit(data_path, {
                        "event": "task.suspend_request", "task": entity_task_id,
                        "group": group["id"], "by": role, "todo": todo.get("id"),
                    })
                except Exception:
                    pass
        if role != "cto":
            _notify(data_path, group["id"], role, f"报告阻塞：{note}", doc=doc)
            _escalate(
                data_path, group, role,
                f"{role} 报告阻塞：{note}\n"
                "请决定：换人 / 缩小范围 / 给资源，三选一，不要原样重派。",
                doc,
            )
        store.append_audit(data_path, {
            "event": "blocked", "group": group["id"], "role": role,
            "task": task_id, "note": note,
        })

    if role == "cto":
        for message in messages:
            if message.get("tag") == "HIRE":
                _route_hire(data_path, group, message)
        memory_parts = [
            f"{message.get('tag')}: {message.get('text')}"
            for message in messages
            if message.get("tag") in ("UNDERSTAND", "PLAN", "RESULT", "ASSIGN", "HIRE", "CLARIFY")
        ]
        if memory_parts:
            try:
                store.add_cto_memory(data_path, {
                    "group": group["id"],
                    "groupTitle": group.get("title"),
                    "task": task_id or "",
                    "text": "\n".join(memory_parts)[:800],
                })
            except Exception:
                pass

    if hr_error is not None:
        store.append_message(
            data_path, group["id"], "cto", "user",
            f"角色卡不合规：{hr_error.message}（{hr_error.code}）。HR 请改完再出一次。",
            tag="ESCALATE",
        )

    store.append_audit(data_path, {
        "event": "run",
        "group": group["id"],
        "role": role,
        "task": task_id,
        "model": model,
        "provider": result.get("provider"),
        "route": {"tier": tier, "reason": route_reason, "from": base_model, "to": model},
        "reasoningEffort": effort,
        "requests": max(1, total_requests),
        "session": result.get("sessionId"),
        "tags": [m.get("tag") for m in messages],
        "dispatched": dispatched,
        "redirects": redirects,
    })
    return {
        "messages": messages,
        "message": messages[-1],
        "tag": messages[-1].get("tag"),
        "sessionId": result["sessionId"],
        "usage": result.get("usage"),
        "requests": max(1, total_requests),
        "model": model,
        "log": result.get("log"),
        "dispatched": dispatched,
        "redirects": redirects,
        "taskErrors": task_errors,
        "quota": quota_state(),
    }


UNTAGGED_NEGATIVE = (
    "不写", "不能", "无法", "做不了", "做不到", "不该", "不应该",
    "阻塞", "卡住", "等 commit", "未提交", "转交", "转呈",
)


def _json_payload(text: str):
    """从模型输出里取 JSON：允许 ```json 围栏、前后说明、首个 JSON 对象/数组。

    组长常把 TASK 写成「{...JSON...}\\n\\n提交后我评审…」，整段 json.loads 会失败；
    这里只取第一个完整 JSON，忽略后面的自然语言。
    """
    raw = str(text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.S | re.I)
    if fenced:
        raw = fenced.group(1).strip()
    decoder = json.JSONDecoder()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    if raw[:1] in ("{", "["):
        # 顶层就是 JSON：只从开头解析。解析失败通常是 JSON 被截断/写坏，
        # 不能再往里捞（否则会把截断 JSON 里的内层 files 数组误当 payload）。
        try:
            value, _ = decoder.raw_decode(raw)
            return value
        except ValueError as exc:
            raise ValueError("no json payload") from exc
    for index, char in enumerate(raw):
        if char not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(raw[index:])
            return value
        except ValueError:
            continue
    raise ValueError("no json payload")


def _parse_eta(text: str) -> float | None:
    """把 ETA 解析成时间戳：支持 15m / 15分钟 / ISO 时间。"""
    raw = str(text or "").strip()
    match = re.search(r"(\d+)\s*(?:m|min|分钟|分)(?![a-z])", raw, re.I)
    if match:
        return time.time() + int(match.group(1)) * 60
    candidate = raw.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(candidate)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    except ValueError:
        return None


def _infer_untagged(role: str, segments: list[dict[str, Any]],
                    doc: dict[str, Any], group_id: str) -> list[dict[str, Any]]:
    """模型常把说明写成「@某人 …」却不给标签；没有标签等于没发出去。

    这里兜底：以 @角色 开头的无标签发言，按内容推断成 CLARIFY 或 BLOCKED，
    并在正文标注，避免组长的“我不写代码/我卡住了”被静默丢掉。
    """
    out: list[dict[str, Any]] = []
    for segment in segments:
        text = str(segment.get("text") or "").strip()
        if segment.get("tag") or not text.startswith("@"):
            out.append(segment)
            continue
        match = re.match(r"@([A-Za-z0-9_\-\u4e00-\u9fff]+)", text)
        target = hierarchy.resolve_target(doc, group_id, match.group(1)) if match else None
        if not target:
            out.append(segment)
            continue
        tag = "BLOCKED" if any(key in text for key in UNTAGGED_NEGATIVE) else "CLARIFY"
        out.append({
            **segment,
            "tag": tag,
            "to": target,
            "text": f"（原发言无标签，已按 {tag} 处理）{text}",
        })
    return out


def _normalize_targets(doc: dict[str, Any], segments: list[dict[str, Any]],
                       group_id: str | None = None) -> list[dict[str, Any]]:
    """把 @ 到不存在的角色的段落降级为 CLARIFY，别让整次运行 500/静默丢。

    给了 group_id 时先按「角色 id / 角色名 / 中文别名（组长、PM、QA…）」解析一遍。
    """
    cards = store.all_role_cards(doc)
    names = "、".join(
        sorted(role for role, card in cards.items()
               if role != "user" and card.get("active", True) is not False)
    )
    result: list[dict[str, Any]] = []
    for segment in segments:
        target = segment.get("to")
        resolved = target
        if target and target not in cards and group_id:
            resolved = hierarchy.resolve_target(doc, group_id, target)
        if resolved and resolved not in cards:
            result.append({
                "tag": "CLARIFY",
                "to": "user",
                "text": f"没有这个角色：@{target}。可用角色：{names}（编排器补记）",
            })
        elif resolved != target:
            result.append({**segment, "to": resolved})
        else:
            result.append(segment)
    return result


def _prepare_hr_result(
    data_path: str | Path,
    group: dict[str, Any],
    doc: dict[str, Any],
    instruction: str,
    text: str,
    segments: list[dict[str, Any]],
) -> store.StoreError | None:
    """解析 HR 输出：ROLE_CARD 入库待批，RECOMMEND 变成结构化推荐。"""
    error: store.StoreError | None = None
    try:
        payload = talent.parse_role_card(text)
    except store.StoreError as exc:
        return exc
    if payload is not None:
        try:
            # 待批的卡也要占 id：两张同专精的卡先后出，不能撞成同一个 id
            roles = store.all_role_cards(doc)
            for hire in doc.get("hires") or []:
                pending = hire.get("card")
                if hire.get("state") == "pending" and isinstance(pending, dict) and pending.get("id"):
                    roles.setdefault(pending["id"], pending)
            card = talent.validate_card(roles, payload)
            hire = store.record_hire(data_path, group["id"], instruction, card)
        except store.StoreError as exc:
            error = exc
        else:
            for segment in segments:
                if segment.get("tag") == "ROLE_CARD":
                    segment["text"] = (
                        f"角色卡：{card['name']}（{card['id']}），"
                        f"{card['industry']}/{card['family']}/{card['specialty']}；"
                        f"hireId={hire['id']}，等 BOSS 批准。"
                    )
    recommend = talent.parse_recommend(text)
    role_id = recommend.get("roleId")
    if role_id:
        card = store.role_card(doc, role_id)
        if card and card.get("active", True) is not False:
            score = int(recommend.get("score") or 0)
            reasons = [recommend["reasons"]] if recommend.get("reasons") else []
            store.set_recommendation(data_path, group["id"], role_id, score, reasons)
            store.append_audit(data_path, {
                "event": "hire.recommend", "group": group["id"],
                "role": role_id, "score": score,
            })
            for segment in segments:
                if segment.get("tag") == "RECOMMEND":
                    segment["text"] = (
                        f"推荐 {card.get('name', role_id)}（{role_id}），匹配度 {score or '—'} 分；"
                        "等 BOSS 决定「就用他 / 换一个」。"
                    )
    return error


def _annotate_matches(doc: dict[str, Any], matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给检索结果补上「是不是组长」，HR 才能判断推荐的人岗位对不对。"""
    leads = {team.get("leadId") for team in doc.get("teams") or []}
    for match in matches:
        match["isLead"] = match.get("roleId") in leads
    return matches


def _hire_matches(doc: dict[str, Any], text: str) -> list[dict[str, Any]]:
    """从 CTO 的招聘 ASSIGN 里尽量抽出行业/职能，给 HR 备好候选检索结果。"""
    cards = store.all_role_cards(doc)
    need: dict[str, str] = {}
    found = re.search(r"行业\s*[:：=]?\s*([A-Za-z_\-]+)", text or "")
    if found:
        need["industry"] = found.group(1)
    found = re.search(r"职能\s*[:：=]?\s*([A-Za-z_\-]+)", text or "")
    if found:
        need["family"] = found.group(1)
    if not need:
        return []
    return _annotate_matches(doc, talent.search(cards, need))


def _hire_instruction(doc: dict[str, Any], text: str) -> str:
    """CTO → HR 的招聘指令：把服务端检索结果补进去（不重新解析 BOSS 原话）。"""
    matches = _hire_matches(doc, text)
    parts = [f"CTO 的招聘需求：\n{text}"]
    if matches:
        parts.append(
            "服务端检索结果（已算好，供你判断，不要重复检索）：\n"
            + json.dumps(matches, ensure_ascii=False)
        )
    parts.append(
        "招聘规则：需求必须已由 CTO 理解并补全（行业/岗位/技能/职责/交付物/验收）；"
        "若信息不足，先 CLARIFY 列出缺失字段，不要直接 RECOMMEND/ROLE_CARD。"
        "有 ≥70 分且岗位匹配就 RECOMMEND；没有就出 ROLE_CARD；信息不够就 CLARIFY。"
    )
    return "\n\n".join(parts)


def _route_hire(data_path: str | Path, group: dict[str, Any], message: dict[str, Any]) -> None:
    """CTO 在项目群发 HIRE：转人才中心，不在项目群弹卡片。"""
    info = talent.parse_hire_line(message.get("text") or "")
    if not info.get("industry") or not info.get("family"):
        store.append_message(
            data_path, group["id"], "cto", "user",
            "HIRE 缺少 industry/family，先补全（示例：HIRE: industry=iot; family=backend; "
            "specialty=vision; need=…; for=T-12）",
            tag="CLARIFY",
        )
        return
    need = {key: info[key] for key in ("industry", "family", "specialty", "seniority") if info.get(key)}
    doc = store.load(data_path)
    matches = _annotate_matches(doc, talent.search(store.all_role_cards(doc), need))
    hr_group = store.ensure_hr_group(data_path, str(VC_ROOT / "docs" / "company" / "roles"))
    instruction = (
        f"CTO 在项目群提出缺人：\n{message.get('text')}\n\n"
        "服务端检索结果（已按权重算好，不要重复检索）：\n"
        + json.dumps(matches, ensure_ascii=False)
        + "\n\n招聘规则：需求必须已由 CTO 理解并补全（行业/岗位/技能/职责/交付物/验收）；"
        "若 HIRE 只是原样转述 BOSS 的话，先 CLARIFY 列出缺失字段，不要直接 RECOMMEND/ROLE_CARD。"
        "\n如果最高分 ≥70：输出 RECOMMEND；否则按 HIRE 行的行业/职能/专精出 ROLE_CARD。"
        "\n检索结果里 isLead=true 的是组长；需求要组员时他不算合适候选，按上一条出 ROLE_CARD。"
        "\n若需求明确要「再来一个 / 复制一个」同专精的人（不是补空缺）：即使有 ≥70 分候选也直接出 ROLE_CARD，"
        "行业/职能/专精照实写，系统会自动给 id 加序号；不要自造专精。"
    )
    assign = store.append_message(
        data_path, hr_group["id"], "cto", "hr", instruction, tag="ASSIGN"
    )
    enqueue_role(data_path, hr_group["id"], "hr", instruction, assign["id"], priority=1)
    store.append_message(
        data_path, group["id"], "cto", "user",
        f"已转人才中心（{assign['id']}），HR 检索后会在那边给结论。",
        tag="ACK",
    )
    store.append_audit(data_path, {
        "event": "hire.request", "from": "cto", "group": group["id"],
        "task": assign["id"], "need": need,
    })


def start_hire(data_path: str | Path, group_id: str, text: str) -> dict[str, Any]:
    """BOSS 在人才中心提需求：服务端先检索，再把结果交给 HR。"""
    doc = store.load(data_path)
    need, missing = talent.parse_need(text)
    if not need.get("family") and not need.get("specialty"):
        # 交 CTO 会话判断：招人就补全后派 HR，闲聊就正常对话（不再固定 CLARIFY）
        prompt = (
            f"BOSS 在人才中心说：\n{text}\n\n"
            "先判断意图：\n"
            "1) 招人：结合行业理解把 BOSS 的想法补全为招聘需求"
            "（行业/岗位/技能/职责/交付物/验收），再派 HR；\n"
            "2) 不是招人：正常对话回答 BOSS，不要转 HR、不要套模板。\n"
            "只输出一段，按群聊标签规则。"
        )
        item = enqueue_role(data_path, group_id, "cto", prompt, priority=1)
        return {"task": None, "queue": item, "matches": [], "need": need}
    matches = _annotate_matches(doc, talent.search(store.all_role_cards(doc), need))
    instruction = (
        f"BOSS 的招聘需求（原文，需按规则理解后使用）：\n{text}\n\n"
        f"服务端检索结果（已算好，不要重复检索）：\n{json.dumps(matches, ensure_ascii=False)}\n"
        f"缺失字段：{missing or '无'}\n\n"
        "招聘规则：需求必须已由 CTO 理解并补全（行业/岗位/技能/职责/交付物/验收）；"
        "若只是原样转述或信息不足，先 CLARIFY 列出缺失字段，不要直接 RECOMMEND/ROLE_CARD。\n"
        "有 ≥70 分就推荐；没有就出 ROLE_CARD；信息不够就 CLARIFY。"
        "检索结果里 isLead=true 的是组长；需求要组员时他不算合适候选，出 ROLE_CARD。"
        "若需求明确要「再来一个 / 复制一个」同专精的人：直接出 ROLE_CARD，"
        "行业/职能/专精照实写，系统会自动给 id 加序号；不要自造专精。"
    )
    assign = store.append_message(data_path, group_id, "cto", "hr", instruction, tag="ASSIGN")
    item = enqueue_role(data_path, group_id, "hr", instruction, assign["id"], priority=1)
    store.append_audit(data_path, {
        "event": "hire.request", "from": "boss", "group": group_id,
        "task": assign["id"], "need": need, "missing": missing,
    })
    return {"task": assign["id"], "queue": item, "matches": matches, "need": need}


def onboard_role(data_path: str | Path, group_id: str, role_id: str, note: str = "") -> dict[str, Any]:
    """入职通告（发给 BOSS 看，全群可见），再由 CTO 按汇报链安排第一个任务。"""
    doc = store.load(data_path)
    card = store.role_card(doc, role_id)
    if not card:
        raise store.StoreError(f"角色不存在：{role_id}", 404, "ROLE_NOT_FOUND")
    up = hierarchy.parent_of(doc, group_id, role_id) or "cto"
    message = store.append_message(
        data_path, group_id, "cto", "user",
        f"入职：{card.get('name')}（{card.get('industry')}/{card.get('family')}/"
        f"{card.get('specialty')}），汇报给 @{up}。{note}".strip(),
        tag="ONBOARD", system=True,
    )
    try:
        enqueue_role(
            data_path, group_id, "cto",
            f"新同事 @{role_id}（{card.get('name')}）已入职，汇报给 @{up}。"
            f"请按汇报链把第一个任务交给 @{up}（ASSIGN @{up}: 任务…；验收：…），"
            "由它的直接上级派活；不要直接给组员派实现任务。",
            None, priority=1,
        )
    except store.StoreError:
        pass
    store.append_audit(data_path, {
        "event": "role.onboard", "group": group_id, "role": role_id,
    })
    return {"message": message, "role": card}


def run_role(
    data_path: str | Path,
    group_id: str,
    role: str,
    instruction: str,
    task_id: str | None = None,
    entity_task_id: str | None = None,
) -> dict[str, Any]:
    """同步版：等角色说完再返回（CLI / 测试用）。"""
    prepared = _validate(data_path, group_id, role, instruction)
    key = _reserve(data_path, group_id, role, task_id)
    _remember_chain(data_path, group_id, role, "role", instruction, task_id, task_id, 0, 1)
    try:
        return _execute(data_path, prepared["group"], role, prepared["instruction"], task_id,
                        prepared["member"], entity_task_id=entity_task_id)
    except Exception:
        store.set_member_state(data_path, group_id, role, "blocked", "运行失败，等 CTO 处理")
        raise
    finally:
        _finish(data_path, group_id, role, key)


def _thread_run(data_path: str | Path, group_id: str, role: str, instruction: str,
                task_id: str | None, member: dict[str, Any], key: str,
                attempts: int = 1, resumes: int = 0) -> None:
    try:
        result = _execute(data_path, store.find_group(store.load(data_path), group_id), role,
                          instruction, task_id, member)
        try:
            messages = (result or {}).get("messages") or []
            if _eta_from_messages(messages):
                _schedule_followup(
                    data_path, group_id, role, instruction, task_id or "",
                    task_id, messages, resumes=resumes, fallback=None, kind="role",
                )
        except Exception:
            pass
    except Exception as exc:  # 失败不抛给 HTTP，群里状态变「卡住了」
        if _is_transient_error(str(exc)) and attempts < 3:
            delay = min(300, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
            try:
                store.enqueue(
                    data_path, group_id, role, "role",
                    {"instruction": instruction, "taskId": task_id}, 2,
                    not_before=time.time() + delay, attempts=attempts + 1,
                )
                store.set_member_state(
                    data_path, group_id, role, "queued", f"provider 超时退避 {delay}s"
                )
                _notify(
                    data_path, group_id, role,
                    f"provider 超时（{str(exc)[:80]}）：{delay} 秒后自动重试"
                    f"（第 {attempts + 1} 次）。任务不丢。",
                )
                store.append_audit(data_path, {
                    "event": "provider_timeout", "role": role, "task": task_id,
                    "delay": delay, "attempt": attempts + 1, "kind": "role",
                })
                return
            except Exception:
                pass
        try:
            store.set_member_state(data_path, group_id, role, "blocked", f"运行失败：{exc}"[:120])
        except Exception:
            pass
    finally:
        _finish(data_path, group_id, role, key)


def start_role(
    data_path: str | Path,
    group_id: str,
    role: str,
    instruction: str,
    task_id: str | None = None,
    attempts: int = 1,
    resumes: int = 0,
) -> dict[str, Any]:
    """异步版：立刻返回，角色在后台跑，说完自己把话写进群。"""
    prepared = _validate(data_path, group_id, role, instruction)
    key = _reserve(data_path, group_id, role, task_id)
    _remember_chain(data_path, group_id, role, "role", instruction, task_id, task_id, 0, 1)
    thread = threading.Thread(
        target=_thread_run,
        args=(data_path, group_id, role, prepared["instruction"], task_id,
              prepared["member"], key, attempts, resumes),
        daemon=True,
    )
    thread.start()
    return {"accepted": True, "role": role, "taskId": task_id,
            "sessionId": prepared["member"].get("sessionId"), "quota": quota_state()}


_GROUP_TARGET_RE = re.compile(r"群\s*[:=]\s*([^\s，。；;、]+)")


def parse_group_target(text: str) -> str | None:
    """从 ASSIGN 正文里取跨群目标：`群:开发群` / `群=dev`。取不到返回 None。"""
    found = _GROUP_TARGET_RE.search(text or "")
    return found.group(1) if found else None


def _start_chain(
    data_path: str | Path,
    group_id: str,
    role: str,
    task_text: str,
    source_msg: str,
    entity_task_id: str | None = None,
) -> None:
    """（旧入口）直接起链；新代码应走 enqueue_chain + 调度器。"""
    enqueue_chain(data_path, group_id, role, task_text, source_msg, task_id=entity_task_id)


# ── M3.1 调度器：真队列 + 优先级 + 额度门控 ──────────────────────────────

_scheduler_started = False


def enqueue_chain(
    data_path: str | Path,
    group_id: str,
    role: str,
    task_text: str,
    source_msg: str,
    priority: int = 1,
    task_id: str | None = None,
) -> dict[str, Any]:
    item = store.enqueue(
        data_path, group_id, role, "chain",
        {"text": task_text, "source": source_msg, "taskId": task_id}, priority,
    )
    _ack_queued(data_path, group_id, role, source_msg)
    ensure_scheduler(data_path)
    return item


def enqueue_role(
    data_path: str | Path,
    group_id: str,
    role: str,
    instruction: str,
    task_id: str | None = None,
    priority: int = 2,
) -> dict[str, Any]:
    item = store.enqueue(
        data_path, group_id, role, "role",
        {"instruction": instruction, "taskId": task_id}, priority,
    )
    _ack_queued(data_path, group_id, role, task_id)
    ensure_scheduler(data_path)
    return item


def ensure_scheduler(data_path: str | Path) -> bool:
    """确保调度线程在跑（幂等）。重启后必须显式调用：

    调度线程只在「有人入队」时启动；服务重启后队列里可能还留着活，
    但线程已经随进程没了——不补这一下，BOSS 点「继续」只会改一个标志位，没人取队列。
    返回 True 表示本次新起了线程。
    """
    global _scheduler_started
    with _lock:
        if _scheduler_started:
            return False
        _scheduler_started = True
    threading.Thread(target=_scheduler_loop, args=(str(data_path),), daemon=True).start()
    return True


def _ensure_watchdog(data_path: str | Path) -> None:
    global _watchdog_started
    with _lock:
        if _watchdog_started:
            return
        _watchdog_started = True
    threading.Thread(target=_watchdog_loop, args=(str(data_path),), daemon=True).start()


def _watchdog_loop(data_path: str) -> None:
    while True:
        time.sleep(15)
        try:
            _watchdog_tick(data_path)
        except Exception:
            pass


def shutdown() -> int:
    """服务收到 Ctrl+C 时调用：不再起新活，并停掉还在跑的角色子进程。

    不杀的话它们会变成没人看的孤儿进程继续改工作区。下次启动时重启恢复会把这些
    中断的链路重新排队，BOSS 点「继续」即可续跑。返回停掉的进程数。
    """
    global _stopping
    _stopping = True
    with _lock:
        live = list(_live.items())
    for _run_id, process in live:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True, text=True,
            )
            process.kill()
        except Exception:
            pass
    return len(live)


def reap_orphans(pids: list[int]) -> list[int]:
    """重启后清理上一进程留下的角色子进程。

    服务被强杀时，dsh 子进程可能还在工作区里改文件；不杀掉的话，重新排队后
    新旧两条链路会同时改同一批文件。只杀命令行里带 `--profile headless` 的
    （本运行时自己拉起的角色），避免 pid 复用时误伤别的进程。
    """
    killed: list[int] = []
    for raw in pids or []:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == os.getpid():
            continue
        try:
            probe = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
                ],
                capture_output=True, text=True, timeout=20,
            )
            command = (probe.stdout or "").strip()
            if "--profile" not in command or "headless" not in command:
                continue
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True
            )
            killed.append(pid)
        except Exception:
            continue
    return killed


def _iso_age_seconds(value: str | None, now: float) -> float:
    try:
        moment = datetime.fromisoformat(str(value or ""))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, now - moment.timestamp())
    except ValueError:
        return 0.0


def _stall_scan(data_path: str | Path) -> None:
    """群完全空闲、队列为空时巡检未收尾任务（每 10 分钟以上才提醒，且同一任务 30 分钟冷却）。"""
    global _last_stall_scan
    now = time.time()
    if now - _last_stall_scan < 60:
        return
    _last_stall_scan = now
    try:
        doc = store.load(data_path)
    except Exception:
        return
    if (doc.get("settings") or {}).get("schedulerPaused") or doc.get("queue"):
        return
    for group in doc.get("groups") or []:
        gid = str(group.get("id") or "")
        members = group.get("members") or []
        if any(str(m.get("state")) in ("working", "thinking", "queued", "waiting")
               for m in members):
            continue
        messages = group.get("messages") or []
        last_msg = messages[-1] if messages else {}
        if _iso_age_seconds(last_msg.get("ts"), now) < STALL_IDLE_SECONDS:
            continue
        candidates = []
        for task in doc.get("tasks") or []:
            if task.get("groupId") != gid:
                continue
            if task.get("status") not in ("running", "blocked", "review", "qa", "merge"):
                continue
            meta = task.get("meta") or {}
            nudged = float(meta.get("stallNudgeTs") or 0)
            if nudged and now - nudged < STALL_NUDGE_COOLDOWN:
                continue
            if _iso_age_seconds(task.get("updatedAt"), now) < STALL_IDLE_SECONDS:
                continue
            candidates.append(task)
        if not candidates:
            continue
        task = candidates[-1]
        idle_min = int(_iso_age_seconds(last_msg.get("ts"), now) // 60)
        snippet = (last_msg.get("text") or "")[:200].replace("\n", " ")
        reason = ""
        review = task.get("review") or {}
        if review.get("decision") == "changes" and review.get("comments"):
            reason = "最近一次评审 changes：" + str(review.get("comments")[0])[:200]
        else:
            reason = f"最后一条群消息（{last_msg.get('from', '?')}→{last_msg.get('to', '?')}）：{snippet}"
        try:
            _notify_task_lead(
                data_path, task,
                f"巡检：{task['id']}（{str(task.get('title') or '')[:40]}）停在 {task.get('status')}，"
                f"owner 空闲、队列为空、群内已 {idle_min} 分钟无新消息。请确认继续/返工/取消；"
                f"卡住或失败原因：{reason}",
            )
        except Exception:
            pass
        try:
            def mark(doc2):
                current = next((x for x in doc2.get("tasks") or []
                                if x.get("id") == task["id"]), None)
                if current is not None:
                    current.setdefault("meta", {})["stallNudgeTs"] = now
                return None
            store.mutate(data_path, mark)
            store.append_audit(data_path, {
                "event": "stall.nudge", "group": gid, "task": task["id"],
                "status": task.get("status"),
            })
        except Exception:
            pass


ESCALATION_ACK_TIMEOUT = 15 * 60
ESCALATION_REMIND_MAX = 2


def _ack_escalations(data_path: str | Path, group_id: str, role: str) -> int:
    """被转交的上级已经跑过一轮 → 标记已接手，不再发超时提醒。"""
    payload: dict[str, Any] = {}

    def fn(doc: dict[str, Any]) -> int:
        acked = 0
        for task in doc.get("tasks") or []:
            if task.get("groupId") != group_id or task.get("kind") != "analysis":
                continue
            meta = task.get("meta") or {}
            if meta.get("escalatedTo") != role or meta.get("escalationAcknowledgedTs"):
                continue
            meta["escalationAcknowledgedTs"] = time.time()
            task["meta"] = meta
            acked += 1
        payload["acked"] = acked
        return acked

    store.mutate(data_path, fn)
    return int(payload.get("acked") or 0)


def _escalation_reminders(data_path: str | Path) -> list[str]:
    """上级收到转交后长时间无动作：按任务给上级补一条提醒，最多 2 次。"""
    doc = store.load(data_path)
    now = time.time()
    reminded: list[str] = []
    for task in doc.get("tasks") or []:
        if task.get("kind") != "analysis":
            continue
        meta = task.get("meta") or {}
        target = str(meta.get("escalatedTo") or "")
        if not target or meta.get("escalationAcknowledgedTs"):
            continue
        count = int(meta.get("escalationReminderCount") or 0)
        if count >= ESCALATION_REMIND_MAX:
            continue
        last = float(meta.get("escalationReminderAt") or meta.get("escalatedTs") or 0)
        if last and now - last < ESCALATION_ACK_TIMEOUT:
            continue
        if not target or target == "user":
            continue
        group_id = str(task.get("groupId") or "")
        try:
            if not store.is_role(doc, target):
                continue
            text = (
                f"【待确认提醒】此前收到的交付（任务 {task['id']}）还没有处理回执。"
                "请核验后回复对应角色，或回 RESULT 交给 BOSS；不要重复执行已完成的工作。"
            )
            msg = store.append_message(
                data_path, group_id, "cto", target, text, tag="ASSIGN", system=True
            )
            enqueue_role(data_path, group_id, target, text, msg["id"], priority=1)
            def fn(fresh: dict[str, Any]) -> None:
                for item in fresh.get("tasks") or []:
                    if item.get("id") != task.get("id"):
                        continue
                    m = item.setdefault("meta", {})
                    m["escalationReminderCount"] = count + 1
                    m["escalationReminderAt"] = now
                    return None
                return None
            store.mutate(data_path, fn)
            store.append_audit(data_path, {
                "event": "escalation.remind", "group": group_id,
                "task": task.get("id"), "to": target, "count": count + 1,
            })
            reminded.append(str(task.get("id") or ""))
        except Exception:
            continue
    return reminded


def _watchdog_tick(data_path: str) -> list[dict[str, Any]]:
    try:
        reconcile.reconcile(data_path)
    except Exception:
        pass
    try:
        _escalation_reminders(data_path)
    except Exception:
        pass
    try:
        _stall_scan(data_path)
    except Exception:
        pass
    try:
        governance.activate_ready_meetings(data_path)
    except Exception:
        pass
    actions = runs.tick(data_path)
    handled: list[dict[str, Any]] = []
    for action in actions:
        run_id = action["runId"]
        state = action.get("state") or "hung"
        process = _live.get(run_id)
        if process is not None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                )
                process.kill()
            except Exception:
                pass
        message = (
            f"运行 {run_id} 被判定为 {state}"
            f"（{action.get('silentMs', 0) // 1000}s 无事件），已中止；"
            "现场保留，可重试或缩小任务。"
        )
        runs.mark_interrupted(data_path, run_id, state, message)
        task_id = action.get("taskId")
        if task_id:
            try:
                doc = store.load(data_path)
                task = tasks.find_task(doc, task_id)
                if task.get("status") in ("running", "review", "qa"):
                    tasks.update_task(data_path, task_id, {
                        "status": "paused",
                        "by": "system",
                        "pause": {
                            "code": "RUN_HUNG" if state == "hung" else "RUN_LOOPING",
                            "runId": run_id,
                            "message": message,
                        },
                    })
            except store.StoreError:
                pass
        try:
            group_id = action.get("groupId")
            if group_id:
                store.append_message(
                    data_path, group_id, "cto", "user", message, tag="ESCALATE"
                )
        except store.StoreError:
            pass
        store.append_audit(data_path, {
            "event": f"run.{state}", "run": run_id, "group": action.get("groupId"),
            "task": task_id, "silentMs": action.get("silentMs"),
        })
        handled.append(action)
    return handled


def _scheduler_loop(data_path: str) -> None:
    while True:
        time.sleep(1.2)
        try:
            _scheduler_tick(data_path)
        except Exception:
            pass


def _scheduler_tick(data_path: str) -> None:
    if _stopping:
        return
    doc = store.load(data_path)
    if (doc.get("settings") or {}).get("schedulerPaused"):
        return
    if not doc.get("queue"):
        return
    with _lock:
        if len(_running) >= MAX_CONCURRENT:
            return
    head = _queue_head(doc)
    if head is not None:
        try:
            head_member = next(
                (
                    m for m in store.find_group(doc, head["groupId"]).get("members") or []
                    if m.get("role") == head.get("role")
                ),
                None,
            )
            if head_member is not None and head_member.get("state") == "in_meeting":
                return
        except store.StoreError:
            pass
    if _quota_left() <= 0:
        # 免费模型的每分钟额度用完了：只有队列里排最前的活也是免费模型时才等；
        # 付费模型不占额度，照常放行。
        if head is None or _is_free_model(doc, store.role_model(doc, head["role"])):
            return
    item = store.dequeue_next(data_path)
    if item is None:
        return
    key = f"{item['groupId']}:{item['role']}"
    with _lock:
        if key in _running:
            # 同角色在跑：放回队列（保持原优先级），等它结束
            store.enqueue(
                data_path, item["groupId"], item["role"], item["kind"],
                item["payload"], item["priority"],
            )
            return
        _running.add(key)
        _workspace_epochs[item["groupId"]] = _workspace_epochs.get(item["groupId"], 0) + 1
    threading.Thread(
        target=_run_queue_item, args=(data_path, item, key), daemon=True
    ).start()


def _run_queue_item(data_path: str, item: dict[str, Any], key: str) -> None:
    try:
        if item["kind"] == "chain":
            payload = item["payload"]
            if payload.get("autoResume") and payload.get("taskId"):
                try:
                    auto_task = tasks.find_task(store.load(data_path), payload["taskId"])
                    if auto_task.get("status") in tasks.TERMINAL:
                        with _lock:
                            _running.discard(key)
                        return
                except store.StoreError:
                    pass
            _chain_run(
                data_path, item["groupId"], item["role"],
                payload.get("text", ""), payload.get("source", "任务"), key,
                attempts=int(item.get("attempts", 1)),
                task_id=payload.get("taskId"),
                resumes=int(payload.get("resumes") or 0),
            )
        else:
            with _lock:
                _running.discard(key)
            payload = item["payload"]
            if payload.get("autoResume") and payload.get("taskId"):
                try:
                    auto_task = tasks.find_task(store.load(data_path), payload["taskId"])
                    if auto_task.get("status") in tasks.TERMINAL:
                        return
                except store.StoreError:
                    pass
            start_role(
                data_path, item["groupId"], item["role"],
                payload.get("instruction", ""), payload.get("taskId"),
                attempts=int(item.get("attempts", 1)),
                resumes=int(payload.get("resumes") or 0),
            )
    except RuntimeErrorBusy as exc:
        # 额度/并发挡住：出队已经发生，放回队列等下一分钟，别把活丢了
        with _lock:
            _running.discard(key)
        _requeue_item(data_path, item, str(exc))
    except Exception as exc:
        with _lock:
            _running.discard(key)
        try:
            store.append_audit(data_path, {
                "event": "queue.error", "group": item.get("groupId"),
                "role": item.get("role"), "kind": item.get("kind"),
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            })
        except Exception:
            pass


def _requeue_item(data_path: str, item: dict[str, Any], reason: str) -> None:
    attempts = int(item.get("attempts", 1))
    delay = min(300, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
    try:
        store.enqueue(
            data_path, item["groupId"], item["role"], item["kind"],
            item["payload"], item["priority"],
            not_before=time.time() + delay, attempts=attempts + 1,
        )
        store.set_member_state(
            data_path, item["groupId"], item["role"], "queued", f"退避 {delay}s 后重试"
        )
        _notify(
            data_path, item["groupId"], item["role"],
            f"被额度/并发挡住：{reason}。{delay} 秒后自动重试（第 {attempts + 1} 次）。任务不丢。",
        )
    except Exception:
        pass


def _is_transient_error(text: str) -> bool:
    """provider/网络的瞬时错误：超时、连接重置、5xx、限流。"""
    lower = (text or "").lower()
    return any(marker in lower for marker in (
        "429", "rate limit", "too many requests", "timed out", "timeout",
        "etimedout", "econnreset", "connection reset", "502", "503", "504",
        "overloaded", "upstream", "限流",
    ))


def cto_instruction(task_text: str, step: int, steps_limit: int, project_facts: str) -> str:
    """CTO 每一步的指令：先分清「闲聊/问进度」和「新需求」，回答只依据项目事实。"""
    return (
        f"BOSS 的话：{task_text}\n"
        f"这是第 {step} 步（最多 {steps_limit} 步，禁止 subagent/workflow，禁止自己分析代码库）。\n"
        "先判断 BOSS 这句话是哪一类（只选一类）：\n"
        "A) 闲聊 / 问进度 / 问情况 / 问某个东西是什么 / 让你解释 → "
        "只输出一行 ANSWER: <直接回答，≤150 字>；禁止 ASSIGN/PLAN/HIRE，禁止派活，"
        "禁止说“我去安排”。答案只能来自下面的「项目事实」，事实里没有就直说“我这边没有这个记录”。\n"
        "B) 新需求 / 要改东西 / 要排期 / 要人 → 按协议：不清晰只输出 CLARIFY（≤2 问）；"
        "已理解就 UNDERSTAND + PLAN + ASSIGN @pm。\n"
        "只要本轮已经发出 ASSIGN/PLAN/ANSWER，就到此结束，不要再输出 UNDERSTAND。\n"
        "等别人回执、等 BOSS 决定、等归属分配时，用 CLARIFY 或 BLOCKED 说明卡点，"
        "禁止连续 UNDERSTAND 空转。\n"
        "汇报链（BOSS 定的规矩，不许越级）：你只和 PM 说话；缺人 → HIRE 给 HR。\n"
        "需求不清、要 PRD/技术方案 → ASSIGN @pm；要评估拆解 → 也先 ASSIGN @pm，由 PM 转给组长。\n"
        "禁止直接 @组长 / @组员 / @QA（没有 PM 的群才可以直派组长）。\n"
        "不要写 PRD、不要替角色产出、不要编造结果。\n\n"
        "项目事实（编排器根据看板实时生成；回答 A 类问题时只能用这里的事实）：\n"
        + project_facts
    )


def _is_qa_protocol_text(text: str | None, task_id: str | None = None) -> bool:
    """QA 的验收/复验/终验流程（而不是普通 QA 杂活）判定，不再依赖单个关键词。"""
    qa_text = text or ""
    return bool(
        task_id
        or re.search(r"t-\d+", qa_text)
        or any(word in qa_text for word in ("验收", "复验", "终验", "自检", "ACCEPT"))
    )


def _referenced_task_id(doc: dict[str, Any], text: str, role: str | None = None) -> str | None:
    """从文本里找任务号；优先已存在、属于目标角色、处于待验收(qa)状态的任务，其次取最后一个。"""
    ids = re.findall(r"t-\d+", str(text or ""))
    if not ids:
        return None
    by_id = {str(item.get("id")): item for item in doc.get("tasks") or []}
    known = [(index, tid) for index, tid in enumerate(ids) if tid in by_id]
    if not known:
        return ids[-1]

    def score(pair: tuple[int, str]) -> tuple[int, int, int, int]:
        index, tid = pair
        task = by_id[tid]
        return (
            0 if role and task.get("owner") == role else 1,
            0 if task.get("status") == "qa" else 1,
            0 if task.get("status") not in tasks.TERMINAL else 1,
            -index,
        )

    return min(known, key=score)[1]


_ETA_INLINE_RE = re.compile(r"ETA\s*[:：]?\s*(\d+\s*(?:m|min|分钟|分))", re.I)
_PENDING_RESULT_RE = re.compile(
    r"(?:ETA\s*[:：]?\s*\d|预计\s*\d+\s*(?:m|min|分钟|分)|稍后|"
    r"等待.{0,12}(?:完成|回执|确认)|待.{0,12}(?:完成|回执|确认))",
    re.I,
)


def _eta_from_messages(messages: list[dict[str, Any]]) -> float | None:
    """本次输出里承诺的 ETA：ETA 标签，或正文里的 "ETA: 30m"。"""
    for message in messages or []:
        if message.get("tag") == "ETA":
            at = _parse_eta(message.get("text") or "")
            if at:
                return at
    for message in messages or []:
        found = _ETA_INLINE_RE.search(message.get("text") or "")
        if found:
            at = _parse_eta(found.group(1))
            if at:
                return at
    return None


def _task_owned_open(data_path: str | Path, task_id: str | None, role: str) -> bool:
    if not task_id:
        return False
    try:
        task = tasks.find_task(store.load(data_path), task_id)
    except store.StoreError:
        return False
    return (task.get("owner") == role
            and task.get("status") in ("queued", "running", "blocked", "paused", "failed"))


def _schedule_followup(
    data_path: str | Path, group_id: str, role: str, task_text: str,
    source_msg: str, task_id: str | None, messages: list[dict[str, Any]],
    resumes: int = 0, fallback: float | None = None, kind: str = "chain",
) -> float | None:
    """把「ETA 到了再继续」落成真正的队列项；返回计划时间。

    kind="chain"：原链是 _chain_run（指令在 payload.text）；
    kind="role"：原链是 start_role/_thread_run（指令在 payload.instruction）。
    """
    at = _eta_from_messages(messages)
    if at is None:
        if fallback is None:
            return None
        at = time.time() + fallback
    at = max(at, time.time() + 20)
    at = min(at, time.time() + 3600)
    if resumes >= AUTO_RESUME_MAX:
        try:
            _notify(
                data_path, group_id, role,
                f"自动续跑已达上限（{AUTO_RESUME_MAX} 次），任务 {task_id or source_msg} 仍未收尾；"
                "请上级/负责人接手或缩小范围。",
            )
            store.append_audit(data_path, {
                "event": "auto_resume.exhausted", "group": group_id,
                "role": role, "task": task_id or source_msg,
            })
        except Exception:
            pass
        return None
    try:
        doc = store.load(data_path)
        for item in doc.get("queue") or []:
            payload = item.get("payload") or {}
            if (item.get("groupId") == group_id and item.get("role") == role
                    and payload.get("taskId") == task_id
                    and payload.get("source") == source_msg
                    and payload.get("autoResume")):
                return None
        if kind == "role":
            payload = {"instruction": task_text, "source": source_msg, "taskId": task_id,
                       "resumes": resumes + 1, "autoResume": True}
        else:
            payload = {"text": task_text, "source": source_msg, "taskId": task_id,
                       "resumes": resumes + 1, "autoResume": True}
        store.enqueue(data_path, group_id, role, kind, payload, priority=2, not_before=at)
        ensure_scheduler(data_path)
        store.append_audit(data_path, {
            "event": "auto_resume.schedule", "group": group_id, "role": role,
            "task": task_id or source_msg, "resumes": resumes + 1,
            "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
        })
        return at
    except Exception:
        return None


def _after_chain_stop(
    data_path: str | Path, group_id: str, role: str, task_text: str,
    source_msg: str, task_id: str | None, messages: list[dict[str, Any]],
    resumes: int = 0, *, premature: bool = False,
) -> float | None:
    """链收尾时：有 ETA 就按 ETA 回来；阶段性 RESULT 但任务还没收尾，也给一次续跑。"""
    has_eta = _eta_from_messages(messages) is not None
    own_open = _task_owned_open(data_path, task_id, role)
    if has_eta:
        # 绑定任务但任务已交给别人（review/qa/merge…）：这条 ETA 是等别人的说明，不是自己欠的活。
        if task_id and not own_open:
            return None
        return _schedule_followup(
            data_path, group_id, role, task_text, source_msg, task_id, messages,
            resumes=resumes, fallback=None,
        )
    if premature and own_open:
        return _schedule_followup(
            data_path, group_id, role, task_text, source_msg, task_id, messages,
            resumes=resumes, fallback=AUTO_RESUME_DELAY,
        )
    return None


def _advance_qa_task_to_done(data_path: str | Path, task_id: str, by: str = "qa") -> bool:
    """QA 自己的复验任务：走合法状态机到 done（blocked/paused 也能走通）。"""
    from collections import deque

    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    start = str(task.get("status") or "")
    if start == "done":
        return True
    queue = deque([[start]])
    seen = {start}
    path = None
    while queue:
        path = queue.popleft()
        if path[-1] == "done":
            break
        for nxt in sorted(tasks.TRANSITIONS.get(path[-1], set())):
            # 这两条是 BOSS/系统保留状态，角色不能自己走进去（见 tasks.update_task
            # 的 TASK_PAUSE_SYSTEM_ONLY / TASK_SUSPEND_BOSS_ONLY），BFS 不能选这种
            # 看起来合法的路径，否则 set 遍历顺序不同会偶发走成 paused→…→done。
            if nxt in ("paused", "suspended") or nxt in seen:
                continue
            seen.add(nxt)
            queue.append(path + [nxt])
    if not path or path[-1] != "done":
        return False
    for nxt in path[1:]:
        try:
            tasks.update_task(data_path, task_id, {"status": nxt, "by": by})
        except store.StoreError:
            return False
    return True


def _task_merge_policy(task: dict[str, Any]) -> str:
    policy = str(task.get("mergePolicy") or "").strip()
    if policy in ("auto", "none"):
        return policy
    if task.get("kind") in ("implementation", "resolve") and task.get("owner") not in (
        "user", "cto", "pm", "qa", "hr", "dev-manager",
    ):
        return "auto"
    return "none"


def _notify_task_lead(data_path: str | Path, task: dict[str, Any], text: str,
                      tag: str = "ESCALATE") -> None:
    """把返工/失败信息交给技术负责人（研发经理），不打扰 BOSS。"""
    doc = store.load(data_path)
    try:
        group = store.find_group(doc, task["groupId"])
    except store.StoreError:
        return
    members = {str(m.get("role")) for m in group.get("members") or []}
    lead = str(task.get("leadId") or "").strip()
    if lead not in members:
        lead = "dev-manager" if "dev-manager" in members else ("pm" if "pm" in members else "")
    if not lead:
        return
    if lead == "cto":
        try:
            store.append_message(data_path, group["id"], "cto", "user", text,
                                 tag="ESCALATE", system=True)
        except store.StoreError:
            pass
        return
    try:
        sender = _assigner(doc, group["id"], lead)
        msg = store.append_message(data_path, group["id"], sender, lead, text,
                                   tag="ASSIGN", system=True)
        enqueue_role(data_path, group["id"], lead, text, msg["id"], priority=1)
    except Exception:
        pass


def _recover_task_branch(data_path: str | Path, task_id: str) -> bool:
    """任务没有记录提交、但 owner 已在角色分支上手工提交时，补偿记录可合并的提交。

    只接受两种情况：HEAD 的父提交正是当前基线；或基线..HEAD 中触碰认领文件的提交。
    """
    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    if (task.get("branch") or {}).get("commits"):
        return False
    group = store.find_group(doc, task["groupId"])
    workspace = str(group.get("workspace") or "")
    if not workspace or not task.get("files"):
        return False
    role = str(task.get("owner") or "")
    try:
        repo = worktrees.repo_of(workspace)
        task_mode = _task_worktree_mode(group)
        wt_path = (
            worktrees.task_worktree_path(repo, task_id)
            if task_mode else worktrees.worktree_path(repo, role)
        )
        if not Path(wt_path).is_dir():
            return False
        code, head, _ = worktrees._git(wt_path, ["rev-parse", "HEAD"])
        code2, base, _ = worktrees._git(workspace, ["rev-parse", "HEAD"])
        if code != 0 or code2 != 0:
            return False
        head, base = head.strip(), base.strip()
        if not head or head == base:
            return False
        commits: list[str] = []
        code3, parent, _ = worktrees._git(wt_path, ["rev-parse", f"{head}^"])
        if code3 == 0 and parent.strip() == base:
            commits = [head]
        else:
            code4, out, _ = worktrees._git(
                wt_path, ["log", "--format=%H", f"{base}..{head}", "--", *task["files"]]
            )
            if code4 == 0:
                commits = [line.strip() for line in out.splitlines() if line.strip()][::-1]
        if not commits:
            return False

        def fn(doc2: dict[str, Any]) -> None:
            current = tasks.find_task(doc2, task_id)
            branch = dict(current.get("branch") or {})
            branch["role"] = role
            if task_mode:
                branch["taskId"] = task_id
                branch["path"] = str(wt_path)
                branch["branch"] = worktrees.task_branch(task_id)
            branch["commits"] = commits
            branch["recovered"] = True
            current["branch"] = branch
            current["updatedAt"] = store.now_iso()
            return None

        store.mutate(data_path, fn)
        store.append_audit(data_path, {
            "event": "task.branch_recover", "task": task_id, "role": role,
            "commits": commits,
        })
        return True
    except Exception:
        return False


def _finish_after_qa_pass(data_path: str | Path, task_id: str, by: str = "qa") -> dict[str, Any]:
    """QA 通过后的收尾：代码任务自动合并（不再需要 BOSS 审批），其余任务直接 done。"""
    doc = store.load(data_path)
    task = tasks.find_task(doc, task_id)
    if task.get("status") != "merge":
        return {"skipped": True, "status": task.get("status")}
    policy = _task_merge_policy(task)
    if policy == "none":
        tasks.update_task(data_path, task_id, {"status": "done", "by": by})
        store.append_audit(data_path, {
            "event": "task.auto_done", "task": task_id, "group": task.get("groupId"),
            "by": by, "reason": "mergePolicy=none",
        })
        if task.get("kind") in ("implementation", "resolve") and task.get("files"):
            closure.mark_pending_receipt(
                data_path, task_id,
                "mergePolicy=none：QA 通过已记 done，收口入库证据等待系统核验",
            )
        _start_ready_dependents(data_path, task["groupId"])
        return {"done": True, "policy": policy}
    lead = str(task.get("leadId") or "dev-manager")
    try:
        _recover_task_branch(data_path, task_id)
        result = merge.auto_merge(data_path, task_id, by=lead)
    except store.StoreError as exc:
        try:
            cur = tasks.find_task(store.load(data_path), task_id)
            if cur.get("status") == "merge":
                tasks.update_task(data_path, task_id, {
                    "status": "running",
                    "merge": {"state": "failed", "error": str(exc.message)[:300]},
                })
        except store.StoreError:
            pass
        store.append_audit(data_path, {
            "event": "merge.auto_failed", "task": task_id, "group": task.get("groupId"),
            "code": exc.code, "reason": str(exc.message)[:300],
        })
        _notify_task_lead(
            data_path, task,
            f"{task_id} 自动合并失败：{exc.message}（{exc.code}）。任务已退回；"
            "请用 HANDOFF 派 owner 返工（不要新建同文件 TASK，无需 BOSS 审批）。",
        )
        return {"error": str(exc.message), "code": exc.code}
    if result.get("conflict"):
        files = list(result.get("files") or [])
        try:
            group = store.find_group(store.load(data_path), task["groupId"])
            worktrees.cherry_pick_abort(str(group.get("workspace") or ""))
        except Exception:
            pass
        try:
            tasks.update_task(data_path, task_id, {
                "status": "running",
                "merge": {"state": "failed", "error": "冲突文件：" + "、".join(files)},
            })
        except store.StoreError:
            pass
        store.append_audit(data_path, {
            "event": "merge.auto_conflict", "task": task_id, "group": task.get("groupId"),
            "files": files,
        })
        _notify_task_lead(
            data_path, task,
            f"{task_id} 自动合并冲突：{'、'.join(files) or '未知文件'}。任务已退回 running；"
            "请用 HANDOFF 派 owner 解决冲突并重新提交评审/验收（无需 BOSS 审批）。",
        )
        return {"conflict": True, "files": files}
    _start_ready_dependents(data_path, task.get("groupId"))
    return result


def _start_ready_dependents(data_path: str | Path, group_id: str) -> list[str]:
    """依赖任务完成后，自动启动等待中的 queued 任务。"""
    doc = store.load(data_path)
    started: list[str] = []
    for task in list(doc.get("tasks") or []):
        if task.get("groupId") != group_id or task.get("status") != "queued":
            continue
        deps = task.get("dependsOn") or []
        if not deps:
            continue
        ready = True
        for dep_id in deps:
            try:
                dep = tasks.find_task(doc, dep_id)
            except store.StoreError:
                ready = False
                break
            if dep.get("status") != "done":
                ready = False
                break
        if not ready:
            continue
        try:
            start_task(data_path, task["id"])
            started.append(task["id"])
        except Exception:
            continue
    return started


def _schedule_plan_retry(
    data_path: str | Path, group_id: str, role: str, task_text: str,
    source_msg: str, task_id: str | None, errors: list[str], resumes: int = 0,
) -> str | None:
    """TASK 落库失败（认领冲突/格式错等）→ 把原因回灌给组长/研发经理并自动重试。"""
    reason = "；".join(str(item) for item in (errors or []))[:800] or "TASK 未生成可执行任务"
    if resumes >= AUTO_RESUME_MAX:
        try:
            store.append_message(
                data_path, group_id, "cto", "user",
                f"{role} 的任务落库连续失败（自动重试 {resumes} 次），最后失败原因：{reason}。"
                "请 PM/研发经理接手处理（失败通知，不是合并审批）。",
                tag="ESCALATE", system=True,
            )
            store.append_audit(data_path, {
                "event": "plan_retry.exhausted", "group": group_id, "role": role,
                "task": task_id, "reason": reason,
            })
        except Exception:
            pass
        return None
    retry_text = (
        task_text
        + "\n\n【编排器自动重试】上次 TASK 没有落库，原因：" + reason
        + "\n请根据原因调整后重新输出 TASK（只补/改失败的部分，已经落库的不要重复；"
          "认领冲突先让上级释放或换不会冲突的文件；确实无法解决就输出 CLARIFY/BLOCKED 说明卡点），"
          "不要原样重发同一条 TASK。"
    )
    try:
        doc = store.load(data_path)
        for item in doc.get("queue") or []:
            payload = item.get("payload") or {}
            if (item.get("groupId") == group_id and item.get("role") == role
                    and payload.get("planRetry") and payload.get("source") == source_msg):
                return None
        store.enqueue(
            data_path, group_id, role, "chain",
            {"text": retry_text, "source": source_msg, "taskId": task_id,
             "resumes": resumes + 1, "planRetry": True},
            priority=2, not_before=time.time() + AUTO_RESUME_DELAY,
        )
        ensure_scheduler(data_path)
        store.append_audit(data_path, {
            "event": "plan_retry.schedule", "group": group_id, "role": role,
            "task": task_id, "reason": reason, "resumes": resumes + 1,
        })
        return retry_text
    except Exception:
        return None


def _chain_run(
    data_path: str | Path,
    group_id: str,
    role: str,
    task_text: str,
    source_msg: str,
    key: str,
    attempts: int = 1,
    task_id: str | None = None,
    resumes: int = 0,
) -> None:
    step = 0
    total_requests = 0
    try:
        doc_now = store.load(data_path)
        request_budget = int(
            store.merge_settings(doc_now).get("maxRequestsPerTask", MAX_REQUESTS_PER_TASK)
        )
        is_lead = bool(_lead_team(doc_now, group_id, role))
        is_qa_protocol = role == "qa" and _is_qa_protocol_text(task_text, task_id)
        protocol_role = role == "cto" or is_lead or is_qa_protocol
        steps_limit = 3 if (role == "cto" or is_lead) else MAX_STEPS
        _remember_chain(
            data_path, group_id, role, "chain", task_text, source_msg, task_id, 0, steps_limit
        )
        inbox_since = _max_seq(store.find_group(store.load(data_path), group_id))
        inbox_seen: set[str] = set()
        for step in range(1, steps_limit + 1):
            step_doc = store.load(data_path)
            if _is_free_model(step_doc, store.role_model(step_doc, role)):
                # 免费模型的额度不足会抛 RuntimeErrorBusy → 由调用方放回队列；付费模型不占额度
                _consume_quota()
            group = store.find_group(store.load(data_path), group_id)
            member = next((m for m in group["members"] if m["role"] == role), None)
            if member is None:
                raise RuntimeError("角色不在群里")
            inbox = _collect_inbox(data_path, group_id, role, inbox_since, inbox_seen)
            for item in inbox:
                inbox_seen.add(str(item.get("id")))
            store.set_member_state(
                data_path, group_id, role, "working", f"{source_msg} 第 {step} 步",
                step=step, max_steps=steps_limit,
            )
            _remember_chain(
                data_path, group_id, role, "chain", task_text, source_msg, task_id,
                step, steps_limit,
            )
            if role == "cto":
                project_facts = status.digest(store.load(data_path), group_id)
                instruction = cto_instruction(task_text, step, steps_limit, project_facts)
            elif is_lead:
                lead_label = "研发经理" if role == "dev-manager" else "组长"
                instruction = (
                    f"任务（{source_msg}）：{task_text}\n"
                    f"这是第 {step} 步（最多 {steps_limit} 步）。你是{lead_label}，只做协议：\n"
                    "- 不要修改任何文件，不要写实现代码，不要跑实现/构建命令；\n"
                    "- 只允许只读命令（git status/diff/log、列目录、读文档）来确认仓库与分支状态；\n"
                    "- 评估方案：不能完成就只输出 OBJECT 或 CLARIFY 说明缺什么；"
                    "需要 PM 改方案/改范围就 HANDOFF: @PM + 说明；\n"
                    "- 只给自己组成员派活；能完成：确认/创建 git 仓库与任务分支后，"
                    "一次性输出全部 TASK: {JSON} 行（最多 5 条），然后结束。\n"
                    "不要输出 ACTION / RESULT，不要反复检查同一件事。"
                )
            elif is_qa_protocol:
                instruction = (
                    f"任务（{source_msg}）：{task_text}\n"
                    f"这是第 {step} 步（最多 {steps_limit} 步）。你是 QA，做验收/起草标准：\n"
                    "- 起草验收标准：输出 ACCEPTANCE: 主题 + 每条（前置/操作/期望/证据），然后 HANDOFF: @PM 等确认；\n"
                    "- 你直接归 PM：验收标准/结论直接 @PM，不要经组长转呈，也不接组长的派活；\n"
                    "- 验收任务：先看任务证据，能复跑的命令复跑，然后输出 ACCEPT: pass 或 ACCEPT: fail + 证据；\n"
                    "- 不要改产品代码，不要替开发修 bug。"
                )
            else:
                instruction = (
                    f"任务（{source_msg}）：{task_text}\n"
                    f"这是第 {step} 步（最多 {steps_limit} 步）。只做一个小动作：读一个文件、改一处、或跑一次命令；"
                    "**最多 2 次工具调用**，做完立刻在群里同步，格式 ACTION: 做了什么 + 下一步打算（100 字以内）"
                    "或者 RESULT: 做完了 + 证据。不要一次把整件事做完，也不要连续读多个文件。"
                    "计划/ETA/下一步用 ACTION；RESULT 只用于任务真正完成。"
                )
            if inbox:
                instruction = (
                    "步间收到的新消息（先用一句话回应，不要现在开始做，它们已在队列里）：\n"
                    + "\n".join(
                        f"[{m.get('id')}] {m.get('from')}：{(m.get('text') or '')[:200]}"
                        for m in inbox
                    )
                    + "\n\n" + instruction
                )
            if step == steps_limit:
                if is_qa_protocol:
                    instruction += (
                        f"\n\n这是最后一步（{step}/{steps_limit}）：必须用 ACCEPT: pass 或 ACCEPT: fail"
                        "（或 CLARIFY / BLOCKED）收尾；不要只报计划或 ETA。"
                    )
                else:
                    instruction += (
                        f"\n\n这是最后一步（{step}/{steps_limit}）：必须用 RESULT / CLARIFY / BLOCKED 之一收尾；"
                        "不要再输出 UNDERSTAND、PLAN 或下一步计划。"
                    )
            nudge = _budget_nudge(step_doc, role, total_requests, request_budget)
            if nudge:
                instruction += nudge
            step_timeout = CTO_TIMEOUT if (role == "cto" or is_lead) else STEP_TIMEOUT
            try:
                result = _execute(
                    data_path, group, role, instruction, source_msg, member,
                    timeout=step_timeout, entity_task_id=task_id,
                )
            except RuntimeError as exc:
                text = str(exc).lower()
                if any(k in text for k in ("429", "rate limit", "too many requests", "限流", "quota")):
                    # 被 provider 限流：不判失败，按指数退避重新入队
                    delay = min(300, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
                    store.enqueue(
                        data_path, group_id, role, "chain",
                        {"text": task_text, "source": source_msg, "taskId": task_id}, 1,
                        not_before=time.time() + delay, attempts=attempts + 1,
                    )
                    store.set_member_state(
                        data_path, group_id, role, "queued", f"限流退避 {delay}s"
                    )
                    _notify(
                        data_path, group_id, role,
                        f"被限流/429：{delay} 秒后自动重试（第 {attempts + 1} 次）。任务不丢。",
                    )
                    store.append_audit(data_path, {
                        "event": "rate_limit", "role": role, "task": source_msg,
                        "delay": delay, "attempt": attempts + 1,
                    })
                    return
                if _is_transient_error(str(exc)):
                    # provider 超时/连接重置/5xx：不判任务失败，退避重排，避免一次网络抖动把任务打死
                    if attempts >= 3:
                        store.set_member_state(
                            data_path, group_id, role, "blocked",
                            f"provider 连续超时 {attempts} 次：{str(exc)[:80]}",
                        )
                        _notify(
                            data_path, group_id, role,
                            f"{attempts} 次 provider 超时/网络错误，任务先停下。"
                            "请决定：稍后重试 / 换人 / 缩小任务。",
                        )
                        store.append_audit(data_path, {
                            "event": "provider_timeout_exhausted", "role": role,
                            "task": source_msg, "attempts": attempts,
                        })
                        return
                    delay = min(300, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
                    store.enqueue(
                        data_path, group_id, role, "chain",
                        {"text": task_text, "source": source_msg, "taskId": task_id}, 1,
                        not_before=time.time() + delay, attempts=attempts + 1,
                    )
                    store.set_member_state(
                        data_path, group_id, role, "queued", f"provider 超时退避 {delay}s"
                    )
                    _notify(
                        data_path, group_id, role,
                        f"provider 超时（{str(exc)[:80]}）：{delay} 秒后自动重试"
                        f"（第 {attempts + 1} 次）。任务不丢。",
                    )
                    store.append_audit(data_path, {
                        "event": "provider_timeout", "role": role,
                        "task": source_msg, "delay": delay, "attempt": attempts + 1,
                    })
                    return
                if "超时" in str(exc):
                    # 超时不是任务失败：记一笔，接着做更小的一步（BOSS 要的是分步推进，不是限时完成）
                    _notify(
                        data_path, group_id, role,
                        f"第 {step} 步超时（{step_timeout}s）。下一步让它拆得更小："
                        "最多 2 次工具调用，做完立刻 ACTION，不要连续读多个文件。",
                    )
                    store.append_audit(data_path, {
                        "event": "step_timeout", "role": role, "task": source_msg, "step": step,
                    })
                    continue
                raise
            total_requests += int(result.get("requests", 1))
            if total_requests > request_budget:
                store.set_member_state(
                    data_path, group_id, role, "blocked",
                    f"预算用尽（{total_requests} 次请求）",
                )
                _notify(
                    data_path, group_id, role,
                    f"{source_msg} 已用掉 {total_requests} 次请求（上限 {request_budget}），"
                    "先停下。请决定：缩小范围 / 换人 / 放弃。",
                )
                store.append_audit(data_path, {
                    "event": "budget_exhausted", "role": role, "task": source_msg,
                    "requests": total_requests, "limit": request_budget,
                })
                return
            task_errors = result.get("taskErrors") or []
            if task_errors and (role == "pm" or _lead_team(store.load(data_path), group_id, role)):
                store.set_member_state(data_path, group_id, role, "idle", None)
                _schedule_plan_retry(
                    data_path, group_id, role, task_text, source_msg, task_id,
                    task_errors, resumes,
                )
                return
            last = result["messages"][-1]
            if role == "cto":
                # CTO 的协议是「一问 / 或 一安排」就结束；已经派出去活也算收尾，
                # 否则消息标签是 UNDERSTAND 时会继续空转，把 3 步上限耗尽。
                if last.get("tag") in ("CLARIFY", "RESULT", "ASSIGN", "ANSWER", "BLOCKED") or result.get("dispatched"):
                    store.set_member_state(data_path, group_id, role, "idle", None)
                    _after_chain_stop(data_path, group_id, role, task_text, source_msg,
                                      task_id, result.get("messages") or [], resumes)
                    return
                continue
            if is_lead or is_qa_protocol:
                # 组长/QA 协议型：出了 TASK / REVIEW / ACCEPT / OBJECT / CLARIFY 就收尾
                tags = {m.get("tag") for m in result["messages"]}
                if tags & {"TASK", "REVIEW", "ACCEPT", "ACCEPTANCE", "OBJECT", "CLARIFY", "BLOCKED", "HANDOFF"}:
                    store.set_member_state(data_path, group_id, role, "idle", None)
                    _after_chain_stop(data_path, group_id, role, task_text, source_msg,
                                      task_id, result.get("messages") or [], resumes)
                    return
                continue
            if last.get("tag") in ("RESULT", "BLOCKED"):
                idle_text = last.get("text") or ""
                premature = (last.get("tag") == "RESULT"
                             and bool(_PENDING_RESULT_RE.search(idle_text)))
                store.set_member_state(data_path, group_id, role, "idle", None)
                _after_chain_stop(data_path, group_id, role, task_text, source_msg,
                                  task_id, result.get("messages") or [], resumes,
                                  premature=premature)
                return
        # 步数用尽仍未收尾：有 ETA/名下任务未收尾就安排自动续跑
        _after_chain_stop(data_path, group_id, role, task_text, source_msg, task_id,
                          (result or {}).get("messages") or [], resumes, premature=True)
        # 如果还在等别人/别人 ETA 未到，先置等待，不判阻塞
        waiting = _waiting_members(store.load(data_path), group_id, role)
        if waiting:
            store.set_member_state(
                data_path, group_id, role, "waiting",
                f"步数用尽，等待 {'、'.join(waiting)} 完成/ETA",
            )
            store.append_audit(data_path, {
                "event": "steps_waiting", "group": group_id, "role": role,
                "waiting": waiting,
            })
            _notify(
                data_path, group_id, role,
                f"在 {source_msg} 上步数用尽，但 {'、'.join(waiting)} 仍在执行/ETA 未到；"
                "先置等待，不判阻塞，等其完成后继续。",
            )
            return
        store.set_member_state(
            data_path, group_id, role, "blocked", f"做了 {steps_limit} 步未收尾"
        )
        _notify(
            data_path, group_id, role,
            f"在 {source_msg} 上走了 {steps_limit} 步还没收尾。建议缩小范围或换人；"
            "已按 ETA/默认延迟安排自动续跑（有上限），到点仍无进展请上级接手。",
        )
    except RuntimeErrorBusy as exc:
        # 出队已经发生：放回队列（退避重试），消息里说的「留在队列」要算数
        try:
            delay = min(300, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
            store.enqueue(
                data_path, group_id, role, "chain",
                {"text": task_text, "source": source_msg, "taskId": task_id}, 1,
                not_before=time.time() + delay, attempts=attempts + 1,
            )
            store.set_member_state(
                data_path, group_id, role, "queued", f"{source_msg} 排队中（{delay}s 后重试）"
            )
            _notify(
                data_path, group_id, role,
                f"在第 {step} 步被额度/并发挡住：{exc}。"
                f"任务已放回队列，{delay} 秒后自动重试（第 {attempts + 1} 次）。",
            )
            store.append_audit(data_path, {
                "event": "busy_requeue", "role": role, "task": source_msg,
                "delay": delay, "attempt": attempts + 1,
            })
        except Exception:
            pass
    except Exception as exc:
        try:
            store.set_member_state(
                data_path, group_id, role, "blocked", f"第 {step} 步失败：{str(exc)[:110]}"
            )
            _notify(
                data_path, group_id, role,
                f"在第 {step} 步失败：{str(exc)[:200]}",
            )
        except Exception:
            pass
    finally:
        _forget_chain(data_path, group_id, role)
        with _lock:
            _running.discard(key)
            _workspace_epochs[group_id] = _workspace_epochs.get(group_id, 0) + 1
