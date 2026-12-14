# Changelog

## 0.4.1 - 2026-12-14

- DI-R1：确认时从原 case 重建完整 draft，严格核对 `draft`、三段 SHA、`stage`/`bundle_version`/`artifact_kind`/`model_task`；逐工具重放原参数，核观测字节 SHA 与成功/失败错误文本。
- DI-R1：agent 的 `plan.summary`、`explanation` 和 `capabilities` 全部从已核轨迹重建；base 使用 `base_request_sha256`，agent 使用 `planner_request_sha256` 并核 `model_run.decisions`。
- DI-R2：新增 `effective_config()`，每次业务调用、设置页和探测实时解析，外部非空环境变量优先；保存/清除只改应用 SQLite，不再写进程环境；删除启动中间件。
- DI-R3：SQLite 唯一键改为 `(case_id, input_sha256, output_sha256)`，旧 `(case_id,input_sha256)` 表自动迁移；新增同输入双合法 final 的实际 JSON/Markdown/计划/exchange 证据、工具失败恢复和设置双端点即时生效测试。
- 版本 0.4.1；不移动或重推 0.4.0 的 tag/remote CI。

## 0.4.0 - 2026-12-12

- 阶段 C：8 个只读工具（观测带 SHA）与 tool-or-final 规划，最多 5 步、final 前必须成功查过。
- agent 路径 `run_agent_review` / `POST /api/agent` / CLI `agent`；确认时重跑 `validate_plan` 并核对轨迹。
- 多页 UI：`/`、`/app`、`/records`、`/records/{id}`、`/assistant`、`/settings/ai`、`/help`，静态 CSS/JS 独立。
- BYOK：`/settings/ai` 加密保存、掩码显示、探测与清除；配置优先级高于环境变量。
- 可靠性：未知工具/坏参数记失败步可续跑、步数超限、final 前置、输出违规、篡改与坏端点均显式失败。
- 测试新增规划协议与 agent 端到端；合成端点支持多轮队列。

## 0.2.0 - 2026-12-10

- 阶段 B：规则层硬事实与 9 类候选（相互作用、成分重复、剂量上限、过敏、肾功能、数据缺口）。
- 运行时模型调用与严格输出门禁（候选子集、严重度下限、优先级、证据/规则授权、数字回溯、处置用语拦截）。
- 确认三段 SHA 校验、SQLite 按 `(case_id, input_sha256)` 幂等保存、JSON/Markdown 导出。
- 三页 Web 工作台与 `/api/sample`、`/api/model-status`、`/api/review`、`/api/confirm`、导出接口。
- CI 增加合成证据上传、wheel 外部安装、未配置模型必失败、Web 启动 smoke。

## 0.1.0 - 2026-12-10

- 阶段 A 原创骨架、输入样例、契约测试与基础 CI。
