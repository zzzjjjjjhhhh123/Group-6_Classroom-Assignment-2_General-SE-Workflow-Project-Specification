"""Tool-based implementation, independent verification, and bounded repair."""
from __future__ import annotations

import ast
import copy
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from executor import MAX_FILE_BYTES, _safe_relpath, _template_content, detect_project_kind, plan_task_file
from llm import IncompleteModelOutput, LLMError, LLMPaymentRequired, LLMTimeout
from local_workspace import file_path
from pipeline import _emit
import discussion_obs
import metrics
import product_checks
from requirements_workflow import ask
from config import SYNTAX_CHECK_TIMEOUT

TOOL_CALL_LIMIT = 18
TOOL_CONTINUATION_LIMIT = 6
REPAIR_PLAN_ATTEMPTS = 3
MAX_WORKER_CHECKS = 256
MAX_REPEATED_READS = 3
REVIEW_SOURCE_CHARS = 12_000
REVIEW_EVIDENCE_BATCH = 24
ACCEPTANCE_REPAIR_BATCH = 8
# 连续 N 轮审查：工作区摘要未变且问题指纹集合相同，即判定返工无实质进展，转 waiting 交人裁决。
REVIEW_STALL_LIMIT = 2
# 契约拒写熔断（F-1）：同一任务在单次调用内连续被契约拒绝 N 次，说明"任务目标"与"允许文件"互斥，
# 继续重试只会把工具预算烧在同一个拒绝上，因此直接终断本轮，交给返工编排重排或交人裁定。
SCOPE_BLOCK_LIMIT = 2
# 未授权跑命令的熔断（F-3）：没勾"允许运行项目命令和测试"时，Worker 会反复试 command，
# 表现和越界写入一样是空转。连续 N 次就直接转成"请求授权"，而不是耗光预算。
AUTHORIZATION_BLOCK_LIMIT = 2
# 返工总轮次上限（F-4）：人工答复会把 repair_until 重置为 cycle+2，等于允许无限续期。
# 这里给一个与"人类回答次数"无关的硬上限，避免 10 轮 8 轮地空转。
MAX_REPAIR_CYCLE = 6
# 阻断级问题（F-5）：这些必须修完才能交付；提示级问题才允许"带已知问题交付"由人放行。
# 判定口径放在 metrics 里与复盘/证据包共用，这里只做别名，避免两份清单各自漂移。
BLOCKING_REASONS = metrics.BLOCKING_REASONS
# 人工接管任务时登记的证据方法：文件必须真实存在，语义由接管人负责，复盘可区分人与模型。
HUMAN_CHECK_METHOD = "human_confirmed"
# 交付档位（ADR-007 S5）：demo=跑通即可、跳过签收；course=必须人工签收才写回与允许打包。
# 不再设 serious：它此前与 course 行为完全相同，只是标签不同，留着会让"更严格"变成假承诺。
GATE_PROFILES = ("demo", "course")
MAX_TAKEOVER_FILES = 200
PAUSE_REASON_DEFAULT = "用户暂停"
# 单任务产出预算（ADR-007 D3）：把"AI 能写多大"变成可判定的上限，而不是提示词里的请求。
MAX_TASK_FILES = 12
MAX_TASK_LOC = 800
# 测试基线（ADR-007 D5）：首次审查时冻结 tests/ 的内容，之后只允许新增，不允许修改或删除。
TESTS_PREFIX = "tests/"
# 上下文预算（ADR-007 S2）：单次注入字符上限，超限按层级丢弃。
MAX_CONTEXT_CHARS = 24000
# 首轮注入的规格节选上限；全文仍可用 read_spec 分页读取。
MAX_SPEC_INJECT = 12000
# 写入范围强制开关：默认开启；置 0 可在排障时退回到"只警告不拒绝"。
STRICT_SCOPE = (os.environ.get("SE_WORKFLOW_STRICT_SCOPE") or "1").strip().lower() not in ("0", "false", "no")
TOOL_ACTIONS = {"list", "read", "read_many", "read_spec", "write", "shell", "command", "criterion", "criteria", "finish", "blocked"}
READ_ACTIONS = ("list", "read", "read_many", "read_spec")


class ToolCallLimit(ValueError):
    pass


class InvalidAcceptanceCheck(ValueError):
    pass


class ScopeDeadEnd(ToolCallLimit):
    """契约与任务目标互斥（F-1）：连续被拒写后终断，不再续跑第二次。

    继承 ToolCallLimit 是为了复用"失败即进返工"的既有链路，但调用方必须区别对待：
    续跑只会重复同一批拒绝，等于继续烧预算。
    """


class AuthorizationDeadEnd(ToolCallLimit):
    """未授权跑命令导致的空转（F-3）：连续被拒后终断，转成"请求授权"。

    和 ScopeDeadEnd 一样不能续跑：没授权的情况下续跑只是再被拒一次。
    """


class WorkerFailure(ValueError):
    def __init__(self, error, transcript):
        super().__init__(str(error))
        self.reason = "tool_limit" if isinstance(error, ToolCallLimit) else "execution_error"
        if isinstance(error, ScopeDeadEnd):
            self.reason = "scope_dead_end"
        elif isinstance(error, AuthorizationDeadEnd):
            self.reason = "authorization_dead_end"
        if isinstance(error, LLMPaymentRequired):
            self.reason = "payment_required"
        elif isinstance(error, LLMTimeout):
            self.reason = "model_timeout"
        elif isinstance(error, InvalidAcceptanceCheck):
            self.reason = "invalid_acceptance_check"
        self.actions = [item["action"]["action"] if isinstance(item["action"]["action"], str)
                        and item["action"]["action"] in TOOL_ACTIONS else "unknown" for item in transcript]
        self.transcript = transcript


def _tools_context(state):
    return {"tool_call_limit": TOOL_CALL_LIMIT, "syntax_command": "syntax",
            "commands_authorized": state["allow_tests"],
            "allowed_project_commands": product_checks.available_executables() if state["allow_tests"] else []}


def add_product_verification(result, pipeline, cfg, web_product):
    tasks = result["tasks"]
    used_ids = {task["task_id"] for task in tasks}
    index = len(tasks) + 1
    while f"T-{index:02}" in used_ids:
        index += 1
    final_task = {
        "task_id": f"T-{index:02}", "title": "完整产品验收", "module": "交付", "kind": "test",
        "suggested_role": "qa", "estimate_days": 1, "priority": "P0", "status": "ready",
        "description": "汇总项目测试，验证从干净副本启动和真实业务行为，维护项目检查清单和启动说明。"
                       + ("使用真实浏览器完成页面、接口与数据联调。" if web_product else ""),
        "deliverable": "workflow-checks.json、项目验收脚本和 README.md",
        "acceptance_criteria": ["按启动说明准备并启动应用，关键业务操作通过"],
        "depends_on": [task["task_id"] for task in tasks],
        "source_refs": [{"req_id": req["req_id"], "section": req.get("section", ""),
                         "line": req.get("line", 0), "quote": req["text"]} for req in result["spec"]["requirements"]],
        "origin": "rule",
        "product_verification": True,
    }
    planned = pipeline.reorchestrate({**result, "tasks": [*tasks, final_task]}, cfg)
    if planned.get("ok"):
        planned["product_verification_id"] = final_task["task_id"]
    return planned


def start(spec_text, result, allow_tests=False, require_product_checks=False, web_product=False, gate_profile=None):
    spec = result["spec"]
    tasks = copy.deepcopy(result["tasks"])
    criteria = []
    for task in tasks:
        tid = task["task_id"]
        criteria.extend(_criterion(f"{tid}-AC{i}", tid, text, "plan", task.get("source_refs", []))
                        for i, text in enumerate(task["acceptance_criteria"], 1))
    criteria.extend(_criterion(f"SPEC-AC{i}", "", text, "spec", [])
                    for i, text in enumerate(spec["acceptance"], 1))
    # 冻结清单与流程一共用同一口径（discussion_obs.freeze_manifest）：strip 后哈希 + 字数 + 依赖引用，
    # 这样流程一产出的清单能被流程二直接复核，不会出现"两边各算一套哈希、互判漂移"（P0）。
    freeze = discussion_obs.freeze_manifest(spec_text, source="workflow-start")
    return {"status": "execute", "spec_text": spec_text, "spec_version": freeze["sha256"],
            "spec_freeze": freeze,
            "spec": spec, "tasks": tasks, "plan": result["plan"], "criteria": criteria, "checks": {},
            "cycle": 1, "batch": 0, "done": [], "issues": [], "history": [], "files": {}, "changes": {},
            "question": "", "answer": "", "allow_tests": allow_tests,
            "require_product_checks": require_product_checks, "web_product": web_product,
            "product_verification_id": result.get("product_verification_id"),
            "review_digest": "", "review_keys": [], "stall_rounds": 0,
            "paused": False, "pause_reason": "", "paused_at": "", "paused_batch": None,
            # 档位（ADR-007 S5）：demo 不要求签收，course 必须人工签收才放行写回与打包
            "gate_profile": gate_profile if gate_profile in GATE_PROFILES else "course",
            "signoff": None, "impact_scope": [],
            "takeovers": {}, "interactions": []}


def _criterion(identifier, tid, text, source, refs):
    return {"id": identifier, "task_id": tid, "text": text, "origin": source, "source_refs": refs,
            "method": "审查证据", "expected": text}


def _context(state, task=None):
    """按层级组织注入上下文（ADR-007 S2）：产品层 → 需求层 → 任务层 → 证据层。

    不再注入整份 `specification`（最大字符来源）；规格原文走 read_spec 分页按需读取，
    首轮另由 _run_worker 注入不超过 MAX_SPEC_INJECT 的节选。
    """
    spec = state["spec"]
    result = {"spec_version": state["spec_version"], "product": spec["product"], "goal": spec["goal"],
              "constraints": spec["constraints"], "acceptance": (spec.get("acceptance") or [])[:20],
              "issues": (state.get("issues") or [])[:10],
              "user_answer": state["answer"], "workspace_files": sorted(state["files"])[:200]}
    if task:
        refs = {ref["req_id"] for ref in task.get("source_refs", [])}
        result.update(task=task, requirements=[r for r in spec["requirements"] if r["req_id"] in refs],
                      criteria=[c for c in state["criteria"] if not c["task_id"] or c["task_id"] == task["task_id"]],
                      issues=[issue for issue in state["issues"] if issue.get("reason") != "model_timeout"
                              and (not issue["task_ids"] or task["task_id"] in issue["task_ids"])])
    else:
        result.update(requirements=spec["requirements"], criteria=state["criteria"])
    return result


def _context_chars(context):
    return len(json.dumps(context, ensure_ascii=False))


def _fit_context(state, context):
    """上下文预算（ADR-007 S2）：超过 MAX_CONTEXT_CHARS 就按层级丢弃，并留痕。

    丢弃顺序固定为 工作区文件清单 → 问题明细 → 需求正文截断，
    保证"产品/目标/约束/版本"这类判定依据永远最后被牺牲。
    统计写进 state["context_stats"]，由批次结束时统一发 context.budget 事件。
    """
    before = _context_chars(context)
    steps = []
    if before > MAX_CONTEXT_CHARS and context.get("workspace_files"):
        context["workspace_files"] = context["workspace_files"][:50]
        steps.append("workspace_files:50")
    if _context_chars(context) > MAX_CONTEXT_CHARS and context.get("workspace_files"):
        context["workspace_files"] = []
        steps.append("workspace_files:0")
    if _context_chars(context) > MAX_CONTEXT_CHARS and context.get("issues"):
        context["issues"] = [{key: value for key, value in issue.items() if key != "actions"}
                             for issue in context["issues"][-5:]]
        steps.append("issues:5")
    if _context_chars(context) > MAX_CONTEXT_CHARS and context.get("requirements"):
        context["requirements"] = [{**req, "text": str(req.get("text") or "")[:200]}
                                   for req in context["requirements"]]
        steps.append("requirements:200")
    for keep in (60, 20):
        if _context_chars(context) > MAX_CONTEXT_CHARS and isinstance(context.get("requirements"), list) \
                and len(context["requirements"]) > keep:
            context["requirements"] = context["requirements"][:keep]
            steps.append(f"requirements:{keep}")
    after = _context_chars(context)
    stats = state.setdefault("context_stats", {"calls": 0, "max_before": 0, "max_after": 0, "truncated": 0,
                                               "steps": [], "budget": MAX_CONTEXT_CHARS})
    stats["calls"] += 1
    stats["max_before"] = max(stats["max_before"], before)
    stats["max_after"] = max(stats["max_after"], after)
    if steps:
        stats["truncated"] += 1
        for step in steps:
            if step not in stats["steps"]:
                stats["steps"].append(step)
    return context


def _direct_downstream(tids, tasks):
    """只取一层下游：直接依赖这些任务的任务（ADR-007 S4 的影响域算法）。"""
    wanted = set(tids)
    return {task["task_id"] for task in tasks if wanted.intersection(task.get("depends_on") or [])}


