"""项目类型模板（M4 可定制）：不同项目类型跑不同流程。

模板是一份 JSON 声明（templates/<key>.json）：
- decompose / orchestrate：作为 DecomposeConfig / OrchestrateConfig 的**默认值**，
  请求里显式传的字段仍然覆盖模板——模板打底，人说了算；
- stages：阶段序列开关（如 converge=false 会真的跳过第二轮收敛）；
- gates：该模板需要的人工闸门（G1 想法确认 / G3 计划审批 / G4 失败处置）。

新增一种项目类型 = 在 templates/ 放一个 JSON，不改代码。
未知字段一律丢弃（防止模板里的错字把配置改坏），加载失败不影响主流程。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")

# 只允许这些字段进入配置，其余（模板里的说明性字段）不影响运行
DECOMPOSE_KEYS = (
    "granularity", "role_pool", "max_estimate_days", "min_estimate_days",
    "require_source_refs", "split_non_functional", "auto_test_task", "auto_review_task",
)
ORCHESTRATE_KEYS = ("strategy", "max_parallel", "per_role_wip_limit", "respect_priority")
STAGE_KEYS = ("converge",)
GRANULARITIES = ("coarse", "medium", "fine")
STRATEGIES = ("dependency_first", "max_parallel", "role_batch", "critical_path")


def _clean(section: Dict[str, Any], keys, granularities=None, strategies=None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k in keys:
        if k not in section:
            continue
        v = section[k]
        if granularities and k == "granularity" and v not in granularities:
            continue
        if strategies and k == "strategy" and v not in strategies:
            continue
        if k in ("max_estimate_days", "min_estimate_days"):
            try:
                v = max(0.5, min(2.0, float(v)))
            except (TypeError, ValueError):
                continue
        if k in ("max_parallel", "per_role_wip_limit"):
            try:
                v = max(0 if k == "per_role_wip_limit" else 1, min(8, int(v)))
            except (TypeError, ValueError):
                continue
        if k == "role_pool" and not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
            continue
        if isinstance(v, bool) or k in ("granularity", "strategy", "role_pool") or not isinstance(v, (dict, list)):
            out[k] = v
    return out


def _load_one(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    key = os.path.splitext(os.path.basename(path))[0]
    if not isinstance(raw, dict) or not raw.get("name"):
        return None
    decompose = _clean(raw.get("decompose") or {}, DECOMPOSE_KEYS, GRANULARITIES)
    orchestrate = _clean(raw.get("orchestrate") or {}, ORCHESTRATE_KEYS, None, STRATEGIES)
    stages = _clean(raw.get("stages") or {}, STAGE_KEYS)
    gates = [g for g in (raw.get("gates") or []) if isinstance(g, str) and g.startswith("G")]
    return {
        "key": raw.get("key") or key,
        "name": str(raw.get("name"))[:40],
        "description": str(raw.get("description") or "")[:200],
        "default": bool(raw.get("default")),
        "decompose": decompose,
        "orchestrate": orchestrate,
        "stages": stages,
        "gates": gates,
    }


def list_templates(root: str = TEMPLATES_DIR) -> List[Dict[str, Any]]:
    """列出全部模板；default 的排最前，其余按 key 排序。"""
    if not os.path.isdir(root):
        return []
    items = []
    for fname in sorted(os.listdir(root)):
        if not fname.endswith(".json"):
            continue
        tpl = _load_one(os.path.join(root, fname))
        if tpl:
            items.append(tpl)
    items.sort(key=lambda t: (0 if t.get("default") else 1, t["key"]))
    return items


def get_template(key: Any, root: str = TEMPLATES_DIR) -> Optional[Dict[str, Any]]:
    """按 key 取模板；key 为空或不存在返回 None（走默认配置，不影响主流程）。"""
    k = str(key or "").strip()
    if not k:
        return None
    if "/" in k or "\\" in k or k in (".", ".."):
        return None
    return _load_one(os.path.join(root, f"{k}.json"))


def template_snapshot(tpl: Optional[Dict[str, Any]], fallback_key: str = "web-app") -> Dict[str, Any]:
    """写入 run 记录的模板快照：只留会改变行为的字段，保证旧 run 可复现。"""
    if not tpl:
        return {"key": fallback_key, "name": "", "stages": {}, "gates": []}
    return {
        "key": tpl.get("key") or fallback_key,
        "name": tpl.get("name") or "",
        "stages": dict(tpl.get("stages") or {}),
        "gates": list(tpl.get("gates") or []),
    }
