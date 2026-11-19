# 工作流测试基座使用指南

## 1. 首次探索

```bash
mobilerun run "打开被测 App，搜索订单并验证结果" --save-trajectory action
mobilerun macro list
```

找到生成的轨迹目录后，先进行无模型回放检查：

```bash
mobilerun macro replay trajectories/<run> --on-mismatch stop
```

## 2. 导入、审核和发布

```bash
mobilerun workflow import trajectories/<run> \
  --id order-search \
  --name "订单搜索"

mobilerun workflow validate order-search
mobilerun workflow inspect order-search
mobilerun workflow activate order-search --version 1
```

导入后的版本默认是 `draft`。只有校验通过并显式激活后，才会被工作流运行命令执行。

## 3. 定时执行

```bash
mobilerun workflow run order-search --device <serial>
mobilerun workflow runs order-search
```

可以由 cron、CI 或外部调度系统调用 `workflow run`。当前命令本身不内置常驻调度器，避免把设备调度和测试平台强耦合。

## 4. 参数化

工作流元数据可以声明参数，例如：

```json
{
  "parameters": {
    "query": {"required": true},
    "environment": {"default": "staging"}
  }
}
```

Macro 动作中使用 `{{query}}`，运行时传入：

```bash
mobilerun workflow run order-search --param query=手机 --param environment=staging
```

参数替换是字面替换，不执行 Python、Shell 或其他表达式。

## 5. 异常恢复

```bash
mobilerun workflow run order-search --on-divergence recover
```

恢复 Agent 会接收整体目标、完整步骤目录、当前分岔、步骤备注、已验证经验和本次恢复的操作历史。它可以使用回放执行器支持的全部设备及业务动作，包括坐标/selector 点击、滑动、输入、应用启停和 `type_secret`。恢复可以回到失败步骤的前置状态，也可以完成该步骤后交回执行器；两条路径都需要代码验证，模型声明完成不能直接续跑。仅有包名的状态不能证明步骤已经完成。未知副作用仍停止并等待核查。

新导入的工作流默认每次恢复最多 20 个动作、300 秒；已有版本显式设置的预算保持有效。每个动作支持 `intent`、`notes` 和 `recovery_notes`，已验证恢复经验保存到本地 `workflows/<id>/recovery/lessons.jsonl`，后续在相同动作契约分岔时自动注入。字段示例、验证规则及与全 AI 模式的区别见 [AI 恢复机制](ai-recovery.md)。

正常路径不调用 LLM；模型调用数记录在 `result.json` 中。

会话导航会先等待可识别的交易入口、券商列表或登录控件，默认最多 15 秒；
`ensure_broker_session` 的 `session_ready_seconds` 和 `session_poll_seconds` 可设置等待预算和轮询间隔。
未识别到券商列表时不会滚动，等待超时会记录 `session_ui_not_ready`。

`verify_order_status` 支持 `status_wait_seconds` 和 `status_poll_seconds`，用于只读等待委托或撤单状态到达终态。
默认等待为 0 秒，已有工作流可显式启用；`refresh_retries` 控制唯一刷新按钮的点击次数（默认 1 次，上限 3 次）。
这些操作只刷新或读取状态，不会重复提交订单或撤单，也不会把中间态视为完成。
当同一标的出现多条记录时，只检查最上方的目标行，防止旧委托的状态替本次检查通过。

指定输入目标坐标的 `input_text` 和 `input_node_text` 会先从已观测状态中识别目标输入框的稳定标识，输入后按同一控件核对文字；键盘或页面重排导致输入框移动时，不再按旧坐标误判。控件在过渡态中暂时消失或不唯一时，会只读等待其稳定，`target_ready_seconds` 默认 3 秒、上限 10 秒，超时停止。缺少稳定标识时保留坐标核对。
只有清空重填的输入允许再尝试一次；已识别的输入框会按最新位置重新聚焦，控件缺失或不唯一时停止，不在旧坐标盲重试。第二次仍核对失败就停止，不进入后续提交步骤。

## 6. 执行日志和回顾

每次工作流运行都会在 `workflows/<id>/runs/<run-id>/` 下保存：

- `manifest.json`：工作流版本、设备、配置和运行时间
- `result.json`：最终状态、完成步骤、恢复次数和失败原因
- `journal.jsonl`：逐步状态、前后观测、匹配分数和恢复事件
- `artifacts/states/`：每一步的状态快照
- `artifacts/screenshots/`：每一步的前后截图
- `repair_proposal.json`：divergence 上下文、恢复模型交互、恢复动作和候选修复动作

生成可展开的 HTML 时间线：

```bash
mobilerun workflow report order-search
mobilerun workflow report order-search --run-id <run-id>
```

