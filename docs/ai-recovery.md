# AI 恢复的上下文、执行与经验

`--on-divergence recover` 在自动化分岔时接管当前步骤，通过现有 `MacroPlayer` 执行动作，再交回确定性回放。正常路径不调用模型。它与全 AI 模式共享模型配置加载规则，恢复模型默认使用 `fast_agent` profile；显式指定 provider/model 时两者必须同时提供。

## 模型收到的内容

每次请求的 `Context JSON` 包含：

- `goal`：Macro 的 `goal` 或完整 `description`。
- `workflow`：工作流名称、ID、版本、run ID、非凭证参数及入口/完成条件。
- `workflow_steps`：完整步骤目录，每一步都有动作参数、意图、备注、恢复提示和前后页面摘要。
- `failed_step_index`、`last_verified_checkpoint` 和 `divergence`：分岔位置、已验证进度、失败原因及分数；步骤索引从 0 开始。
- `failed_step_action` 和 `expected_pre_state`：失败动作及其完整目标状态；如果配置了 `post_state`，也会包含在动作中。
- `current_state`：本次完整 UI 节点树、package/activity、屏幕尺寸。
- `remaining_actions`：从失败步骤开始的全部动作参数，不限后续三步。
- `recovery_history`：本次恢复之前的每次动作、简短决策说明、执行结果、错误和动作后页面摘要。
- `recovery_lessons`：相同动作契约最近最多 5 条已验证恢复经验。
- `rejoin_feedback`：模型申报完成但状态验证失败时的反馈。
- 动作预算及已消耗数量。

其他步骤和历史页面只提供最多 12 个有效节点的签名，并标明总节点数和省略数。当前页面和失败步骤的目标状态保留完整节点，避免把所有历史裸树重复塞入请求。没有人工备注的旧录制，会根据动作类型、selector 或点击坐标下的最小可识别节点生成操作描述；这只能说明录制目标，不能补回当时未记录的业务意图。

截图落盘成功且解析后的模型能力声明支持图像时，会把当前截图作为 ImageBlock 附在请求中。能力按 [模型网关与能力配置](model-gateways.md) 的顺序解析；未验证的通用兼容端点默认不附图，可用 `supports_images: true` 显式开启。实际 prompt、截图路径和 `image_attached` 都记录在 journal，不能仅凭存在截图就认定模型看到了图像。

## 步骤备注

在准备导入的新 Macro 或尚未发布的新版本中，可以为动作填写：

```json
{
  "action_type": "tap_selector",
  "selector": {"text": "搜索"},
  "intent": "提交订单查询，进入结果列表",
  "notes": "首次使用可能有帮助浮层；登录过期可能进入登录页。",
  "recovery_notes": [
    "有帮助浮层时关闭后重新定位搜索按钮。",
    "登录过期时用工作流提供的 secret_id 登录，再回查询页。"
  ],
  "pre_state": {"phone_state": {"package": "example.app"}},
  "post_state": {
    "phone_state": {"package": "example.app"},
    "nodes": [{"text": "查询结果", "resource_id": "example:id/results_title"}]
  }
}
```

`workflow import` 保留人工填写的内容，为缺省字段补上操作描述、空备注和空恢复提示列表。修改已发布工作流需要新版本；恢复经验不会改写已发布的 Macro。`post_state` 示例只展示结构，实际状态应由可信录制或可靠页面证据构造并验证匹配效果。

## 动作与交回

恢复动作覆盖工作流回放支持的全部动作，包括坐标和 selector 点击、swipe/drag、普通输入、`type_secret`、系统按键、应用启停、会话导航和代码侧业务校验。业务动作沿用原执行器的参数及行为，模型可以直接参考失败动作的参数。每轮只执行一个动作，下一轮读取更新后的页面及历史。

模型用 `done` 声明交回，并附简短说明：

