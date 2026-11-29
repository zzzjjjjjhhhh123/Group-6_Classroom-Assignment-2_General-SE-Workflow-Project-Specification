# SE Workflow — 形式化技术规格（四层）

> 本文档仿照工程规格文档的写法，把本系统的边界、分层契约与关键机制形式化，供评审与答辩使用。
> 配套阅读：[DESIGN-ALIGNMENT.md](./DESIGN-ALIGNMENT.md)（设计↔实现映射）、[CHECKLIST.md](./CHECKLIST.md)（交付清单）。

## 1. 子系统边界

`SE Workflow` 的输入是一份**产品设计规格（Markdown / JSON）**，输出是**可审核的任务集 + 可执行的编排计划 + 全程可回放的运行事件**。

```
产品设计规格 ──▶ 规格解析 ──▶ PM Agent 任务分解 ──▶ 依赖分析/编排器 ──▶ 依赖图 + 批次 + 状态可视化
```

- **入口契约**：规格文本必须可被 `spec_parser.parse_spec` 解析出 ≥1 条需求条目，否则 400 拒绝；
- **出口契约**：`{spec, tasks, plan, coverage, validation, events}` 六件套，全部为纯 JSON；
- **边界外**：上游的产品想法澄清（仅提供辅助草稿，不产出正式基线）、下游的真实代码执行（本系统产出计划并以演练/模拟替代真实执行）。

## 2. 四层架构

### 2.1 契约层（`contracts.py`）

唯一契约源：`DesignSpec / Task / ExecutionPlan / WorkflowEvent` 四个数据类 + 全部校验口径。

- **结构校验**（`validate_spec` / `validate_tasks`）：product 非空、需求编号唯一、依赖闭合且无自环、source_refs 必须指向真实需求；
- **降级规则**（`normalize_task_status`）：无出处 / 缺交付物 / 缺验收标准 → 状态置 `pending`，不进入执行计划（fail-closed，不允许"没有出处却看起来已确认"）；
- **覆盖口径**（`check_coverage`）：需求映射覆盖、可执行覆盖、疑似重复、字段缺失统计；
- **覆盖分级校验**（`validate_coverage_gate`）：把覆盖缺口归成 `Error`（需求未映射到任何任务）/ `Warning`（仅待确认任务支撑、疑似重复、验收条件无任务认领）两级诊断，fail-visible 随 `/api/run` 返回。

### 2.2 智能层（`pm_agent.py` / `idea_to_spec.py` / `llm.py`）

- **PM Agent 分解**：混合模式——配置 DeepSeek 时由 LLM 产出候选任务，未配置或失败时走规则模板兜底；两种模式输出同一 JSON Schema，字段校验失败逐条降级；
- **想法 → 规格**：想法 → 多体讨论（R1a 四角色独立调用发言 → R1b 逐角色互评 → R2 主持人收敛）→ 建设方案 → 多方评价 → 第三轮共识收敛 → 人工确认，产出的草稿仍需走同一入口契约。

### 2.3 编排层（`graph.py` / `orchestrator.py` / `pipeline.py`）

- **依赖图**：Tarjan 强连通分量 + 层级计算 + 关键路径（CPM），冗余传递依赖可检出；
- **编排器**：四策略（dependency_first / max_parallel / role_batch / critical_path），按依赖层级 + 并行上限 + 单角色 WIP 分批；循环依赖、缺失依赖、待确认任务进入 `blocked` 清单；
- **流水线**：`parse → decompose → quality → orchestrate` 四阶段 Span 埋点，事件全程可回放；
- **动态语义**：`simulate` 产生真实事件口径——前置失败/阻塞的任务产 `task.block` 而非 `done`；`diff_plans(old, new, done_ids)` 区分"已完成不再排期 / 转为阻塞 / 失败返工"。

### 2.4 观测与呈现层（`observability.py` / `metrics.py` / `app.py` / `web/`）

- **Run/Span/Event**：append-only `events.jsonl`，事件 seq 连续，`run.json` 记录配置快照（含模板快照）；
- **指标**：阶段耗时、LLM 调用、计划 vs 实际偏差、归因与复盘建议，可导出 Markdown 报告；
- **API**：`/api/run`、`/api/reorchestrate`、`/api/simulate`、`/api/replan`、`/api/templates`、`/api/export`、`/api/runs`、`/api/run`、`/api/review` 等；
- **可视化**：Span 瀑布 / 甘特双条 / 依赖图三视图（分组卡片默认收起、S 型/纵向/横向布局、传递依赖约简、悬停聚焦）、失败注入 → 真实重排演示。

## 3. 关键决策记录

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 覆盖缺口是否拦截计划 | fail-visible（Error 呈现但不拦截） | 课堂演示不能被单条缺口卡死；缺口通过红条 + 事件流强制显式呈现，"无出处任务"另有 fail-closed 降级兜底 |
| 模板对阶段序列的影响 | 真实生效（`stages.converge=false` 跳过收敛、影响任务构成） | 模板不是皮肤，而是真实改变分解与编排行为 |
| 重排语义 | 已完成不排期、失败返工、其余重新分批 | 与真实研发迭代语义一致，避免"假动态" |
| 导出格式 | Markdown WBS + Mermaid flowchart | 两者都是纯文本，可直接进文档 / PR / 答辩材料 |
