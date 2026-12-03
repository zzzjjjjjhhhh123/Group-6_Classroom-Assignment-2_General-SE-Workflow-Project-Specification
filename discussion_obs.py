"""多体讨论观测（作业1）：把三阶段讨论过程拆成细粒度事件写入 RunRecorder。

契约见 docs/adr/ADR-006-多体讨论观测事件契约.md（冻结 V1.0）：
- 6 种事件：discussion.speak / critique / moderate / rebuttal / consensus / defense
- 事件信封复用 RunRecorder.emit（seq/ts/span_id/type/stage/actor/status/data）
- rec 为 None 时全部静默——观测绝不能拖垮主流程

这里只负责"发"，指标统计在 discussion_summary()，供复盘接口用。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

STANCES = ("支持", "反驳", "补充")


def _call_ms(calls: List[Dict[str, Any]], stage: str, role: str) -> int:
    """从 debate_meta.calls 里取某角色某阶段的调用耗时；无记录返回 0。"""
    for c in calls or []:
        if c.get("stage") == stage and c.get("role") == role:
            return int(c.get("ms") or 0)
    return 0


def _stance_summary(items: List[Dict[str, Any]]) -> Dict[str, int]:
    summary = {s: 0 for s in STANCES}
    for item in items or []:
        stance = item.get("stance")
        if stance in summary:
            summary[stance] += 1
    return summary


def _need_human_count(draft: Dict[str, Any]) -> int:
    """全量统计 need_human=true 的风险数——需用户拍板的信号。"""

    def flag(risk: Any) -> int:
        return 1 if isinstance(risk, dict) and risk.get("need_human") else 0

    count = 0
    for item in draft.get("discussion") or []:
        count += sum(flag(p.get("risk")) for p in item.get("points") or [])
    count += sum(flag(c.get("risk")) for c in draft.get("critiques") or [])
    count += sum(flag(e.get("risk")) for e in draft.get("evaluations") or [])
    count += sum(flag(r.get("risk")) for r in draft.get("rebuttals") or [])
    return count


def emit_discussion_events(rec: Any, draft: Dict[str, Any], round2_only: bool = False) -> int:
    """按 ADR-006 把一场讨论的结果对象拆成细粒度事件。

    draft 是 idea_to_spec 的返回值（discussion/critiques/debate_meta/proposals/
    evaluations/rebuttals/consensus 等）。
    - 第一轮（默认）：只发 speak/critique/moderate，在 idea 阶段结束后调用；
    - round2_only=True：只发 rebuttal/consensus，在收敛段结束后调用。
    两段分开调用，保证事件各发一次、不重复。
    返回发出的事件条数，便于冒烟验证。
    """
    if rec is None:
        return 0
    count = 0
    calls = (draft.get("debate_meta") or {}).get("calls") or []

    if round2_only:
        return _emit_round2(rec, draft)

    # R1a 独立发言 ×4
    for item in draft.get("discussion") or []:
        role = item.get("role") or ""
        points = item.get("points") or []
        rec.emit(
            "discussion.speak",
            stage="idea",
            actor=role,
            data={
                "phase": "R1a",
                "role": role,
                "direction": item.get("direction") or "",
                "points": points,
                "point_count": len(points),
                "duration_ms": _call_ms(calls, "propose", role),
            },
        )
        count += 1

    # R1b 互评 ×4（按评价方角色聚合）
    by_role: Dict[str, List[Dict[str, Any]]] = {}
    for c in draft.get("critiques") or []:
        by_role.setdefault(c.get("role") or "", []).append(c)
    for role, items in by_role.items():
        rec.emit(
            "discussion.critique",
            stage="idea",
            actor=role,
            data={
                "phase": "R1b",
                "role": role,
                "critiques": items,
                "stance_summary": _stance_summary(items),
                "duration_ms": _call_ms(calls, "critique", role),
            },
        )
        count += 1

    # R2 主持人收敛 ×1
    stats = draft.get("stats") or {}
    rec.emit(
        "discussion.moderate",
        stage="idea",
        actor="Moderator",
        data={
            "phase": "R2",
            "mode": draft.get("mode") or "",
            "module_count": stats.get("modules") or 0,
            "requirement_count": stats.get("requirements") or 0,
            "proposal_count": len(draft.get("proposals") or []),
            "evaluation_count": len(draft.get("evaluations") or []),
            "duration_ms": _call_ms(calls, "moderate", "Moderator"),
        },
    )
    count += 1

    # 第二轮事件由 round2_only=True 的调用单独发出，这里不重复发
    return count


def _emit_round2(rec: Any, draft: Dict[str, Any]) -> int:
    """发第二轮事件：discussion.rebuttal + discussion.consensus。"""
    count = 0
    rebuttals = draft.get("rebuttals") or []
    if rebuttals:
        actors = "/".join(dict.fromkeys(r.get("role") or "" for r in rebuttals if r.get("role")))
        rec.emit(
            "discussion.rebuttal",
            stage="converge",
            actor=actors or "Moderator",
            data={
                "phase": "R2+",
                "rebuttals": rebuttals,
                "stance_summary": _stance_summary(rebuttals),
            },
        )
        count += 1

    # 共识决策（有收敛模式才发；模板跳过收敛时也发，mode 会标明）
    consensus = draft.get("consensus") or {}
    if consensus and draft.get("converge_mode"):
        rec.emit(
            "discussion.consensus",
            stage="converge",
            actor="Moderator",
            data={
                "mode": draft.get("converge_mode") or "",
                "agreed_count": len(consensus.get("agreed") or []),
                "diverged_count": len(consensus.get("diverged") or []),
                "suggestion": consensus.get("suggestion") or {},
                "need_human_count": _need_human_count(draft),
            },
        )
        count += 1
    return count


def emit_defense(rec: Any, code: str, detail: Any, action: str, phase: str) -> None:
    """防御/降级事件（ADR-006 §2.6）：status 恒为 warn。"""
    if rec is None:
        return
    rec.emit(
        "discussion.defense",
        stage="idea" if phase in ("R1a", "R1b", "R2") else "converge",
        actor="system",
        status="warn",
        data={"code": code, "detail": str(detail)[:300], "action": action, "phase": phase},
    )


# ---------------------------------------------------------------- 议题制工作流（V1.2）
#
# 需求分析工作流（requirements_workflow.py）是"状态机 + 状态差分"观测：
# 在 app.py 调 advance() 前后各拿一次状态，由本函数对比差异发事件——
# 不侵入她的工作流模块。事件契约见 ADR-006 §8：
#   discussion.issue(open) / discussion.speak(topic,round) / discussion.issue(summarize)
#   discussion.clarify / discussion.decision / discussion.draft
#   discussion.defense(MAX_ROUNDS_EXCEEDED→问用户, REVIEW_REJECTED→打回) / discussion.consensus(审查通过)


def emit_requirements_diff(rec: Any, before: Dict[str, Any], after: Dict[str, Any]) -> int:
    """对比 advance() 前后的工作流状态，把发生的讨论动作拆成细粒度事件。

    before/after 是 requirements_workflow 的 state（JSON 可序列化 dict）。
    rec 为 None 时静默。返回发出的事件条数。
    """
    if rec is None:
        return 0
    count = 0
    stage = "requirements"
    cycle_after = after.get("cycle", 1)

    # 1. 主持人向用户澄清（intake → clarification）
    question = after.get("question") or ""
    if question and not before.get("question"):
        rec.emit("discussion.clarify", stage=stage, actor="需求主持人",
                 data={"question": question, "cycle": cycle_after})
        count += 1

    # 2. 用户答复（澄清或议题裁决）
    if before.get("question") and not question:
        answers = after.get("answers") or []
        last = answers[-1] if answers else {}
        rec.emit("discussion.decision", stage=stage, actor="用户",
                 data={"question": before.get("question", ""), "answer": last.get("answer", ""),
                       "cycle": cycle_after})
        count += 1

    # 3. 议题开启（新出现的 issue）
    before_issue_ids = {i.get("id") for i in before.get("issues") or []}
    for issue in after.get("issues") or []:
        if issue.get("id") in before_issue_ids:
            continue
        rec.emit("discussion.issue", stage=stage, actor="主持人",
                 data={"action": "open", "topic_id": issue.get("id") or "", "topic": issue.get("title") or "",
                       "roles": issue.get("roles") or [],
                       "kind": "review" if str(issue.get("id") or "").startswith("review-") else "discussion",
                       "cycle": cycle_after})
        count += 1

    # 4. 群聊式发言（含用户在议题内的裁决发言），带 topic/round（ADR-006 §6 预留字段落地）
    before_msgs = {(i.get("id"), m.get("role"), m.get("round"), m.get("text"))
                   for i in before.get("issues") or [] for m in i.get("messages") or []}
    for issue in after.get("issues") or []:
        for m in issue.get("messages") or []:
            key = (issue.get("id"), m.get("role"), m.get("round"), m.get("text"))
            if key in before_msgs:
                continue
            rec.emit("discussion.speak", stage=stage, actor=m.get("role") or "",
                     data={"topic": issue.get("title") or "", "topic_id": issue.get("id") or "",
                           "round": m.get("round") or 0, "role": m.get("role") or "",
                           "text": m.get("text") or "", "cycle": cycle_after})
            count += 1

    # 5. 议题总结（history 新增条目 = 议题有了结论）
    before_hist_keys = {(h.get("id"), h.get("phase")) for h in before.get("history") or []}
    for h in after.get("history") or []:
        if (h.get("id"), h.get("phase")) in before_hist_keys:
            continue
        rec.emit("discussion.issue", stage=stage, actor="主持人",
                 data={"action": "summarize", "topic": h.get("title") or "", "topic_id": h.get("id") or "",
                       "outcome": h.get("outcome") or "", "summary": h.get("summary") or "",
                       "kind": h.get("phase") or "", "cycle": cycle_after})
        count += 1

    # 6. 超最大轮次未收敛 → 问用户（decision 阶段）
    if after.get("phase") == "decision" and before.get("phase") != "decision":
        current = next((i for i in after.get("issues") or [] if not i.get("outcome")), None) or {}
        rec.emit("discussion.defense", stage=stage, actor="system", status="warn",
                 data={"code": "MAX_ROUNDS_EXCEEDED", "detail": f"议题「{current.get('title') or ''}」达到最大轮次仍未收敛",
                       "action": "ask_user", "phase": "discussion",
                       "topic": current.get("title") or "", "round": current.get("round") or 0})
        count += 1

    # 7. 审查不通过 → 打回重来（cycle 增加）
    if cycle_after > before.get("cycle", 1):
        feedback = "；".join(after.get("feedback") or [])
        rec.emit("discussion.defense", stage=stage, actor="system", status="warn",
                 data={"code": "REVIEW_REJECTED", "detail": f"审查发现未解决问题，已打回第 {cycle_after} 轮：{feedback[:200]}",
                       "action": "return_to_intake", "phase": "review", "cycle": cycle_after})
        count += 1

    # 8. 规格草稿产出（draft 首次出现或内容更新）
    draft_after = after.get("draft") or ""
    if draft_after and draft_after != (before.get("draft") or ""):
        rec.emit("discussion.draft", stage=stage, actor="需求主持人",
                 data={"cycle": cycle_after, "markdown_chars": len(draft_after),
                       "review_phase": after.get("phase") or ""})
        count += 1

    # 9. 审查通过（approved）
    if after.get("phase") == "approved" and before.get("phase") != "approved":
        rec.emit("discussion.consensus", stage=stage, actor="规格审查主持人",
                 data={"mode": "审查通过", "spec_version": after.get("spec_version") or "",
                       "cycles": cycle_after, "issues_total": len(after.get("history") or [])})
        count += 1
    return count


def discussion_summary(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从事件列表计算讨论复盘统计（事后追溯复盘的数据源）。

    输入是 read_events() 的输出（一次 run 的全部事件），内部只过滤 discussion.*。
    """
    speak = [e for e in events if e.get("type") == "discussion.speak"]
    critique = [e for e in events if e.get("type") == "discussion.critique"]
    moderate = [e for e in events if e.get("type") == "discussion.moderate"]
    rebuttal = [e for e in events if e.get("type") == "discussion.rebuttal"]
    consensus = [e for e in events if e.get("type") == "discussion.consensus"]
    defense = [e for e in events if e.get("type") == "discussion.defense"]
    issue = [e for e in events if e.get("type") == "discussion.issue"]
    clarify = [e for e in events if e.get("type") == "discussion.clarify"]
    decision = [e for e in events if e.get("type") == "discussion.decision"]
    draft = [e for e in events if e.get("type") == "discussion.draft"]

    stances = {s: 0 for s in STANCES}
    for e in critique + rebuttal:
        for k, v in ((e.get("data") or {}).get("stance_summary") or {}).items():
            if k in stances:
                stances[k] += v

    by_code: Dict[str, int] = {}
    for e in defense:
        code = (e.get("data") or {}).get("code") or "UNKNOWN"
        by_code[code] = by_code.get(code, 0) + 1

    # 议题制工作流（V1.2）：议题开启/结论、澄清/拍板、按议题聚合发言
    opened = [e for e in issue if (e.get("data") or {}).get("action") == "open"]
    summarized = [e for e in issue if (e.get("data") or {}).get("action") == "summarize"]
    outcome_count: Dict[str, int] = {}
    for e in summarized:
        outcome = (e.get("data") or {}).get("outcome") or "unknown"
        outcome_count[outcome] = outcome_count.get(outcome, 0) + 1
    speak_by_topic: Dict[str, int] = {}
    for e in speak:
        topic = (e.get("data") or {}).get("topic") or ""
        if topic:
            speak_by_topic[topic] = speak_by_topic.get(topic, 0) + 1

    return {
        "speak": [
            {
                "role": (e.get("data") or {}).get("role"),
                "point_count": (e.get("data") or {}).get("point_count") or 0,
                "duration_ms": (e.get("data") or {}).get("duration_ms") or 0,
            }
            for e in speak
        ],
        "speak_by_topic": [{"topic": t, "count": c} for t, c in speak_by_topic.items()],
        "critique_events": len(critique),
        "stances": stances,
        "moderate": (moderate[-1].get("data") or None) if moderate else None,
        "converge": (consensus[-1].get("data") or None) if consensus else None,
        "rebuttal_count": sum(len((e.get("data") or {}).get("rebuttals") or []) for e in rebuttal),
        "need_human_count": (consensus[-1].get("data") or {}).get("need_human_count") or 0 if consensus else 0,
        "issues": {
            "opened": len(opened),
            "summarized": len(summarized),
            "outcomes": outcome_count,
        },
        "clarify_count": len(clarify),
        "decision_count": len(decision),
        "draft": (draft[-1].get("data") or None) if draft else None,
        "defense": {
            "total": len(defense),
            "by_code": by_code,
            "details": [
                {
                    "code": (e.get("data") or {}).get("code"),
                    "detail": (e.get("data") or {}).get("detail"),
                    "phase": (e.get("data") or {}).get("phase"),
                }
                for e in defense
            ],
        },
    }
