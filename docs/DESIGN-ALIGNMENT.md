# 设计 ↔ 实现映射矩阵

> 本文档记录课程设计要求（通用 SE Workflow 编排系统的各设计维度）与本工程实际实现之间的对应关系，以及有意的取舍。仿照 DESIGN-ALIGNMENT 矩阵写法，逐项可核对。

| 设计维度 | 设计要求 | 本工程实现 | 取舍说明 |
| :--- | :--- | :--- | :--- |
| **入口边界** | 从已确认的设计规格开始，推进到可执行编排 | `spec_parser.parse_spec` 解析 Markdown/JSON 规格；阻断级缺失直接 400 拒绝（`require_complete_spec`） | 上游想法澄清是辅助路径（`idea_to_spec.py`），草稿必须经人工确认后才进入主链路 |
| **任务分解** | 层次化分解 + 依赖声明 + 可追溯出处 | `pm_agent.py`：模块/需求 → 任务（task_id / kind / deliverable / acceptance_criteria / depends_on / source_refs）；`source_refs` 逐条回指需求编号 | 规则模板与 LLM 双模式输出同一 Schema，字段校验失败逐条降级，不编造出处 |
| **可追溯性** | 每个任务可追溯到规格条目 | `SourceRef(req_id, section, line, quote)`；无出处任务被 `normalize_task_status` 硬降级为 pending（fail-closed） | —— |
| **覆盖校验** | 每条功能需求 / 验收条件映射到至少一个任务；缺口分级呈现 | `validate_coverage_gate`：需求缺口 → Error；仅待确认支撑 / 疑似重复 / 缺字段 / 验收条件无认领 → Warning；随 `/api/run` 返回并在前端红条呈现 | 对齐组采用"Error 硬拦截启动"；本工程口径为 fail-visible：不拦计划但强制显式呈现（见 SPEC.md 决策记录），另有 pending 降级兜底 |
| **依赖分析与编排** | DAG + 环检测 + 多策略分批 + 关键路径 | `graph.py`（Tarjan SCC / 层级 / CPM 关键路径 / 传递依赖约简）+ `orchestrator.py`（dependency_first / max_parallel / role_batch / critical_path 四策略，并行上限 + 单角色 WIP） | —— |
| **动态语义** | 失败/阻塞的真实传导；已完成任务不重复排期 | `simulate` 产 `task.block` 事件；`diff_plans(old, new, done_ids)` 区分"已完成不再排期 / 转为阻塞 / 失败返工"；重排批次真实变化 | 对齐组额外支持条件分支 + Join 屏障；本工程以失败注入→重排覆盖同等教学语义，条件路由列为后续项 |
| **可定制性** | 流程模板可切换且真实改变行为 | `templates/*.json` 四模板（web-app / mini-program / data-service / data-analysis）；`stages.converge=false` 真跳过收敛；模板快照写入 `run.json` 可复现 | —— |
| **版本隔离** | 计划可重排且差异可解释 | `plan_vN` 序号 + `diff_plans` 差异清单（批次号级）；重排记录进事件流 | 对齐组的不可变版本快照（v1/v2 绑定 Run）为后续项；本工程以 run 级配置快照部分覆盖 |
| **观测底座** | 全程事件可回放、状态可审计 | `observability.py`：Run/Span/Event + append-only `events.jsonl`；`metrics.py`：耗时/偏差/归因/复盘建议 Markdown 报告 | 对齐组用 SQLite WAL + FTS5 + SSE；本工程零依赖文件存储满足课堂规模，接口形态一致 |
| **计划导出** | 计划能以可读文本交付 | `export.py`：Markdown WBS（总览表 + 按批次任务卡）+ Mermaid flowchart（按批次 subgraph + 类型着色），`/api/export` 一键下载 | 借鉴对齐组做法 |
| **人机协作** | 人工审核后可改任务再重排 | 前端任务编辑 → `/api/reorchestrate`（重排 + 差异）；闸门事件 `/api/run/event` 全部入观测 | —— |
| **离线可用** | 未配置模型时全流程可演示 | 规则分解 <0.05s 且条数可复现；讨论/评价走行业模板并明确标注 | 这是课堂演示的硬需求 |
