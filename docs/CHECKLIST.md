# 增量交付清单

> 每一行都是“可演示、可验证”的最小闭环；验收方式全部离线可复现。
> 测试入口：`python -m unittest discover -s tests -v`（当前 81 条全绿）。

| 序 | 交付物 | 内容 | 验收方式 | 状态 |
| --- | --- | --- | --- | --- |
| 1 | 规格解析 | Markdown/JSON → DesignSpec（模块/需求/约束/验收/待确认项），缺内容出阻断级问题 | `tests/test_pipeline.py::TestParse`（3 条） | ✅ |
| 2 | 任务分解 | PM Agent：LLM + 规则模板双模式，同 Schema 输出；0.5–2 人日收敛 | `test_pipeline.py` 两产品无代码差异用例 | ✅ |
| 3 | 契约与降级 | 无出处/缺字段任务硬降级 pending；依赖闭合、编号唯一 | `TestPipeline::test_missing_criteria_becomes_pending` 等 | ✅ |
| 4 | 覆盖率统计 | 需求映射覆盖 / 可执行覆盖 / 重复 / 缺字段 | `TestPipeline` coverage 用例 | ✅ |
| 5 | 依赖分析与编排 | SCC 去环、层级分批、四策略、关键路径 CPM、并行上限 + 单角色 WIP | `test_pipeline.py` 环阻塞 / 策略差异用例 | ✅ |
| 6 | 重排与差异 | 人工审核 → 重编排 → 批次级差异清单 | `test_pipeline.py::test_cycle_is_blocked` | ✅ |
| 7 | 观测底座 M1 | Run/Span/Event + append-only events.jsonl，seq 连续 | `tests/test_runs.py`（7 条） | ✅ |
| 8 | 复盘指标 M2 | 阶段耗时 / LLM 调用 / 计划 vs 实际偏差 / 归因 / 建议 / Markdown 报告 | `tests/test_runs.py` metrics 用例 | ✅ |
| 9 | 可视化 M3 | Span 瀑布 / 甘特双条 / 依赖图（分组卡片收起、S/纵/横布局、传递依赖约简、悬停聚焦） | 端到端冒烟 + 截图审阅 | ✅ |
| 10 | 可定制模板 M4 | 四模板真实改变阶段序列与任务构成；模板快照入 run.json | `tests/test_templates.py`（7 条） | ✅ |
| 11 | 动态语义修正 | 失败传导 `task.block`、done 集真实口径、重排"已完成不排期/失败返工" | `tests/test_dynamic_flow.py` | ✅ |
| 12 | 计划导出 | `/api/export` → Markdown WBS + Mermaid 流程图；前端一键下载 | `tests/test_export_gate.py::ExportTest`（4 条） | ✅ |
| 13 | 覆盖分级校验 | `validate_coverage_gate`：Error=需求缺口 / Warning=质量隐患；前端红条呈现 | `tests/test_export_gate.py::CoverageGateTest`（4 条） | ✅ |
| 14 | 项目工作区 | 多项目、文件管理、项目聊天（仅勾选文件作上下文） | 手工验收 | ✅ |
| 15 | 想法 → 规格 | 五步讨论流 + 人工确认 + 决策导出 | `tests/test_idea_to_spec.py` | ✅ |
| 16 | 计划版本快照 | 首版冻结 v1（配置指纹）；人工/动态重排自动 v+1 并携带 supersedes，旧版本不可变；事件记 `plan.version`；前端版本徽标 | `tests/test_versioning.py`（5 条） | ✅ |
| 17 | 换需求泛化验证 | 三领域规格互不混入；改一条需求仅受影响任务变化，其余逐字稳定 | `tests/test_generalization.py`（6 条） | ✅ |
| 18 | 多体讨论三阶段 | R1a 四角色独立调用发言（互不可见）→ R1b 逐角色互评（禁自评/非法立场丢弃）→ R2 主持人带完整辩论稿出规格；离线模板同构（互评由评价结论推导，independent_calls=0 不虚报） | `tests/test_idea_to_spec.py`（10 条） | ✅ |
| 19 | 真实执行（规划落地） | 按批次逐任务生成代码文件落盘 `build/`；失败重试一次、下游阻塞、延后与续跑；web 拼装 index.html / python 拼装 main.py；产物面板可查看与直接打开 | `tests/test_executor.py`（19 条）+ LLM 冒烟（2 任务 31s 出可交互页面） | ✅ |

## 后续候选

- 条件分支 + 跳过传播（Decision 节点 / Join 屏障）；
- 执行成本遥测（每任务时长 / Token 汇总面板）；
- 真实执行的自动化验证（生成后跑语法检查 / 冒烟测试，失败自动返工）。

> 已完成：运行级不可变版本快照（见序 16）与换需求泛化验证（见序 17）。
