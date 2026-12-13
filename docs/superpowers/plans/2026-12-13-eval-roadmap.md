# 评测系统后续 5 项能力实施路线图

> **For agentic workers:** REQUIRED SUB-SKILL: 按阶段选择 `superpowers:subagent-driven-development`（推荐，逐任务派发 + 两阶段评审）或 `superpowers:executing-plans`（本会话内分批执行，带检查点）。执行单个阶段时，只加载对应计划文件，不要一次加载全部。

**Goal:** 补齐设计文档 3/4/7/8/9/10 号中尚未实现的机制类能力：执行证据与回放、自动根因分析、用例导入审核、线上实时拦截、看板与策略化门禁/抽样。

**Architecture:** 五个阶段按依赖排序、各自独立可交付。阶段 1 先落地 `agent_event` 账本与回放，为阶段 2 的归因证据、阶段 4 的审计追溯提供地基；阶段 3 与阶段 4 互不依赖，可与阶段 2 并行；阶段 5 只消费已有汇总能力，最后做。

**Tech Stack:** Python 3.11 / FastAPI / SQLAlchemy 2.x async / asyncpg / Alembic / PostgreSQL 17 / pytest（asyncio_mode=auto）

## Global Constraints

- 运行环境：Windows PowerShell 5，项目根 `f:\pythonProtect\marketing-agent-eval`，虚拟环境 `.venv`。
- 测试命令：`.\.venv\Scripts\python.exe -m pytest -q`；迁移命令：`.\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "..."` + `upgrade head`。
- 现有基线：96 个测试必须保持全绿；任何阶段结束都要跑全量回归。
- 服务层首参 `AsyncSession`，业务异常继承 `ValueError` 子类；API 层映射 4xx；`app/cli.py` 退出码 `EXIT_PASSED=0` / `EXIT_ERROR=1` / `EXIT_BLOCKED=2` / `EXIT_REGRESSED=3`。
- 报告类 HTML 必须自包含、复用 `app/reporting/styles.py` 的 `BASE_CSS`，所有动态内容 `html.escape`。
- 测试必须自清理：fixture teardown 用原生 SQL 按编码前缀删除；LLM 一律 monkeypatch `app.evaluation.llm_judge.get_llm_judge`。
- 不修改现有对外接口语义（尤其是 `complete_task` 门禁、`online/summary` 返回结构）除非该阶段计划显式说明兼容策略。

## 阶段与依赖

| 阶段 | 计划文件 | 任务数 | 依赖 | 主要产出 |
|---|---|---|---|---|
| 1 | [2026-12-13-transcript-ledger-and-replay.md](2026-12-13-transcript-ledger-and-replay.md) | 3 | 无 | `agent_event` 表、`transcript_service`、`replay_service`、回放/事件/复现 API 与 CLI |
| 2 | [2026-12-13-root-cause-and-regression-case.md](2026-12-13-root-cause-and-regression-case.md) | 3 | 阶段 1（可选读取，失败降级） | `diagnosis_service`、问题自动归因、`create_regression_case_from_issue` |
| 3 | [2026-12-13-case-import-and-approval.md](2026-12-13-case-import-and-approval.md) | 4 | 无 | `case_import_service`、审核流转、导入/候选/审批 API 与 CLI |
| 4 | [2026-12-13-online-realtime-guard.md](2026-12-13-online-realtime-guard.md) | 2 | 无（与阶段 1 有弱耦合） | `guard_service`、`POST /online/guard`、审计落库 |
| 5 | [2026-12-13-dashboard-gate-and-sampling.md](2026-12-13-dashboard-gate-and-sampling.md) | 3 | 阶段 2/4 的数据可选 | 门禁阈值、分层抽样、`dashboard_service` + 看板 HTML |

建议执行顺序：**1 → 2 → 3 → 4 → 5**；若想先拿业务价值，可 1 → 4 → 2 → 3 → 5（阶段 4 不依赖阶段 2）。

## 跨阶段接口契约（执行时不得改名）

- 阶段 1 产出：`transcript_service.append_event / list_events / compute_ledger_hash / finalize_ledger`；`replay_service.replay_agent_run / reproduce_results`；新表 `agent_event`；`agent_run` 新增 `ledger_hash / prompt_hash / prompt_content / rag_context / tool_responses`。
- 阶段 2 消费：`transcript_service.list_events`（`try/except ImportError` 降级为空事件）；产出 `diagnosis_service.diagnose_issue`、`create_regression_case_from_issue`。
- 阶段 3 产出：`case_import_service.import_cases / create_candidate_case_from_run`、`case_service.set_approval_status`；并把 `eval_case_version.approval_status` 默认值改为 `APPROVED`、历史 PENDING 数据回填。
- 阶段 4 产出：`guard_service.check_text / check_and_record / guard_config`、`RISK_ORDER`；审计运行编码前缀固定 `ONLINE-GUARD-`。
- 阶段 5 产出：`task_service.evaluate_gate`、`online_eval_service.sample_pending_runs`、`dashboard_service.build_dashboard`、`dashboard_html.render_dashboard_html`。

## 每阶段验收标准

1. 该阶段全部新测试通过，且全量 `pytest -q` 不回退（≥96 passed，按阶段递增）。
2. 至少一条真实链路验证：阶段 1 回放真实 `PROD-DEMO-*` 运行；阶段 2 对真实 FAIL 问题跑 `diagnose`；阶段 3 导入一份真实 JSON；阶段 4 对真实违规文案返回 BLOCK 并落库；阶段 5 生成 `reports/dashboard.html`。
3. 文档同步：新增接口/CLI 写入对应计划文件末尾的「接口一览」小节，若新增配置项同步 `.env.example`。
4. 数据清理：验证产生的演示数据保留前缀规范（`PROD-DEMO-*`、`ONLINE-GUARD-*` 等），其余测试数据必须清除。

## 已知风险与对策

- **迁移冲突**：阶段 1、3 都会改 `agent_run`/`eval_case_version`，执行时按顺序各自生成迁移，避免并行改同一 Alembic head。
- **审核默认值变更**：阶段 3 把默认值改为 `APPROVED`，必须同时回填历史数据并跑全量测试，否则 `dataset_service.add_case` 的新校验会打挂旧用例。
- **门禁语义变更**：阶段 5 必须保持「无 `config_snapshot["gate"]` 时任意 FAIL 即 BLOCKED」，避免既有 `test_gate_cli` 失败。
- **LLM 成本**：阶段 2 的 LLM 归因、阶段 4 的 guard 均要求可降级；测试一律 fake，不产生真实调用。
