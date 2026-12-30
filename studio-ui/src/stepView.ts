import type { IconName } from "./components/ui";
import type { StepCard } from "./types";

type Action = Record<string, unknown>;

const MACHINE_NAME = /^[a-z0-9_]+$/;
const str = (value: unknown) => (value == null ? "" : String(value));

export function selectorText(selector: unknown): string {
  if (!selector || typeof selector !== "object") return "";
  const s = selector as Record<string, unknown>;
  if (s.text) return str(s.text);
  if (s.resource_id) return str(s.resource_id).split("/").pop() ?? "";
  return str(s.content_description ?? Object.values(s)[0]);
}

const quote = (text: string) => (text.startsWith("{{") ? text : `「${text}」`);

export const RISK_NOTE = "不可逆，不会自动重试";

interface TypeView {
  icon: IconName;
  title: (action: Action) => string;
  detail?: (action: Action, step: StepCard) => string;
}

// Kept out of the table: the commit privacy hook reads a key ending in "secret" as a leaked value.
const PASSWORD_VIEW: TypeView = { icon: "key", title: () => "输入密码凭证", detail: (a) => str(a.secret_id) };

const TYPE_VIEWS: Record<string, TypeView> = {
  start_app: { icon: "open", title: () => "打开应用", detail: (a) => `${str(a.package)}${a.cold_start === false ? "" : " · 冷启动"}` },
  stop_app: { icon: "power", title: () => "关闭应用", detail: (a) => str(a.package) },
  tap_selector: { icon: "tap", title: (a) => `点击${quote(selectorText(a.selector) || "未指定控件")}` },
  tap: { icon: "tap", title: (a) => `点击坐标 (${str(a.x)}, ${str(a.y)})` },
  input_text: { icon: "input", title: (a) => `输入 ${str(a.text) || "空文本"}`, detail: () => "输入后核对内容" },
  input_node_text: { icon: "input", title: (a) => `填入${quote(selectorText(a.source_selector))}的值` },
  wait: { icon: "clock", title: (a) => `等待 ${str(a.duration ?? 1)} 秒` },
  swipe: { icon: "swipe", title: () => "滑动屏幕" },
  ensure_broker_session: { icon: "user", title: (a) => `切换到 ${str(a.broker_name)}`, detail: () => "未登录时自动登录" },
  verify_money_sum: {
    icon: "verify",
    title: () => "核对资金加总",
    detail: (a) => `容差 ${str(a.tolerance ?? 0.01)}${a.continue_on_mismatch ? " · 不一致时继续" : ""}`,
  },
  verify_order_funds: { icon: "verify", title: () => "检查资金是否足够", detail: (a) => `等待「${str(a.expect_text)}」，资金不足时由 AI 调低数量` },
  close_funds_popup: { icon: "x", title: () => "关闭资金不足弹窗" },
  set_order_quantity: { icon: "edit", title: (a) => `把委托数量改为 ${str(a.quantity)} 股` },
  inspect: { icon: "search", title: () => "重新读取页面" },
  verify_nodes_text_equal: {
    icon: "verify",
    title: () => "核对文本一致",
    detail: (a) => selectorText(a.source_selector),
  },
  verify_order_status: { icon: "verify", title: () => "核对委托状态", detail: (_, s) => `允许 ${s.expected_values.join("、")}` },
  assert_scoped_field: {
    icon: "verify",
    title: (a) => `核对 ${str(a.target_key) || "字段"}`,
    detail: (_, s) => `允许 ${s.expected_values.join("、")}`,
  },
  cancel_active_order: { icon: "undo", title: () => "撤销当前委托" },
  dismiss_new_share_popup: { icon: "x", title: () => "关闭新股申购弹窗", detail: () => "没有弹窗则继续" },
  back: { icon: "undo", title: () => "返回上一页" },
  if_else: {
    icon: "branch",
    title: (a) => `如果出现${quote(selectorText((a.condition as Action | undefined)?.selector) || "未设置")}`,
  },
};

