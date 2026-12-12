"""可配置项：工作流的"定制"就落在这里。

设计说明里说"按依赖、角色能力、优先级和可配置策略生成执行顺序"——本文件把
那句抽象话变成一张可改的参数表，前端左侧面板直接编辑这些字段，无需改代码。

分两类：
1. DecomposeConfig —— 影响 PM Agent 的任务分解粒度（拆多细）
2. OrchestrateConfig —— 影响编排器排期（怎么排）
另含 LLMConfig —— DeepSeek 接入；缺失时自动降级为规则分解，保证离线可演示。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"

# 服务默认端口：app.py 与 start.bat 统一引用此处，避免多处硬编码对不上。
# 与《项目说明书》7.1 的约定地址 http://127.0.0.1:8000 保持一致。
SERVER_PORT = 8000

# ── 统一超时口径（秒）。模型调用与子进程检查都从这里取超时，避免各处散落硬编码。──
MODEL_TIMEOUT = 120              # 常规模型对话一轮的读超时
MODEL_PROBE_TIMEOUT = 45         # 讨论入口/收敛等快速探测调用
SYNTAX_CHECK_TIMEOUT = 10        # 单文件语法检查
PROJECT_COMMAND_TIMEOUT = 90     # 产品命令 / 单元测试在干净副本中的运行上限
WORKER_COMMAND_TIMEOUT = 30      # Worker 临时命令在暂存副本中的运行上限
KILL_WAIT_TIMEOUT = 5            # 超时后杀子进程的等待上限
UI_DIALOG_TIMEOUT = 120          # 本地目录选择器等待上限

# 任务粒度 → 是否给每个需求单独出前端任务、是否拆契约任务、估算缩放
GRANULARITY_PRESETS = {
    "coarse": {
        "label": "粗（按模块）",
        "split_frontend": False,
        "split_contract": True,
        "merge_same_module": True,
        "estimate_scale": 1.5,
    },
    "medium": {
        "label": "中（按需求）",
        "split_frontend": True,
        "split_contract": True,
        "merge_same_module": False,
        "estimate_scale": 1.0,
    },
    "fine": {
        "label": "细（按需求 × 层）",
        "split_frontend": True,
        "split_contract": True,
        "merge_same_module": False,
        "estimate_scale": 0.7,
    },
}

STRATEGIES = {
    "dependency_first": {
        "label": "依赖优先",
        "desc": "严格按拓扑层分批，同层全部并行，批次数最少",
    },
    "max_parallel": {
        "label": "并行最大化",
        "desc": "在依赖允许的前提下尽量塞满并行额度，压缩总工期",
    },
    "role_batch": {
        "label": "角色批量",
        "desc": "同层内按角色归拢，减少上下文切换，适合按人分派",
    },
    "critical_path": {
        "label": "关键路径优先",
        "desc": "关键路径上的任务优先进入前序批次，风险早暴露",
    },
}


@dataclass
class DecomposeConfig:
    granularity: str = "medium"
    # 角色池：只把任务派给团队里真实存在的角色；空列表表示不限制
    role_pool: List[str] = field(default_factory=lambda: ["pm", "backend", "frontend", "qa", "devops"])
    max_estimate_days: float = 2.0
    min_estimate_days: float = 0.5
    require_source_refs: bool = True
    # 非功能需求是否单独出任务（性能、安全、可观测性）
    split_non_functional: bool = True
    auto_test_task: bool = True
    # 评审任务：编码→测试→评审闭环。默认关，打开后每模块在测试后追加评审任务
    auto_review_task: bool = False

    def preset(self) -> Dict[str, Any]:
        return GRANULARITY_PRESETS.get(self.granularity, GRANULARITY_PRESETS["medium"])

    def clamp(self, days: float) -> float:
        return max(self.min_estimate_days, min(self.max_estimate_days, round(days, 1)))

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["granularity_label"] = self.preset()["label"]
        return d


@dataclass
class OrchestrateConfig:
    strategy: str = "dependency_first"
    max_parallel: int = 3
    # 每人最多同时承担几个任务（0=不限制）
    per_role_wip_limit: int = 2
    respect_priority: bool = True
    # 规模档位（ADR-007 S1）：auto 按任务数/模块数自动判定，small 强制单线程顺序执行
    profile: str = "auto"
    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["strategy_label"] = STRATEGIES.get(self.strategy, {}).get("label", self.strategy)
        return d


def _task_field(task: Any, key: str, default: Any = "") -> Any:
    """任务可能是 dict（前端传回）也可能是 Task 数据类，取值方式不同。"""
    if isinstance(task, dict):
        return task.get(key, default)
    return getattr(task, key, default)


def apply_profile(cfg: OrchestrateConfig, tasks) -> OrchestrateConfig:
    """规模自适应（ADR-007 S1）：小项目压成单线程顺序执行，其余保持原策略。

    判定口径固定为「任务数 ≤ 12 且只涉及 1 个模块」，不引入模型判断；
    显式指定 small / large 时按指定值执行，便于演示与压测。
    """
    tasks = list(tasks or [])
    profile = str(getattr(cfg, "profile", "auto") or "auto")
    if profile not in ("small", "large"):
        modules = {str(_task_field(task, "module", "")) for task in tasks}
        profile = "small" if len(tasks) <= 12 and len(modules) == 1 else "large"
    cfg.profile = profile
    if profile == "small":
        cfg.max_parallel = 1
        cfg.strategy = "dependency_first"
    return cfg


@dataclass
class LLMConfig:
    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: int = MODEL_TIMEOUT
    enabled: bool = True

    @property
    def available(self) -> bool:
        return bool(self.enabled and self.api_key)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "available": self.available,
            "model": self.model,
            "base_url": self.base_url,
        }


def _parse_dotenv(path: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not os.path.isfile(path):
        return values
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:]
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key] = value
    return values


def load_llm_config(root: str = "") -> LLMConfig:
    """优先级：环境变量 > 项目根 .env > 空（空则走规则兜底）。"""
    root = root or os.path.dirname(os.path.abspath(__file__))
    env = _parse_dotenv(os.path.join(root, ".env"))
    key = os.environ.get("DEEPSEEK_API_KEY") or env.get("DEEPSEEK_API_KEY", "")
    base = os.environ.get("DEEPSEEK_BASE_URL") or env.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL)
    model = os.environ.get("DEEPSEEK_MODEL") or env.get("DEEPSEEK_MODEL", DEFAULT_MODEL)
    disabled = (os.environ.get("SE_WORKFLOW_OFFLINE") or env.get("SE_WORKFLOW_OFFLINE", "")).lower() in ("1", "true", "yes")
    return LLMConfig(api_key=key, base_url=base, model=model, enabled=not disabled)


def load_plan_llm_config(root: str = "") -> LLMConfig:
    """规划/审查角色模型：与执行共用 base_url/key，仅模型可通过 DEEPSEEK_PLAN_MODEL 覆盖。

    未单独配置时退回主模型（全局单模型行为不变）。用于"执行用便宜模型、
    分解/返工/审查用更强模型"的分角色路由。
    """
    main = load_llm_config(root)
    root = root or os.path.dirname(os.path.abspath(__file__))
    env = _parse_dotenv(os.path.join(root, ".env"))
    plan_model = os.environ.get("DEEPSEEK_PLAN_MODEL") or env.get("DEEPSEEK_PLAN_MODEL", "")
    if not plan_model or plan_model == main.model:
        return main
    return LLMConfig(api_key=main.api_key, base_url=main.base_url, model=plan_model,
                     timeout=main.timeout, enabled=main.enabled)


def load_review_llm_config(root: str = "") -> LLMConfig:
    """代码审查角色模型：默认沿用规划模型，可用 DEEPSEEK_REVIEW_MODEL 指定异构模型。

    审查者与实现者换模型，是为了打断"自己写、自己判"的相关性盲区（ADR-007 D6）。
    未配置时行为完全不变，退回规划/主模型。
    """
    base = load_plan_llm_config(root)
    root = root or os.path.dirname(os.path.abspath(__file__))
    env = _parse_dotenv(os.path.join(root, ".env"))
    review_model = os.environ.get("DEEPSEEK_REVIEW_MODEL") or env.get("DEEPSEEK_REVIEW_MODEL", "")
    if not review_model or review_model == base.model:
        return base
    return LLMConfig(api_key=base.api_key, base_url=base.base_url, model=review_model,
                     timeout=base.timeout, enabled=base.enabled)
