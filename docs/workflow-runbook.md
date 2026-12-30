# 工作流测试基座使用指南

## Workflow Studio

### 启动与登录

在已安装 `uv` 的环境中，进入仓库根目录（包含 `pyproject.toml` 和 `studio-ui/` 的目录），启动 Studio。

```bash
uv run mobilerun workflow studio --host 127.0.0.1 --port 8765
```

Python 服务同时提供网页和 API，前端使用 `mobilerun/studio/static/` 内已构建的文件。服务默认加载仓库根目录下的 `workflows/`。如果要查看另一套工作流，把 `--root` 写在 `studio` 前。

```bash
uv run mobilerun workflow --root /path/to/workflows studio --host 127.0.0.1 --port 8765
```

1. 等终端显示 `Uvicorn running`，打开同一终端打印的启动链接。链接里的 `token=` 后面是本次启动的访问令牌。
2. 如果已经打开了登录页，可以粘贴令牌后点击「进入」。浏览器登录后保存会话 Cookie。按默认配置重启服务后，使用新终端输出的令牌。
3. 如果 Studio 运行在远程机器上，先通过工作区的私有端口转发面板转发 `8765`，再打开转发地址并附上同一个 `?token=…`。有访问令牌的启动链接应保存在本机。

终端保持运行时可以继续使用页面。按 `Ctrl+C` 停止服务。如果端口已被占用，重新启动时可改用 `--port 8766`。用相同端口访问 `/api/health` 可检查服务是否在线，例如 `curl http://127.0.0.1:8765/api/health`。响应里的 `ui_built: true` 表示静态入口已就绪。

### 从旧版升级云沙箱

在云沙箱的部署目录检出要升级的提交，共用现有的工作流目录、配置和设备连接。使用锁文件同步 Python 依赖，再按上面的方式启动 Studio。如果现有工作流保存在仓库目录以外，使用 `workflow --root /原工作流目录 studio`。

```bash
uv sync --locked
uv run --locked mobilerun workflow studio --host 127.0.0.1 --port 8765
```

1. 在沙箱内请求 `http://127.0.0.1:8765/api/health`，确认 `ok`、`auth_required` 和 `ui_built` 都为 `true`。
2. 在私有端口转发页面打开 Studio。转发地址如果有路径前缀，以 `/` 结尾再拼接 `?token=…`。确认左侧的工作流列表和中间的步骤都能加载。
3. 新建一份临时草稿，修改一个节点并刷新页面，确认改动已保存。已发布版本从所选版本新建草稿后再编辑。页面报「当前 Studio 为只读预览」时，检查启动入口是否额外包了只读代理，并用本节的命令启动普通 Studio。

### 修改前端后重新构建

Node.js 和 npm 用于修改前端后的打包。在仓库根目录执行以下命令，再刷新 Studio 页面。

```bash
npm --prefix studio-ui ci
npm --prefix studio-ui run build
```

构建会更新 `mobilerun/studio/static/`。改动显示逻辑后可以用 `npm --prefix studio-ui test` 做一次快速检查。

### 页面结构

左侧是定时计划和工作流列表，打开工作流后有三个视图：

- **编排**：步骤、最近一次运行中这一步执行前后的手机画面（并排）、步骤设置。草稿里可以拖动步骤左侧的手柄调整顺序（也可以聚焦手柄后按上下键），点步骤之间的「+」插入，或在底部描述改动让 Agent 生成预览，输入框下方显示当前使用的模型（`config.yaml` 的 `fast_agent`）。带箭头的连线画出实际的执行路径：条件分支的两条路径和汇合点、可跳过步骤的绕行、刷新重试和按券商循环。
- **运行**：用一台手机连续回放一次运行：先显示起始步骤执行前的画面，之后每一步只显示执行后的画面（失败的步骤显示停下时的画面），每步时间相同，点进度条右侧的齿轮可填写每步间隔的秒数（0.1 到 60）。暂停后可以手动切换执行前后。试跑开始后自动切到这里并跟随当前步骤，点任意步骤停止跟随，点「回到实时」恢复。
- **版本**：每个版本相对上一版的改动、草稿的修改记录和回滚。

点左上角的 Mobilerun Studio 标志，可以打开一张可交互的工作原理图。

不常用的参数在步骤的「高级设置」和右上角菜单的「工作流设置」里。