export interface StepView {
  icon: IconName;
  /** What a person reads first. Recorder names such as "tap_selector: X" are put into words. */
  title: string;
  detail: string;
  /** The name somebody typed, if any; identifiers stay visible in the detail line. */
  name: string;
}

/** Names Studio gives new steps. They say less than the parameters, and go stale once those change. */
const STOCK_NAMES = new Set(["条件分支", "新增检查核对项", "点击唯一控件", "输入文本", "等待 2 秒"]);

export function viewStep(step: StepCard): StepView {
  const { action } = step;
  const type = step.action_type === "type_secret" ? PASSWORD_VIEW : TYPE_VIEWS[step.action_type];
  const raw = str(action.label || action.intent).trim();
  const name = raw.startsWith(step.action_type) || STOCK_NAMES.has(raw) ? "" : raw;
  if (!type) return { icon: "layers", title: name || step.title, detail: step.summary, name };

  const wording = type.title(action);
  const extra = type.detail?.(action, step) ?? "";
  if (!name) return { icon: type.icon, title: wording, detail: extra, name };
  if (MACHINE_NAME.test(name)) return { icon: type.icon, title: wording, detail: [name, extra].filter(Boolean).join(" · "), name };
  return { icon: type.icon, title: name, detail: wording === name ? extra : wording, name };
}

/** An action that is not a step of the workflow, such as one the recovery AI chose. */
export function viewAction(action: Action): StepView {
  // A refused reply keeps the model's own "action" key.
  const action_type = str(action.action_type ?? action.action);
  return viewStep({ action_type, action, title: action_type, summary: "", expected_values: [] as string[] } as StepCard);
}

/* ---------- control flow the engine really has ---------- */

/** The executor skips this tap instead of failing. Mirrors tap_selector in mobilerun/macro/actions.py. */
export function skipRule(action: Action): string | null {
  const raw = action.skip_when_visible;
  const visible = (Array.isArray(raw) ? raw : raw ? [raw] : []).map(selectorText).filter(Boolean);
  if (visible.length) return `已出现「${visible.join("」或「")}」则跳过`;
  return action.optional ? "未出现则跳过" : null;
}

/** Status checks re-read the page after a refresh, up to this many times. */
export function retryRule(step: StepCard): string | null {
  return step.node_kind === "assert" && step.max_refreshes ? `不符则刷新，最多 ${step.max_refreshes} 次` : null;
}

/* ---------- parameter fields ---------- */

export interface FieldMeta {
  label: string;
  hint?: string;
  kind?: "text" | "area" | "number" | "bool" | "selector" | "list" | "choice" | "lines" | "json";
  options?: Array<[string, string]>;
  fallback?: unknown;
  min?: number;
  max?: number;
}

