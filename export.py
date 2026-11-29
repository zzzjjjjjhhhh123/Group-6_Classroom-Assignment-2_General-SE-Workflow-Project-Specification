"""计划导出：把任务分解与执行计划导出为 Markdown WBS 与 Mermaid 流程图。

借鉴对齐小组的做法：计划不只留在页面里，还能以可读文本直接贴进文档 / PR / 答辩材料。
纯标准库实现；输入是 /api/run 返回的 dict 结构（spec / tasks / plan），不依赖内部数据类，
因此前端编辑过的任务、重排后的计划都能原样导出。
"""

import re
from typing import Any, Dict, List

KIND_ZH = {
    "backend": "后端",
    "frontend": "前端",
    "test": "测试",
    "review": "评审",
    "design": "设计",
    "contract": "契约",
    "release": "发布",
    "doc": "文档",
    "data": "数据",
}


def _zh_kind(kind: str) -> str:
    return KIND_ZH.get(kind, kind or "任务")


def _plan_stats(plan: Dict[str, Any]) -> Dict[str, Any]:
    return plan.get("stats") or {}


def _total_days(tasks: List[Dict[str, Any]]) -> float:
    return round(sum(float(t.get("estimate_days") or 0) for t in tasks), 1)


def wbs_markdown(spec: Dict[str, Any], tasks: List[Dict[str, Any]], plan: Dict[str, Any]) -> str:
    """生成 Markdown WBS：概览表 + 按批次分组的任务卡（含出处/交付物/验收/依赖）。"""
    product = (spec or {}).get("product") or "未命名产品"
    stats = _plan_stats(plan or {})
    batches = (plan or {}).get("batches") or []
    blocked = (plan or {}).get("blocked") or []
    by_id = {t.get("task_id"): t for t in tasks}
    lines: List[str] = []
    lines.append(f"# {product} · 任务分解 WBS")
    lines.append("")
    meta_bits = []
    if stats.get("strategy_label"):
        meta_bits.append(f"编排策略：{stats['strategy_label']}")
    elif (plan or {}).get("strategy"):
        meta_bits.append(f"编排策略：{plan['strategy']}")
    meta_bits.append(f"任务总数：{len(tasks)}")
    meta_bits.append(f"总人日：{_total_days(tasks)}")
    if batches:
        meta_bits.append(f"执行批次：{len(batches)}")
    if stats.get("critical_path_days"):
        meta_bits.append(f"关键路径：{stats['critical_path_days']} 人日")
    lines.append("> " + " ｜ ".join(meta_bits))
    lines.append("")

    # 概览表
    lines.append("## 任务总览")
    lines.append("")
    lines.append("| 任务 | 模块 | 类型 | 角色 | 人日 | 优先级 | 依赖 | 状态 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for t in tasks:
        deps = "、".join(t.get("depends_on") or []) or "—"
        lines.append(
            "| {task_id} {title} | {module} | {kind} | {role} | {days} | {pri} | {deps} | {status} |".format(
                task_id=t.get("task_id", ""),
                title=str(t.get("title") or "")[:24],
                module=t.get("module") or "—",
                kind=_zh_kind(t.get("kind") or ""),
                role=t.get("role_label") or t.get("suggested_role") or "—",
                days=t.get("estimate_days", ""),
                pri=t.get("priority") or "P1",
                deps=deps,
                status=t.get("status_label") or t.get("status") or "",
            )
        )
    lines.append("")

    # 按批次分组展开
    lines.append("## 执行计划")
    lines.append("")
    listed: set = set()
    for b in batches:
        idx = b.get("batch_index")
        ids = [i for i in (b.get("task_ids") or []) if i in by_id]
        btasks = [by_id[i] for i in ids]
        listed.update(ids)
        days = _total_days(btasks)
        lines.append(f"### 批次 {idx}（并行上限 {b.get('parallel_limit', '—')}，共 {days} 人日）")
        if b.get("rationale"):
            lines.append(f"> 编排依据：{b['rationale']}")
        lines.append("")
        for n, t in enumerate(btasks, 1):
            lines.extend(_task_card(f"{idx}.{n}", t))
        lines.append("")
    # 未进批次的任务（待确认 / 阻塞）
    rest = [t for t in tasks if t.get("task_id") not in listed]
    if rest:
        lines.append(f"### 未进入执行批次（{len(rest)} 条）")
        lines.append("")
        for n, t in enumerate(rest, 1):
            lines.extend(_task_card(f"R.{n}", t))
        lines.append("")
    if blocked:
        lines.append("### 阻塞清单")
        lines.append("")
        for bl in blocked:
            if isinstance(bl, dict):
                lines.append(
                    f"- {bl.get('task_id', '')}：{bl.get('reason') or bl.get('pending_reason') or '阻塞'}"
                )
            else:
                lines.append(f"- {bl}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _task_card(num: str, t: Dict[str, Any]) -> List[str]:
    out = [f"#### {num} {t.get('task_id', '')} {t.get('title', '')}"]
    tags = [
        _zh_kind(t.get("kind") or ""),
        t.get("role_label") or t.get("suggested_role") or "",
        f"{t.get('estimate_days', '')} 人日",
        str(t.get("priority") or ""),
    ]
    tags = [x for x in tags if x]
    out.append("")
    out.append("- 标签：" + " / ".join(tags))
    refs = [r.get("req_id") for r in (t.get("source_refs") or []) if r.get("req_id")]
    out.append("- 需求出处：" + ("、".join(refs) if refs else "（无出处）"))
    if t.get("deliverable"):
        out.append(f"- 交付物：{t['deliverable']}")
    crit = t.get("acceptance_criteria") or []
    if crit:
        out.append("- 验收标准：")
        out.extend(f"  - {c}" for c in crit)
    deps = t.get("depends_on") or []
    if deps:
        out.append("- 依赖：" + "、".join(deps))
    reason = t.get("pending_reason")
    if reason:
        out.append(f"- 待确认原因：{reason}")
    return out


def _safe_id(task_id: str) -> str:
    return "N" + re.sub(r"[^A-Za-z0-9]", "", task_id or "")


def mermaid_flow(tasks: List[Dict[str, Any]], plan: Dict[str, Any]) -> str:
    """生成 Mermaid flowchart：按批次 subgraph 分组，依赖为实线边，节点按任务类型着色。"""
    by_id = {t.get("task_id"): t for t in tasks}
    batches = (plan or {}).get("batches") or []
    assigned: set = set()
    lines: List[str] = ["flowchart LR"]
    node_of: Dict[str, str] = {}
    for t in tasks:
        node_of[t["task_id"]] = _safe_id(t.get("task_id"))

    def node_decl(tid: str) -> str:
        t = by_id.get(tid) or {}
        title = str(t.get("title") or tid).replace('"', "'")[:22]
        days = t.get("estimate_days", "")
        return f'{node_of[tid]}["{tid} {title}\\n{days}d"]'

    if batches:
        for b in batches:
            ids = [i for i in (b.get("task_ids") or []) if i in by_id]
            assigned.update(ids)
            lines.append(f"  subgraph B{b.get('batch_index', len(assigned))}[\"批次 {b.get('batch_index', '')}\"]")
            for tid in ids:
                lines.append(f"    {node_decl(tid)}")
            lines.append("  end")
        rest = [t["task_id"] for t in tasks if t["task_id"] not in assigned]
        if rest:
            lines.append('  subgraph BP["待确认 / 阻塞"]')
            for tid in rest:
                lines.append(f"    {node_decl(tid)}")
            lines.append("  end")
    else:
        for tid in by_id:
            lines.append(f"  {node_decl(tid)}")

    lines.append("  %%% 依赖关系")
    for t in tasks:
        for dep in t.get("depends_on") or []:
            if dep in node_of:
                lines.append(f"  {node_of[dep]} --> {node_of[t['task_id']]}")

    lines.append("  %%% 按任务类型着色")
    lines.append("  classDef backend fill:#dbe7ff,stroke:#5b7bd0,color:#233a5e")
    lines.append("  classDef frontend fill:#dcf3e3,stroke:#5aa773,color:#1f4430")
    lines.append("  classDef test fill:#fdeeda,stroke:#c99b4a,color:#5d430f")
    lines.append("  classDef review fill:#f3def2,stroke:#a3649f,color:#4f234d")
    lines.append("  classDef other fill:#eceff4,stroke:#8b97ab,color:#333f55")
    buckets: Dict[str, List[str]] = {}
    for t in tasks:
        k = t.get("kind") if t.get("kind") in ("backend", "frontend", "test", "review") else "other"
        buckets.setdefault(k, []).append(node_of[t["task_id"]])
    for k, ids in buckets.items():
        if ids:
            lines.append(f"  class {','.join(ids)} {k}")
    return "\n".join(lines) + "\n"


def export_all(spec: Dict[str, Any], tasks: List[Dict[str, Any]], plan: Dict[str, Any]) -> Dict[str, str]:
    return {
        "wbs_md": wbs_markdown(spec or {}, tasks or [], plan or {}),
        "mermaid": mermaid_flow(tasks or [], plan or {}),
    }