### 条件分支

在草稿里，先放好两条路径需要的操作和一个共用的后续步骤。点步骤之间的「+」，选择「条件分支」，填要判断的控件和所在页面的标志，再选择「否则」从哪一步开始，以及两条路径在哪一步汇合。若某一侧无需操作，可让它直接进入汇合步骤。

执行器在页面锚点唯一时，用精确的控件 ID、文本或描述判断目标。唯一命中走「满足」，零命中走「否则」。观测不可用、页面无法确认或目标重复时，运行会停止，等待人工核对。选择的路径执行完后，汇合步骤和后续主线各执行一次。执行证据会记录所选路径和跳过的步骤。可先选中分支步骤，在右侧的「规则模拟」里试条件。

JSON 工作流在 `actions` 中使用 `action_type: "if_else"`，配置 `condition.package`、`condition.page_anchor` 和 `condition.selector`。用 `else_step_id` 标记否则路径的起点，用 `join_step_id` 标记汇合点。条件之后到否则入口之前的步骤属于满足路径，否则入口到汇合前的步骤属于否则路径。否则入口等于汇合点时，否则路径直接汇合。两条路径都按原有步骤规则执行。首版支持依次出现的向前分支和汇合。

## 多台电脑开发

代码走公开仓库。券商档案 `config/broker_profiles.yaml`、`workflows/` 的工作流定义和各工作流的恢复经验 `recovery/` 走另一个**私有**仓库，由 `scripts/private_sync.sh` 同步，文件位置不变。这个仓库可以给多个项目共用，每个项目用自己的分支，本项目是 `mobilerun`。能读这个仓库的密钥可以读到所有分支。`config.yaml`、`config/schedules.yaml`、`config/credentials.yaml` 和 `config/credentials.key` 由每台电脑各自保留：私有仓库里有一份，只在新电脑第一次同步时用来起步，之后脚本不会发送、替换或删除它们。

第一台电脑先建一个空的私有仓库，再执行（`init` 只做设置，不发送任何内容）：

```bash
scripts/private_sync.sh init git@github.com:<you>/<private-repo>.git
scripts/private_sync.sh
```

新电脑：

```bash
git clone -b <branch> git@github.com:<you>/mobilerun.git && cd mobilerun
git config core.hooksPath .githooks
scripts/private_sync.sh init git@github.com:<you>/<private-repo>.git
scripts/private_sync.sh                    # 在首次运行 mobilerun 之前执行；只接收的机器用 scripts/private_sync.sh pull
uv sync --locked
# 按这台电脑的情况修改 config.yaml 和 config/schedules.yaml（模型、设备地址、通知）
```

日常换电脑前后各执行一次 `scripts/private_sync.sh`（提交本地改动、拉取、推送）。两台电脑改了同一个文件时会停下并列出文件，不覆盖任何一边；恢复经验和发布记录只会追加，两边的内容都保留。新建工作流版本前先同步一次，否则两台电脑可能用到同一个版本号。

只接收的机器（例如云主机）执行 `scripts/private_sync.sh pull`：拉取更新，不发送任何内容，只在本机改过的文件会列出来。给它配只读的 deploy key。同步会带上线上版本指针，下一次定时运行就会使用新版本，所以不要在交易时段拉取。

脚本发现私有仓库可被公开访问时拒绝同步。

**只在一台电脑上运行 `mobilerun workflow scheduler`。** 当天已完成的阶段只记录在本机，两台同时运行会重复下单。打开 Studio 不会启动定时任务。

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

### 券商分阶段巡检与预登录

`kind: staged_broker_inspection` 的定时任务按 `brokers` 列表逐家执行各阶段，列表可配置任意家券商；每家券商单独留一次运行记录，一家失败不影响其余券商。`stages.login` 为可选的预登录阶段，须早于 `place.time`。`cutoff` 默认等于 `place.time`，到点后剩余券商不再登录，避免拖慢下单阶段；写 `login: {}` 即按默认值启用。该阶段逐家登录，登录前勾选「保持在线3小时」，之后各阶段切换券商时不必再输密码。某家预登录失败会发告警，后续阶段仍会对该家输密码登录。不配置 `login` 时行为不变。

```yaml
stages:
  login: {time: '08:30:00', workflow_id: broker-morning-login, per_broker_timeout_s: 60}
```