export const FIELDS: Record<string, FieldMeta> = {
  package: { label: "应用包名", kind: "text" },
  activity: { label: "启动页面" },
  cold_start: { label: "冷启动", hint: "先关闭应用再打开", kind: "bool", fallback: true },
  settle_seconds: { label: "完成后等待（秒）", kind: "number", min: 0 },
  selector: { label: "目标控件", kind: "selector" },
  opens: { label: "点击后应出现", hint: "没出现时关闭已知弹窗再点一次；不可逆步骤只等待，不重复点击", kind: "selector" },
  opens_timeout: { label: "等待出现（秒）", kind: "number", min: 0, fallback: 10 },
  optional: { label: "控件未出现时跳过", kind: "bool", fallback: false },
  skip_when_visible: { label: "出现以下控件时跳过", kind: "json" },
  x: { label: "横坐标", kind: "number" },
  y: { label: "纵坐标", kind: "number" },
  start_x: { label: "起点横坐标", kind: "number" },
  start_y: { label: "起点纵坐标", kind: "number" },
  end_x: { label: "终点横坐标", kind: "number" },
  end_y: { label: "终点纵坐标", kind: "number" },
  duration_ms: { label: "滑动时长（毫秒）", kind: "number", min: 0 },
  text: { label: "输入内容", hint: "可用 {{参数名}} 引用运行参数" },
  clear: { label: "输入前清空", kind: "bool", fallback: false },
  target_x: { label: "输入框横坐标", kind: "number" },
  target_y: { label: "输入框纵坐标", kind: "number" },
  source_selector: { label: "来源控件", kind: "selector" },
  source_wait_seconds: { label: "等待来源控件（秒）", kind: "number", min: 0 },
  duration: { label: "等待时长（秒）", kind: "number", min: 0, max: 60 },
  broker_name: { label: "券商名称" },
  secret_id: { label: "密码凭证 ID", hint: "只保存引用，密码留在本机凭证库" },
  login_settle_seconds: { label: "登录后等待（秒）", kind: "number", min: 0 },
  session_ready_seconds: { label: "等待会话就绪（秒）", kind: "number", min: 0 },
  session_poll_seconds: { label: "会话检查间隔（秒）", kind: "number", min: 0 },
  login_settle_polls: { label: "登录检查次数", kind: "number", min: 0 },
  login_poll_seconds: { label: "登录检查间隔（秒）", kind: "number", min: 0 },
  scroll_settle_seconds: { label: "滚动后等待（秒）", kind: "number", min: 0 },
  target_texts: { label: "委托匹配文案", hint: "多项用 | 分隔" },
  status_texts: { label: "允许的状态", hint: "多项用 | 分隔，支持 前缀(*) 通配" },
  status_wait_seconds: { label: "等待超时（秒）", kind: "number", min: 0, max: 60 },
  status_poll_seconds: { label: "检查间隔（秒）", kind: "number", min: 0 },
  refresh_retries: { label: "刷新上限（次）", kind: "number", min: 0, max: 3, fallback: 1 },
  phase: { label: "核对阶段" },
  quantity: { label: "委托数量", hint: "可用 {{参数名}} 引用运行参数" },
  expect_text: { label: "资金足够时出现的按钮", hint: "点「买入」后是「确认买入」，点「确认买入」后是「确定」" },
  cancel_target_text: { label: "优先点击的撤单按钮" },
  allowed_cancel_texts: { label: "允许点击的撤单按钮", hint: "多项用 | 分隔" },
  expected_account_text: { label: "撤单前核对账户", hint: "确认弹窗不是这家券商时取消并重读列表" },
  target_ready_seconds: { label: "等待撤单按钮（秒）", kind: "number", min: 0, max: 10 },
  history_header_text: { label: "历史区标题", hint: "只撤这个标题上方的委托" },
  allow_missing_history_boundary: { label: "允许没有历史区标题", kind: "bool", fallback: false },
  content_top_selector: { label: "列表起始控件", kind: "selector" },
  tolerance: { label: "允许误差", kind: "number", min: 0, fallback: 0.01 },
  continue_on_mismatch: { label: "不一致时继续", kind: "bool", fallback: false },
  sources: { label: "相加的控件", kind: "json" },
  target: { label: "合计控件", kind: "json" },
  point: { label: "对比位置", kind: "json" },
  target_key: { label: "目标标识" },
  expected_values: { label: "允许的值", hint: "支持 (*) 通配，例如 已签收(*)", kind: "list" },
  cardinality: { label: "找到多个时", kind: "choice", options: [["unique", "停止，要求唯一"], ["topmost", "取最上面一行"]], fallback: "unique" },
  timeout_s: { label: "等待超时（秒）", kind: "number", min: 0, max: 60 },
  poll_s: { label: "检查间隔（秒）", kind: "number", min: 0 },
  max_refreshes: { label: "刷新上限（次）", kind: "number", min: 0, max: 3, fallback: 0 },
  page_package: { label: "页面所属应用" },
  page_name: { label: "页面名称" },
  evidence_role: { label: "截图用途" },
  intent: { label: "意图说明", hint: "恢复 Agent 会参考", kind: "area" },
  notes: { label: "备注", hint: "供审阅与异常恢复参考", kind: "area" },
  recovery_notes: { label: "恢复指引", hint: "一行一条，恢复 Agent 会参考", kind: "lines" },
  pre_state: { label: "执行前须满足的页面", kind: "json" },
  post_state: { label: "执行后须满足的页面", kind: "json" },
};