def diff_view(state, limit=12, warnings=None):
    """L2 汇总层（ADR-007 S3）：只把需要人决策/异常的行捞出来，其余折叠。

    解决的问题是"报告洪水"——状态里几百条证据不适合直接铺给用户看。
    返回 total（全部异常条数）/ rows（前 limit 条）/ hidden（被折叠的条数）。
    warnings：外部算出的质量告警（如"可执行验收占比过低"），排在最前面。
    """
    rows = [{"kind": "warning", "task": "", "text": str(text)[:120]} for text in (warnings or [])]
    if question := str(state.get("question") or "").strip():
        rows.append({"kind": "decision", "task": "", "text": question[:120]})
    for issue in state.get("issues") or []:
        owners = issue.get("task_ids") or []
        rows.append({"kind": "issue", "task": owners[0] if owners else "",
                     "text": str(issue.get("message") or "")[:120]})
    for criterion in state.get("criteria") or []:
        # 执行阶段"还没跑到"不等于"没通过"，只有进入审查/返工/等待才算异常。
        if state.get("history") or state.get("status") in {"review", "repair", "acceptance", "waiting", "delivered"}:
            if not criterion.get("verified"):
                rows.append({"kind": "unverified", "task": criterion.get("task_id") or "",
                             "text": str(criterion.get("text") or "")[:120]})
    deduped, seen = [], set()
    for row in rows:
        key = (row["kind"], row["task"], row["text"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    return {"total": len(deduped), "rows": deduped[:limit], "hidden": max(0, len(deduped) - limit)}


def _path(root, value):
    rel = _safe_relpath(value)
    if not rel:
        raise ValueError("无效的工作区路径")
    return rel, file_path(root, rel)


def _shell(check, source, suffix):
    """Run a fixed validation command without invoking content as a shell script."""
    if check != "syntax":
        raise ValueError('shell 仅支持 command="syntax" 语法检查；运行测试或项目命令请改用 command，argv 例如 ["python","-m","unittest","discover","-s","tests"]')
    # Isolated Python ignores PYTHONIOENCODING. Decode piped source explicitly.
    if suffix == ".py":
        args = [sys.executable, "-I", "-S", "-c",
                "import sys; compile(sys.stdin.buffer.read().decode('utf-8'), '<artifact>', 'exec')"]
    elif suffix == ".js":
        node = shutil.which("node")
        if not node:
            return {"ok": False, "detail": "Node.js 不可用，无法检查 JavaScript"}
        args = [node, "--check", "-"]
    elif suffix == ".json":
        args = [sys.executable, "-I", "-S", "-c", "import json,sys; json.loads(sys.stdin.buffer.read().decode('utf-8'))"]
    else:
        return {"ok": False, "detail": "该文件类型没有语法命令"}
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(args, input=source.encode("utf-8"), capture_output=True, timeout=SYNTAX_CHECK_TIMEOUT, cwd=cwd, env=env)
    detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")
    return {"ok": proc.returncode == 0, "detail": detail[-1500:] or "语法检查通过"}


def _worker(state, task, root, client, number):
    draft = state.get("worker_drafts", {}).get(task["task_id"], {})
    files, checks, transcript = copy.deepcopy((draft.get("files", {}), draft.get("checks", []), draft.get("transcript", [])))
    try:
        try:
            return _run_worker(state, task, root, client, number, transcript, files, checks, TOOL_CALL_LIMIT)
        except (ScopeDeadEnd, AuthorizationDeadEnd):
            # 契约死局 / 未授权跑命令都不续跑：续跑只会把剩下的次数继续撞在同一批拒绝上（F-1、F-3）。
            raise
        except ToolCallLimit:
            if not files:
                raise
            return _run_worker(state, task, root, client, number, transcript, files, checks, TOOL_CONTINUATION_LIMIT)
    except (ValueError, LLMError, OSError, subprocess.TimeoutExpired) as error:
        failure = WorkerFailure(error, transcript)
        if isinstance(error, (LLMTimeout, InvalidAcceptanceCheck)):
            failure.draft = {"files": files, "checks": checks, "transcript": transcript}
        raise failure from error


def _worker_checks(state, task, root, actions, files=None):
    if not isinstance(actions, list) or len(actions) > MAX_WORKER_CHECKS:
        raise InvalidAcceptanceCheck(f"checks 必须是数组，每个任务最多登记 {MAX_WORKER_CHECKS} 项不同检查")
    checks = []
    tid = task["task_id"]
    methods = ("contains", "python_symbol", "json_key", "unit_test", "project_command", "syntax")
    for index, action in enumerate(actions):
        field = f"checks[{index}]"
        if not isinstance(action, dict):
            raise InvalidAcceptanceCheck(f"{field} 必须是对象")
        check, expected, criterion_id = (action.get(key) for key in ("check", "expected", "id"))
        if check not in methods:
            raise InvalidAcceptanceCheck(f"{field}.check 必须是 {'、'.join(methods)} 之一")
        if not isinstance(expected, str) or not expected.strip():
            raise InvalidAcceptanceCheck(f"{field}.expected 必须是非空字符串，unit_test 使用完整测试方法 ID")
        try:
            rel, _ = _path(root, action.get("path"))
        except ValueError as exc:
            raise InvalidAcceptanceCheck(f"{field}.path 无效，须提供工作区内的相对文件路径") from exc
        if check in ("unit_test", "project_command"):
            expected = expected.strip()
        if check == "unit_test":
            parts = expected.split(".")
            if (len(parts) < 3 or not all(part.isidentifier() for part in parts)
                    or ".".join(parts[:-2]) != _test_module(rel)):
                raise InvalidAcceptanceCheck(
                    f"{field}.expected 须填写与 path 对应的完整 unittest ID，例如 test_home.HomeTest.test_status"
                )
        if check == "project_command":
            if rel != product_checks.MANIFEST:
                raise InvalidAcceptanceCheck(f"{field}.path 须填写 {product_checks.MANIFEST}")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", expected):
                raise InvalidAcceptanceCheck(f"{field}.expected 须填写清单中的命令 ID，例如 smoke")
        if check == "syntax" and (expected != "syntax" or Path(rel).suffix.lower() not in {".py", ".js", ".json"}):
            raise InvalidAcceptanceCheck(f"{field}.expected 须填写 syntax，且 path 必须是可检查的代码或 JSON 文件")
        if files is not None:
            try:
                _, _, source = _worker_file(state, root, files, rel)
                if source is None:
                    raise ValueError("文件尚不存在，须先写入或选择已有文件")
                if check == "unit_test":
                    classes = (node for node in ast.parse(source).body if isinstance(node, ast.ClassDef))
                    ids = {f"{_test_module(rel)}.{cls.name}.{method.name}" for cls in classes for method in cls.body
                           if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test")}
                    if expected not in ids:
                        raise ValueError("该文件未声明此测试方法，可选 ID：" + "、".join(sorted(ids)[:30]))
                elif check == "project_command":
                    ids = _command_ids(source)
                    if expected not in ids:
                        raise ValueError("清单未声明该验收命令，可选 ID：" + "、".join(sorted(ids)))
            except (OSError, ValueError, SyntaxError) as exc:
                raise InvalidAcceptanceCheck(f"{field} {rel}：{exc}") from exc
        known = next((c for c in state["criteria"] if c["id"] == criterion_id and c["task_id"] in (tid, "")), None)
        label = action.get("text")
        if criterion_id not in (None, "") and known is None:
            raise InvalidAcceptanceCheck(f"{field}.id 必须引用本任务或规格已有的验收条件")
        if known is None and (not isinstance(label, str) or not label.strip()):
            raise InvalidAcceptanceCheck(f"{field}.text 必须为新增验收条件提供说明")
        key = known["id"] if known else f"{tid}-EXEC-{hashlib.sha256(label.strip().encode()).hexdigest()[:10]}"
        checks.append({"criterion": known or _criterion(key, tid, label.strip(), "executor", task.get("source_refs", [])),
                       "task_id": tid, "path": rel, "method": check, "expected": expected})
    return checks


def _command_ids(source):
    data = json.loads(source)
    entries = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("命令清单需要 commands 数组")
    return {entry["id"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            and entry.get("kind") in {"unit", "smoke", "browser"}}


def _worker_history(transcript):
    """Keep the latest copy of each identical read result in the model context."""
    history = []
    seen = set()
    for entry in reversed(transcript[-14:]):
        action = entry["action"]
        if action["action"] in READ_ACTIONS:
            key = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            if key in seen:
                entry = {**entry, "result": "同一读取结果见后面的记录"}
            else:
                seen.add(key)
        history.append(entry)
    return list(reversed(history))


def _worker_file(state, root, files, value):
    rel, path = _path(root, value)
    content = files.get(rel)
    if content is None and rel in state["files"] and path.is_file():
        content = path.read_text(encoding="utf-8")
    return rel, path, content


def _ask_with_timeout_retry(client, role, instruction, context):
    try:
        return ask(client, role, instruction, context)
    except LLMTimeout:
        return ask(client, role, instruction, context)


def _write_streak(transcript):
    """统计最近一次 write 的路径被覆盖写入的次数（≥2 表示在反复重写同一文件）。"""
    writes = {}
    for entry in transcript:
        action = entry["action"]
        if action["action"] == "write":
            path = action.get("path")
            writes[path] = writes.get(path, 0) + 1
    last = transcript[-1]["action"].get("path") if transcript else None
    return writes.get(last, 0)


def _read_streak(transcript):
    reads, repeats = {}, 0
    for entry in transcript:
        if entry["action"]["action"] not in READ_ACTIONS:
            reads.clear()
            repeats = 0
            continue
        action = entry["action"]
        if action["action"] == "read_many":
            results = entry.get("result")
            if not isinstance(results, dict):
                continue
        elif action["action"] == "read":
            results = {action.get("path"): entry.get("result")}
        else:
            results = {json.dumps(action, ensure_ascii=False, sort_keys=True): entry.get("result")}
        if any(key not in reads or reads[key] != result for key, result in results.items()):
            repeats = 0
            reads.update(results)
        else:
            repeats += 1
    return repeats


def _run_worker(state, task, root, client, number, transcript, files, added, budget):
    tid = task["task_id"]
    kind = detect_project_kind(state["spec_text"])
    main = plan_task_file(task, number, kind)
    if not client:
        return {main: _template_content(task, main, kind)}, [], []
    if state.get("require_product_checks"):
        verification = (
            '完整产品验收任务维护 workflow-checks.json，格式为 '
            '{"commands":[{"id":"unit","kind":"unit","argv":["python","-m","unittest","discover","-s","tests"]}]}。'
            '可按顺序加入 setup、build，必须有 unit 和 smoke。smoke 要在干净副本启动真实应用并检查关键行为，'
            '随后关闭进程。网页应用还必须有 browser 命令，使用真实浏览器从页面验证公开的关键流程及规格要求的持久化。'
            '命令 ID 保持 unit、smoke、browser，便于其他任务引用。README.md 包含依赖、数据初始化、启动和测试步骤。'
            '用 project_command 验收时，path 填 workflow-checks.json，expected 填命令 ID。'
        )
        if tid != state["product_verification_id"]:
            verification += "本任务实现和测试分配给你的功能。引用项目命令前，清单必须已有该命令。"
        else:
            # 验证质量要求（ADR-007 S5）：冒烟必须打主路径，不能只测"能启动"
            verification += (
                "本任务的 smoke 命令必须覆盖主业务路径（例如 录入 → 查询 → 汇总），"
                "至少断言两处真实数据变化或接口返回，不得只做“能启动/页面能打开”的浅检查；"
                "再补一条反向用例（非法输入或越权操作必须被拒绝）。"
            )
    else:
        verification = '测试任务提交 tests/test_*.py 标准库 unittest 用例。行为验收用 unit_test，expected 为完整测试 ID。'
    tools = _tools_context(state)
    continued = bool(transcript)
    check_error = next((entry["check_error"] for entry in reversed(transcript) if "check_error" in entry), "")
    context = _context(state, task)
    first_turn_spec = state["spec_text"][:MAX_SPEC_INJECT]
    scope_blocks = 0
    command_blocks = 0

    def _gate_command():
        """未授权跑命令的闸门（F-3）：连续被拒即熔断，避免把预算耗在同一个"未授权"上。"""
        nonlocal command_blocks
        if state["allow_tests"]:
            return None
        command_blocks += 1
        if command_blocks >= AUTHORIZATION_BLOCK_LIMIT:
            raise AuthorizationDeadEnd(
                f"{tid} 连续 {command_blocks} 次要求运行项目命令，但本会话没有勾选"
                "“允许运行项目命令和测试”。请授权后继续，或把该任务改成只写代码与自检。")
        return {"ok": False, "detail": "用户尚未授权运行项目命令"}

    for index in range(budget):
        final_turn = index == budget - 1
        repeated_reads = _read_streak(transcript)
        guidance = ""
        if repeated_reads:
            guidance += " 已多次读取相同内容，请用现有上下文写入实现、登记检查或说明具体阻塞。"
        if _write_streak(transcript) >= 2:
            guidance += " 同一文件已被多次覆盖写入，请勿反复重写该路径；内容已完整就直接 finish 提交，需要其他产物再 write 新路径。"
        if final_turn:
            guidance += " 这是提交专用调用，只允许返回 finish 或 blocked。剩余验收检查可放进 finish.checks。"
        elif not files:
            guidance += " 尚无暂存文件，请尽快 write，finish 需要至少一个文件。"
        action = _ask_with_timeout_retry(client, f"执行 Agent {tid}",
                     '用工具完成任务。每次只返回一个 action。不要使用 <tool_call>、<function> 等工具标签或 Markdown 代码块，直接输出 JSON 对象。list；read(path)；'
                     'read_many(paths=[最多 4 个相关文件的路径])；read_spec(requirement_id，'
                     '省略则读取原始设计规格的一段，可用 offset 翻页)；write(path,content)；'
                     'shell(path,command="syntax") 只做语法检查，不要在 shell 里跑测试；运行测试或项目命令用 command(argv 参数数组，如 ["python","-m","unittest","discover","-s","tests"])；'
                     'criterion(id="可选的已有条件ID",text="新增条件时必填",path,'
                     'check="contains|python_symbol|json_key|unit_test|project_command|syntax",expected)；'
                     'criteria(checks=[多个 criterion 参数对象])；finish(可带 checks 数组一起提交)；blocked(question)。'
                     'write 添加或覆盖一个文本文件，先读取相关文件。只添加实际可验证的检查，优先批量登记。'
                     '不能复用任务写入的文字充当行为证据。至少写入一个文件，项目入口采用规格适用的技术栈。'
                     'command 只使用 allowed_project_commands 中的程序。HTTP 检查可使用 Python urllib.request。'
                     '首轮提供设计规格节选（超长部分用 read_spec 分页读取），后续保留本任务的要求，其他规格条目可随时用 read_spec 查询。'
                     '已知需要多个文件时使用 read_many。workspace_files 已列出工作区文件；除非缺少所需路径，否则跳过 list。'
                     '写入工具已确认暂存，无需重读确认。'
                     '若 previous_check_error 非空，暂存文件和已登记检查仍有效，请纠正并重新提交整组被拒绝的检查。'
                     '必须覆盖你负责的计划验收条件，并为实际支持的规格验收条件注册检查。'
                     '行为测试用 unit_test，path 是测试文件，expected 必须是 unittest discover 报告的完整方法 ID，'
                     '例如 tests/test_home.py 和 test_home.HomeTest.test_status。' + verification + guidance,
                     {**_fit_context(state, {**context, **({"specification": first_turn_spec} if not transcript else {})}),
                      "suggested_path": main, "tool_history": _worker_history(transcript),
                      "actions_used": len(transcript), "actions_remaining": budget - index,
                      "continuing_draft": continued, "submission_only": final_turn,
                      "previous_check_error": check_error,
                      "draft_files": sorted(files), "registered_criteria": sorted({check["criterion"]["id"] for check in added}),
                      **tools})
        name = action.get("action")
        if (name == "finish" and files) or (name in ("criterion", "criteria") and not final_turn):
            submitted = [action] if name == "criterion" else action.get("checks", [] if name == "finish" else None)
            try:
                checks = _worker_checks(state, task, root, submitted, files)
                if check_error and not checks:
                    raise InvalidAcceptanceCheck(check_error)
                new_checks = []
                for check in checks:
                    if check not in added and check not in new_checks:
                        new_checks.append(check)
                if len(added) + len(new_checks) > MAX_WORKER_CHECKS:
                    raise InvalidAcceptanceCheck(f"本任务最多登记 {MAX_WORKER_CHECKS} 项不同检查")
                if name == "finish" and state.get("require_product_checks"):
                    registered = {check["criterion"]["id"] for check in (*added, *new_checks)}
                    missing = [c["id"] for c in context["criteria"] if c["task_id"] == tid and c["id"] not in registered]
                    if missing:
                        # Keep the valid checks from this submission while the worker fills the gaps.
                        added.extend(new_checks)
                        raise InvalidAcceptanceCheck("提交前须补齐本任务的验收登记：" + "、".join(missing))
            except InvalidAcceptanceCheck as exc:
                check_error = str(exc)
                transcript.append({"action": {"action": name}, "result": {"error": check_error},
                                   "check_error": check_error})
                continue
            added.extend(new_checks)
            check_error = ""
            if name == "finish":
                return files, added, transcript
            keys = [check["criterion"]["id"] for check in checks]
            transcript.append({"action": {"action": name}, "result": keys[0] if name == "criterion" else keys,
                               "check_error": ""})
            continue
        entry = {"action": {k: v for k, v in action.items() if k != "content"}}
        entry["action"]["action"] = name
        transcript.append(entry)
        if name == "blocked":
            raise ValueError(str(action.get("question") or "执行 Agent 请求用户决策"))
        if name == "finish":
            answer = "无法提交：没有暂存文件。请使用 write 保存实现后再提交。"
            if final_turn or sum(item["action"]["action"] == "finish" for item in transcript) > 1:
                entry["result"] = answer
                raise ToolCallLimit(answer)
        elif final_turn:
            answer = "提交专用调用，未执行该操作"
        elif name == "list":
            answer = sorted(set(state["files"]) | set(files))[:500]
        elif name == "read_many":
            paths = action.get("paths")
            if not isinstance(paths, list) or not 1 <= len(paths) <= 4:
                raise ValueError("批量读取须提供 1–4 个文件路径")
            answer = {}
            for value in paths:
                rel, _, content = _worker_file(state, root, files, value)
                answer[rel] = content if content is not None else "文件不存在"
        elif name == "command":
            denied = _gate_command()
            answer = denied if denied else product_checks.run_worker_command(root, files, action.get("argv"))
        elif name == "read_spec":
            req_id = action.get("requirement_id")
            offset = action.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("规格读取位置无效")
            answer = ([r for r in state["spec"]["requirements"] if r["req_id"] == req_id]
                      if req_id else state["spec_text"][offset:offset + 12_000])
        elif name in ("write", "read", "shell"):
            rel, path, content = _worker_file(state, root, files, action.get("path"))
            if name == "read":
                answer = content if content is not None else "文件不存在"
            elif name == "write":
                if rel == state.get("spec_relative"):
                    raise ValueError("本次交付使用的设计规格由工作流保存")
                value = action.get("content")
                if not isinstance(value, str) or len(value.encode()) > MAX_FILE_BYTES:
                    raise ValueError("文件内容无效")
                allowed, forbidden = _task_scope(task, state)
                budget_error = _write_budget_error(files, rel, value)
                if STRICT_SCOPE and not _in_scope(rel, allowed, forbidden):
                    # 越界写入不是"提示一下"：文件不落盘，并计入 scope_violations 供度量（ADR-007 D4）。
                    violations = state.setdefault("scope_violations", [])
                    violations.append({"task_id": tid, "path": rel, "cycle": state.get("cycle", 1)})
                    del violations[:-50]
                    scope_blocks += 1
                    if scope_blocks >= SCOPE_BLOCK_LIMIT:
                        # 契约与目标互斥（F-1）：把"再试一次"换成"交出去重排/裁定"，止损在 2 次以内。
                        raise ScopeDeadEnd(
                            f"{tid} 连续 {scope_blocks} 次写入被任务契约拒绝（最近一次 {rel}，"
                            f"允许范围 {'、'.join(allowed[:3]) or '未声明'}）。本任务目标与允许文件互斥，"
                            "请裁定是否放开写入路径，或调整该任务的契约后重排。")
                    answer = (f"拒绝写入 {rel}：不在本任务允许范围内（{'、'.join(allowed[:3])}）。"
                              "只写本任务需要的文件；确需越界请用 blocked 说明原因。")
                elif budget_error:
                    answer = f"拒绝写入 {rel}：{budget_error}"
                else:
                    files[rel] = value
                    answer = "已暂存"
            else:
                if content is None:
                    answer = "文件不存在"
                elif isinstance(action.get("command"), list):
                    denied = _gate_command()
                    answer = denied if denied else product_checks.run_worker_command(root, files, action.get("command"))
                else:
                    answer = _shell(action.get("command"), content or "", path.suffix.lower())
        else:
            answer = "未知操作，或还没有写入文件"
        entry["result"] = answer
        if not final_turn and name in READ_ACTIONS and _read_streak(transcript) >= MAX_REPEATED_READS:
            raise ToolCallLimit("执行 Agent 连续重复读取相同内容，未继续实现或提交，已结束本次调用以节省额度。")
    if check_error and (continued or not files):
        raise InvalidAcceptanceCheck(check_error)
    if not files:
        raise ToolCallLimit(f"执行 Agent 用完 {len(transcript)} 次工具操作，仍未暂存任何文件。")
    if continued:
        # 兜底提交：续跑仍未主动 finish、但已有暂存产物时，先提交当前内容交审查阶段核验，
        # 避免弱模型反复重写同一文件、始终不收尾而卡死整条链路。
        transcript.append({"action": {"action": "finish"}, "result": "budget_salvage"})
        return files, added, transcript
    raise ToolCallLimit(f"执行 Agent 达到工具调用上限（{len(transcript)} 次）")


def _issue(message, task_ids=(), path="", criterion=""):
    return {"message": message, "task_ids": sorted(set(task_ids)), "path": path, "criterion": criterion}


def _normalize_message(text):
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()[:400]


def _issue_fingerprint(issue):
    """跨轮去重指纹：任务集合 + 位置 + 验收条件 + 归一化后的问题描述。"""
    return (tuple(sorted(issue.get("task_ids") or [])), issue.get("path", ""),
            issue.get("criterion", ""), _normalize_message(issue.get("message", "")))


def assert_spec_frozen(state):
    """规格一经发起交付即冻结：目标被改动必须重新走流程一，不能半路换靶子（ADR-007 D1）。

    复核优先用冻结清单（sha256 + chars，与流程一同口径）；旧会话只有裸哈希时退回哈希比对，
    两种口径都容忍"正文尾部空白差异"，避免历史会话一升级就被判漂移。
    """
    text = state.get("spec_text")
    manifest = state.get("spec_freeze")
    recorded = state.get("spec_version")
    if text is None or not (manifest or recorded):
        return
    if isinstance(manifest, dict) and discussion_obs.verify_spec_freeze(text, manifest):
        return
    if recorded and recorded in (discussion_obs.spec_fingerprint(text),
                                 hashlib.sha256(text.encode("utf-8")).hexdigest()):
        return
    raise ValueError("设计规格在交付过程中被修改，请重新发起交付")


def _task_scope(task, state=None):
    """本任务允许写入的 glob 范围；未声明时返回空列表，表示"未建契约"。

    未声明不强制（缺口由 batch.start 的 scope_missing 暴露），因为规则分解与
    历史会话没有 files_allowed；模型分解路径由 PM 提示词强制产出该字段。
    人工裁定批准的新增路径（contract_grants）会并入 allowed：否则"同意新增某文件"
    只是一句记录在 user_decisions 里的文字，Worker 照样被拒（F-1）。
    """
    allowed = [str(p).strip() for p in (task.get("files_allowed") or []) if str(p).strip()]
    forbidden = [str(p).strip() for p in (task.get("files_forbidden") or []) if str(p).strip()]
    if state:
        granted = state.get("contract_grants", {}).get(task.get("task_id"), [])
        allowed += [str(p).strip() for p in granted if str(p).strip() and str(p).strip() not in allowed]
    return allowed, forbidden


def _scope_narrow(task):
    """契约过窄（F-1）：allowed 全是精确文件、一个通配都没有。

    这种契约把任务锁死在"只能改这几个确切文件"上：一旦审查要求新增一个文件，
    任务就无解。写测试类任务尤其容易踩，所以单独作为指标暴露给编排者。
    """
    allowed, _ = _task_scope(task)
    if not allowed or any(any(ch in path for ch in "*?[") for path in allowed):
        return False
    title = str(task.get("title") or task.get("name") or "")
    return all(path.startswith(TESTS_PREFIX) for path in allowed) or "测试" in title


GRANT_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.(?:py|js|ts|tsx|jsx|json|md|txt|html|css|yml|yaml|ini|cfg|sql|java|go|rs)")


def _contract_grants(answer):
    """从人工答复里抽取"被批准写入"的路径（F-1）。

    只有答复里出现授权语义（允许/批准/新增/放开/授权/可以写）时才认路径，
    避免把"不要改 tests/x.py"这种否定句误当成放行。
    """
    text = str(answer or "")
    if not text or not any(word in text for word in ("允许", "批准", "新增", "放开", "授权", "可以写")):
        return []
    seen, paths = set(), []
    for raw in GRANT_PATH_RE.findall(text):
        rel = raw.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if rel and rel not in seen:
            seen.add(rel)
            paths.append(rel)
    return paths[:MAX_TASK_FILES]


def _norm_rel(raw):
    rel = str(raw or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.strip().lstrip("/")


def grant_paths(state, paths):
    """把人工显式授权的路径并入"被点任务"的契约（F-1 的正门）。

    优先于自然语言解析：前端输入框直接给路径，不依赖"允许/批准"这类措辞是否写得对。
    目标是当前 issue 指向的任务；没有 issue 时落到全部任务。
    """
    clean = []
    for raw in paths or []:
        rel = _norm_rel(raw)
        if rel and rel not in clean:
            clean.append(rel)
    if not clean:
        return []
    targets = sorted({tid for issue in state.get("issues", []) for tid in issue.get("task_ids", [])})
    if not targets:
        targets = sorted(task["task_id"] for task in state.get("tasks", []) if task.get("task_id"))
    table = state.setdefault("contract_grants", {})
    for tid in targets:
        bucket = table.setdefault(tid, [])
        for path in clean:
            if path not in bucket:
                bucket.append(path)
    _interaction(state, "contract_grant", tasks=targets, paths=clean)
    return clean


def _in_scope(rel, allowed, forbidden):
    """glob 范围判定：forbidden 优先；allowed 为空视为未约束。"""
    def hit(patterns):
        return any(fnmatch.fnmatchcase(rel, pattern) for pattern in patterns)

    if hit(forbidden):
        return False
    return not allowed or hit(allowed)


def _write_budget_error(files, rel, content):
    """写入预算校验：单任务文件数与累计行数（ADR-007 D3）。返回错误文案，空串表示通过。"""
    if rel not in files and len(files) >= MAX_TASK_FILES:
        return f"本任务最多写入 {MAX_TASK_FILES} 个文件，请拆分为多个任务"
    others = sum(text.count("\n") + 1 for name, text in files.items() if name != rel)
    if others + content.count("\n") + 1 > MAX_TASK_LOC:
        return f"本任务产出累计超过 {MAX_TASK_LOC} 行，请拆分为多个任务"
    return ""


def _tests_baseline(state, root):
    """冻结 tests/ 基线：首次调用写入，之后只允许新增文件（ADR-007 D5）。

    返回 (当前基线, 被修改或删除的路径列表)。删除也算篡改：文件从 state["files"] 消失后
    比对结果必然是 <deleted>。
    """
    current = {}
    for name in sorted(state.get("files") or {}):
        if not str(name).startswith(TESTS_PREFIX):
            continue
        try:
            current[name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except OSError:
            current[name] = "<missing>"
    baseline = state.get("tests_baseline")
    if baseline is None:
        state["tests_baseline"] = current
        return current, []
    tampered = [name for name, digest in baseline.items() if current.get(name, "<deleted>") != digest]
    return baseline, tampered


def _review_finding(finding, default_path):
    """把一条审查意见规范成 (message, path, line, repro)，兼容旧版纯字符串输出。"""
    if isinstance(finding, str):
        return finding.strip(), default_path, 0, ""
    if not isinstance(finding, dict):
        return "", default_path, 0, ""
    message = str(finding.get("message") or finding.get("text") or "").strip()
    path = str(finding.get("path") or default_path or "").strip()
    try:
        line = max(0, int(finding.get("line") or 0))
    except (TypeError, ValueError):
        line = 0
    return message, path, line, str(finding.get("repro") or "").strip()


def _admissible_findings(findings, default_path):
    """只采信带复现依据的意见；无 repro 的一律丢弃并留痕（ADR-007 D6）。

    丢弃是反幻觉措施：无路径、无命令、无测试编号的"我觉得有问题"不允许触发返工。
    """
    admitted, dropped = [], []
    for finding in findings:
        message, path, line, repro = _review_finding(finding, default_path)
        if not message:
            continue
        if not repro:
            dropped.append(message[:200])
            continue
        admitted.append((message, path, line, repro))
    return admitted, dropped


def _workspace_digest(root, state):
    """工作区内容摘要：文件清单 + 各文件字节内容，用于判断返工后是否有实质改动。"""
    digest = hashlib.sha256()
    for name in sorted(state["files"]):
        digest.update(name.encode("utf-8"))
        try:
            digest.update((root / name).read_bytes())
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()


def _merge(state, root, outputs, client):
    claims = {}
    for tid, (files, checks, _) in outputs.items():
        for name, content in files.items():
            claims.setdefault(name, {})[tid] = content
    merged, conflicts = {}, []
    for name, variants in sorted(claims.items()):
        if len(set(variants.values())) == 1:
            content = next(iter(variants.values()))
        elif client:
            answer = ask(client, "汇总 Agent", '合并同一路径的变更，保留各任务的实现。'
                         '返回 {"content":"合并后的完整内容"} 或 {"conflict":"无法解决的原因"}。',
                         {**_context(state), "path": name, "variants": variants,
                          "base": (root / name).read_text(encoding="utf-8") if name in state["files"] else ""})
            content = answer.get("content")
            if not isinstance(content, str) or not content or len(content.encode()) > MAX_FILE_BYTES:
                conflicts.append(_issue(str(answer.get("conflict") or "汇总发生冲突"), variants, name))
                continue
        else:
            conflicts.append(_issue("多个任务修改了同一个文件", variants, name))
            continue
        merged[name] = content
    if conflicts:
        return conflicts
    for name, content in merged.items():
        _, path = _path(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("." + path.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
        state["files"][name] = sorted(set(state["files"].get(name, [])) | set(claims[name]))
    for tid, (_, checks, _) in outputs.items():
        for key, current in list(state["checks"].items()):
            kept = [check for check in current if check["task_id"] != tid]
            if kept:
                state["checks"][key] = kept
            else:
                del state["checks"][key]
        state["criteria"] = [c for c in state["criteria"] if c["origin"] != "executor" or c["task_id"] != tid]
        for check in checks:
            criterion = check.pop("criterion")
            key = criterion["id"]
            if not any(c["id"] == key for c in state["criteria"]):
                state["criteria"].append(criterion)
            if check not in state["checks"].setdefault(key, []):
                state["checks"][key].append(check)
    return []


def _test_module(path):
    parts = Path(path).parts
    if len(parts) >= 2 and parts[0] == "tests" and Path(parts[-1]).suffix == ".py":
        return ".".join((*parts[1:-1], Path(parts[-1]).stem))
    return None


def _verified_test_id(check, tests):
    module = _test_module(check["path"])
    if not module:
        return None
    expected = check["expected"]
    passed = tests.get("passed", [])
    if expected.rsplit(".", 2)[0] == module and expected in passed:
        return expected
    # Older sessions can contain only a method name or use a tests. prefix.
    # Resolve within the declared module, leaving module-only and ambiguous references unverified.
    matches = {test_id for test_id in tests.get("collected", passed)
               if test_id.rsplit(".", 2)[0] == module
               and expected in (test_id.rsplit(".", 1)[-1], f"tests.{test_id}")}
    if len(matches) == 1:
        matched = next(iter(matches))
        if matched in passed:
            return matched
    return None


def _verify_check(root, check, tests, commands=()):
    path = file_path(root, check["path"])
    expected, method = check["expected"], check["method"]
    case = unittest.TestCase()
    if method == HUMAN_CHECK_METHOD:
        if not path.is_file():
            raise AssertionError(f"{check['path']} 不存在，人工接管登记的产物文件缺失")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise AssertionError(f"{check['path']} 超过单文件上限")
        return ""
    if method == "unit_test":
        if not (test_id := _verified_test_id(check, tests)):
            raise AssertionError(f"{check['path']} 中的测试引用 {expected!r} 未匹配到唯一通过的测试方法")
        return test_id
    elif method == "project_command":
        if check["path"] != product_checks.MANIFEST:
            raise AssertionError(f"命令 {expected!r} 的验收路径须填写 {product_checks.MANIFEST}")
        if not any(r["command_id"] == expected and r["ok"] and r["command_kind"] in {"unit", "smoke", "browser"}
                   for r in commands):
            raise AssertionError(f"清单命令 {expected!r} 没有通过记录，请核对命令 ID 和执行结果")
    elif method == "syntax":
        case.assertEqual(expected, "syntax")
        case.assertTrue(any(item.get("path") == check["path"] and item.get("ok")
                            for item in tests.get("syntax", [])))
    elif method == "contains":
        case.assertIn(expected, path.read_text(encoding="utf-8"))
    elif method == "json_key":
        case.assertIn(expected, json.loads(path.read_text(encoding="utf-8")))
    else:
        case.assertIn(expected, {node.name for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))})


def _local_review(state, root):
    issues, evidence = [], []
    _, tampered = _tests_baseline(state, root)
    if tampered:
        # 测试是验收的锚，锚被改过之后所有"通过"都不再可信（ADR-007 D5）。
        owners = {tid for name in tampered for tid in state["files"].get(name, [])}
        issues.append({**_issue("测试文件在交付过程中被修改或删除：" + "、".join(sorted(tampered)[:5]),
                               owners, ""),
                       "reason": "test_tampered"})
    covered = {ref["req_id"] for task in state["tasks"] if task["task_id"] in state["done"]
               for ref in task.get("source_refs", [])}
    for req in state["spec"]["requirements"]:
        if req["req_id"] not in covered:
            issues.append(_issue(f"需求 {req['req_id']} 无已执行的任务：{req['text']}"))
    for name, owners in state["files"].items():
        path = root / name
        if not owners or path.suffix.lower() not in (".py", ".js", ".json"):
            continue
        try:
            outcome = _shell("syntax", path.read_text(encoding="utf-8"), path.suffix.lower())
        except (OSError, subprocess.TimeoutExpired) as exc:
            outcome = {"ok": False, "detail": str(exc)}
        evidence.append({"path": name, "kind": "syntax", **outcome})
        if not outcome["ok"]:
            issues.append(_issue(outcome["detail"], owners, name))
    tests = [name for name in state["files"] if name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")]
    product = state.get("require_product_checks")
    needs_unittest = not product or any(check["method"] == "unit_test" for checks in state["checks"].values() for check in checks)
    test_result = _run_unit_tests(root, state["files"]) if needs_unittest and tests and state["allow_tests"] else {
        "kind": "unit_tests", "ok": False, "passed": [], "detail": "缺少可执行的 Python 单元测试，或本次未启用工作区测试运行",
    }
    if needs_unittest:
        evidence.append(test_result)
        if not test_result["ok"]:
            issues.append(_issue(test_result["detail"], {tid for name in tests for tid in state["files"][name]}))
    commands = product_checks.run(root, state["web_product"]) if product and state["allow_tests"] else []
    evidence.extend(commands)
    verification_tests = {**test_result, "syntax": [item for item in evidence if item.get("kind") == "syntax"]}
    for command in commands:
        if not command["ok"]:
            manifest_tasks = state["files"].get(product_checks.MANIFEST) or [state["product_verification_id"]]
            issues.append(_issue(f'{command["command_id"]}：{command["detail"]}', manifest_tasks, product_checks.MANIFEST))
    if product and not (root / "README.md").is_file():
        issues.append(_issue("缺少项目启动说明 README.md", [task["task_id"] for task in state["tasks"] if task["kind"] == "doc"]))
    for criterion in state["criteria"]:
        key = criterion["id"]
        checks = state["checks"].get(key, [])
        criterion["method"] = "、".join(sorted({check["method"] for check in checks})) or "缺少验证"
        criterion["mapped_task_ids"] = sorted({check["task_id"] for check in checks})
        criterion["verified"] = bool(checks)
        tampered_checks = [check for check in checks if str(check.get("path") or "") in tampered]
        if tampered_checks:
            criterion["verified"] = False
            criterion["method"] = "测试已被修改"
            evidence.append({"kind": "acceptance", "criterion": key, "path": tampered_checks[0]["path"],
                             "method": "test_tampered", "expected": "", "ok": False,
                             "detail": "该条件依赖的测试文件在交付过程中被修改，验收结论不可采信"})
            continue
        if not checks:
            issues.append({**_issue("缺少可运行的逐项验收证据",
                                    [criterion["task_id"]] if criterion["task_id"] else [], criterion=key),
                           "reason": "acceptance_registration"})
        for check in checks:
            entry = {"kind": "acceptance", "criterion": key, "path": check["path"], "method": check["method"],
                     "expected": check["expected"]}
            try:
                test_id = _verify_check(root, check, verification_tests, commands)
                if test_id:
                    entry["matched_test_id"] = test_id
                evidence.append({**entry, "ok": True, "detail": "检查通过"})
            except (AssertionError, OSError, ValueError, SyntaxError, TypeError) as exc:
                criterion["verified"] = False
                detail = str(exc)[:1500]
                evidence.append({**entry, "ok": False, "detail": detail})
                issue = _issue(detail, [check["task_id"]], check["path"], key)
                if ((check["method"] == "unit_test" and test_result["ok"])
                        or (check["method"] == "project_command" and all(r["ok"] for r in commands))
                        or check["method"] in {"contains", "python_symbol", "json_key"}):
                    issue["reason"] = "acceptance_registration"
                issues.append(issue)
    if product:
        linked = {ref["req_id"] for c in state["criteria"] if c["verified"]
                  and any(check["method"] in {"unit_test", "project_command", HUMAN_CHECK_METHOD}
                          for check in state["checks"].get(c["id"], []))
                  for ref in c["source_refs"]}
        for req in state["spec"]["requirements"]:
            if req["req_id"] not in linked:
                related = [task["task_id"] for task in state["tasks"] if any(
                    ref["req_id"] == req["req_id"] for ref in task.get("source_refs", []))]
                issues.append(_issue(f'需求 {req["req_id"]} 缺少通过的行为测试：{req["text"]}', related))
    return issues, evidence


def _acceptance_candidates(state, evidence):
    candidates = []
    paths = {_test_module(path): path for path in state["files"] if _test_module(path)}
    for item in evidence:
        if not item["ok"]:
            continue
        if item["kind"] == "unit_tests":
            for test_id in item["passed"]:
                if path := paths.get(test_id.rsplit(".", 2)[0]):
                    candidates.append({"method": "unit_test", "path": path, "expected": test_id})
        elif item["kind"] == "project_command" and item["command_kind"] in {"unit", "smoke", "browser"}:
            candidates.append({"method": "project_command", "path": product_checks.MANIFEST,
                               "expected": item["command_id"], "command_kind": item["command_kind"]})
        elif item["kind"] == "syntax":
            candidates.append({"method": "syntax", "path": item["path"], "expected": "syntax"})
        elif item["kind"] == "acceptance" and item.get("method") in {"contains", "python_symbol", "json_key"}:
            candidates.append({key: item[key] for key in ("method", "path", "expected")})
    return list({(c["method"], c["path"], c["expected"]): c for c in candidates}.values())


def _criterion_evidence_kind(text):
    """Return the evidence kind explicitly required by a command-level criterion."""
    if re.search(r"py_compile|语法检查|syntax", text, re.IGNORECASE):
        return "syntax"
    if re.search(r"\b(?:python(?:3(?:\.\d+)?)?|py)\s+-m\s+(?:unittest|pytest)\b|单元测试", text, re.IGNORECASE):
        return "unit"
    if re.search(r"浏览器|browser", text, re.IGNORECASE):
        return "browser"
    if re.search(r"启动|smoke", text, re.IGNORECASE):
        return "smoke"
    return None


def _acceptance_candidate_matches_criterion(candidate, criterion):
    text = criterion["text"]
    required_kind = _criterion_evidence_kind(text)
    if required_kind == "syntax":
        return (candidate["method"] == "syntax"
                and Path(candidate["path"]).name in text)
    if candidate["method"] == "project_command":
        return bool(required_kind and candidate.get("command_kind") == required_kind)
    if required_kind:
        return False
    return candidate["method"] not in {"project_command", "syntax"}


def _verified_acceptance_repair_candidate(state, key, candidate, root, evidence):
    criterion = next((item for item in state["criteria"] if item["id"] == key), None)
    if (criterion is None or candidate.get("method") not in {
            "contains", "python_symbol", "json_key", "unit_test", "project_command", "syntax"}
            or not isinstance(candidate.get("path"), str)
            or candidate["path"] not in state["files"]
            or not isinstance(candidate.get("expected"), str)):
        return None

    commands = [item for item in evidence if item.get("kind") == "project_command"]
    if candidate["method"] == "project_command":
        command = next((item for item in commands
                        if item.get("command_id") == candidate["expected"] and item.get("ok")), None)
        if not command:
            return None
        candidate = {**candidate, "command_kind": command["command_kind"]}

    if not _acceptance_candidate_matches_criterion(candidate, criterion):
        return None

    owner_ids = state["files"].get(candidate["path"], [])
    task_id = criterion["task_id"]
    if (task_id and task_id not in owner_ids
            and candidate["method"] not in {"project_command", "syntax"}):
        return None

    unit_tests = next((item for item in evidence if item.get("kind") == "unit_tests"), {})
    verification_tests = {**unit_tests,
                          "syntax": [item for item in evidence if item.get("kind") == "syntax"]}
    try:
        _verify_check(root, candidate, verification_tests, commands)
    except (AssertionError, OSError, ValueError, SyntaxError, TypeError, KeyError):
        return None

    owner = task_id or next(iter(owner_ids), None) or state.get("product_verification_id") or state["done"][0]
    return {name: candidate[name] for name in ("method", "path", "expected")} | {"task_id": owner}


def _evidence_file_sources(state, root, keys):
    criteria = {item["id"]: item for item in state["criteria"]}
    wanted = set()
    include_global_sources = any(not criteria[key]["task_id"] for key in keys)
    for key in keys:
        task_id = criteria[key]["task_id"]
        wanted.update(name for name, owners in state["files"].items()
                      if not task_id or task_id in owners)
    result = []
    remaining = 24_000
    for name in sorted(wanted):
        if Path(name).suffix.lower() not in {".md", ".txt", ".json", ".py", ".js", ".html", ".css"}:
            continue
        if include_global_sources and not (
            name == "README.md" or name.startswith("docs/") or name.startswith("tests/")
        ):
            continue
        if remaining <= 0:
            break
        try:
            content = file_path(root, name).read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            continue
        if content:
            excerpt = content[:min(8_000, remaining)]
            result.append({"path": name, "content": excerpt, "truncated": len(content) > len(excerpt)})
            remaining -= len(excerpt)
    return result


def _repair_acceptance(state, client, root):
    work = state["acceptance_repair"]
    all_pending = list(work["pending"])
    criteria = {c["id"]: c for c in state["criteria"]}
    evidence = work["evidence"]
    candidates = _acceptance_candidates(state, evidence)
    resolved_checks = {}
    for key in all_pending:
        for candidate in candidates:
            if candidate["method"] not in {"project_command", "syntax"}:
                continue
            check = _verified_acceptance_repair_candidate(state, key, candidate, root, evidence)
            if check:
                resolved_checks[key] = [check]
                break

    model_keys = [key for key in all_pending if key not in resolved_checks][:ACCEPTANCE_REPAIR_BATCH]
    batch_keys = [key for key in all_pending if key in resolved_checks or key in model_keys]
    if model_keys and not client:
        _pause_model_stage(state, "请启用模型后继续补验收登记")
        return

    if model_keys:
        candidates = [candidate for candidate in candidates if any(
            _acceptance_candidate_matches_criterion(candidate, criteria[key])
            and (criteria[key]["task_id"] in state["files"].get(candidate["path"], [])
                 or candidate["method"] in {"project_command", "syntax"})
            for key in model_keys
        )]
        file_sources = _evidence_file_sources(state, root, model_keys)
        failed = [item for item in evidence if item["kind"] == "acceptance" and not item["ok"]
                  and item["criterion"] in model_keys]
        reply = _ask_with_timeout_retry(client, "验收证据登记 Agent",
            '优先从 candidates 按编号为每个条件选择能直接证明该条件的证据。'
            '也可从 file_sources 为条件提出检查对象，形如 {"method":"contains|python_symbol|json_key|unit_test|project_command|syntax",'
            '"path":"候选文件路径","expected":"文件片段、符号、JSON 键、完整测试 ID、通过命令 ID 或 syntax"}。'
            '文件片段和符号必须确实存在于候选文件，测试和命令必须精确引用已通过记录。'
            '不得用全量命令替代单项行为，除非条件本身要求运行该命令。'
            '按条件给出 {"mappings":{"验收条件ID":[证据编号或检查对象]}}，无法确认时省略该条件。'
            '对已有失败引用，仅在选中的证据能替代该条件下的全部失败引用时登记。',
            {"criteria": [criteria[key] for key in model_keys], "failed_checks": failed,
             "candidates": [{"id": i, **c} for i, c in enumerate(candidates, 1)],
             "file_sources": file_sources})
        mappings = reply.get("mappings")
        if not isinstance(mappings, dict) or any(
            key not in model_keys or not isinstance(ids, list)
            or any(not (type(i) is int and 1 <= i <= len(candidates)) and not isinstance(i, dict) for i in ids)
            for key, ids in mappings.items()
        ):
            raise IncompleteModelOutput("验收证据登记须引用当前批次的条件和可选证据编号")
    else:
        mappings = {}

    for key, ids in mappings.items():
        if not ids:
            continue
        bad = {(item["method"], item["path"], item["expected"]) for item in failed if item["criterion"] == key}
        current = state["checks"].get(key, [])
        kept = [check for check in current if (check["method"], check["path"], check["expected"]) not in bad]
        selected = []
        for item in ids:
            candidate = candidates[item - 1] if type(item) is int else item
            check = _verified_acceptance_repair_candidate(state, key, candidate, root, evidence)
            if check:
                selected.append(check)
        if selected:
            resolved_checks[key] = kept + [check for check in selected if check not in kept]

    for key, selected in resolved_checks.items():
        bad = {(item["method"], item["path"], item["expected"]) for item in evidence
               if item.get("kind") == "acceptance" and not item.get("ok") and item.get("criterion") == key}
        kept = [check for check in state["checks"].get(key, [])
                if (check["method"], check["path"], check["expected"]) not in bad]
        state["checks"][key] = kept + [check for check in selected if check not in kept]

    processed = set(batch_keys)
    work["pending"] = [key for key in work["pending"] if key not in processed]
    unresolved = [key for key in model_keys if key not in resolved_checks]
    if unresolved:
        remaining = list(dict.fromkeys([*unresolved, *work["pending"]]))
        work["pending"] = remaining
        state.update(status="waiting", issues=[_issue(
            f"验收条件 {key} 暂无可匹配的通过证据，需要补充测试或指定正确引用。",
            [criteria[key]["task_id"]] if criteria[key]["task_id"] else [], criterion=key)
            for key in unresolved], acceptance_retry_blocked=True,
            question="部分验收条件没有可直接匹配的证据，已暂停自动返工。请补充验证或修正引用后继续。")
        return
    if not work["pending"]:
        state.pop("acceptance_repair")
        state.pop("acceptance_retry_blocked", None)
        state.update(status="review", issues=[], question="", acceptance_repaired_cycle=state["cycle"])
    else:
        state.pop("acceptance_retry_blocked", None)
        state.update(status="acceptance", issues=[], question="")


def _review_checkpoint(state, root):
    issues, evidence = _local_review(state, root)
    pending = []
    for name, owners in state["files"].items():
        if not owners:
            continue
        source = (root / name).read_text(encoding="utf-8")
        for start in range(0, max(1, len(source)), REVIEW_SOURCE_CHARS):
            pending.append({"path": name, "start": start, "end": min(start + REVIEW_SOURCE_CHARS, len(source))})
    if state.get("require_product_checks"):
        for start in range(0, max(1, len(evidence)), REVIEW_EVIDENCE_BATCH):
            pending.append({"start": start, "end": min(start + REVIEW_EVIDENCE_BATCH, len(evidence))})
    return {"cycle": state["cycle"], "plan_version": state["plan"]["version"], "issues": issues,
            "evidence": evidence, "pending": pending, "completed": 0}


def _review_context(state, checkpoint, item, root):
    spec = state["spec"]
    context = {key: spec[key] for key in ("product", "goal", "constraints")}
    context["spec_version"] = state["spec_version"]
    context["requirements"] = spec["requirements"]
    start, end = item["start"], item["end"]
    evidence = checkpoint["evidence"]
    criteria = {c["id"]: c["text"] for c in state["criteria"]}
    units = next((check for check in evidence if check["kind"] == "unit_tests"), {})
    context["unit_test_run"] = {"ok": units.get("ok"), "passed_count": len(units.get("passed", []))}
    evidence_guidance = (
        "unit_test_run 汇总实际单测执行；单条 acceptance 记录是该条件的引用核对结果。"
        "验收引用错误由平台记录，不要重复列为测试未运行或功能缺失。"
        "需引用规格或可见证据说明独立发现的实质缺陷；风格、加固、覆盖建议不计入问题。"
    )
    if name := item.get("path"):
        source = (root / name).read_text(encoding="utf-8")
        checks = [check for check in evidence if check.get("path") == name]
        context.update(path=name, source=source[start:end], source_start_line=source.count("\n", 0, start) + 1,
                       source_partial=start != 0 or end != len(source),
                       checks=[{**{key: check[key] for key in ("criterion", "kind", "ok", "method", "expected",
                                                               "matched_test_id") if key in check},
                                **({"criterion_text": criteria[check["criterion"]]} if check.get("criterion") in criteria else {})}
                               for check in checks])
        return context, ("审查这段文件内容的缺陷，结合规格和验收结果。"
                         "若 source_partial 为真，只报告本段能确认的问题。" + evidence_guidance)
    checks = [{**{key: check[key] for key in check if key not in {"detail", "passed"}},
               "detail": check.get("detail", "")[-1500:]} for check in evidence[start:end]]
    for check in checks:
        check.pop("collected", None)
        if check.get("criterion") in criteria:
            check["criterion_text"] = criteria[check["criterion"]]
    context.update(checks=checks, files=sorted(state["files"]),
                   product_commands=[{key: check[key] for key in ("command_id", "command_kind", "ok")}
                                     for check in evidence if check["kind"] == "project_command"])
    return context, ("交叉核对本批项目证据及全部命令结果，确认启动、关键操作及数据符合规格。"
                     "网页项目需验证真实浏览器操作。" + evidence_guidance)


def _review(state, root, client, recorder=None):
    checkpoint = state.get("review_checkpoint")
    if (not checkpoint or checkpoint["cycle"] != state["cycle"]
            or checkpoint["plan_version"] != state["plan"]["version"]):
        checkpoint = state["review_checkpoint"] = _review_checkpoint(state, root)
    pending, issues = checkpoint["pending"], checkpoint["issues"]
    if state.get("require_product_checks") and not checkpoint["completed"]:
        hard_keys = {issue["criterion"] for issue in issues if issue.get("reason") != "acceptance_registration"}
        registration = [issue for issue in issues if issue.get("reason") == "acceptance_registration"
                        and issue["criterion"] not in hard_keys]
        if registration and state.get("acceptance_repaired_cycle") != state["cycle"] and client:
            state["acceptance_repair"] = {"pending": list(dict.fromkeys(issue["criterion"] for issue in registration)),
                                          "evidence": checkpoint["evidence"]}
            state.pop("review_checkpoint")
            state.update(status="acceptance", issues=registration)
            return None
        if registration:
            state.pop("review_checkpoint")
            return issues, checkpoint["evidence"]
    hard = [issue for issue in issues if issue.get("reason") != "acceptance_registration"]
    if hard:
        # 客观硬失败（语法/单测/命令实际失败、交付物缺失、需求未覆盖）已足以阻断，
        # 不再消耗模型做主观复核，直接返回这些硬问题进入返工。
        state.pop("review_checkpoint")
        return issues, checkpoint["evidence"]
    if not client:
        issues.append(_issue("离线模板产物需要独立代码审查，启用模型后可继续"))
    elif pending:
        item = pending[0]
        context, instruction = _review_context(state, checkpoint, item, root)
        try:
            try:
                reviewed = _ask_with_timeout_retry(
                    client, "独立代码审查 Agent",
                    instruction + '仅在以下情况列问题：违反规格明确要求或验收条件；已登记的检查/测试/命令实际失败；交付物缺失或不可运行。'
                    '代码风格、命名、未用导入、加固建议、规格未禁止的存储或精度选择、测试覆盖建议、规格未提及的边界用例、文档措辞差异都不算问题。'
                    '返回 {"issues":[{"message":"问题","path":"文件路径","line":行号,"repro":"复现依据"}],"approved":true}。'
                    '每条问题必须给 repro：可复现的位置（文件+行号）、失败命令或测试编号；没有 repro 的意见会被直接丢弃，不要凭印象提意见。'
                    '没有上述实质问题就把 issues 留空并批准。', context)
            except ValueError as exc:
                raise IncompleteModelOutput(str(exc)) from exc
            findings = reviewed.get("issues")
            if not isinstance(findings, list) or not all(isinstance(text, (str, dict)) for text in findings):
                raise IncompleteModelOutput("审查 Agent 未返回有效问题列表")
            if not findings and not isinstance(reviewed.get("approved"), bool):
                raise IncompleteModelOutput("审查 Agent 未返回有效的批准状态")
            if not findings and reviewed.get("approved") is False:
                findings = [{"message": "审查 Agent 未批准此项交付",
                             "path": item.get("path", ""), "repro": "review.approved=false"}]
        except IncompleteModelOutput:
            start, end = item["start"], item["end"]
            min_span = 500 if "path" in item else 1
            if end - start <= min_span:
                raise
            middle = (start + end) // 2
            pending[:1] = [{**item, "end": middle}, {**item, "start": middle}]
            return None
        name = item.get("path", "")
        admitted, dropped = _admissible_findings(findings, name)
        if dropped and reviewed.get("approved") is not True:
            # 明确的"不批准"是决策信号，不能因为缺复现依据就静默放行；
            # 这类意见保留并标记 ungrounded，用于返工与统计，而不是当成噪音丢掉。
            admitted.extend((text, name, 0, "") for text in dropped)
            dropped = []
        known = {_issue_fingerprint(issue) for issue in issues}
        for message, path, line, repro in admitted:
            where = path or name
            text = message if not line else f"{message}（第 {line} 行）"
            issue = _issue(text, state["files"].get(where, []), where)
            fingerprint = _issue_fingerprint(issue)
            if fingerprint not in known:
                known.add(fingerprint)
                if repro:
                    issue["repro"] = repro
                else:
                    issue["ungrounded"] = True
                issues.append(issue)
        if dropped:
            # 无复现依据的意见不进入返工，只留痕：这是"审查不能靠印象"的可观测证据（ADR-007 D6）。
            _emit(recorder, "review.dropped", stage="review", actor="review-agent",
                  data={"cycle": state["cycle"], "count": len(dropped), "path": name,
                        "approved": reviewed.get("approved"), "samples": dropped[:3]})
        pending.pop(0)
        checkpoint["completed"] += 1
        if pending:
            return None
    state.pop("review_checkpoint")
    return issues, checkpoint["evidence"]


def _run_unit_tests(root, files):
    script = """import json, pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path.cwd()))
class Result(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        collected.append(test.id())

    def addSuccess(self, test):
        super().addSuccess(test)
        passed.append(test.id())
passed = []
collected = []
suite = unittest.defaultTestLoader.discover('tests')
result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
print(json.dumps({"passed": passed, "collected": collected}))
sys.exit(0 if passed and result.wasSuccessful() else 1)
"""
    try:
        with tempfile.TemporaryDirectory() as scratch:
            test_root = Path(scratch) / "workspace"
            test_root.mkdir()
            temp_dir = Path(scratch) / "temp"
            temp_dir.mkdir()
            if len(files) > 1000:
                return {"kind": "unit_tests", "ok": False, "passed": [], "detail": "工作区文件数量超过测试上限"}
            for name in sorted(files):
                source = file_path(root, name)
                if source.is_symlink() or not source.is_file():
                    continue
                if source.stat().st_size > MAX_FILE_BYTES:
                    return {"kind": "unit_tests", "ok": False, "passed": [], "detail": f"测试文件超过大小上限：{name}"}
                destination = test_root / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            proc = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", script], cwd=test_root,
                                  env=product_checks.command_environment(temp_dir), capture_output=True,
                                  encoding="utf-8", errors="replace", timeout=product_checks.PROJECT_CHECK_TIMEOUT)
        lines = proc.stdout.splitlines()
        ids = json.loads(lines[-1]) if lines else {"passed": [], "collected": []}
        return {"kind": "unit_tests", "ok": proc.returncode == 0 and bool(ids["passed"]),
                **ids, "detail": proc.stderr[-5000:]}
    except subprocess.TimeoutExpired as exc:
        output = (exc.stderr or b"").decode("utf-8", errors="replace")
        detail = f"单元测试超过 {exc.timeout} 秒。\n" + output[-4500:]
        return {"kind": "unit_tests", "ok": False, "passed": [], "detail": detail}
    except (OSError, ValueError) as exc:
        return {"kind": "unit_tests", "ok": False, "passed": [], "detail": str(exc)}


def _fallback_split(parent):
    """编排器不肯拆分工具超限任务时的确定性兜底：拆成"骨架 + 收尾"两个顺序步骤。"""
    criteria = list(parent.get("acceptance_criteria") or []) or ["任务验收条件满足"]
    deliverable = parent.get("deliverable") or parent.get("title") or "任务产物"
    return {"task_id": parent["task_id"], "parts": [
        {"title": parent.get("title", "任务") + "（骨架）",
         "description": "先搭建项目骨架与基础结构文件，为后续功能实现打底，不追求一次完成全部细节。",
         "deliverable": deliverable, "acceptance_criteria": ["骨架文件已创建，结构清晰且可被导入"]},
        {"title": parent.get("title", "任务"),
         "description": parent.get("description", ""), "deliverable": deliverable,
         "acceptance_criteria": criteria},
    ]}


def _backfill_refs(task, tasks, requirements):
    """为缺出处的跨切任务（文档/集成/骨架）补挂上溯需求引用，返回是否补挂成功。

    优先级：沿 depends_on 继承上游任务已引用的需求 → 标题/描述/交付物与需求文本
    字符重合度最高的需求 → 兜底第一条需求。仅用于返工兜底恢复，避免编排器反问死锁。
    """
    existing = {r.get("req_id") for r in task.get("source_refs", [])} & set(requirements)
    if existing:
        return False
    picked = []
    for dep in task.get("depends_on", []):
        parent = tasks.get(dep)
        if not parent:
            continue
        for ref in parent.get("source_refs", []):
            rid = ref.get("req_id")
            if rid in requirements and rid not in picked:
                picked.append(rid)
    if not picked:
        text = f"{task.get('title', '')} {task.get('description', '')} {task.get('deliverable', '')}"
        chars = set(text)
        best, best_score = None, 0
        for rid, req in requirements.items():
            score = len(chars & set(req.get("text", "")))
            if score > best_score:
                best, best_score = rid, score
        if best and best_score > 0:
            picked.append(best)
    if not picked:
        picked.append(next(iter(requirements)))
    task["source_refs"] = [
        {"req_id": rid, "section": requirements[rid].get("section", ""),
         "line": int(requirements[rid].get("line") or 0), "quote": requirements[rid].get("text", "")}
        for rid in picked[:2]
    ]
    return True


def _split_repair_tasks(tasks, splits, eligible):
    if not isinstance(splits, list):
        raise ValueError("子任务拆分须为数组")
    created = {}
    for split in splits:
        if not isinstance(split, dict) or not isinstance(split.get("task_id"), str):
            raise ValueError("拆分缺少原任务编号")
        tid = split["task_id"]
        if tid not in eligible or tid in created:
            raise ValueError(f"无法拆分任务 {tid}：仅可对本轮直接返工任务拆分一次")
        parts = split.get("parts")
        if not isinstance(parts, list) or not 2 <= len(parts) <= 4:
            raise ValueError(f"{tid} 须拆为 2–4 个可独立执行的步骤")
        parent = tasks[tid]
        dependencies = parent["depends_on"]
        part_ids = []
        for index, part in enumerate(parts):
            fields = ("title", "description", "deliverable")
            if not isinstance(part, dict) or any(not isinstance(part.get(key), str) or not part[key].strip() for key in fields):
                raise ValueError(f"{tid} 的每个步骤须有标题、说明和交付物")
            conditions = part.get("acceptance_criteria")
            if not isinstance(conditions, list) or not conditions or not all(isinstance(c, str) and c.strip() for c in conditions):
                raise ValueError(f"{tid} 的每个步骤须有明确的验收条件")
            last = index == len(parts) - 1
            part_id = tid
            if not last:
                suffix = index + 1
                part_id = f"{tid}-S{suffix}"
                while part_id in tasks:
                    suffix += 1
                    part_id = f"{tid}-S{suffix}"
            criteria = list(parent["acceptance_criteria"]) if last else []
            criteria.extend(c for c in dict.fromkeys(item.strip() for item in conditions) if c not in criteria)
            tasks[part_id] = {**parent, **{key: part[key].strip() for key in fields},
                              "task_id": part_id, "status": "ready", "depends_on": dependencies,
                              "acceptance_criteria": criteria}
            dependencies = [part_id]
            part_ids.append(part_id)
        created[tid] = part_ids
    return created


def _repair(state, pipeline, cfg, client, recorder):
    if state["cycle"] >= MAX_REPAIR_CYCLE:
        # F-4：人工答复会把 repair_until 重置成 cycle+2，等于无限续期。这里给一个与答复次数无关的硬上限。
        state.update(status="waiting", repair_cap_reached=True,
                     question=(f"已达返工总轮次上限（{MAX_REPAIR_CYCLE} 轮，不随人工答复重置）。"
                               "可以带已知问题交付（仅提示级问题），或修改任务契约 / 规格后重新开始一轮。"))
        _emit(recorder, "repair.cap", stage="repair", actor="orchestrator", status="warn",
              data={"cycle": state["cycle"], "limit": MAX_REPAIR_CYCLE})
        return
    if not client:
        state.update(status="waiting", question="请启用模型继续审查和修复。")
        return
    exhausted = {tid for issue in state["issues"]
                 if issue.get("reason") == "tool_limit" or issue["message"].startswith("执行 Agent 达到工具调用上限")
                 for tid in issue["task_ids"]}
    issue_tasks = {tid for issue in state["issues"] for tid in issue["task_ids"]}
    only_tool_limits = bool(exhausted) and all(
        issue.get("reason") == "tool_limit" or issue["message"].startswith("执行 Agent 达到工具调用上限")
        for issue in state["issues"])
    error = ""
    for _ in range(REPAIR_PLAN_ATTEMPTS):
        try:
            result = ask(client, f"第 {state['cycle'] + 1} 轮编排器 Agent",
                 '依据失败证据制定修复，返回 {"task_ids":["任务ID"],"question":"无法继续时向用户提出的问题",'
                 '"updates":[{"task_id":"已有任务ID","description":"修复指导","depends_on":["已有任务ID"],'
                 '"requirement_ids":["新增关联的规格需求ID"]}],'
                 '"splits":[{"task_id":"原任务ID","parts":[{"title":"步骤名","description":"实现说明",'
                 '"deliverable":"可独立提交的文件改动","acceptance_criteria":["可验证的条件"]}]}]}。'
                 '工具调用耗尽的任务必须通过 splits 拆成 2–4 个有顺序的真实任务，每个步骤单独执行。'
                 '最后一步沿用原任务编号，负责最后一块改动和原任务全部验收条件；其余步骤提供各自验收。'
                 '若仅发生工具超限，只允许指定当前超限的任务，不得重拆已完成的前置任务。'
                 '拆分会自动设置步骤间的顺序；没有明确必要时不要改动已有依赖。'
                 '若有 previous_plan_error，请纠正其中指出的问题，再返回完整计划。'
                 '若无合理拆法，请给出 question。仅安排 allowed_project_commands 列出的程序，'
                 '未授权时只安排语法检查和编写测试，HTTP 验证可用 Python urllib.request。',
                 {**_fit_context(state, {**_context(state), "tasks": state["tasks"], "done_task_ids": state["done"],
                                            # 精简证据包（P1）：替代把整份 history/issues 塞进 prompt，
                                            # 每条带 task_id / cycle 引用，模型能回指但不会被"报告洪水"淹掉。
                                            "evidence": metrics.flow_evidence_packet(state, max_items=8),
                                            "required_split_task_ids": sorted(exhausted),
                                            "previous_plan_error": error, **_tools_context(state)})})
            _apply_repair(state, pipeline, cfg, recorder, result, issue_tasks, exhausted, only_tool_limits)
            return
        except (ValueError, IncompleteModelOutput) as exc:
            error = str(exc)
    state.update(status="waiting", question=f"修复计划无法应用：{error}。请补充返工范围或任务依赖。")


def _apply_repair(state, pipeline, cfg, recorder, result, issue_tasks, exhausted, only_tool_limits):
    known = {task["task_id"] for task in state["tasks"]}
    tasks = {task["task_id"]: copy.deepcopy(task) for task in state["tasks"]}
    requirements = {req["req_id"]: req for req in state["spec"]["requirements"]}
    # 编排器只反问、不给结构化方案时的确定性兜底，避免 waiting↔repair 死循环。
    if result.get("question"):
        if only_tool_limits and exhausted:
            fallback = [_fallback_split(tasks[tid]) for tid in sorted(exhausted)
                        if tid in tasks and "-S" not in tid]
            if fallback:
                result = {**result, "question": "", "splits": list(result.get("splits", [])) + fallback,
                          "task_ids": result.get("task_ids") or sorted(exhausted)}
        else:
            backfilled = [tid for tid in sorted(issue_tasks)
                          if tid in tasks and _backfill_refs(tasks[tid], tasks, requirements)]
            if backfilled:
                result = {**result, "question": "", "task_ids": result.get("task_ids") or backfilled}
    if result.get("question"):
        state.update(status="waiting", question=str(result["question"]))
        return
    choices = result.get("task_ids")
    if not isinstance(choices, list) or not all(isinstance(tid, str) and tid in known for tid in choices):
        raise ValueError("修复编排返回了无效任务")
    rewrites = result.get("updates", [])
    if not isinstance(rewrites, list):
        raise ValueError("修复编排更新必须是数组")
    direct = set(choices) | issue_tasks
    for update in rewrites:
        if not isinstance(update, dict) or not isinstance(update.get("task_id"), str) or update["task_id"] not in tasks:
            raise ValueError("修复编排引用了不存在的任务")
        tid = update["task_id"]
        dependencies = update.get("depends_on")
        if dependencies is not None:
            if not isinstance(dependencies, list) or not all(isinstance(dep, str) and dep in tasks and dep != tid for dep in dependencies):
                raise ValueError("修复编排的依赖无效")
            tasks[tid]["depends_on"] = list(dict.fromkeys(dependencies))
        description = update.get("description")
        if isinstance(description, str) and description.strip():
            tasks[tid]["description"] = description.strip()
        req_ids = update.get("requirement_ids", [])
        if not isinstance(req_ids, list) or not all(isinstance(rid, str) and rid in requirements for rid in req_ids):
            raise ValueError("修复编排引用了未知的需求")
        refs = tasks[tid].setdefault("source_refs", [])
        old = {ref["req_id"] for ref in refs}
        for rid in dict.fromkeys(req_ids):
            if rid not in old:
                req = requirements[rid]
                refs.append({"req_id": rid, "section": req.get("section", ""), "line": req.get("line", 0), "quote": req["text"]})
        direct.add(tid)
    if only_tool_limits and direct - exhausted:
        unrelated = "、".join(sorted(direct - exhausted))
        raise ValueError(f"仅可返工工具调用超限的任务，移除无关任务 {unrelated}")
    if not direct:
        state.update(status="waiting", question="请说明哪些任务应修复，或补充对应的需求与验收信息。")
        return
    splits = _split_repair_tasks(tasks, result.get("splits", []), direct)
    if exhausted - splits.keys():
        missing = "、".join(sorted(exhausted - splits.keys()))
        raise ValueError(f"编排器未能为 {missing} 生成独立子任务")
    impacted = direct | {tid for ids in splits.values() for tid in ids}
    # 影响域回退（ADR-007 S4）：默认只带一层下游，连续两轮无进展才退回全量传递闭包。
    # 全量闭包的代价是"一处小错，整个项目重跑"，既烧额度又掩盖真实影响面。
    if state.get("stall_rounds", 0) >= REVIEW_STALL_LIMIT:
        while True:
            downstream = {task["task_id"] for task in tasks.values() if impacted.intersection(task["depends_on"])}
            if downstream <= impacted:
                break
            impacted.update(downstream)
        scope_mode = "global"
    else:
        impacted |= _direct_downstream(impacted, tasks.values())
        scope_mode = "direct"
    state.setdefault("impact_scope", []).append(
        {"cycle": state["cycle"], "mode": scope_mode, "tasks": sorted(impacted)})
    done = sorted(set(state["done"]) - impacted)
    if state["plan"].get("blocked"):
        replanned = pipeline.reorchestrate({**state, "tasks": list(tasks.values())}, cfg)
    else:
        replanned = pipeline.dynamic_replan({**state, "tasks": list(tasks.values()), "done_task_ids": done,
                                            "failed_task_ids": sorted(impacted), "cause": "code_review"}, cfg, recorder=recorder)
    if not replanned.get("ok"):
        raise ValueError(str(replanned.get("error") or "无法重新编排任务"))
    blocked = replanned["plan"].get("blocked", [])
    if blocked:
        detail = "；".join(f"{item['task_id']}：{item['reason']}" for item in blocked[:6])
        raise ValueError(f"修复计划仍有阻塞：{detail}")
    state.setdefault("plan_history", []).append(state["plan"])
    current_tasks = {task["task_id"]: task for task in replanned["tasks"]}
    for criterion in state["criteria"]:
        if criterion["origin"] == "plan":
            criterion["source_refs"] = current_tasks[criterion["task_id"]]["source_refs"]
    known_criteria = {criterion["id"] for criterion in state["criteria"]}
    for tid in sorted({child for ids in splits.values() for child in ids}):
        task = current_tasks[tid]
        state["criteria"].extend(_criterion(f"{tid}-AC{i}", tid, text, "plan", task["source_refs"])
                                 for i, text in enumerate(task["acceptance_criteria"], 1)
                                 if f"{tid}-AC{i}" not in known_criteria)
    if splits:
        state.setdefault("task_splits", []).append({"cycle": state["cycle"] + 1, "tasks": splits})
    state.update(status="execute", plan=replanned["plan"], tasks=replanned["tasks"],
                 done=done, batch=0, cycle=state["cycle"] + 1)
    _emit(recorder, "repair.plan", stage="repair", actor="orchestrator",
          data={"cycle": state["cycle"], "tasks": sorted(direct), "splits": splits,
                "scope": scope_mode, "impacted": sorted(impacted),
                "batches": len(replanned["plan"].get("batches", [])), "done": len(done)})


PAYMENT_QUESTION = "模型服务额度/账户受限（HTTP 402 余额不足 / 403 免费额度耗尽 / 400 账户欠费或访问受限），已暂停。充值、解除限制或切换可用模型后可重试当前阶段。"


def _payment_issue(issue):
    if issue.get("reason") == "payment_required":
        return True
    message = issue.get("message", "")
    return issue.get("reason") in (None, "execution_error") and (
        message.startswith("HTTP 402:")
        or ("HTTP 403:" in message and "insufficient_quota" in message)
        or ("HTTP 400:" in message and any(k in message for k in ("Arrearage", "Access denied", "overdue-payment"))))


def payment_retry_stage(state):
    if state["status"] not in {"waiting", "repair"} or state.get("waiting_for_tests"):
        return None
    if stage := state.get("payment_retry_stage"):
        return stage
    if state["issues"] and all(_payment_issue(issue) for issue in state["issues"]):
        return "execute"
    return None


def can_retry_acceptance(state):
    return (state["status"] == "waiting" and not state.get("waiting_for_tests")
            and not state.get("payment_retry_stage") and bool(state["issues"])
            and all(issue.get("reason") == "invalid_acceptance_check" or (
                issue.get("reason") == "execution_error" and issue["message"] in {
                    "验收检查无效", "引用未知的验收条件或缺少新增条件说明", "批量验收检查必须是至多 24 项的数组",
                })
                    for issue in state["issues"]))


def can_resume_acceptance_review(state):
    if (state["status"] != "waiting" or not state.get("require_product_checks") or not state["allow_tests"]
            or len(state["done"]) != len(state["tasks"])):
        return False
    if state.get("acceptance_repair", {}).get("pending"):
        return not state.get("acceptance_retry_blocked")
    if not state["history"]:
        return False
    last = state["history"][-1]
    return (last["cycle"] == state["cycle"] and not last.get("superseded")
            and any(i.get("reason") == "acceptance_registration" or i["message"] == "缺少可运行的逐项验收证据"
                    for i in last["issues"]))


def review_retry_reason(state):
    if (state["status"] != "waiting" or not state["allow_tests"] or state.get("model_retry_stage")
            or payment_retry_stage(state) or not state["history"]):
        return ""
    last = state["history"][-1]
    if last["cycle"] != state["cycle"] or last.get("superseded"):
        return ""
    if any(
        item.get("kind") == "syntax" and not item.get("ok") and item.get("path", "").endswith(".py")
        and "UnicodeEncodeError" in item.get("detail", "") and "surrogates not allowed" in item.get("detail", "")
        and 'ast.py"' in item.get("detail", "")
        for item in last["evidence"]
    ):
        return "平台语法检查编码错误"
    if any(
        item.get("command_kind") == "browser" and not item.get("ok")
        and "BrowserType.launch: EPERM" in item.get("detail", "")
        and "mkdtemp" in item.get("detail", "") and "playwright-artifacts-" in item.get("detail", "")
        for item in last["evidence"]
    ):
        return "浏览器临时目录权限错误"
    unit_result = next((item for item in last["evidence"] if item.get("kind") == "unit_tests" and item.get("ok")), {})
    legacy_failures = {(item["criterion"], item["path"]) for item in last["evidence"]
                       if item.get("kind") == "acceptance" and not item.get("ok") and "method" not in item}
    if unit_result and any(
        check["method"] == "unit_test" and (criterion_id, check["path"]) in legacy_failures
        and _verified_test_id(check, unit_result) not in (None, check["expected"])
        for criterion_id, checks in state["checks"].items() for check in checks
    ):
        return "历史验收记录包含可按测试文件解析的旧版测试引用"
    return ""


def _pause_model_stage(state, error):
    stage = state["status"]
    state.update(status="waiting", model_retry_stage=stage,
                 question=f"{error}。进度已保存，可以重试当前阶段。")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _interaction(state, action, **data):
    entry = {"action": action, "at": _now(), "status": state.get("status"), "batch": state.get("batch"), **data}
    state.setdefault("interactions", []).append(entry)
    return entry


def pause(state, reason=""):
    """在批次边界暂停推进。暂停不改执行状态，只阻止下一次 advance 调模型。"""
    if state.get("status") == "delivered":
        raise ValueError("已交付的会话不能再暂停")
    if state.get("status") == "waiting":
        raise ValueError("会话正在等待用户处理，无需暂停")
    if state.get("paused"):
        return {"paused": True, "already": True, "pause_reason": state.get("pause_reason", "")}
    entry = _interaction(state, "pause", reason=(reason or PAUSE_REASON_DEFAULT)[:200])
    state.update(paused=True, pause_reason=entry["reason"],
                 paused_at=entry["at"], paused_batch=state.get("batch"))
    return {"paused": True, **entry}


def resume(state):
    """清除暂停标记，下一次 advance 继续推进（不在此处自动跑批次，便于前端控制）。"""
    if state.get("status") == "delivered":
        raise ValueError("已交付的会话无需继续")
    if not state.get("paused"):
        return {"paused": False, "already": True}
    entry = _interaction(state, "resume", paused_batches=state.get("batch"))
    state.update(paused=False, pause_reason="", paused_at="", paused_batch=None)
    return {"paused": False, **entry}


def requires_signoff(state):
    """该会话是否卡在人工签收门上（course 档 delivered 且尚未签收）。"""
    return (state.get("status") == "delivered" and state.get("gate_profile", "course") == "course"
            and not state.get("signoff"))


def signoff(state, operator="human", cycle=0):
    """人工签收（ADR-007 S5）：交付完成的最后一道人工门，签收后才允许写回项目与打包下载。"""
    if state.get("status") != "delivered":
        raise ValueError("只有审查通过（delivered）的交付才能签收")
    if state.get("signoff"):
        return {"signoff": state["signoff"], "already": True}
    entry = _interaction(state, "signoff", by=str(operator or "human")[:80],
                         profile=state.get("gate_profile", "course"),
                         cycle=int(cycle or state.get("cycle") or 0),
                         files=len(state.get("files") or {}))
    state["signoff"] = {"by": entry["by"], "at": entry["at"], "cycle": entry["cycle"],
                        "profile": entry["profile"]}
    return {"signoff": state["signoff"]}


def _takeover_checks(state, task, root, files, checks):
    """接管任务的验收登记：默认逐条人工确认；也接受可执行证据，由审查阶段真跑。"""
    tid = task["task_id"]
    provided = checks if isinstance(checks, list) else []
    entries, unknown = [], []
    if provided:
        for check in _worker_checks(state, task, root, provided):
            criterion = check.pop("criterion")
            entries.append((criterion["id"], check))
        return entries
    for criterion in state["criteria"]:
        if criterion["task_id"] != tid or criterion["origin"] not in ("plan", "spec"):
            continue
        entries.append((criterion["id"], {"task_id": tid, "path": files[0],
                                          "method": HUMAN_CHECK_METHOD, "expected": criterion["text"]}))
    if not entries:
        unknown.append(tid)
    return entries


def takeover(state, root, task_id, files, note="", checks=None, actor="human", recorder=None):
    """人把某个任务自己做完：声明产物文件 + 验收登记，任务直接并入已完成集，跳过模型执行。"""
    if state.get("status") == "delivered":
        raise ValueError("已交付的会话不能再接管任务")
    tid = str(task_id or "").strip()
    task = next((item for item in state["tasks"] if item["task_id"] == tid), None)
    if task is None:
        raise ValueError(f"任务 {tid} 不存在")
    if tid in state["done"]:
        raise ValueError(f"任务 {tid} 已完成，无需接管")
    if tid in state.get("takeovers", {}):
        raise ValueError(f"任务 {tid} 已被接管")
    names = files if isinstance(files, list) else []
    if not names:
        raise ValueError("接管需要声明至少一个已完成的工作区文件")
    if len(names) > MAX_TAKEOVER_FILES:
        raise ValueError(f"一次最多接管 {MAX_TAKEOVER_FILES} 个文件")
    rels = []
    for name in names:
        rel, path = _path(root, name)
        if not path.is_file():
            raise ValueError(f"{rel} 不在工作区，请先把人工完成的文件放进去")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"{rel} 超过单文件上限")
        if rel not in rels:
            rels.append(rel)
    entries = _takeover_checks(state, task, root, rels, checks)
    for rel in rels:
        state["files"][rel] = sorted(set(state["files"].get(rel, [])) | {tid})
    for key, check in entries:
        current = [item for item in state["checks"].get(key, []) if item["task_id"] != tid]
        state["checks"][key] = current + [check]
    state["done"].append(tid)
    state["changes"][tid] = {"files": sorted(rels), "tools": [HUMAN_CHECK_METHOD]}
    state.setdefault("takeovers", {})[tid] = {"files": sorted(rels), "note": str(note or "")[:200],
                                              "actor": str(actor or "human")[:80], "at": _now()}
    entry = _interaction(state, "takeover", task_id=tid, files=sorted(rels),
                         checks=len(entries), note=str(note or "")[:200])
    _emit(recorder, "human.decision", stage="interaction", actor=str(actor or "human"),
          data={"action": "takeover", "task_id": tid, "files": sorted(rels), "checks": len(entries)})
    return {"takeover": tid, "files": sorted(rels), "checks": len(entries), **entry}


def issue_severity(issue):
    """问题分级（F-5）：阻断级必须修完；提示级才允许人工放行。

    阻断级的共同点是"结构性/安全性"，不是文风或覆盖率意见：契约死局、缺授权、
    验收参数无效、测试被篡改、规格漂移、合并冲突、额度受限。
    实现在 metrics（与复盘/证据包共用同一口径），这里只是转发。
    """
    return metrics.issue_severity(issue)


def blocking_issues(state):
    return metrics.blocking_issues(state)


def deliver_with_issues(state, note=""):
    """带已知问题交付（F-1/F-2 出口）：审查反复不收敛时，由人明确放行并留痕。

    只允许在 waiting 且确有未解决问题时调用——否则"带已知问题交付"会变成一个
    绕过审查的通用按钮。放行后仍受签收门约束（course 档还要人工签收）。
    F-5 起只放行提示级问题，阻断级必须修完，避免"一行契约死局也能被放过去"。
    """
    if state.get("status") != "waiting":
        raise ValueError("只有等待人工处理时才能带已知问题交付")
    issues = state.get("issues") or []
    if not issues:
        raise ValueError("当前没有未解决问题，请直接继续推进")
    blocking = blocking_issues(state)
    if blocking:
        raise ValueError(
            f"仍有 {len(blocking)} 条阻断级问题（{blocking[0].get('message', '')[:60]}…），"
            "必须先修复或改契约；只有提示级问题允许带交付")
    state["known_issues"] = [
        {"message": _normalize_message(issue.get("message", "")), "tasks": list(issue.get("task_ids") or []),
         "reason": issue.get("reason", ""), "path": issue.get("path", ""), "severity": issue_severity(issue)}
        for issue in issues[:20]
    ]
    _interaction(state, "deliver_with_issues", count=len(state["known_issues"]), note=str(note or "").strip()[:500])
    state.update(status="delivered", issues=[], review_digest="", review_keys=[], stall_rounds=0, question="")
    return {"delivered_with_issues": len(state["known_issues"])}


def advance(state, root, pipeline, cfg, client=None, recorder=None, answer="", allow_tests=False,
            on_checkpoint=None, plan_client=None, action="", review_client=None, grants=None):
    """Advance one batch or decision. State is persisted by the caller.

    action：pause / resume 只改交互状态，不推进流水线；缺省按 status 正常推进。
    grants：人工显式授权的写入路径（F-1 正门），只在 waiting 答复时生效。
    暂停后 advance 一律不调模型，等 resume 后由下一次调用继续，保证批次边界可停。
    on_checkpoint(state)：每批成功产物落地后回调一次，供调用方把会话检查点写盘，
    避免长批次中断后丢失已完成任务。
    plan_client：规划角色专用客户端（分解、返工编排）；缺省退回 client。
    review_client：代码审查角色专用客户端；缺省退回 plan_client。换成异构模型是为了
    打断"实现者自己判自己"的相关性盲区（ADR-007 D6）。
    """
    action = str(action or "").strip().lower()
    if action == "pause":
        result = pause(state, answer)
        _emit(recorder, "human.decision", stage="interaction", actor="human",
              data={"action": "pause", "batch": state.get("batch"), "reason": state.get("pause_reason", "")})
        if on_checkpoint:
            on_checkpoint(state)
        return result
    if action == "resume":
        result = resume(state)
        _emit(recorder, "human.decision", stage="interaction", actor="human",
              data={"action": "resume", "batch": state.get("batch")})
        if on_checkpoint:
            on_checkpoint(state)
        return result
    if action == "signoff":
        result = signoff(state, operator=answer or "human", cycle=state.get("cycle") or 0)
        _emit(recorder, "human.decision", stage="interaction", actor="human",
              data={"action": "signoff", "by": state["signoff"]["by"], "profile": state["signoff"]["profile"],
                    "files": len(state.get("files") or {})})
        if on_checkpoint:
            on_checkpoint(state)
        return result
    if action == "deliver_with_issues":
        result = deliver_with_issues(state, answer)
        _emit(recorder, "human.decision", stage="interaction", actor="human",
              data={"action": "deliver_with_issues", "count": result["delivered_with_issues"],
                    "profile": state.get("gate_profile", "course")})
        if on_checkpoint:
            on_checkpoint(state)
        return result
    if state.get("paused"):
        return {"paused": True, "need_resume": True, "pause_reason": state.get("pause_reason", "")}
    plan_client = plan_client or client
    assert_spec_frozen(state)
    if stage := state.get("model_retry_stage"):
        if not client:
            state["question"] = "请启用模型服务后重试当前阶段。"
            return
        state.pop("model_retry_stage")
        state.update(status=stage, question="")
    stage = payment_retry_stage(state)
    if stage:
        if not client:
            state.update(status="waiting", payment_retry_stage=stage,
                         question="请启用模型服务后重试当前阶段。")
            return
        state.pop("payment_retry_stage", None)
        state.update(status=stage, question="", issues=[i for i in state["issues"] if not _payment_issue(i)])
    try:
        _advance(state, root, pipeline, cfg, client, recorder, answer, allow_tests, on_checkpoint,
                 plan_client, review_client, grants)
    except LLMPaymentRequired:
        state.update(payment_retry_stage=state["status"], status="waiting", question=PAYMENT_QUESTION)
    except (LLMTimeout, IncompleteModelOutput) as exc:
        _pause_model_stage(state, exc)


def _advance(state, root, pipeline, cfg, client, recorder, answer, allow_tests, on_checkpoint=None,
             plan_client=None, review_client=None, grants=None):
    plan_client = plan_client or client
    review_client = review_client or plan_client
    status = state["status"]
    if status == "delivered":
        return
    if status == "waiting":
        if reason := review_retry_reason(state):
            state["history"][-1].update(superseded=True, superseded_reason=reason)
            state.update(status="review", question="", issues=[])
            return
        if can_resume_acceptance_review(state):
            last = state["history"][-1] if state["history"] else None
            state.pop("acceptance_repaired_cycle", None)
            state.pop("acceptance_retry_blocked", None)
            if not state.get("acceptance_repair"):
                last.update(superseded=True, superseded_reason="验收登记重新核对")
                pending = list(dict.fromkeys(
                    issue["criterion"] for issue in last["issues"]
                    if issue.get("reason") == "acceptance_registration"
                    or issue["message"] == "缺少可运行的逐项验收证据"
                ))
                state["acceptance_repair"] = {"pending": pending, "evidence": last["evidence"]}
            state.update(status="acceptance", question="", issues=[])
            return
        if can_retry_acceptance(state):
            if not client:
                state["question"] = "请启用模型服务后重试当前批次。"
                return
            state.update(status="execute", question="")
            return
        if state.get("waiting_for_tests") and not allow_tests:
            raise ValueError("请勾选允许运行项目命令和测试后继续")
        if not answer.strip():
            raise ValueError("请先填写答复")
        state.pop("acceptance_repair", None)
        state.pop("acceptance_repaired_cycle", None)
        next_status = "review" if state.pop("waiting_for_tests", False) and allow_tests else "repair"
        answer_text = answer.strip()
        state.setdefault("user_decisions", []).append({"cycle": state["cycle"], "question": state["question"], "answer": answer_text})
        # 显式授权的路径优先；答复文本里的授权语义只作兜底（F-1 正门 / 兜底两条路都留）。
        grant_paths(state, list(grants or []) + _contract_grants(answer_text))
        state.update(status=next_status, answer=answer_text, question="", repair_until=state["cycle"] + 2,
                     allow_tests=bool(allow_tests) or state["allow_tests"])
        return
    if status == "repair":
        _repair(state, pipeline, cfg, plan_client, recorder)
        return
    if status == "acceptance":
        _repair_acceptance(state, client, root)
        return
    if status == "review":
        if not state["allow_tests"]:
            state.update(status="waiting", waiting_for_tests=True, question="请确认是否允许运行本次工作区的项目命令和测试。")
            return
        result = _review(state, root, review_client, recorder)
        if result is None:
            return
        issues, evidence = result
        state["history"].append({"cycle": state["cycle"], "evidence": evidence, "issues": issues})
        _emit(recorder, "review.result", stage="review", actor="review-agent",
              status="warn" if issues else "ok",
              data={"cycle": state["cycle"], "issues": len(issues),
                    "blocking": len([issue for issue in issues if metrics.issue_severity(issue) == "blocking"])})
        if not issues:
            state.update(status="delivered", issues=[], review_digest="", review_keys=[], stall_rounds=0)
            return
        digest = _workspace_digest(root, state)
        keys = [list(k) for k in sorted(_issue_fingerprint(issue) for issue in issues)]
        unchanged = digest == state.get("review_digest") and keys == state.get("review_keys")
        stall_rounds = state.get("stall_rounds", 0) + (1 if unchanged else 0)
        if unchanged and stall_rounds >= REVIEW_STALL_LIMIT:
            summary = "；".join(_normalize_message(issue["message"]) for issue in issues[:5])
            state.update(status="waiting", issues=issues, stall_rounds=stall_rounds,
                         question="返工后工作区与上一轮审查相比没有实质改动，以下问题仍未解决：" + summary + "。请补充处理意见后继续。")
            return
        state.update(stall_rounds=stall_rounds, review_digest=digest, review_keys=keys)
        _failed(state, issues)
        return
    batches = state["plan"]["batches"]
    if state["plan"].get("blocked"):
        issues = [_issue(str(item.get("reason") or "任务未进入执行计划"), [item["task_id"]])
                  for item in state["plan"]["blocked"]]
        state.update(status="waiting", issues=issues, question="请补充阻塞任务的依赖、出处或验收条件。")
        return
    if state["batch"] >= len(batches):
        state["status"] = "review"
        return
    tasks = {task["task_id"]: (i, task) for i, task in enumerate(state["tasks"], 1)}
    outputs = state.setdefault("batch_outputs", {})
    drafts = state.setdefault("worker_drafts", {})
    batch = batches[state["batch"]]
    tids = [tid for tid in batch["task_ids"] if tid not in state["done"] and tid not in outputs]
    if not tids:
        state["batch"] += 1
        return
    _emit(recorder, "batch.start", stage="execute", actor="orchestrator",
          data={"batch": state["batch"] + 1, "total_batches": len(batches), "tasks": tids,
                "parallel_limit": batch.get("parallel_limit", 0),
                "scope_missing": sorted(tid for tid in tids if not (tasks[tid][1].get("files_allowed") or [])),
                "scope_narrow": sorted(tid for tid in tids if _scope_narrow(tasks[tid][1])),
                "takeovers": sorted(set(tids) & set(state.get("takeovers", {})))})
    issues = []
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(tids)))) as pool:
        jobs = {tid: pool.submit(_worker, state, tasks[tid][1], root, client, tasks[tid][0]) for tid in tids}
        for tid, job in jobs.items():
            _emit(recorder, "task.start", stage="execute", actor="execution-agent", data={"task_id": tid, "batch": state["batch"] + 1})
            try:
                outputs[tid] = job.result()
            except WorkerFailure as exc:
                issue = {**_issue(str(exc), [tid]), "reason": exc.reason, "actions": exc.actions}
                issues.append(issue)
                state.setdefault("execution_failures", []).append({"cycle": state["cycle"], **issue})
                if exc.reason in {"model_timeout", "invalid_acceptance_check"}:
                    drafts[tid] = exc.draft
                    continue
            drafts.pop(tid, None)
    if not drafts:
        state.pop("worker_drafts")
    timeout_issues = [issue for issue in issues if issue["reason"] == "model_timeout"]
    # 只有整批全部超时才整体暂停模型阶段；部分超时时先落地成功产物，失败任务进返工，不被同批卡死。
    if timeout_issues and not outputs:
        state["issues"] = issues
        _pause_model_stage(state, "执行 Agent 的模型请求重试后仍超时")
        return
    conflicts = []
    if outputs:
        conflicts = _merge(state, root, outputs, client)
    conflict_tids = {tid for conflict in conflicts for tid in conflict.get("task_ids", [])}
    issues.extend(conflicts)
    clean = {tid: value for tid, value in outputs.items() if tid not in conflict_tids}
    for tid, (files, _, trace) in clean.items():
        if tid not in state["done"]:
            state["done"].append(tid)
            state["changes"][tid] = {"files": sorted(files), "tools": [item["action"]["action"] for item in trace]}
            _emit(recorder, "task.done", stage="execute", actor="execution-agent", data={"task_id": tid, "files": sorted(files)})
    # 成功产物已登记，移出待重跑缓存；冲突任务保留，待返工重排后再执行。
    for tid in list(outputs):
        if tid not in conflict_tids:
            outputs.pop(tid, None)
    if not outputs:
        state.pop("batch_outputs")
    if on_checkpoint:
        on_checkpoint(state)
    _emit(recorder, "batch.end", stage="execute", actor="orchestrator",
          data={"batch": state["batch"] + 1, "done": len(clean), "failed": len(issues),
                "files": sum(len(files) for files, _, _ in clean.values()),
                "paused": bool(state.get("paused"))})
    if stats := state.get("context_stats"):
        # 上下文预算的实际体检结果（ADR-007 S2）：超限被裁剪过就一目了然。
        _emit(recorder, "context.budget", stage="execute", actor="orchestrator",
              data={"budget": MAX_CONTEXT_CHARS, **stats})
    if issues:
        for issue in issues:
            for tid in issue["task_ids"]:
                _emit(recorder, "task.fail", stage="execute", actor="execution-agent", status="warn",
                      data={"task_id": tid, "cycle": state["cycle"], "reason": issue["message"]})
        if any(_payment_issue(issue) for issue in issues):
            state.update(status="waiting", payment_retry_stage="execute", question=PAYMENT_QUESTION, issues=issues)
        else:
            _failed(state, issues)
        return
    state["batch"] += 1
    state["issues"] = [issue for issue in state["issues"] if issue.get("reason") != "model_timeout"]


def _failed(state, issues):
    state.update(issues=issues)
    if any(issue.get("reason") == "authorization_dead_end" for issue in issues):
        # F-3：不是代码问题，是缺授权。直接问人，而不是继续返工烧额度。
        state.update(status="waiting", waiting_for_tests=True,
                     question="执行 Agent 需要运行项目命令或测试，但本会话没有授权。请确认是否允许运行项目命令和测试后继续。")
        return
    state.update(status="repair")
    if issues and all(issue.get("reason") == "invalid_acceptance_check" for issue in issues):
        state.update(status="waiting", question="验收参数在调用额度内未能纠正。可以重试当前批次。")
        return
    if state["cycle"] >= state.get("repair_until", 3):
        state.update(status="waiting", question="当前修复未通过。请补充处理意见以继续。")