```bash
mobilerun workflow schedule run <schedule-id> --stage login --brokers nanjing,csc
```

`ensure_broker_session` 在已带券商标题栏的交易子页（如撤单页）上，直接点标题切换券商，不再先回「交易」首页，所以撤完一家后仍停在撤单页，接着撤下一家。工作流的 `policy.delay_between_actions` 是步骤间的固定间隔，默认 1 秒。`cancel_active_order` 的 `target_ready_seconds` 会轮询，直到撤单按钮出现（上限 10 秒），可以代替撤单前的固定等待。确认撤单步骤在 `pre_state.nodes` 中声明确认按钮后，会等弹窗出现再点击。刚切换券商时，页面可能还显示上一家的委托列表。去掉撤单前的固定等待时，应给 `cancel_active_order` 配置 `expected_account_text: "{{broker_name}}"`：点「撤买」后先核对确认弹窗上的证券账户，若是别家账户就点「取消」（此时尚未提交撤单），重新读取列表，最多重试 3 次。等不到弹窗则停止。

### 券商业务状态待核对

如果观测正常，委托状态仍无法确认，回放停止并在结果和日志中标记 `manual_review_required`。请结合该次截图、柜台委托与撤单记录、券商的交易或清算时段核对。若已有交易操作，结果保持 `UNKNOWN_OUTCOME`，核对前不要重跑。Portal 树不可用时，按观测故障处理。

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

### 业务能力包

普通工作流只使用内置通用动作。需要券商动作时，在导入草稿时添加 `--capability broker_inspection`，或在草稿的 `workflow.json` 中声明：

```json
{
  "capabilities": ["broker_inspection"]
}
```

能力包来自项目源码 `mobilerun/capabilities/`，不会从工作流目录加载 Python。校验、回放和 AI 恢复使用同一份动作定义；未启用的业务动作无法通过校验。通用券商巡检 `broker-daily-inspection` 的旧版本缺少 `capabilities` 时仍自动启用券商能力；其他流程如果需要复用，须显式声明。显式填写 `[]` 则关闭业务能力。旧动作名不变，无需改写已发布的 Macro。

脱离工作流直接回放券商 Macro 时，不会读取工作流配置，需在 `mobilerun macro replay` 中明确传入 `--capability broker_inspection`。

## 5. 异常恢复

```bash
mobilerun workflow run order-search --on-divergence recover
```

恢复 Agent 会接收整体目标、完整步骤目录、当前分岔、步骤备注、已验证经验和本次恢复的操作历史。它可以使用本次工作流允许恢复的动作，包括坐标/selector 点击、滑动、输入、应用启停和 `type_secret`。券商专属页面知识及自动弹窗规则只在启用券商能力包、且观测到对应 App 时使用；高风险动作不开放给恢复 Agent。恢复可以回到失败步骤的前置状态，也可以完成该步骤后交回执行器；两条路径都需要代码验证，模型声明完成不能直接续跑。仅有包名的状态不能证明步骤已经完成。未知副作用仍停止并等待核查。

新导入的工作流默认每次恢复最多 20 个动作、300 秒；已有版本显式设置的预算保持有效。每个动作支持 `intent`、`notes` 和 `recovery_notes`，已验证恢复经验保存到本地 `workflows/<id>/recovery/lessons.jsonl`，后续在相同动作契约分岔时自动注入。字段示例、验证规则及与全 AI 模式的区别见 [AI 恢复机制](ai-recovery.md)。

正常路径不调用 LLM；模型调用数记录在 `result.json` 中。

启用 `broker_inspection` 后，底栏「交易」步骤会在最多 20 秒内轮询实时 Portal 控件树（可通过该动作的 `target_ready_seconds` 调整，上限 60 秒）。只有目标 App 已就绪、选择器唯一、目标或同名父控件可点击、且没有检测到已知启动浮层时才点击。过期或降级的快照不作为点击依据；超时停止，不让 AI 用坐标绕过这一步。既有券商工作流不需要修改已发布的 Macro。

会话导航会先等待可识别的交易入口、券商列表或登录控件，默认最多 15 秒；
`ensure_broker_session` 的 `session_ready_seconds` 和 `session_poll_seconds` 可设置等待预算和轮询间隔。
未识别到券商列表时不会滚动，等待超时会记录 `session_ui_not_ready`。

