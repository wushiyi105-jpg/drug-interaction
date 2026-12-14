# 阶段 C 自检（2026-12-12）· 0.4.1 整改

- 批次：`next40-20261210`
- 任务：`next40-06-drug-interaction-20261210`
- 版本：`0.4.0`（阶段 C）；`0.4.1`（DI-R1/R2/R3 整改）
- 自评：**85 / 100**

| 维度 | 分 | 依据 |
| --- | --- | --- |
| 业务闭环 | 25 / 30 | 规则硬事实 7 项指标、9 个候选（5 关键）、证据链、确认入库、JSON/Markdown 导出；无真实药物库与真实模型，扣 5 |
| 四能力 | 20 / 20 | 判断（候选内 4–6 项、关键覆盖、stance）、解释（逐步轨迹 + reason）、生成（摘要、复核点、药师核查事项受证据/规则/数字约束）、规划（tool-or-final 5 步、final 前成功工具） |
| UI | 14 / 15 | 7 页真实路由、1280/390 无横向溢出、44px 控件、堆叠表格；无 dark mode 与键盘全流程，扣 1 |
| 可靠性 | 13 / 15 | 未知工具/坏参数记失败步可续跑、final 前置、步数超限、漏关键/越权证据/处置动词/数字不可回溯、篡改、坏端点、坏输入均有显式失败；模型传输仅重试一次；未有并发压测，扣 2 |
| 文档 | 13 / 15 | README、CHANGELOG、PAGES、SELF_CHECK、AI_CAPABILITIES、BUILD_STATUS、报告；无真实模型效果对比数据，扣 2 |

## 本地验证（合成 HTTP，无真实 Key）

- `ruff check .` 全绿；`compileall` 通过。
- 7 路由 `/`、`/app`、`/records`、`/assistant`、`/settings/ai`、`/help`、`/healthz` 全 200；`/static/app.css`、`/static/app.js` 200。
- 硬事实候选 9、关键 5；agent 4 步、3 次工具（case_profile → candidate_detail → medication_detail → final）。
- 四能力齐备（explanation/generation/judgement/planning）；确认后 `stage=agent`，`plan.summary.output_sha256 == model_output_sha256`。
- 详情页含“规划轨迹”；JSON 33646B、Markdown 6517B；`/api/stats` records=1。
- BYOK：掩码 `••••9999`、坏端点探测 502、清除后无 Key；坏输入 422；final 先行 422。
- 旧 `/api/review` 一步式路径仍保留。

## 截图

- 1280：落地、工作台、详情、模型对照、BYOK；390：工作台、详情。
- 截图时 `innerWidth == scrollWidth`，移动端候选长 JSON 已用 `table-layout: fixed` + `overflow-wrap: anywhere` 消除横向溢出。

## 0.4.1 整改（2026-12-14）

- DI-R1：确认时重建 draft 和三段 SHA；`validate_plan` 逐工具重放、核观测 SHA/错误文本；agent 的 summary/explanation/capabilities 从轨迹重建，base/agent 请求 SHA 与版本绑定；增加随机 SHA、改观测、改 summary/explanation、stage relabel 负例。
- DI-R2：`effective_config()` 每次实时解析，环境优先；保存/清除只改应用库；设置页显示生效值与应用值；同一进程双合成端点 A/B/clear 业务调用测试。
- DI-R3：唯一键改为 `(case_id,input_sha256,output_sha256)` 并迁移旧表；新增同输入双合法 final 的实际 JSON/Markdown/计划/exchange、失败恢复、下载字节 SHA 和 manifest；本轮仅本地合成冒烟与 ruff/compile，测试结果以远端同 SHA CI 为准。

## 未做

- 未在本机运行项目 pytest/E2E；测试数量与结果以远端同 SHA CI 为准。
- 未使用真实用药清单、真实药物数据库、真实模型；截图与 CI 证据见后续报告。