1. `completed_step: false`：回到失败步骤的前置状态；代码重新观测、匹配后才回放该步骤。动作失败后触发恢复的路径同样验证，不能直接盲重试。
2. `completed_step: true`：AI 已完成失败步骤。代码验证该步骤 `post_state`；缺省时可使用下一步的前置状态。证据必须含 UI 节点且不同于失败步骤前置状态。通过后省略原动作，防止重复提交；没有足够证据时拒绝省略。

模型不能通过 `done` 跳过任意后续步骤，不能回头重复已验证步骤。申报完成被拒绝时，恢复循环会获得验证失败反馈，在动作、调用和时间预算内继续纠正。执行器仍会在交接时独立验证。

新导入版本默认 `max_agent_actions_per_recovery: 20`、`max_recovery_seconds: 300`。思考不可关闭的模型（如 GLM 系列）在长提示词上可能需要更高的时间预算；如仍不够，可在新版本策略中继续调高。旧版本的显式策略继续生效；如需调整，在新版本中修改。设备动作预算外允许完成申报，模型调用另有上限，整个过程受总时间限制。

失败的高风险动作或超时返回 `UNKNOWN_OUTCOME`。journal 会保留动作发起记录及已消耗计数，后续应先查证实际执行结果。凭证通过 `secret_id` 由代码解析，模型无需知道密码值。可识别的密码节点在 prompt 和状态快照中脱敏，截图中遮盖相应区域；敏感区域缺少边界或遮盖失败时不保存或发送该截图。

## 经验何时可信

恢复后重新接入成功，并且该步骤完成验证后，才追加一条本地经验到：

```text
workflows/<id>/recovery/lessons.jsonl
```

经验记录分岔原因、模型给出的简短经验、实际动作和观测摘要、交回方式、工作流版本、来源 journal。检索使用动作契约的哈希，包括动作参数和状态约束；动作变了就不会误用旧行号对应的经验。同一工作流中完全相同的动作契约可共享经验。失败恢复和未经验证的完成申报不写入。

经验是辅助证据，不是自动执行脚本，也不替代当前状态判断。此存储独立于异常扫描器的 `runs/scans/lessons.json`：前者直接服务在线恢复，后者继续服务离线异常分析和修复。它们都保留在本地忽略目录。

## 事后查看

```bash
uv run mobilerun workflow report <workflow-id> --run-id <run-id>
```

报告默认位于对应 run 的 `report.html`，可以勾选“Show recovery events only”。恢复事件展示工作流步骤号、模型的简短决策说明、执行动作、成功/失败和动作前后截图。展开详情可核对实际 prompt、响应、模型是否收到图片、状态文件及续跑验证记录。

`recovery_action_started` 在设备动作前写入并同步到磁盘；随后 `recovery_action` 记录结果。每次恢复使用独立 recovery ID，防止同一步多次恢复覆盖截图。崩溃或中断后只有 started 记录时，意味着动作可能已发出，不能推断未执行。

## 与全 AI 模式的关系

| 方面 | 全 AI 模式 | 工作流恢复 |
| --- | --- | --- |
| 目标 | 完成整个用户任务 | 理解全任务，接回当前失败步骤 |
| 决策器 | MobileAgent/FastAgent，工具调用及其历史/记忆机制 | 独立 JSON 决策循环，带恢复动作历史和步骤经验 |
| 设备执行能力 | 全 AI 工具注册表 | MacroPlayer 支持的全部设备和业务动作 |
| 完成判定 | Agent 完成协议与任务验证 | 代码验证交回状态，再继续剩余 Macro |
| 可观测性 | 全 AI 轨迹与日志 | journal、实际请求、逐动作前后截图、验证结果和 HTML 报告 |

恢复没有直接嵌套启动整任务 MobileAgent，因此两者仍不是同一执行机制。此次补齐的是任务与步骤背景、连续观测和动作能力，同时保留可验证的断点交接。离线测试只能证明这些机制按契约工作；实际恢复率需要在具体工作流和设备上重复测量。