`verify_order_status` 支持 `status_wait_seconds` 和 `status_poll_seconds`，用于只读等待委托或撤单状态到达终态。
默认等待为 0 秒，已有工作流可显式启用；`refresh_retries` 控制唯一刷新按钮的点击次数（默认 1 次，上限 3 次）。
这些操作只刷新或读取状态，不会重复提交订单或撤单，也不会把中间态视为完成。
当同一标的出现多条记录时，只检查最上方的目标行，防止旧委托的状态替本次检查通过。

指定输入目标坐标的 `input_text` 和 `input_node_text` 会先从已观测状态中识别目标输入框的稳定标识，输入后按同一控件核对文字；键盘或页面重排导致输入框移动时，不再按旧坐标误判。控件在过渡态中暂时消失或不唯一时，会只读等待其稳定，`target_ready_seconds` 默认 3 秒、上限 10 秒，超时停止。缺少稳定标识时保留坐标核对。

`tap_selector` 可用 `opens` 写明点击后应出现的控件，代替固定等待：控件一出现就继续，默认最多等 10 秒（`opens_timeout`）。页面还在加载或被已知弹窗挡住时，点击可能丢失，执行器会关掉弹窗，或在 3 秒后再点一次；标为 `risk: "high"` 的步骤只等待，绝不重复点击，等不到就以 `UNKNOWN_OUTCOME` 停止。
只有清空重填的输入允许再尝试一次；已识别的输入框会按最新位置重新聚焦，控件缺失或不唯一时停止，不在旧坐标盲重试。第二次仍核对失败就停止，不进入后续提交步骤。

## 6. 执行日志和回顾

常规工作流在 `workflows/<id>/runs/<run-id>/` 下保存运行证据；券商每日巡检在 `workflows/broker-daily-inspection/runs/YYYY-MM-DD/<run-id>/` 下保存，以 UTC+8 的启动日期分目录。两种目录结构都能通过原有 run ID 查询。

每次运行包含：

- `manifest.json`：工作流版本、设备、配置和运行时间
- `result.json`：最终状态、完成步骤、恢复次数和失败原因
- `journal.jsonl`：逐步状态、前后观测、匹配分数和恢复事件
- `artifacts/states/`：每一步的状态快照
- `artifacts/screenshots/`：每一步的前后截图
- `repair_proposal.json`：divergence 上下文、恢复模型交互、恢复动作和候选修复动作

券商每日巡检 Skill 使用 `scripts/broker_inspection.sh`，从 `doctor` 前就创建并实时追加对应运行目录里的 `console.log`。标准输出和错误输出同时保留在终端和文件里。用支持跟随模式的日志软件打开预检打印的路径，或运行 `tail -F` 跟踪该文件。预检不通过也会留下日志；仅有预检日志的目录不参与最新运行报告的选择。独立调用 `doctor` 或 `broker-run` 不会自动关联两条命令的输出。日志可能含业务信息，仅在本地保留。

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
`verify_money_sum` 可给各金额坐标指定 `resource_id`，并在 `pre_state.nodes` 声明稳定页面标记。启用后，页面标记齐全、指定金额控件可读时才执行核对；AI 恢复回该状态后，由 Macro 执行原核对动作。金额不相等仍按原规则记录，不会被当成页面未就绪。

```bash
uv run mobilerun workflow audit-report \
  --workflow inspection \
  --run inspection:<run-id>
```

命令返回的 `png` 字段是图片路径；单次巡检结果的 `details.audit_summary_png` 指向对应图片。
券商每日巡检的合并汇总默认写入 `workflows/broker-daily-inspection/reports/YYYY-MM-DD/YYYY-MM-DD.{html,json,png}`，以生成时的 UTC+8 日期分目录。指定 `--output` 时使用指定路径。单次汇总和时间线仍保存在各自的运行目录里。同一天的多份汇总使用 `_02`、`_03` 等后缀，三个文件保持同名。

图片导出使用本地中文字体。macOS 和 Windows 会自动查找系统字体；Linux 可安装 Noto Sans CJK，
也可以设置 `MOBILERUN_REPORT_FONT` 指向本地字体文件。
如果字体不可用，会提示 PNG 导出失败并保留 HTML/JSON 和原巡检结果，图片路径返回 `null`。