不传 `--run-id` 时使用最近一次运行。报告默认写入对应运行目录的 `report.html`，可以直接在浏览器中打开，查看每一步的动作、状态、匹配结果、恢复记录和截图。

恢复链路会记录 `recovery_start`、`recovery_prompt`、`recovery_llm`、`recovery_action_started`、`recovery_action`、`recovery_state` 和 `recovery_verified` 等事件。动作发起前先写入意图及截图，动作后保存执行结果和截图；不同恢复尝试使用独立文件名。HTML 报告支持只看恢复事件、直接查看决策说明和并排比较动作前后画面。`recovery_prompt` 保存实际文本及 `image_attached`，可以核对模型究竟收到了哪些内容。候选修复只写入 `repair_proposal.json`，默认 `auto_publish` 为 `false`；审核者需要确认前置状态、动作副作用和重复可行性后，再把候选动作导入新版本并重新验证。

## 7. 领域工作流附录

具体业务工作流的检查项、状态文本、证据要求和副作用边界，放在对应的本地工作流目录中；`workflows/` 目录被 Git 忽略，不应把真实账号、凭证、截图、journal 或具体运行记录提交到仓库。

通用原则仍然适用于所有有副作用的工作流：副作用动作只执行一次，未知结果停止并等待人工核查，恢复预算保持有限，候选修复必须经过审核、校验和显式激活。具体业务规则由工作流自己的附录和 profile 定义。

## 8. 异常扫描与修复

扫描本地工作流运行证据，生成持久化的异常索引和人类可读摘要：

```bash
mobilerun workflow scan
mobilerun workflow scan --workflow order-search --version 3
```

扫描结果保存在本地忽略的 `runs/scans/` 目录中，包含 `index.jsonl`、`state.json`、每次扫描的 JSON/Markdown 摘要以及修复计划。异常有稳定 ID 和状态生命周期，可用于过滤和追溯。

扫描会把重复失败模式派生为 `lessons.json`。`workflow run` 结束后会自动刷新一次，不需要单独记住扫描命令。lesson 记录失败模式、涉及 run、候选修复操作、置信度、权重、验证/重试次数和重现次数；修复在目标版本验证通过后标记 `verified`，同一模式重现会回到 `active`，久未使用或多次未解决问题只降低权重并归入 `secondary`，不会被删除。修复先读取 `primary` lessons；第一轮 static/AI 没有给出安全方案时，才检索 `secondary` lessons。verified 操作会作为修复上下文，但仍必须经过现有 draft、validate、activate 和重放验证流程。

先使用静态证据分诊；只有明确需要模型判断时才启用 AI：

```bash
mobilerun workflow repair <anomaly-id>
mobilerun workflow repair <anomaly-id> --ai [--with-screenshots]
```

修复计划只允许插入等待、返回、唯一 selector 点击，将坐标点击改为唯一 selector，或设置 package/selector completion check。不允许提高恢复预算、削弱前置状态、发明坐标或自动重试未知副作用。确认计划后，使用 `--create-draft` 生成下一个 draft 版本：

```bash
mobilerun workflow repair <anomaly-id> --create-draft
mobilerun workflow validate <workflow-id> --version <new-version>
mobilerun workflow activate <workflow-id> --version <new-version>
```

`--create-draft` 不会自动激活。只有显式激活并在测试设备上重新验证通过后，才把异常标记为已修复。

## 9. 本地工作流说明

需要业务术语、profile 字段和运行命令时，优先读取目标工作流目录中的说明和本地配置，再使用对应的 Agent skill 执行。这样通用引擎文档不会随着某个业务工作流的状态文本或检查表变化而膨胀。

## 10. 审计汇总与分享图片

`workflow audit-report` 和 `workflow broker-run` 的审计汇总会同时生成同名 HTML、JSON、PNG。
HTML 保留完整证据；PNG 仅包含汇总表和备注，可作为群聊分享图片，备注自动换行并完整保留。
资金核算按分使用十进制数计算，报告中的金额与差值固定显示两位小数，既有浮点日志也按此格式展示。

```bash
uv run mobilerun workflow audit-report \
  --workflow inspection \
  --run inspection:<run-id>
```

命令返回的 `png` 字段是图片路径；单次巡检结果的 `details.audit_summary_png` 指向对应图片。
同一日期的多份报告仍使用递增后缀，三个文件保持相同文件名主体。

图片导出使用本地中文字体。macOS 和 Windows 会自动查找系统字体；Linux 可安装 Noto Sans CJK，
也可以设置 `MOBILERUN_REPORT_FONT` 指向本地字体文件。
如果字体不可用，会提示 PNG 导出失败并保留 HTML/JSON 和原巡检结果，图片路径返回 `null`。
