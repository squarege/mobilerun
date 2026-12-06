# 声明式移动巡检：方案调研

本文是架构讨论，不改变现有代码、配置或已发布工作流。

## 现状与问题

- `mobilerun/capabilities/broker_inspection/actions.py` 的 `verify_order_status` 已接收配置的 `status_texts`、`target_texts` 和等待时间。新增一个允许文案，现有能力内不必改 Python。`phase_keywords` 中的硬编码词用于收集诊断候选，**不决定通过**；匹配范围、按纵坐标归行、默认取最上记录和刷新按钮仍是券商页面假设。诊断日志可能因此漏掉实际但未配置的状态。
- `mobilerun/macro/replay.py` 的续跑校验要求页面证据，不能拿 App 包名当成当前步骤完成证据。会话动作已可通过 `ActionSpec.verify_completion` 提供专用校验。这是通用断言复用的现成接入点，而不是放宽守卫的理由。

## 成熟做法（第一方来源）

| 参考 | 已有设计 | 对本项目的启发 |
|---|---|---|
| Maestro | 官方仓库的 [`assertVisible`](https://github.com/mobile-dev-inc/maestro/blob/main/e2e/demo_app/.maestro/commands/assertVisible.yaml) 和 [`extendedWaitUntil`](https://github.com/mobile-dev-inc/maestro/blob/main/e2e/demo_app/.maestro/commands/extendedWaitUntil.yaml) 通过 YAML 配置控件文字、ID、可见/不可见条件与超时。 | 从有限的、可读的 UI 命令开始，配置不同参数不需要开发新命令。 |
| Playwright | [Locators](https://playwright.dev/docs/locators) 支持在容器内再定位；[Assertions](https://playwright.dev/docs/test-assertions) 对控件断言自动重试；[Actionability](https://playwright.dev/docs/actionability) 区分唯一、可见、稳定、未被遮挡和启用。 | 分离“找哪个对象”“判什么结果”“是否能点”。Android 无障碍树不是浏览器 DOM，不能假定具备同样的遮挡判定能力。 |
| Amazon States Language | [Error Handling](https://states-language.net/spec.html#errors) 将有限重试策略和失败转向显式建模为 `Retry` / `Catch`。 | 区分只读核验可重试、观察异常可恢复、交易结果不明须停止；不直接引入工作流编排平台。 |
| JSON Schema / CEL | [JSON Schema 对象](https://json-schema.org/understanding-json-schema/reference/object) 支持必填和拒绝未声明字段；[CEL 概览](https://cel.dev/overview/cel-overview) 展示发布时 Parse/Check、运行时 Evaluate。 | 先用小型字段化语法和结构校验；确有跨字段组合需求，再考虑受限表达式，只对脱敏的结构化数据求值。 |

## 方案取舍

1. **继续完善现有能力包参数**：最容易保持兼容，适合作为短期补丁；但其他 App 仍无法自然复用这套订单专用动作，也容易把并不通用的页面习惯做成通用默认值。
2. **声明式 UI 断言 + 可选业务适配器（推荐）**：通用引擎解释少量操作；App 配置声明页面和控件；业务配置声明期望值；业务适配器只承载配置表达不了的结构解析或必须审查的有副作用动作。
3. **引入完整 DSL / 通用编排器**：复杂分支和跨步骤变量更多时有用，现阶段会扩大语法、调试和迁移成本。不要以“支持写任意脚本”换取配置便利。

## 最小接口与验收方向

首版从只读 `assert_text` / `wait_for` 开始，用字段描述“哪个页面 → 哪条记录 → 哪个字段 → 什么结果 → 等多久”，返回观察值、候选数、命中证据和失败原因。区分未找到、匹配多条、值不符和观测不可用；重试只重新读取，可选刷新必须是被审查的只读入口。通用引擎和恢复后复核使用同一份不可变断言。配置允许规则组合，但不允许执行脚本或用全屏模糊匹配证明交易成功。

- `workflow`：编排步骤，固定引用 App 适配和期望值版本。
- `app_profile`：记录页面、控件、容器/行关系和已知浮层；不能靠 App 包名证明在业务页面。
- `expectations`：配置文案、适用状态和阈值。涉及当前委托时优先用可验证的委托标识；没有唯一证据则不续跑，不将“最新一行”作为通用规则。若某 App 必须用兼容定位策略，留在其适配器，明确约束与风险。
- **编写链路**：自然语言 → AI 产出结构化草稿和改动摘要 → Schema + 引用/风险校验 → 用脱敏 UI 快照验证 → 审核发布。关键业务规则变更由人确认。运行时 AI 可协助恢复页面，不能修改通过条件，不能把一次放宽条件后的成功当成原断言成功。

建议先用已有巡检和一个非交易流程验证复用：新增状态文案不改代码；同名旧记录、错页、多个目标不会误通过；普通 App 不需要券商能力；恢复后以原规则复核；旧 Macro、报告事件与行为保持兼容。初期保留 `verify_order_status` 作为兼容入口，不在同一次迁移里重写交易流程。
