"""Web 入口：只用标准库 http.server，不装任何依赖。

    python app.py            # http://127.0.0.1:8000
    python app.py --port 8080

接口：
    GET  /                     单页界面
    GET  /api/config           可用策略、粒度预设、LLM 是否可用
    GET  /api/examples         样例规格列表
    GET  /api/example?name=xx  读一份样例规格原文
    POST /api/run              {spec_text, decompose, orchestrate} → 全链路结果
    POST /api/reorchestrate    {spec, tasks, orchestrate} → 重排计划 + 版本差异
    POST /api/simulate         {tasks, plan} → 演练推进的状态事件
    GET  /api/ping             健康检查（前端 boot 探活用），已纳入接口约定
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
import datetime
import io
import ipaddress
import shutil
import zipfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from config import (
    GRANULARITY_PRESETS,
    MODEL_PROBE_TIMEOUT,
    SERVER_PORT,
    STRATEGIES,
    DecomposeConfig,
    LLMConfig,
    OrchestrateConfig,
    load_llm_config,
    load_plan_llm_config,
    load_review_llm_config,
)
from pipeline import Pipeline, simulate
from executor import execute as execute_plan
import delivery_workflow
import local_workspace
import requirements_workflow
from idea_to_spec import (
    apply_choice_selections,
    converge_discussion_llm,
    convergence_template,
    draft_from_idea,
    draft_from_idea_llm,
)
from llm import DeepSeekClient, LLMError
from spec_parser import parse_spec
import discussion_obs
import metrics
import export
from observability import RunRecorder, list_all_runs, list_runs, load_run, open_span, read_events
from templates import get_template, list_templates, template_snapshot

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
EXAMPLES = os.path.join(ROOT, "examples")
PROJECTS = os.path.join(ROOT, "projects")

_LOCK = threading.Lock()
_WORKSPACE_LOCK = threading.Lock()
_DIRECTORY_PICKER_LOCK = threading.Lock()
_SESSION_LOCKS = tuple(threading.Lock() for _ in range(64))
_LLM_CFG = load_llm_config()
# 规划角色模型（分解、返工编排）；未单独配置时与执行模型一致。
_PLAN_CFG = load_plan_llm_config()
# 代码审查角色模型：与实现者异构，避免"自己写自己判"（ADR-007 D6）；未配置时退回规划模型。
_REVIEW_CFG = load_review_llm_config()
# 演示开关：只让"任务分解"走规则，而"想法→规格"仍然可用模型。
# 规则分解 <0.05s 且条数可复现（39/43/64），适合现场演示；模型分解约 20s。
_RULE_DECOMPOSE = (os.environ.get("SE_WORKFLOW_RULE_DECOMPOSE") or "").strip().lower() in ("1", "true", "yes")
# 真实执行开关：置 1 时执行引擎走离线模板模式（秒出、确定性），不调模型。
_RULE_EXECUTE = (os.environ.get("SE_WORKFLOW_RULE_EXECUTE") or "").strip().lower() in ("1", "true", "yes")
# 验证质量下限（ADR-007 S5）：可执行验收占比低于它就在交付卡片顶部告警，提醒结论不能只看模型自述。
VERIFY_RATE_FLOOR = 0.8
_PIPELINE = Pipeline(
    LLMConfig(api_key=_PLAN_CFG.api_key, base_url=_PLAN_CFG.base_url, model=_PLAN_CFG.model, enabled=False)
    if _RULE_DECOMPOSE
    else _PLAN_CFG
)


def _new_trace(stage: str) -> dict:
    """开一条调用链路：trace_id 贯穿本次"想法→讨论→规格"或"分解→编排"。"""
    return {
        "trace_id": uuid.uuid4().hex[:12],
        "stage": stage,
        "started_at": _now(),
        "llm_calls": [],
        "ok": True,
    }


def _finish_trace(trace: dict, started: float) -> dict:
    trace["duration_ms"] = int((time.time() - started) * 1000)
    trace["finished_at"] = _now()
    return trace


def _record_llm_call(trace: dict, name: str, model: str, t0: float, ok: bool, error: str = "") -> None:
    trace["llm_calls"].append(
        {
            "name": name,
            "model": model,
            "duration_ms": int((time.time() - t0) * 1000),
            "ok": ok,
            **({"error": str(error)[:200]} if error else {}),
        }
    )
    if not ok:
        trace["ok"] = False


def _persist_trace(project_id, trace: dict, extra: dict = None) -> None:
    """把链路写进项目快照（留最近 20 条）；写不进去也不影响主流程。"""
    if not project_id:
        return
    try:
        pid = _project_id(project_id)
        entry = dict(trace)
        if extra:
            entry.update(extra)
        entry["created_at"] = _now()
        with _WORKSPACE_LOCK:
            project = _read_project(pid)
            traces = project.setdefault("traces", [])
            traces.append(entry)
            project["traces"] = traces[-20:]
            project["updated_at"] = _now()
            _save_project(project)
    except Exception:
        pass


def _start_run(project_id, template: str, config: dict, label: str = ""):
    """开一次运行记录；观测出问题不能拖垮主流程，失败即返回 None。"""
    try:
        if _project_deleted(project_id):
            return None
        return RunRecorder.start(ROOT, project_id=project_id, template=template, config=config, label=label)
    except Exception:  # noqa: BLE001
        return None


def _finish_run(rec, status: str = "ok") -> None:
    if rec is None:
        return
    try:
        rec.finish(status=status)
    except Exception:  # noqa: BLE001
        pass


def _emit_run(rec, etype: str, **kwargs) -> None:
    if rec is None:
        return
    try:
        rec.emit(etype, **kwargs)
    except Exception:  # noqa: BLE001
        pass


def _emit_trace_calls(rec, trace: dict, begin: int, stage: str) -> int:
    """把 trace 里尚未落成事件的模型调用按阶段补发，返回已发到的下标。"""
    calls = trace.get("llm_calls") or []
    for call in calls[begin:]:
        _emit_run(
            rec,
            "llm.call" if call.get("ok", True) else "llm.fail",
            stage=stage,
            actor="pm-agent",
            status="ok" if call.get("ok", True) else "error",
            data={
                "name": call.get("name"),
                "model": call.get("model"),
                "duration_ms": call.get("duration_ms"),
                "ok": call.get("ok", True),
                **(({"error": call.get("error")}) if call.get("error") else {}),
            },
        )
    return len(calls)


def _attach_run(run_id):
    """按 run_id 接续已有运行；找不到就返回 (None, run_id)，不影响主流程。"""
    rid = str(run_id or "").strip()
    if not rid:
        return None, ""
    try:
        return RunRecorder.attach(ROOT, rid), rid
    except Exception:  # noqa: BLE001
        return None, rid


def _run_artifacts(run_id: str) -> dict:
    """读取一次运行的产物：最新版计划 + 任务清单（甘特双条 / DAG 热力的数据源）。

    产物由 pipeline 落在 run 目录 artifacts/ 下；读不到就返回空 dict，
    前端拿到空值时只画计划口径，不报错。
    """
    try:
        meta = load_run(ROOT, run_id)
    except FileNotFoundError:
        return {}
    art_dir = os.path.join(meta.get("dir") or "", "artifacts")
    out: dict = {}
    if os.path.isdir(art_dir):
        plans = sorted(
            (n for n in os.listdir(art_dir) if re.fullmatch(r"plan_v\d+\.json", n)),
            key=lambda n: int(re.findall(r"\d+", n)[0]),
        )
        if plans:
            out["plan_detail"] = _read_json_file(os.path.join(art_dir, plans[-1]))
        tasks_path = os.path.join(art_dir, "tasks.json")
        if os.path.isfile(tasks_path):
            out["tasks_detail"] = _read_json_file(tasks_path)
    return out


def _read_json_file(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _review_payload(run_id: str) -> dict:
    """把一次运行翻译成指标 + 偏差 + 归因 + 建议 + Markdown 报告。"""
    meta = load_run(ROOT, run_id)
    events = read_events(ROOT, run_id)
    summary = metrics.summarize(meta, events)
    dev = metrics.deviation(summary)
    attr = metrics.attribution(summary)
    sugs = metrics.suggestions(summary, dev)
    review = {
        "run": {k: meta.get(k) for k in ("run_id", "project_id", "label", "template", "status", "started_at", "finished_at", "event_count", "duration_ms")},
        "summary": summary,
        "deviation": dev,
        "attribution": attr,
        "suggestions": sugs,
        # 事件流门禁（P1）：先把"事件本身可不可信"摆在结论前面，避免用脏事件流讲故事
        "contract": metrics.validate_flow_events(events),
        "markdown": metrics.report_markdown(meta, summary, dev, attr, sugs, events),
    }
    return review


def _template_merged_cfgs(body: dict):
    """M4：按请求里的 template 键取模板，其 decompose/orchestrate 作为默认值打底，
    请求里显式传的字段仍然覆盖（模板打底，人说了算）。返回 (模板, 分解配置, 编排配置)。"""
    tpl = get_template(body.get("template"))
    d_src = {**((tpl or {}).get("decompose") or {}), **(body.get("decompose") or {})}
    o_src = {**((tpl or {}).get("orchestrate") or {}), **(body.get("orchestrate") or {})}
    return tpl, _decompose_cfg(d_src), _orchestrate_cfg(o_src)


def build_draft(idea: str, details: str = "", proposal: str = "", project_id=None, template: dict = None) -> dict:
    """想法 → 多体讨论 + 建设方案 + 多方评价 + 规格草稿。

    proposal 非空表示用户已选定方案，规格对齐该方案重新生成。
    模型优先（任意领域都能进），失败退回快速模板并说明原因。
    全程记录 trace（链路编号 + 每次模型调用的耗时/成败），并写入 Run Store（可回放、可复盘）。
    template：M4 项目类型模板，stages.converge=false 会真的跳过第二轮收敛。
    """
    trace = _new_trace("idea_to_spec")
    started = time.time()
    tpl_key = (template or {}).get("key") or ""
    rec = _start_run(project_id, tpl_key or "idea-to-spec", {"model": _LLM_CFG.model if _LLM_CFG.available else "rule-template", "template_snapshot": template_snapshot(template)}, (idea or "")[:40])
    idea_stage = open_span(rec, "idea", "pm-agent", chars=len(idea)).begin()
    cfg = _LLM_CFG
    if cfg.available:
        # 入口要"敢等"一点，但别把浏览器拖死：单独给 45s 上限
        quick = LLMConfig(api_key=cfg.api_key, base_url=cfg.base_url, model=cfg.model, timeout=MODEL_PROBE_TIMEOUT, enabled=cfg.enabled)
        t0 = time.time()
        try:
            draft = draft_from_idea_llm(idea, details, quick, proposal=proposal)
            draft["elapsed"] = round(time.time() - t0, 1)
            calls = (draft.get("debate_meta") or {}).get("independent_calls") or 1
            _record_llm_call(trace, f"多体讨论+规格（{calls} 次独立调用）", cfg.model, t0, True)
        except ValueError:
            idea_stage.end(status="error", error="想法内容无效")
            _finish_run(rec, "failed")
            raise
        except Exception as exc:  # 模型层任何异常都不该让入口 500：一律退回模板
            _record_llm_call(trace, "讨论与规格生成", cfg.model, t0, False, exc)
            t1 = time.time()
            draft = draft_from_idea(idea, details)
            draft["mode"] = "快速模板（模型降级）"
            draft["warning"] = f"模型生成失败，已退回快速模板：{exc}"
            _record_llm_call(trace, "模板兜底", "rule-template", t1, True)
            # 入口级降级：三阶段任一环节失败都走这里，phase 记为讨论入口（粗粒度标记）
            discussion_obs.emit_defense(rec, "LLM_CALL_FAILED", exc, "fallback_template", "R1a")
    else:
        t0 = time.time()
        draft = draft_from_idea(idea, details)
        if not draft.get("warning"):
            draft["warning"] = "未配置模型，当前为快速模板：只做结构引导，不替你编造功能。"
        _record_llm_call(trace, "模板兜底", "rule-template", t0, True)

    idea_stage.end(discussion=len(draft.get("discussion") or []), proposals=len(draft.get("proposals") or []), mode=draft.get("mode"))
    # 作业1（ADR-006）：第一轮讨论细粒度事件（R1a 发言 / R1b 互评 / R2 主持收敛）
    discussion_obs.emit_discussion_events(rec, draft)
    _emit_run(
        rec,
        "artifact.produced",
        stage="idea",
        actor="pm-agent",
        data={"kind": "discussion", "count": len(draft.get("proposals") or []), "quality": {"points": len(draft.get("discussion") or []), "proposals": len(draft.get("proposals") or []), "critiques": len(draft.get("critiques") or []), "independent_calls": (draft.get("debate_meta") or {}).get("independent_calls", 0)}},
    )
    emitted = _emit_trace_calls(rec, trace, 0, "idea")

    # 第二轮收敛（chatmanager 式）：互相回应 → 共识决策。LLM 主路径 + 规则兜底。
    # 模板的 stages.converge=false 时跳过（轻流程：一轮讨论直接出规格）。
    conv_stage = open_span(rec, "converge", "pm-agent").begin()
    stages_cfg = (template or {}).get("stages") or {}
    if not stages_cfg.get("converge", True):
        conv = {"rebuttals": [], "consensus": {"agreed": [], "diverged": [], "suggestion": []}, "converge_mode": "模板跳过收敛"}
        _record_llm_call(trace, "模板跳过收敛", "rule-template", time.time(), True)
        draft["rebuttals"] = []
        draft["consensus"] = conv["consensus"]
        draft["converge_mode"] = "模板跳过收敛"
        draft["converge_skipped"] = True
    elif draft.get("discussion"):
        t_conv = time.time()
        conv = None
        if cfg.available and draft.get("source") == "llm":
            quick_conv = LLMConfig(api_key=cfg.api_key, base_url=cfg.base_url, model=cfg.model, timeout=MODEL_PROBE_TIMEOUT, enabled=cfg.enabled)
            try:
                conv = converge_discussion_llm(
                    idea,
                    draft["discussion"],
                    draft.get("proposals") or [],
                    draft.get("evaluations") or [],
                    draft.get("open_questions") or [],
                    quick_conv,
                )
                _record_llm_call(trace, "第二轮收敛", cfg.model, t_conv, True)
            except ValueError:
                conv_stage.end(status="error")
                _finish_run(rec, "failed")
                raise
            except Exception as exc:
                _record_llm_call(trace, "第二轮收敛", cfg.model, t_conv, False, exc)
                discussion_obs.emit_defense(rec, "LLM_CALL_FAILED", exc, "fallback_rule", "converge")
                conv = None
        if conv is None:
            conv = convergence_template(draft)
            _record_llm_call(trace, "规则收敛", "rule-template", t_conv, True)
        draft["rebuttals"] = conv["rebuttals"]
        draft["consensus"] = conv["consensus"]
        draft["converge_mode"] = conv["converge_mode"]
    # 作业1（ADR-006）：第二轮细粒度事件（回应 + 共识；模板跳过收敛时 mode 会标明）
    discussion_obs.emit_discussion_events(rec, draft, round2_only=True)
    cons = draft.get("consensus") or {}
    conv_stage.end(
        rebuttals=len(draft.get("rebuttals") or []),
        agreed=len(cons.get("agreed") or []),
        diverged=len(cons.get("diverged") or []),
        mode=draft.get("converge_mode") or "",
    )
    _emit_run(
        rec,
        "artifact.produced",
        stage="converge",
        actor="pm-agent",
        data={"kind": "consensus", "count": len(cons.get("agreed") or []), "quality": {"rebuttals": len(draft.get("rebuttals") or []), "diverged": len(cons.get("diverged") or [])}},
    )
    _emit_trace_calls(rec, trace, emitted, "converge")

    _finish_trace(trace, started)
    draft["trace"] = trace
    _persist_trace(project_id, trace, {"idea": (idea or "")[:80], "mode": draft.get("mode")})
    if rec is not None:
        rec.label = str((idea or "").strip()[:60] or "未命名想法")
        _finish_run(rec, "ok")
        draft["run_id"] = rec.run_id
    return draft



def list_samples():
    """扫描 examples/ 下的 .md 规格，标题取自首行的「# 产品：xxx」。

    放一份新规格进 examples/ 就会出现在界面上，无需改代码。
    """
    items = []
    if not os.path.isdir(EXAMPLES):
        return items
    for fname in sorted(os.listdir(EXAMPLES)):
        if not fname.lower().endswith(".md"):
            continue
        fp = os.path.join(EXAMPLES, fname)
        label = fname[:-3]
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for _ in range(3):
                    line = f.readline()
                    if not line:
                        break
                    line = line.strip()
                    if line.startswith("#"):
                        label = re.sub(r"^#+\s*", "", line)
                        label = re.sub(r"^(产品|product)\s*[：:]\s*", "", label, flags=re.I).strip() or label
                        break
        except OSError:
            pass
        items.append({"name": label, "file": fname, "chars": os.path.getsize(fp)})
    return items


class Handler(BaseHTTPRequestHandler):
    server_version = "SEWorkflow/1.0"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        sys.stderr.write("[http] " + fmt % args + "\n")

    # ------------------------------------------------------------ 基础响应

    def _send(self, code: int, body: bytes, ctype: str, attachment: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
            self.send_header("X-Content-Type-Options", "nosniff")
        # 允许从其他 origin 调用（例如在内置预览面板、file:// 页面上打开界面）
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"请求体不是合法 JSON：{e}") from e

    # ------------------------------------------------------------ 路由

    def do_OPTIONS(self) -> None:
        """跨源预检：POST + JSON 头会先发 OPTIONS，这里直接放行。"""
        self._send(204, b"", "text/plain; charset=utf-8")

    def _local_request(self):
        origin = self.headers.get("Origin")
        authority = self.headers.get("Host", "")
        host = urlparse("//" + authority).hostname
        return (ipaddress.ip_address(self.client_address[0]).is_loopback
                and host in {"127.0.0.1", "localhost", "::1"}
                and (not origin or origin == "http://" + authority)
                and self.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if (path.startswith("/api/project") or path.startswith("/api/workflow-")) and not self._local_request():
                return self._json({"ok": False, "error": "请从本机项目页面操作"}, 403)
            if path in ("/api/workflow-history", "/api/project/spec"):
                project = _read_project((query.get("id") or [""])[0])
                if path == "/api/workflow-history":
                    return self._json({"ok": True, "sessions": _workflow_history(project["id"])})
                root = _bound_root(project)
                if root is None:
                    raise ValueError("请先绑定本地工作区")
                file = local_workspace.file_path(root, local_workspace.SPEC_PATH)
                if not file.exists():
                    file = local_workspace.file_path(root, local_workspace.DELIVERY_SPEC_PATH)
                if file.stat().st_size > 400_000:
                    raise ValueError("工作区规格过大")
                return self._json({"ok": True, "text": file.read_text(encoding="utf-8")})
            if path in ("/", "/index.html"):
                return self._serve_file(os.path.join(WEB, "index.html"), "text/html; charset=utf-8")
            if path == "/api/ping":
                # 健康检查端点：前端页面加载时用它判断后端是否在线（探活），
                # 返回 pid 便于开发期确认服务重启生效。已纳入①接口约定。
                return self._json({"ok": True, "service": "se-workflow", "pid": os.getpid()})
            if path in ("/api/workflow-session", "/api/workflow-artifacts"):
                sid = (query.get("id") or [""])[0]
                try:
                    session_path = _session_path(sid)
                    with _session_lock(sid):
                        session = _read_json_file(str(session_path / "state.json"))
                        if not session or _project_deleted(session.get("project_id")):
                            return self._json({"ok": False, "error": "工作流会话不存在"}, 404)
                        if path == "/api/workflow-session":
                            return self._json(_session_view(session))
                        state = session["state"]
                        if session["kind"] != "delivery" or state["status"] != "delivered":
                            return self._json({"ok": False, "error": "独立审查通过后才能下载交付物"}, 409)
                        if delivery_workflow.requires_signoff(state):
                            return self._json({"ok": False, "error": "请先完成人工签收，再下载交付物"}, 409)
                        return self._send(200, _delivery_zip(session_path, state), "application/zip",
                                          attachment="delivery-" + sid + ".zip")
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/config":
                cfg = load_llm_config(ROOT)
                return self._json(
                    {
                        "llm": cfg.to_dict(),
                        "granularity": [{"key": k, **{kk: vv for kk, vv in v.items() if kk == "label"}} for k, v in GRANULARITY_PRESETS.items()],
                        "strategies": [{"key": k, "label": v["label"], "desc": v["desc"]} for k, v in STRATEGIES.items()],
                    }
                )
            if path == "/api/templates":
                return self._json({"ok": True, "templates": list_templates()})
            if path == "/api/examples":
                return self._json({"examples": list_samples()})
            if path == "/api/projects":
                return self._json({"projects": _list_projects()})
            if path == "/api/project":
                pid = _project_id((query.get("id") or [""])[0])
                return self._json(_project_view(_read_project(pid)))
            if path == "/api/project/file":
                pid = _project_id((query.get("id") or [""])[0])
                name = (query.get("name") or [""])[0]
                fp = _project_file(_read_project(pid), name)
                if not os.path.isfile(fp):
                    return self._json({"ok": False, "error": "文件不存在"}, 404)
                with open(fp, "r", encoding="utf-8") as f:
                    return self._json({"ok": True, "name": name, "content": f.read()})
            if path == "/api/build-file":
                """托管真实执行产出的构建文件：raw 读取（预览/查看两用）。"""
                raw_pid = (query.get("id") or [""])[0].strip()
                build_id = (query.get("build_id") or [""])[0].strip()
                if raw_pid:
                    if _project_deleted(raw_pid):
                        raise FileNotFoundError("项目已删除")
                    build_dir = os.path.join(_project_dir(_project_id(raw_pid)), "build")
                elif re.fullmatch(r"[0-9a-f]{10}", build_id):
                    build_dir = os.path.join(PROJECTS, "_exec", build_id)
                else:
                    return self._json({"ok": False, "error": "缺少有效的项目或构建编号"}, 400)
                rel = (query.get("name") or [""])[0].strip()
                base = os.path.realpath(build_dir)
                fp = os.path.realpath(os.path.join(base, rel))
                if fp != base and not fp.startswith(base + os.sep):
                    return self._json({"ok": False, "error": "非法路径"}, 400)
                if not os.path.isfile(fp):
                    return self._json({"ok": False, "error": "文件不存在"}, 404)
                mime = {
                    ".html": "text/html; charset=utf-8",
                    ".js": "text/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".json": "application/json; charset=utf-8",
                    ".py": "text/plain; charset=utf-8",
                }.get(os.path.splitext(fp)[1].lower(), "text/plain; charset=utf-8")
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), mime)
            if path == "/api/example":
                name = (query.get("file") or [""])[0]
                fp = os.path.join(EXAMPLES, os.path.basename(name))
                if not os.path.isfile(fp):
                    return self._json({"ok": False, "error": "样例不存在"}, 404)
                with open(fp, "r", encoding="utf-8") as f:
                    return self._json({"ok": True, "text": f.read()})
            if path == "/api/runs":
                pid = (query.get("project_id") or [""])[0].strip()
                limit = (query.get("limit") or ["30"])[0]
                try:
                    limit = max(1, min(100, int(limit)))
                except ValueError:
                    limit = 30
                runs = list_runs(ROOT, pid, limit) if pid else list_all_runs(ROOT, limit)
                runs = [run for run in runs if not _project_deleted(run.get("project_id"))]
                return self._json({"ok": True, "runs": runs})
            if path == "/api/run":
                run_id = (query.get("id") or [""])[0].strip()
                if not run_id:
                    return self._json({"ok": False, "error": "缺少运行编号"}, 400)
                try:
                    review = _review_payload(run_id)
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "运行记录不存在"}, 404)
                events = read_events(ROOT, run_id)
                review["ok"] = True
                review["events"] = events[-300:]
                review.update(_run_artifacts(run_id))
                return self._json(review)
            if path == "/api/run/discussion-summary":
                # 作业1（ADR-006）：讨论复盘统计——收敛/交锋/防御/耗时，回放页数据源
                run_id = (query.get("id") or [""])[0].strip()
                if not run_id:
                    return self._json({"ok": False, "error": "缺少运行编号"}, 400)
                try:
                    load_run(ROOT, run_id)
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "运行记录不存在"}, 404)
                summary = discussion_obs.discussion_summary(read_events(ROOT, run_id))
                return self._json({"ok": True, "run_id": run_id, "summary": summary})
            if path == "/api/review":
                run_id = (query.get("id") or [""])[0].strip()
                if not run_id:
                    return self._json({"ok": False, "error": "缺少运行编号"}, 400)
                try:
                    review = _review_payload(run_id)
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "运行记录不存在"}, 404)
                review["ok"] = True
                return self._json(review)
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._json({"ok": False, "error": f"未知路径 {path}"}, 404)
        except FileNotFoundError:
            return self._json({"ok": False, "error": "项目或文件不存在"}, 404)
        except ValueError as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"ok": False, "error": str(e)}, 500)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except ValueError as e:
            return self._json({"ok": False, "error": str(e)}, 400)

        try:
            if (path.startswith("/api/project") or path == "/api/workflow-session") and not self._local_request():
                return self._json({"ok": False, "error": "请从本机项目页面操作"}, 403)
            if path == "/api/project/pick-directory":
                if not _DIRECTORY_PICKER_LOCK.acquire(blocking=False):
                    return self._json({"ok": False, "error": "文件夹选择器已打开"}, 409)
                try:
                    return self._json({"ok": True, "path": local_workspace.choose_directory()})
                finally:
                    _DIRECTORY_PICKER_LOCK.release()
            if path == "/api/workflow-session":
                try:
                    return self._json(_workflow_session(body))
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "工作流会话不存在"}, 404)
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                except LLMError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 502)

            if path == "/api/projects":
                name = str(body.get("name") or "").strip()[:80]
                if not name:
                    return self._json({"ok": False, "error": "项目名称不能为空"}, 400)
                with _WORKSPACE_LOCK:
                    pid = uuid.uuid4().hex
                    root = _register_workspace(body, pid) if "workspace_path" in body else None
                    os.makedirs(os.path.join(_project_dir(pid), "files"), exist_ok=False)
                    now = _now()
                    project = {"id": pid, "name": name, "created_at": now, "updated_at": now, "files": [], "messages": []}
                    if root:
                        project["workspace_path"] = str(root)
                    _save_project(project)
                return self._json({"ok": True, "project": _project_view(project)})

            if path == "/api/project/workspace":
                with _WORKSPACE_LOCK:
                    project = _read_project(body.get("project_id"))
                    if project.get("workspace_path"):
                        raise ValueError("项目已经绑定工作区")
                    root = _register_workspace(body, project["id"])
                    previous = Path(_project_dir(project["id"])) / "files"
                    files = [file.name for file in previous.iterdir() if file.is_file()] if previous.is_dir() else []
                    local_workspace.publish(root, previous, {}, files)
                    project.update(workspace_path=str(root), updated_at=_now())
                    _save_project(project)
                return self._json({"ok": True, "project": _project_view(project)})

            if path == "/api/project/delete":
                pid = _project_id(body.get("project_id"))
                try:
                    with _WORKSPACE_LOCK:
                        _delete_project(pid)
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "项目不存在"}, 404)
                return self._json({"ok": True})

            if path == "/api/project/files":
                pid = _project_id(body.get("project_id"))
                name = str(body.get("name") or "").strip()
                content = body.get("content")
                if not name or name in (".", "..") or not isinstance(content, str):
                    return self._json({"ok": False, "error": "文件名或内容无效"}, 400)
                if len(content.encode("utf-8")) > 1_000_000:
                    return self._json({"ok": False, "error": "单个文件不能超过 1 MB"}, 413)
                with _WORKSPACE_LOCK:
                    project = _read_project(pid)
                    fp = _project_file(project, name)
                    if project.get("workspace_path") and fp.exists():
                        raise ValueError("文件已存在，请在本地编辑或使用其他文件名")
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(content, encoding="utf-8", newline="")
                    project["files"] = [entry for entry in project["files"] if entry["name"] != name]
                    project["files"].append({"name": name, "size": len(content.encode("utf-8")), "updated_at": _now()})
                    project["updated_at"] = _now()
                    _save_project(project)
                return self._json({"ok": True, "project": _project_view(project)})

            if path == "/api/project/chat":
                pid = _project_id(body.get("project_id"))
                message = str(body.get("message") or "").strip()
                if not message:
                    return self._json({"ok": False, "error": "请输入消息"}, 400)
                project = _read_project(pid)
                wanted = set(body.get("context_files") or [])
                known = {x["name"] for x in _project_view(project)["files"]}
                if not wanted.issubset(known):
                    return self._json({"ok": False, "error": "所选上下文文件不存在"}, 400)
                context = []
                for name in sorted(wanted):
                    with _project_file(project, name).open(encoding="utf-8") as f:
                        context.append(f"--- {name} ---\n{f.read()[:30000]}")
                if not _LLM_CFG.available:
                    return self._json({"ok": False, "error": "项目聊天需要配置 DeepSeek API Key；项目文件和历史仍保存在本地。"}, 503)
                from llm import DeepSeekClient
                system = "你是项目工作区中的开发助手。优先依据用户明确选中的项目文件回答；没有提供文件时，不要声称看过项目资料。用中文清晰回答。"
                history = project.get("messages", [])[-12:]
                messages = [{"role": "system", "content": system}]
                if context:
                    messages.append({"role": "system", "content": "以下是用户本次明确选作上下文的文件内容：\n" + "\n\n".join(context)})
                messages.extend({"role": m["role"], "content": m["content"]} for m in history if m.get("role") in ("user", "assistant"))
                messages.append({"role": "user", "content": message})
                chat_trace = _new_trace("project_chat")
                t_chat = time.time()
                answer = DeepSeekClient(_LLM_CFG).chat(messages)
                _record_llm_call(chat_trace, "项目问答", _LLM_CFG.model, t_chat, True)
                _finish_trace(chat_trace, t_chat)
                _persist_trace(pid, chat_trace, {"chars": len(answer)})
                now = _now()
                with _WORKSPACE_LOCK:
                    project = _read_project(pid)
                    project.setdefault("messages", []).extend([
                        {"role": "user", "content": message, "created_at": now, "context_files": sorted(wanted)},
                        {"role": "assistant", "content": answer, "created_at": _now(), "context_files": []},
                    ])
                    project["messages"] = project["messages"][-100:]
                    project["updated_at"] = _now()
                    _save_project(project)
                return self._json({"ok": True, "project": _project_view(project)})

            if path == "/api/run":
                text = (body.get("spec_text") or "").strip()
                if not text:
                    return self._json({"ok": False, "error": "规格内容为空"}, 400)
                if body.get("requirements_id"):
                    try:
                        text = _approved_spec(body["requirements_id"], text, body.get("project_id") or "")
                    except ValueError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
                if body.get("require_complete_spec"):
                    try:
                        parsed = parse_spec(text)
                    except ValueError as exc:
                        return self._json({"ok": False, "error": f"规格格式有误：{exc}"}, 400)
                    blocking = [q.to_dict() for q in parsed.questions if q.severity == "blocking"]
                    if blocking:
                        questions = "；".join(q["question"] for q in blocking)
                        return self._json({"ok": False, "error": "规格还缺少必要内容：" + questions, "questions": blocking}, 400)
                tpl, dcfg, ocfg = _template_merged_cfgs(body)
                trace = _new_trace("decompose_orchestrate")
                started = time.time()
                rec = _start_run(
                    body.get("project_id"),
                    (tpl or {}).get("key") or str(body.get("template") or "web-app"),
                    {
                        "decompose": dcfg.to_dict(),
                        "orchestrate": ocfg.to_dict(),
                        "template_snapshot": template_snapshot(tpl),
                    },
                    "",
                )
                with _LOCK:
                    result = _PIPELINE.run(text, dcfg, ocfg, recorder=rec)
                _finish_trace(trace, started)
                trace["tasks"] = len(result.get("tasks") or [])
                trace["strategy"] = ocfg.strategy
                result["trace"] = trace
                _persist_trace(body.get("project_id"), trace, {"strategy": ocfg.strategy})
                if rec is not None:
                    rec.label = str(((result.get("spec") or {}).get("product") or "")[:60] or "未命名规格")
                    _finish_run(rec, "ok" if result.get("ok") else "failed")
                    result["run_id"] = rec.run_id
                return self._json(result)

            if path == "/api/draft-spec":
                idea = str(body.get("idea") or "")
                details = str(body.get("details") or "")
                proposal = str(body.get("proposal") or "")
                try:
                    draft = build_draft(idea, details, proposal=proposal, project_id=body.get("project_id"), template=get_template(body.get("template")))
                    draft["preview"] = parse_spec(draft["draft_markdown"]).to_dict()
                    return self._json(draft)
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)

            if path == "/api/confirm-spec-draft":
                idea = str(body.get("idea") or "").strip()
                base_markdown = str(body.get("base_markdown") or "")
                selections = body.get("selections") or {}
                if not idea or not isinstance(selections, dict):
                    return self._json({"ok": False, "error": "想法或选项无效"}, 400)
                markdown = apply_choice_selections(
                    idea,
                    base_markdown,
                    selections,
                    body.get("choice_questions") if isinstance(body.get("choice_questions"), list) else None,
                )
                parsed = parse_spec(markdown)
                blocking = [q.to_dict() for q in parsed.questions if q.severity == "blocking"]
                return self._json({"ok": True, "draft_markdown": markdown, "preview": parsed.to_dict(), "can_confirm": not blocking, "blocking_questions": blocking})

            if path == "/api/reorchestrate":
                ocfg = _orchestrate_cfg(body.get("orchestrate") or {})
                with _LOCK:
                    result = _PIPELINE.reorchestrate(body, ocfg)
                return self._json(result)

            if path == "/api/simulate":
                rec, run_id = _attach_run(body.get("run_id"))
                stage = open_span(rec, "execute", "executor").begin()
                result = simulate(body.get("tasks") or [], body.get("plan") or {}, body.get("fail_task_ids") or [], recorder=rec)
                stage.end(tasks=len(body.get("tasks") or []), failed=len(body.get("fail_task_ids") or []))
                if rec is not None:
                    _finish_run(rec, "ok")
                    result["run_id"] = run_id
                return self._json(result)

            if path == "/api/execute":
                """真实执行：按计划逐任务生成代码文件并落盘，产出可运行项目。"""
                tasks = body.get("tasks") or []
                plan = body.get("plan") or {}
                if not tasks or not plan:
                    return self._json({"ok": False, "error": "缺少任务或计划，请先生成编排计划"}, 400)
                spec_text = _spec_text_of(body)
                rec, run_id = _attach_run(body.get("run_id"))
                client = None
                if _LLM_CFG.available and not _RULE_EXECUTE:
                    try:
                        from llm import DeepSeekClient
                        client = DeepSeekClient(_LLM_CFG)
                    except LLMError:
                        client = None
                pid = ""
                raw_pid = str(body.get("project_id") or "").strip()
                if raw_pid:
                    try:
                        pid = _project_id(raw_pid)
                    except ValueError:
                        return self._json({"ok": False, "error": "项目编号无效"}, 400)
                if pid:
                    if _project_deleted(pid):
                        return self._json({"ok": False, "error": "项目已删除"}, 404)
                    out_dir = os.path.join(_project_dir(pid), "build")
                else:
                    out_dir = os.path.join(PROJECTS, "_exec", uuid.uuid4().hex[:10])
                if rec is None:
                    rec = _start_run(pid or None, "execute", {}, "真实执行")
                    if rec is not None:
                        run_id = rec.run_id
                trace = _new_trace("execute")
                started = time.time()
                stage = open_span(rec, "execute", "real-executor").begin()
                result = execute_plan(
                    tasks, plan, spec_text, out_dir,
                    client=client, recorder=rec,
                    done_ids=body.get("done_task_ids") or [],
                    max_tasks=_int_or_zero(body.get("max_tasks")),
                )
                stage.end(tasks=len(tasks), failed=len(result["failed_task_ids"]))
                _finish_trace(trace, started)
                trace["llm_calls"] = [{"name": f"真实执行·{result['mode']}", "model": _LLM_CFG.model if client else "离线模板", "duration_ms": trace["duration_ms"], "ok": result["ok"]}]
                result["trace"] = trace
                result["project_id"] = pid
                if not pid:
                    result["build_id"] = os.path.basename(out_dir)
                if rec is not None:
                    _finish_run(rec, "ok" if result["ok"] else "failed")
                    result["run_id"] = run_id
                return self._json(result)

            if path == "/api/replan":
                ocfg = _orchestrate_cfg(body.get("orchestrate") or {})
                rec, run_id = _attach_run(body.get("run_id"))
                with _LOCK:
                    result = _PIPELINE.dynamic_replan(body, ocfg, recorder=rec)
                if rec is not None:
                    _finish_run(rec, "ok")
                    result["run_id"] = run_id
                return self._json(result)

            if path == "/api/run/event":
                # 人工交互也入观测：闸门等待、确认、改任务、接管都走这里
                etype = str(body.get("type") or "").strip()
                if not any(etype.startswith(p) for p in ("human.", "gate.", "task.", "anomaly")):
                    return self._json({"ok": False, "error": "事件类型不允许"}, 400)
                rec, run_id = _attach_run(body.get("run_id"))
                if rec is None:
                    return self._json({"ok": False, "error": "运行记录不存在"}, 404)
                ev = rec.emit(
                    etype,
                    stage=str(body.get("stage") or ""),
                    actor=str(body.get("actor") or "human"),
                    status=str(body.get("status") or "ok"),
                    data=body.get("data") if isinstance(body.get("data"), dict) else {},
                )
                if body.get("finish"):
                    _finish_run(rec, "ok")
                return self._json({"ok": True, "seq": ev.get("seq"), "run_id": run_id})

            if path == "/api/export":
                # 计划导出：Markdown WBS + Mermaid 流程图（可直接贴进文档/PR/答辩材料）
                tasks = body.get("tasks")
                if not isinstance(tasks, list) or not tasks:
                    return self._json({"ok": False, "error": "没有可导出的任务"}, 400)
                data = export.export_all(body.get("spec") or {}, tasks, body.get("plan") or {})
                return self._json({"ok": True, **data})

            if path == "/api/project/workflow":
                pid = _project_id(body.get("project_id"))
                wf = body.get("workflow")
                if not isinstance(wf, dict):
                    return self._json({"ok": False, "error": "workflow 数据无效"}, 400)
                if len(json.dumps(wf, ensure_ascii=False).encode("utf-8")) > 4_000_000:
                    return self._json({"ok": False, "error": "工作流快照过大"}, 413)
                with _WORKSPACE_LOCK:
                    project = _read_project(pid)
                    project["workflow"] = wf
                    project["updated_at"] = _now()
                    _save_project(project)
                return self._json({"ok": True})

            if path == "/api/project/entry":
                # 输入区草稿按项目存：切项目时各自恢复，互不覆盖
                pid = _project_id(body.get("project_id"))
                entry = body.get("entry")
                if not isinstance(entry, dict):
                    return self._json({"ok": False, "error": "entry 数据无效"}, 400)
                if len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) > 2_000_000:
                    return self._json({"ok": False, "error": "输入草稿过大"}, 413)
                with _WORKSPACE_LOCK:
                    project = _read_project(pid)
                    project["entry"] = entry
                    project["updated_at"] = _now()
                    _save_project(project)
                return self._json({"ok": True})

            return self._json({"ok": False, "error": f"未知路径 {path}"}, 404)
        except (OSError, ValueError) as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"ok": False, "error": f"服务端异常：{e}"}, 500)

    def _serve_file(self, fp: str, ctype: str) -> None:
        if not os.path.isfile(fp):
            return self._json({"ok": False, "error": "文件不存在"}, 404)
        with open(fp, "rb") as f:
            # _send 自带 Cache-Control: no-store，页面迭代后刷新即生效
            self._send(200, f.read(), ctype)


def _session_path(sid):
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{32}", sid):
        raise ValueError("工作流会话编号无效")
    return Path(PROJECTS) / "_workflow" / sid


def _session_lock(sid):
    return _SESSION_LOCKS[int(sid[:8], 16) % len(_SESSION_LOCKS)]


def _grant_paths(body):
    """解析前端"授权写入路径"输入（F-1 正门）：只收相对路径，挡绝对路径和 ..

    支持 contract_grants 数组，或 contract_grant 一个字符串（逗号/顿号/分号分隔）。
    """
    raw = body.get("contract_grants")
    if raw is None:
        raw = body.get("contract_grant")
    if isinstance(raw, str):
        items = re.split(r"[,，、;\s]+", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    paths = []
    for item in items:
        if not isinstance(item, str):
            continue
        rel = item.strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if (not rel or ".." in rel.split("/") or len(rel) > 200
                or re.match(r"^[A-Za-z]:", rel) or rel.endswith("/")):
            continue
        if rel not in paths:
            paths.append(rel)
    return paths[:20]


def _session_view(session):
    state = session["state"]
    if session["kind"] == "delivery":
        state = {key: value for key, value in state.items()
                 if key not in {"spec_text", "worker_drafts", "batch_outputs", "review_checkpoint", "acceptance_repair"}}
        if checkpoint := session["state"].get("review_checkpoint"):
            state["review_progress"] = {"completed": checkpoint["completed"], "remaining": len(checkpoint["pending"])}
        if repair := session["state"].get("acceptance_repair"):
            state["acceptance_remaining"] = len(repair["pending"])
        if state.get("model_retry_stage"):
            state["can_retry_model"] = True
        elif delivery_workflow.payment_retry_stage(state):
            state["can_retry_payment"] = True
            if not state.get("payment_retry_stage"):
                state["question"] = delivery_workflow.PAYMENT_QUESTION
        elif reason := delivery_workflow.review_retry_reason(state):
            state["can_retry_review"] = True
            state["question"] = f"本轮审查受{reason}影响。请重新审查已完成的产物。"
        elif delivery_workflow.can_resume_acceptance_review(session["state"]):
            state["can_resume_acceptance_review"] = True
            state["question"] = "可以保留已完成的任务，先核对并补登记验收证据。"
        elif delivery_workflow.can_retry_acceptance(state):
            state["can_retry_acceptance"] = True
            if state["question"] == "当前修复未通过。请补充处理意见以继续。":
                state["question"] = "上一批任务的验收参数无效，可以重试当前批次。"
        if state.get("paused"):
            state["can_resume"] = True
            state["pause_reason"] = state.get("pause_reason", "")
        elif state["status"] in {"execute", "review", "repair", "acceptance"}:
            state["can_pause"] = True
        # 签收门（ADR-007 S5）：delivered 但未签收时，前端给"签收"按钮并提示写回被拦截
        if delivery_workflow.requires_signoff(session["state"]):
            state["can_signoff"] = True
            state["signoff_hint"] = "交付已通过审查，签收后才会写回项目并允许打包下载"
        # 带已知问题交付（F-1/F-2 出口）：只有"卡在人工处理且有未解决问题"时才给这个入口，
        # 避免它变成绕过审查的通用按钮；放行后仍要过签收门。
        # F-5：阻断级问题（契约死局/篡改测试/规格漂移）一律不给出口，必须先修。
        if state["status"] == "waiting" and state.get("issues"):
            blocking = delivery_workflow.blocking_issues(session["state"])
            state["blocking_issue_count"] = len(blocking)
            state["can_deliver_with_issues"] = not blocking
        if state.get("known_issues"):
            state["known_issue_count"] = len(state["known_issues"])
        # 可预测性指标（ADR-007 D8）与"需要你决策"的差异视图（S3/L2 汇总层）。
        summary = metrics.flow_summary(session["state"])
        state["metrics"] = summary
        # 精简证据包（P1）：交付卡片与复盘共用同一份摘要，每条带 task_id / cycle 引用
        state["evidence"] = metrics.flow_evidence_packet(session["state"], max_items=6)
        warnings = []
        rate = summary.get("criterion_with_exec_check_rate")
        if rate is not None and rate < VERIFY_RATE_FLOOR:
            # 验证质量告警（ADR-007 S5 降级版）：验收只靠模型自述时，明确告诉用户结论不可全信
            warnings.append(f"可执行验收占比 {int(rate * 100)}%，低于 {int(VERIFY_RATE_FLOOR * 100)}%："
                            "多数验收只有文字结论，没有可复现命令支撑")
        state["diff_view"] = delivery_workflow.diff_view(session["state"], warnings=warnings)
    return {"ok": True, **{key: value for key, value in session.items() if key != "baseline"}, "state": state}


def _workflow_history(pid):
    history = []
    for file in (Path(PROJECTS) / "_workflow").glob("*/state.json"):
        session = _read_json_file(str(file))
        if not session or session.get("project_id") != pid:
            continue
        state = session["state"]
        history.append({"id": session["id"], "kind": session["kind"], "run_id": session["run_id"],
                        "status": "publish" if session.get("publish_error") else state.get("phase") or state["status"],
                        "spec_version": state.get("spec_version"), "requirements_id": session.get("requirements_id"),
                        "updated_at": session.get("updated_at") or datetime.datetime.fromtimestamp(
                            file.stat().st_mtime, datetime.timezone.utc).isoformat()})
    return sorted(history, key=lambda item: item["updated_at"], reverse=True)


def _delivery_zip(path, state):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, artifact in local_workspace.tracked_files(path / "workspace"):
            zipped.write(artifact, name)
        zipped.writestr(".se-workflow/verification.json", json.dumps(
            {key: state[key] for key in ("spec_version", "criteria", "checks", "history")}, ensure_ascii=False, indent=2))
    return stream.getvalue()


def _approved_spec(sid, spec_text, pid, workspace=None):
    approved = _read_json_file(str(_session_path(sid) / "state.json"))
    if (not approved or approved["kind"] != "requirements" or approved["project_id"] != pid
            or approved["state"]["phase"] != "approved" or approved["state"]["draft"].strip() != spec_text):
        raise ValueError("设计规格尚未审查通过，或内容已修改")
    if workspace and approved.get("workspace_path"):
        file = local_workspace.file_path(workspace, local_workspace.SPEC_PATH)
        if not approved.get("publication") or not file.is_file() or file.read_text(encoding="utf-8").strip() != spec_text:
            raise ValueError("工作区没有这版已审查规格。请先写回规格，或读取磁盘上的当前版本重新编排")
    return approved["state"]["draft"]


def _workflow_session(body):
    if not isinstance(body, dict):
        raise ValueError("工作流输入应为 JSON 对象")
    sid = body.get("id") or uuid.uuid4().hex
    path = _session_path(sid)
    with _session_lock(sid):
        if body.get("id"):
            session = _read_json_file(str(path / "state.json"))
            if not session or _project_deleted(session.get("project_id")):
                raise FileNotFoundError(sid)
            if body.get("revision") != session["revision"]:
                return {**_session_view(session), "stale": True}
        else:
            kind = body.get("kind")
            pid = _project_id(body["project_id"]) if body.get("project_id") else ""
            project = _read_project(pid) if pid else {}
            workspace = _bound_root(project)
            requirements_id = body.get("requirements_id") or ""
            baseline = {}
            if kind == "requirements":
                state = requirements_workflow.start(str(body.get("idea") or ""), _int_or_zero(body.get("max_rounds", 2)) or 2)
                if workspace:
                    spec_file = local_workspace.file_path(workspace, local_workspace.SPEC_PATH)
                    baseline[local_workspace.SPEC_PATH] = local_workspace.digest(spec_file)
            elif kind == "delivery":
                spec_text = str(body.get("spec_text") or "").strip()
                if not spec_text or len(spec_text) > 100_000:
                    raise ValueError("请提交有效的设计规格")
                if requirements_id:
                    spec_text = _approved_spec(requirements_id, spec_text, pid, workspace)
                tpl, dcfg, ocfg = _template_merged_cfgs(body)
                web_product = (tpl or {}).get("key", "web-app") == "web-app"
                with _LOCK:
                    if isinstance(body.get("tasks"), list) and body["tasks"]:
                        result = _PIPELINE.reorchestrate({"spec": parse_spec(spec_text).to_dict(),
                                                        "tasks": body["tasks"], "plan": body.get("plan")}, ocfg)
                    else:
                        result = _PIPELINE.run(spec_text, dcfg, ocfg)
                    if workspace and result.get("ok"):
                        result = delivery_workflow.add_product_verification(result, _PIPELINE, ocfg, web_product)
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "无法生成任务计划")
                state = delivery_workflow.start(spec_text, result, allow_tests=body.get("allow_tests") is True,
                                                require_product_checks=bool(workspace),
                                                web_product=web_product,
                                                gate_profile=body.get("gate_profile"))
                root = path / "workspace"
                root.mkdir(parents=True)
                if workspace:
                    try:
                        with _WORKSPACE_LOCK:
                            baseline, state["files"] = local_workspace.snapshot(workspace, root)
                    except (OSError, ValueError):
                        shutil.rmtree(path)
                        raise
                    current_spec = root / local_workspace.SPEC_PATH
                    matches = (local_workspace.SPEC_PATH in state["files"]
                               and current_spec.read_text(encoding="utf-8").strip() == spec_text.strip())
                    state["spec_relative"] = local_workspace.SPEC_PATH if matches else local_workspace.DELIVERY_SPEC_PATH
                    rel = state["spec_relative"]
                    spec_copy = local_workspace.file_path(root, rel)
                    spec_copy.parent.mkdir(parents=True, exist_ok=True)
                    if rel != local_workspace.SPEC_PATH:
                        spec_copy.write_text(spec_text + "\n", encoding="utf-8", newline="")
                    state["files"][rel] = []
                elif pid:
                    source_dir = Path(_project_dir(pid)) / "files"
                    if source_dir.is_dir():
                        for source in source_dir.iterdir():
                            if source.is_file() and not source.is_symlink() and not source.name.startswith("."):
                                rel, target = delivery_workflow._path(root, source.name)
                                target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
                                state["files"][rel] = []
                state["orchestrate"] = ocfg.to_dict()
            else:
                raise ValueError("工作流类型无效")
            if kind == "requirements":
                state["template"] = body.get("template") or ""
            if _project_deleted(pid):
                raise FileNotFoundError("项目已删除")
            rec = _start_run(pid, str(body.get("template") or kind), {}, kind)
            session = {"id": sid, "project_id": pid, "kind": kind, "revision": 0, "state": state,
                       "run_id": rec.run_id if rec else "", "requirements_id": requirements_id,
                       "workspace_path": str(workspace) if workspace else "", "baseline": baseline, "updated_at": _now()}
            _write_json(str(path / "state.json"), session)
            if kind == "delivery":
                if rec:
                    rec.save_artifact("delivery-spec.json", {"version": state["spec_version"], "text": spec_text})
                    rec.save_artifact("tasks.json", state["tasks"])
                    rec.save_artifact(f'plan_v{state["plan"]["version"]}.json', state["plan"])
                return _session_view(session)
        state = session["state"]
        answer = str(body.get("answer") or "").strip()
        if len(answer) > 100_000:
            raise ValueError("答复过长")
        rec, _ = _attach_run(session["run_id"])
        action = str(body.get("action") or "").strip().lower()
        if action == "takeover":
            if session["kind"] != "delivery":
                raise ValueError("仅交付会话支持任务接管")
            summary = delivery_workflow.takeover(state, path / "workspace", body.get("task_id"),
                                                 body.get("files"), note=str(body.get("note") or ""),
                                                 checks=body.get("checks"), recorder=rec)
            session["revision"] += 1
            session["updated_at"] = _now()
            _write_json(str(path / "state.json"), session)
            _emit_run(rec, "workflow.step", stage=session["kind"],
                      data={"phase": "takeover", "revision": session["revision"]})
            return {**_session_view(session), "takeover": summary}
        if action in {"pause", "resume"} and session["kind"] != "delivery":
            raise ValueError("仅交付会话支持暂停与继续")
        available = _LLM_CFG.available and (session["kind"] == "requirements" or not _RULE_EXECUTE)
        client = DeepSeekClient(_LLM_CFG) if available else None
        plan_available = _PLAN_CFG.available and not _RULE_EXECUTE
        plan_client = DeepSeekClient(_PLAN_CFG) if plan_available else None
        review_client = DeepSeekClient(_REVIEW_CFG) if (_REVIEW_CFG.available and not _RULE_EXECUTE) else plan_client
        if session["kind"] == "requirements":
            # 作业1（ADR-006 §8）：状态差分观测——advance 前后对比发细粒度讨论事件
            before_state = json.loads(json.dumps(state, ensure_ascii=False))
            requirements_workflow.advance(state, client, answer)
            discussion_obs.emit_requirements_diff(rec, before_state, state)
            phase = state["phase"]
            if phase == "approved" and rec:
                rec.save_artifact("approved-spec.json", {"version": state["spec_version"], "text": state["draft"]})
        else:
            def _checkpoint(_state=None):
                _write_json(str(path / "state.json"), session)
            try:
                delivery_workflow.advance(state, path / "workspace", Pipeline(_PLAN_CFG), _orchestrate_cfg(state["orchestrate"]),
                                          client, rec, answer, allow_tests=body.get("allow_tests") is True,
                                          on_checkpoint=_checkpoint, plan_client=plan_client, action=action,
                                          review_client=review_client, grants=_grant_paths(body))
            finally:
                # 长批次中断或抛错时，已落地的成功任务也要持久化，避免整批进度丢失。
                _checkpoint()
            phase = state["status"]
        # 签收门（ADR-007 S5）：course/serious 档的 delivered 必须先人工签收，才允许写回项目工作区
        blocked = session["kind"] == "delivery" and delivery_workflow.requires_signoff(state)
        if blocked:
            session["publish_blocked"] = "等待人工签收：签收后才写回项目并允许打包下载"
        else:
            session.pop("publish_blocked", None)
        if phase in {"approved", "delivered"} and not blocked and session.get("workspace_path") and not session.get("publication"):
            try:
                with _WORKSPACE_LOCK:
                    if _project_deleted(session.get("project_id")):
                        raise FileNotFoundError("项目已删除")
                    root = _bound_root(session)
                    if phase == "approved":
                        staged = path / "workspace"
                        file = staged / local_workspace.SPEC_PATH
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_text(state["draft"].strip() + "\n", encoding="utf-8", newline="")
                        names = [local_workspace.SPEC_PATH]
                    else:
                        staged = path / "workspace"
                        names = sorted({name for name, owners in state["files"].items() if owners}
                                       | {state["spec_relative"]})
                    local_workspace.publish(root, staged, session["baseline"], names)
                session.pop("publish_error", None)
                session["publication"] = {"files": names, "time": _now()}
            except (OSError, ValueError) as exc:
                session["publish_error"] = str(exc)
                phase = "publish"
        session["revision"] += 1
        session["updated_at"] = _now()
        _write_json(str(path / "state.json"), session)
        _emit_run(rec, "workflow.step", stage=session["kind"], data={"phase": phase, "revision": session["revision"]})
        if phase in {"approved", "delivered"}:
            _finish_run(rec, "ok")
        return _session_view(session)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _project_id(value) -> str:
    pid = str(value or "")
    if not re.fullmatch(r"[0-9a-f]{32}", pid):
        raise ValueError("项目编号无效")
    return pid


def _project_dir(pid: str) -> str:
    return os.path.join(PROJECTS, _project_id(pid))


def _project_deleted(pid) -> bool:
    return bool(isinstance(pid, str) and re.fullmatch(r"[0-9a-f]{32}", pid)
                and (Path(PROJECTS) / "_deleted" / pid).is_dir())


def _delete_project(pid):
    pid = _project_id(pid)
    if _project_deleted(pid):
        return
    root = Path(PROJECTS).resolve()
    project = root / pid
    archive = root / "_deleted"
    if project.resolve() != project or archive.resolve() != archive:
        raise ValueError("平台项目数据目录路径无效")
    _read_project(pid)
    archive.mkdir(exist_ok=True)
    project.rename(archive / pid)


def _register_workspace(body, pid):
    root = local_workspace.directory(body.get("workspace_path"), create=False) if not body.get("create_workspace") else None
    candidate = root or Path(str(body.get("workspace_path") or "")).resolve()
    internal = Path(PROJECTS).resolve()
    if candidate.is_relative_to(internal) or internal.is_relative_to(candidate):
        raise ValueError("请选择独立于平台数据目录的项目文件夹")
    for project in _list_projects():
        if project["id"] == pid or not project.get("workspace_path"):
            continue
        other = Path(project["workspace_path"])
        if candidate.is_relative_to(other) or other.is_relative_to(candidate):
            raise ValueError("该目录与另一个项目的工作区重叠")
    return root or local_workspace.directory(body.get("workspace_path"), create=True)


def _bound_root(project):
    stored = project.get("workspace_path")
    if not stored:
        return None
    root = local_workspace.directory(stored)
    if root != Path(stored):
        raise ValueError("工作区路径已指向其他目录")
    return root


def _project_file(project, name):
    root = _bound_root(project) or Path(_project_dir(project["id"])) / "files"
    return local_workspace.file_path(root, name)


def _project_view(project):
    root = _bound_root(project)
    if not root:
        return project
    files = []
    for name, file in local_workspace.tracked_files(root):
        if len(files) >= 500:
            break
        size = file.stat().st_size
        if size > 1_000_000:
            continue
        try:
            if "\0" not in file.read_text(encoding="utf-8"):
                files.append({"name": name, "size": size})
        except UnicodeDecodeError:
            continue
    return {**project, "files": files}


def _int_or_zero(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _spec_text_of(body: dict) -> str:
    """执行引擎用的规格摘要：优先取前端传来的原文；否则由规格 dict 拼最小摘要。"""
    text = str(body.get("spec_text") or "").strip()
    if text:
        return text
    spec = body.get("spec") or {}
    parts = []
    if spec.get("product"):
        parts.append(f"# {spec['product']}")
    for r in spec.get("requirements") or []:
        if isinstance(r, dict):
            parts.append(f"- [{r.get('req_id') or ''}] {r.get('text') or ''}")
    return "\n".join(parts)


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def _save_project(project: dict) -> None:
    _write_json(os.path.join(_project_dir(project["id"]), "project.json"), project)


def _read_project(pid: str) -> dict:
    path = os.path.join(_project_dir(pid), "project.json")
    if _project_deleted(pid) or not os.path.isfile(path):
        raise FileNotFoundError("项目不存在")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _list_projects() -> list:
    result = []
    if not os.path.isdir(PROJECTS):
        return result
    for pid in os.listdir(PROJECTS):
        try:
            project = _read_project(pid)
            result.append({k: project.get(k) for k in ("id", "name", "created_at", "updated_at", "workspace_path")})
        except (ValueError, OSError, json.JSONDecodeError):
            continue
    return sorted(result, key=lambda x: x.get("updated_at") or "", reverse=True)


def _decompose_cfg(d: dict) -> DecomposeConfig:
    cfg = DecomposeConfig()
    for key in ("granularity", "role_pool", "max_estimate_days", "min_estimate_days", "require_source_refs", "split_non_functional", "auto_test_task", "auto_review_task"):
        if key in d:
            setattr(cfg, key, d[key])
    if cfg.granularity not in GRANULARITY_PRESETS:
        cfg.granularity = "medium"
    try:
        cfg.max_estimate_days = max(0.5, min(2.0, float(cfg.max_estimate_days)))
        cfg.min_estimate_days = max(0.5, min(cfg.max_estimate_days, float(cfg.min_estimate_days)))
    except (TypeError, ValueError):
        cfg.min_estimate_days, cfg.max_estimate_days = 0.5, 2.0
    return cfg


def _orchestrate_cfg(d: dict) -> OrchestrateConfig:
    cfg = OrchestrateConfig()
    for key in ("strategy", "max_parallel", "per_role_wip_limit", "respect_priority", "profile"):
        if key in d:
            setattr(cfg, key, d[key])
    if cfg.strategy not in STRATEGIES:
        cfg.strategy = "dependency_first"
    if str(cfg.profile) not in ("auto", "small", "large"):
        cfg.profile = "auto"
    try:
        cfg.max_parallel = max(1, min(8, int(cfg.max_parallel)))
        cfg.per_role_wip_limit = max(0, min(8, int(cfg.per_role_wip_limit)))
    except (TypeError, ValueError):
        cfg.max_parallel, cfg.per_role_wip_limit = 3, 2
    return cfg


def main() -> None:
    ap = argparse.ArgumentParser(description="通用 SE workflow 原型：design spec → 任务分解 → 编排 → 可视化")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", str(SERVER_PORT))))
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    cfg = load_llm_config(ROOT)
    print("=" * 66)
    print(" SE Workflow 原型 · design spec → PM 任务分解 → 编排 → 可视化")
    print("=" * 66)
    print(f" LLM  : {'已接入 ' + cfg.model if cfg.available else '未配置 API Key，走规则分解（离线可演示）'}")
    print(f" 地址 : http://{args.host}:{args.port}")
    print("=" * 66)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