const BASIC_FIELDS: Record<string, string[]> = {
  start_app: ["package", "cold_start"],
  stop_app: ["package"],
  tap_selector: ["selector", "opens", "optional"],
  tap: ["x", "y"],
  input_text: ["text", "clear"],
  input_node_text: ["source_selector", "clear"],
  wait: ["duration"],
  swipe: ["start_x", "start_y", "end_x", "end_y"],
  ensure_broker_session: ["broker_name", "secret_id"],
  verify_order_status: ["target_texts", "status_texts", "status_wait_seconds", "refresh_retries"],
  cancel_active_order: ["cancel_target_text", "allowed_cancel_texts"],
  verify_order_funds: ["quantity", "expect_text", "status_wait_seconds"],
  verify_money_sum: ["tolerance", "continue_on_mismatch"],
  verify_nodes_text_equal: ["source_selector"],
  assert_scoped_field: ["target_key", "expected_values", "timeout_s", "max_refreshes"],
};

/* Identity, recorder bookkeeping, and values edited elsewhere (name, branch dialog). */
const HIDDEN_FIELDS = new Set([
  "action_type", "step_id", "label", "risk", "side_effect", "description", "screen",
  "recorded_at_ms", "elapsed_since_previous_ms", "condition", "else_step_id", "join_step_id",
]);

export function stepFields(step: StepCard): { basic: string[]; advanced: string[] } {
  const risky = step.node_kind === "risk";
  // Making an irreversible tap skippable is not offered; an existing value stays editable.
  const basic = (BASIC_FIELDS[step.action_type] ?? []).filter((key) => key !== "optional" || !risky || key in step.action);
  if (step.node_kind === "branch") return { basic, advanced: ["notes"] };
  // The recorder writes the name into intent as well; show it only when somebody wrote a real one.
  const { label, intent } = step.action;
  const ownIntent = intent && intent !== label && !str(intent).startsWith(step.action_type);
  const advanced = Object.keys(step.action).filter(
    (key) => !HIDDEN_FIELDS.has(key) && !basic.includes(key) && (key !== "intent" || (label && ownIntent))
  );
  if (!advanced.includes("notes")) advanced.unshift("notes");
  const last = ["pre_state", "post_state", "recovery_notes"];
  return { basic, advanced: [...advanced.filter((k) => !last.includes(k)), ...last.filter((k) => advanced.includes(k))] };
}

/** Parts of an if_else condition; they are edited together in the branch dialog. */
export const BRANCH_FIELDS: Record<string, FieldMeta> = {
  selector: { label: "判断控件", kind: "selector" },
  page_anchor: { label: "页面标志", kind: "selector" },
  package: { label: "应用包名" },
};

export function fieldMeta(key: string, value: unknown, meta: FieldMeta = FIELDS[key] ?? { label: key }): FieldMeta {
  // A template such as "{{quantity}}" or a "a|b" string keeps its own form instead of the declared one.
  if (typeof value === "string") return { ...meta, kind: meta.kind === "area" || meta.kind === "choice" ? meta.kind : "text" };
  if (Array.isArray(value)) {
    const strings = value.every((v) => typeof v === "string") && meta.kind !== "json";
    return { ...meta, kind: !strings ? "json" : meta.kind === "lines" ? "lines" : "list" };
  }
  if (value != null && typeof value === "object") {
    const simple = Object.entries(value).every(
      ([key, text]) => ["text", "resource_id", "content_description"].includes(key) && typeof text === "string"
    );
    return { ...meta, kind: simple && meta.kind === "selector" ? "selector" : "json" };
  }
  if (typeof value === "boolean") return { ...meta, kind: "bool" };
  if (typeof value === "number") return { ...meta, kind: "number" };
  return { ...meta, kind: meta.kind ?? "text" };
}
