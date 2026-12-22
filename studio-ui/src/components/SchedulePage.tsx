import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { formatDuration, type Tone } from "../runs";
import type {
  DeviceInfo,
  ScheduleItem,
  SchedulesConfig,
  SchedulesPayload,
  WorkflowListItem,
} from "../types";
import { Dialog, Disclosure, Field, Icon, Menu, Segmented, StatusDot, Switch, useReorder } from "./ui";

interface SchedulePageProps {
  /** The page stays mounted while another one is open, so unsaved changes survive looking elsewhere. */
  hidden: boolean;
  payload: SchedulesPayload | null;
  loading: boolean;
  error: string | null;
  devices: DeviceInfo[];
  workflows: WorkflowListItem[];
  saving: boolean;
  onRefresh: () => void;
  onSave: (config: SchedulesConfig) => Promise<boolean>;
  onResume: (scheduleId: string) => Promise<void>;
  onOpenRun: (workflowId: string, runId: string) => void;
  onDirtyChange: (dirty: boolean) => void;
}

const CALENDAR_OPTIONS: Array<{ value: ScheduleItem["calendar"]; label: string; hint: string }> = [
  { value: "cn_trading_day", label: "A 股交易日", hint: "自动跳过周末与法定休市" },
  { value: "weekday", label: "工作日", hint: "周一至周五" },
  { value: "daily", label: "每天", hint: "" },
  { value: "sunday", label: "每周日", hint: "" },
];

const DIVERGENCE_OPTIONS: Array<{ value: "recover" | "stop"; label: string; title: string }> = [
  { value: "recover", label: "尝试恢复", title: "recover：页面偏离预期时由恢复 Agent 尝试回到正轨" },
  { value: "stop", label: "立即停止", title: "stop：页面偏离预期时立刻停止，优先速度与安全" },
];

type StageKey = keyof NonNullable<ScheduleItem["stages"]>;

const STAGES: Array<{ key: StageKey; title: string; short: string; times: Array<{ field: string; label: string; hint?: string }> }> = [
  {
    key: "login",
    title: "预登录",
    short: "登录",
    times: [{ field: "time", label: "开始" }, { field: "cutoff", label: "截止", hint: "不晚于下单开始" }],
  },
  {
    key: "place",
    title: "盘前预埋下单",
    short: "下单",
    times: [{ field: "time", label: "开始" }, { field: "cutoff", label: "截止", hint: "到点未完成即放弃" }],
  },
  {
    key: "cancel",
    title: "极速撤单",
    short: "撤单",
    times: [
      { field: "prewarm_time", label: "预热", hint: "提前进入撤单页" },
      { field: "time", label: "开始" },
      { field: "cutoff", label: "截止" },
    ],
  },
  {
    key: "verify",
    title: "撤单终态与资金核对",
    short: "核验",
    times: [{ field: "time", label: "最晚开始" }],
  },
];

const NOTIFIER_KEY = "__notifier__";
const START_CMD = "nohup uv run mobilerun workflow scheduler > logs/scheduler.log 2>&1 &";

function createBlankMorningSchedule(
  defaultDevice: string,
  brokerIds: string[],
  existingIds: Set<string>
): ScheduleItem {
  let id = "morning-broker-inspection";
  let idx = 2;
  while (existingIds.has(id)) {
    id = `morning-broker-inspection-${idx++}`;
  }
  return {
    id,
    name: "早盘券商三阶段定时巡检",
    enabled: true,
    kind: "staged_broker_inspection",
    device: defaultDevice,
    calendar: "cn_trading_day",
    exclude_dates: [],
    include_dates: [],
    preflight: { doctor: true, auto_recover_portal: true, wake_screen: true },
    safety: { only_active_version: true, pause_on_unknown_outcome: true },
    brokers: brokerIds,
    stages: {
      place: {
        time: "08:40:00",
        cutoff: "09:13:30",
        workflow_id: "broker-morning-place",
        on_divergence: "recover",
        per_broker_timeout_s: 150,
      },
      cancel: {
        prewarm_time: "09:14:20",
        time: "09:15:05",
        cutoff: "09:19:45",
        workflow_id: "broker-morning-cancel",
        on_divergence: "stop",
        per_broker_timeout_s: 40,
        defer_unready_once: true,
      },
      verify: {
        time: "09:20:30",
        run_after_cancel: true,
        workflow_id: "broker-morning-verify",
        on_divergence: "recover",
        per_broker_timeout_s: 120,
      },
    },
  };
}

function createBlankWorkflowSchedule(
  defaultDevice: string,
  firstWorkflowId: string,
  existingIds: Set<string>
): ScheduleItem {
  let id = "sunday-workflow-check";
  let idx = 2;
  while (existingIds.has(id)) {
    id = `scheduled-workflow-${idx++}`;
  }
  return {
    id,
    name: "定时工作流巡检",
    enabled: true,
    kind: "workflow",
    device: defaultDevice,
    calendar: "sunday",
    exclude_dates: [],
    include_dates: [],
    preflight: { doctor: true, auto_recover_portal: true, wake_screen: true },
    safety: { only_active_version: true, pause_on_unknown_outcome: true },
    time: "10:00:00",
    jobs: firstWorkflowId
      ? [{ workflow_id: firstWorkflowId, on_divergence: "stop", params: {}, timeout_s: 300 }]
      : [],
  };
}

function stageBadge(status?: string | null): { tone: string; text: string } {
  if (!status) return { tone: "muted", text: "未运行" };
  if (status === "MACRO_SUCCESS" || status === "RECOVERED_AND_RESUMED" || status === "SUCCESS") {
    return { tone: "ok", text: "通过" };
  }
  if (status === "SKIPPED_NOT_PLACED") return { tone: "muted", text: "未下单跳过" };
  if (status === "DEFERRED_ONCE") return { tone: "warn", text: "已延后重试" };
  if (status === "WINDOW_MISSED") return { tone: "danger", text: "错过窗口" };
  if (status === "UNKNOWN_OUTCOME") return { tone: "danger", text: "未知需核账" };
  return { tone: "danger", text: status };
}

const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d:[0-5]\d$/;

function normTime(raw: string): string {
  const v = raw.trim().replace(/[：.]/g, ":");
  if (/^\d{1,2}:\d{2}$/.test(v)) return `${v.padStart(5, "0")}:00`;
  if (/^\d:\d{2}:\d{2}$/.test(v)) return `0${v}`;
  if (/^\d{6}$/.test(v)) return `${v.slice(0, 2)}:${v.slice(2, 4)}:${v.slice(4)}`;
  return v;
}

/* ---------- Small building blocks ---------- */

/* 24-hour HH:MM:SS text field. Native <input type=time> follows the OS locale and shows AM/PM. */
function TimeInput({
  id,
  value,
  onChange,
  ariaLabel,
}: {
  id?: string;
  value: string;
  onChange: (v: string) => void;
  ariaLabel: string;
}) {
  const [text, setText] = useState(value);
  const focused = useRef(false);
  useEffect(() => {
    if (!focused.current) setText(value);
  }, [value]);
  const invalid = !TIME_RE.test(normTime(text));
  return (
    <input
      id={id}
      type="text"
      inputMode="numeric"
      className={`inp time-inp${invalid ? " invalid" : ""}`}
      aria-label={ariaLabel}
      aria-invalid={invalid}
      title={invalid ? "格式：HH:MM:SS（24 小时制）" : undefined}
      placeholder="HH:MM:SS"
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        const n = normTime(e.target.value);
        if (TIME_RE.test(n)) onChange(n);
      }}
      onFocus={() => (focused.current = true)}
      onBlur={() => {
        focused.current = false;
        const n = normTime(text);
        if (TIME_RE.test(n)) setText(n);
      }}
    />
  );
}

function SecondsInput({ value, onChange, id }: { value: number; onChange: (v: number) => void; id?: string }) {
  const [text, setText] = useState(String(value));
  useEffect(() => setText((prev) => (Number(prev) === value ? prev : String(value))), [value]);
  return (
    <input
      id={id}
      type="number"
      className="inp"
      min={1}
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        if (Number(e.target.value) >= 1) onChange(Number(e.target.value));
      }}
      onBlur={() => setText(String(value))}
    />
  );
}

function WorkflowSelect({
  value,
  workflows,
  onChange,
  id,
}: {
  value: string;
  workflows: WorkflowListItem[];
  onChange: (v: string) => void;
  id?: string;
}) {
  const known = workflows.some((w) => w.id === value);
  return (
    <select id={id} className="inp" value={value} onChange={(e) => onChange(e.target.value)}>
      {!known && <option value={value}>{value ? `${value}（未找到）` : "选择工作流"}</option>}
      {workflows.map((w) => (
        <option key={w.id} value={w.id}>
          {w.name} · {w.id}
          {w.active_version == null ? "（无线上版本）" : ""}
        </option>
      ))}
    </select>
  );
}

function DateList({
  label,
  values,
  onChange,
}: {
  label: string;
  values: string[];
  onChange: (next: string[]) => void;
}) {
  const [pending, setPending] = useState("");
  const add = () => {
    if (!pending || values.includes(pending)) return;
    onChange([...values, pending].sort());
    setPending("");
  };
  return (
    <div className="datelist">
      {values.length > 0 && (
      <div className="datelist-chips">
        {values.map((d) => (
          <span key={d} className="tag">
            {d}
            <button type="button" aria-label={`移除 ${d}`} onClick={() => onChange(values.filter((v) => v !== d))}>
              <Icon name="x" size={12} />
            </button>
          </span>
        ))}
      </div>
      )}
      <div className="datelist-add">
        <input
          type="date"
          className="inp"
          aria-label={label}
          value={pending}
          onChange={(e) => setPending(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && add()}
        />
        <button type="button" className="btn btn-ghost sm" disabled={!pending} onClick={add}>
          添加
        </button>
      </div>
    </div>
  );
}

function Section({
  title,
  aside,
  children,
}: {
  title: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="sec">
      <header className="sec-head">
        <h3>{title}</h3>
        {aside && <div className="sec-aside">{aside}</div>}
      </header>
      {children}
    </section>
  );
}

const toSeconds = (time: string | undefined) =>
  time && TIME_RE.test(time) ? time.split(":").reduce((sum, part) => sum * 60 + Number(part), 0) : null;
const clock = (s: number) => `${String(Math.floor(s / 3600)).padStart(2, "0")}:${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}`;

type Stages = NonNullable<ScheduleItem["stages"]>;

/** The stages of one run day drawn to scale, so a window that is too tight or overlaps shows at a glance. */
function DayTrack({ stages, onPick }: { stages: Stages; onPick: (key: StageKey) => void }) {
  const rows = STAGES.flatMap(({ key, title }) => {
    const stage = stages[key];
    const start = toSeconds(stage?.time);
    if (!stage || start == null) return [];
    return [{ key, title, start, end: "cutoff" in stage ? toSeconds(stage.cutoff) : null, early: key === "cancel" ? toSeconds(stages.cancel.prewarm_time) : null }];
  });
  if (!rows.length) return null;
  const lo = Math.min(...rows.map((r) => r.early ?? r.start));
  const hi = Math.max(...rows.map((r) => r.end ?? r.start));
  const pad = Math.max(60, (hi - lo) * 0.04);
  const [from, to] = [lo - pad, hi + pad * 2];
  const tick = [60, 300, 600, 900, 1800, 3600, 7200].find((s) => (to - from) / s <= 8) ?? 14400;
  const ticks = Array.from({ length: 10 }, (_, i) => (Math.ceil(from / tick) + i) * tick).filter((t) => t <= to);
  const at = (s: number) => `${((s - from) / (to - from)) * 100}%`;

  return (
    <div className="day" aria-label="一个运行日的时间安排" role="group">
      <div className="day-axis" aria-hidden="true">
        {ticks.map((t) => (
          <span key={t} style={{ left: at(t) }}>{clock(t)}</span>
        ))}
      </div>
      {rows.map(({ key, title, start, end, early }) => {
        const stop = end != null && end > start ? end : null;
        return (
          <button key={key} type="button" className={`day-row stage-${key}`} onClick={() => onPick(key)}>
            <span className="day-name">{title}</span>
            <span className="day-lane">
              {ticks.map((t) => <i key={t} style={{ left: at(t) }} />)}
              {early != null && early < start && <span className="day-early" style={{ left: at(early), right: `calc(100% - ${at(start)})` }} />}
              <span
                className={`day-bar${stop == null ? " is-open" : ""}`}
                style={{ left: at(start), right: stop == null ? 0 : `calc(100% - ${at(stop)})` } as CSSProperties}
              />
            </span>
            <span className="day-time">
              {stages[key]!.time.slice(0, 8)}
              {stop != null && ` 至 ${(stages[key] as { cutoff: string }).cutoff}`}
              {stop == null && end == null && " 前开始"}
              {stop == null && end != null && <strong className="danger-text">截止早于开始</strong>}
            </span>
          </button>
        );
      })}
    </div>
  );
}

/* ---------- Main ---------- */

export function SchedulePage({
  hidden,
  payload,
  loading,
  error,
  devices,
  workflows,
  saving,
  onRefresh,
  onSave,
  onResume,
  onOpenRun,
  onDirtyChange,
}: SchedulePageProps) {
  const [draft, setDraft] = useState<SchedulesConfig | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [copiedCmd, setCopiedCmd] = useState(false);
  const [addMenu, setAddMenu] = useState(false);
  const [confirm, setConfirm] = useState<null | "delete" | "resume">(null);

  // Follow the saved config, but never over edits that are still open here.
  useEffect(() => {
    if (!payload || dirty) return;
    setDraft(structuredClone(payload.config));
    setSelectedId((prev) =>
      prev === NOTIFIER_KEY || (prev && payload.config.schedules.some((s) => s.id === prev))
        ? prev
        : payload.config.schedules[0]?.id ?? null
    );
  }, [payload, dirty]);

  useEffect(() => onDirtyChange(dirty), [dirty, onDirtyChange]);

  const save = async () => {
    if (draft && dirty && !saving && (await onSave(draft))) setDirty(false);
  };

  useEffect(() => {
    if (hidden) return;
    const onKey = (e: KeyboardEvent) => {
      if (confirm || !(e.metaKey || e.ctrlKey) || e.key.toLowerCase() !== "s") return;
      e.preventDefault();
      void save();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const selected = draft?.schedules.find((s) => s.id === selectedId) ?? null;

  const updateDraft = (updater: (next: SchedulesConfig) => void) => {
    setDraft((prev) => {
      if (!prev) return prev;
      const cloned = structuredClone(prev);
      updater(cloned);
      return cloned;
    });
    setDirty(true);
  };

  const updateSelected = (updater: (item: ScheduleItem) => void) => {
    if (!selectedId) return;
    updateDraft((cfg) => {
      const target = cfg.schedules.find((s) => s.id === selectedId);
      if (target) updater(target);
    });
  };

  const queue = useReorder(
    (from, to) =>
      updateSelected((item) => {
        const next = [...(item.brokers ?? [])];
        next.splice(to, 0, ...next.splice(from, 1));
        item.brokers = next;
      }),
    () => [0, (selected?.brokers?.length ?? 1) - 1]
  );

  if (!payload || !draft) {
    return (
      <div className="page" hidden={hidden}>
        <div className="empty-state">
          {loading || !error ? (
            <p>正在读取定时计划…</p>
          ) : (
            <>
              <p className="empty-title">无法读取定时计划</p>
              <p>{error}</p>
              <button type="button" className="btn btn-primary" onClick={onRefresh}>重试</button>
            </>
          )}
        </div>
      </div>
    );
  }

  const { daemon } = payload;
  const selectedState = selected ? payload.states[selected.id] : undefined;
  const selectedBatch = selected ? payload.latest_batches[selected.id] : null;
  const brokerName = (id: string) => payload.broker_profiles.find((p) => p.id === id)?.broker_name || id;

  const addSchedule = (kind: ScheduleItem["kind"]) => {
    setAddMenu(false);
    const existing = new Set(draft.schedules.map((s) => s.id));
    const device = devices[0]?.serial || "";
    const item =
      kind === "staged_broker_inspection"
        ? createBlankMorningSchedule(device, payload.broker_profiles.map((b) => b.id), existing)
        : createBlankWorkflowSchedule(device, workflows[0]?.id || "", existing);
    updateDraft((cfg) => void cfg.schedules.push(item));
    setSelectedId(item.id);
  };

  const removeSelected = () => {
    if (!selected) return;
    const remaining = draft.schedules.filter((s) => s.id !== selected.id);
    updateDraft((cfg) => void (cfg.schedules = cfg.schedules.filter((s) => s.id !== selected.id)));
    setSelectedId(remaining[0]?.id ?? null);
  };

  const toggleBroker = (id: string) =>
    updateSelected((item) => {
      const cur = item.brokers ?? [];
      item.brokers = cur.includes(id) ? cur.filter((b) => b !== id) : [...cur, id];
    });

  const copyStartCmd = async () => {
    try {
      await navigator.clipboard.writeText(START_CMD);
      setCopiedCmd(true);
      window.setTimeout(() => setCopiedCmd(false), 1800);
    } catch {
      // ignore clipboard restriction
    }
  };

  const discard = () => {
    setDraft(structuredClone(payload.config));
    setDirty(false);
    if (selectedId !== NOTIFIER_KEY && !payload.config.schedules.some((s) => s.id === selectedId)) {
      setSelectedId(payload.config.schedules[0]?.id ?? null);
    }
  };

  /* ---------- Render pieces ---------- */

  const renderStage = (stages: Stages, def: (typeof STAGES)[number], brokers: number) => {
    const { key, title, times } = def;
    const stage = stages[key]!;
    const set = (patch: Record<string, unknown>) => updateSelected((i) => void Object.assign(i.stages![key]!, patch));
    const id = (name: string) => `stage-${key}-${name}`;
    const start = toSeconds(stage.time);
    const cutoff = "cutoff" in stage ? toSeconds(stage.cutoff) : null;
    const longest = brokers * stage.per_broker_timeout_s;
    const window_ = start != null && cutoff != null ? cutoff - start : null;
    const tight = window_ != null && longest > window_;
    return (
      <li key={key} id={`stage-${key}`} className={`stage-card stage-${key}`}>
        <div className="stage-card-head">
          <h4>{title}</h4>
          {key === "login" && (
            <button
              type="button"
              className="icon-btn"
              title="移除预登录阶段"
              aria-label="移除预登录阶段"
              onClick={() => updateSelected((i) => void delete i.stages!.login)}
            >
              <Icon name="x" size={14} />
            </button>
          )}
        </div>
        <div className="stage-times">
          {times.map(({ field, label, hint }) => (
            <Field key={field} label={label} hint={hint} htmlFor={id(field)}>
              <TimeInput
                id={id(field)}
                ariaLabel={`${title} ${label}时间`}
                value={String((stage as unknown as Record<string, unknown>)[field] ?? "")}
                onChange={(v) => set({ [field]: v })}
              />
            </Field>
          ))}
        </div>
        <p className={`stage-budget${tight ? " is-tight" : ""}`}>
          {tight && <Icon name="alert" size={13} />}
          每家都跑满超时需 {formatDuration(longest)}
          {window_ != null && window_ > 0 && `，时间窗 ${formatDuration(window_)}`}
          {tight && "，排在后面的券商可能赶不上"}
        </p>
        {key === "verify" && (
          <Switch
            checked={stages.verify.run_after_cancel}
            onChange={(v) => set({ run_after_cancel: v })}
            label="撤单全部完成后立即开始，不等到最晚时间"
          />
        )}
        <Disclosure label="高级设置">
          <Field label="工作流" htmlFor={id("workflow")}>
            <WorkflowSelect id={id("workflow")} value={stage.workflow_id} workflows={workflows} onChange={(v) => set({ workflow_id: v })} />
          </Field>
          <div className="grid g2">
            <Field label="页面偏离时">
              <Segmented
                ariaLabel={`${title}：页面偏离时`}
                value={stage.on_divergence}
                options={DIVERGENCE_OPTIONS}
                onChange={(v) => set({ on_divergence: v })}
              />
            </Field>
            <Field label="单家超时（秒）" htmlFor={id("timeout")}>
              <SecondsInput id={id("timeout")} value={stage.per_broker_timeout_s} onChange={(v) => set({ per_broker_timeout_s: v })} />
            </Field>
          </div>
          {key === "cancel" && (
            <Switch
              checked={stages.cancel.defer_unready_once}
              onChange={(v) => set({ defer_unready_once: v })}
              label="撤单按钮未出现时，移到队尾再试一次"
            />
          )}
        </Disclosure>
      </li>
    );
  };

  const renderStages = (stages: Stages, brokers: number) => (
    <Section
      title="执行阶段"
      aside={
        !stages.login && (
          <button
            type="button"
            className="btn btn-ghost sm"
            onClick={() =>
              updateSelected((i) => {
                i.stages = {
                  login: {
                    time: "08:30:00",
                    cutoff: i.stages!.place.time,
                    workflow_id: "broker-morning-login",
                    on_divergence: "stop",
                    per_broker_timeout_s: 60,
                  },
                  ...i.stages!,
                };
              })
            }
          >
            <Icon name="plus" size={14} /> 预登录
          </button>
        )
      }
    >
      <ol className="stage-cards">{STAGES.filter(({ key }) => stages[key]).map((def) => renderStage(stages, def, brokers))}</ol>
    </Section>
  );

  const renderQueue = (chosen: string[]) => {
    const available = payload.broker_profiles.filter((bp) => !chosen.includes(bp.id));
    return (
      <Section title="券商队列" aside={<span className="muted-text">从上到下依次执行，共 {chosen.length} 家</span>}>
        {chosen.length === 0 ? (
          <p className="muted-text">还没有选择券商，从下方添加。</p>
        ) : (
          <ol className={`queue${queue.dragging != null ? " is-sorting" : ""}`} data-reorder>
            {chosen.map((id, i) => (
              <li key={id} data-index={i} className={`queue-row${queue.dragging === i ? " is-dragging" : ""}`} style={queue.shift(i)}>
                <button type="button" className="grip" title="拖动调整顺序" aria-label={`移动 ${brokerName(id)}，按上下键调整`} {...queue.handle(i)}>
                  <Icon name="grip" size={16} />
                </button>
                <span className="queue-idx">{i + 1}</span>
                <span className="queue-name" title={id}>{brokerName(id)}</span>
                <button type="button" className="icon-btn" title="移出队列" aria-label={`移出 ${brokerName(id)}`} onClick={() => toggleBroker(id)}>
                  <Icon name="x" size={14} />
                </button>
              </li>
            ))}
          </ol>
        )}
        {available.length > 0 && (
          <div className="queue-available">
            {available.map((bp) => (
              <button key={bp.id} type="button" className="chip-add" onClick={() => toggleBroker(bp.id)}>
                <Icon name="plus" size={12} />
                {bp.broker_name}
              </button>
            ))}
          </div>
        )}
      </Section>
    );
  };

  const renderWhen = (item: ScheduleItem) => {
    const known = devices.some((d) => d.serial === item.device);
    return (
      <Section title="运行日与设备">
        <Field label="运行日" htmlFor="sched-calendar" hint={CALENDAR_OPTIONS.find((c) => c.value === item.calendar)?.hint}>
          <select
            id="sched-calendar"
            className="inp"
            value={item.calendar}
            onChange={(e) => updateSelected((i) => void (i.calendar = e.target.value as ScheduleItem["calendar"]))}
          >
            {CALENDAR_OPTIONS.map((c) => (
              <option key={c.value} value={c.value}>{c.label}</option>
            ))}
          </select>
        </Field>
        <Field
          label="执行设备"
          htmlFor="sched-device"
          hint={!devices.length ? "没有检测到在线设备，可以手动输入 serial" : !known && item.device ? "这台设备当前不在线" : undefined}
        >
          <input
            id="sched-device"
            className="inp"
            list="sched-device-list"
            value={item.device}
            placeholder="ADB serial"
            onChange={(e) => updateSelected((i) => void (i.device = e.target.value))}
          />
          <datalist id="sched-device-list">
            {devices.map((d) => (
              <option key={d.serial} value={d.serial} />
            ))}
          </datalist>
        </Field>
        <Disclosure label="跳过或补跑的日期" open={item.exclude_dates.length + item.include_dates.length > 0}>
          <Field label="额外跳过">
            <DateList label="额外跳过的日期" values={item.exclude_dates} onChange={(v) => updateSelected((i) => void (i.exclude_dates = v))} />
          </Field>
          <Field label="额外补跑">
            <DateList label="额外补跑的日期" values={item.include_dates} onChange={(v) => updateSelected((i) => void (i.include_dates = v))} />
          </Field>
        </Disclosure>
      </Section>
    );
  };

  const renderJobs = (item: ScheduleItem) => (
    <Section
      title="工作流任务"
      aside={
        <button
          type="button"
          className="btn btn-ghost sm"
          onClick={() =>
            updateSelected((i) => {
              i.jobs = [...(i.jobs ?? []), { workflow_id: workflows[0]?.id || "", on_divergence: "stop", params: {}, timeout_s: 300 }];
            })
          }
        >
          <Icon name="plus" size={14} /> 添加工作流
        </button>
      }
    >
      <div className="stage-times">
        <Field label="触发时间" htmlFor="job-time">
          <TimeInput id="job-time" ariaLabel="触发时间" value={item.time || "10:00:00"} onChange={(v) => updateSelected((i) => void (i.time = v))} />
        </Field>
      </div>
      {(item.jobs ?? []).length === 0 ? (
        <p className="muted-text">还没有任务。点「添加工作流」选择要定时运行的流程。</p>
      ) : (
        <ol className="queue">
          {(item.jobs ?? []).map((job, idx) => (
            <li key={idx} className="queue-row job">
              <span className="queue-idx">{idx + 1}</span>
              <WorkflowSelect
                value={job.workflow_id}
                workflows={workflows}
                onChange={(v) => updateSelected((i) => void (i.jobs![idx].workflow_id = v))}
              />
              <Segmented
                ariaLabel="页面偏离时"
                value={job.on_divergence}
                options={DIVERGENCE_OPTIONS}
                onChange={(v) => updateSelected((i) => void (i.jobs![idx].on_divergence = v))}
              />
              <button
                type="button"
                className="icon-btn"
                title="移除任务"
                aria-label="移除任务"
                onClick={() => updateSelected((i) => void (i.jobs = i.jobs!.filter((_, j) => j !== idx)))}
              >
                <Icon name="trash" size={14} />
              </button>
            </li>
          ))}
        </ol>
      )}
    </Section>
  );

  const renderBatch = (item: ScheduleItem) => {
    if (!selectedBatch) return null;
    const rows = Object.values(selectedBatch.brokers);
    const columns = STAGES.filter(({ key }) => key !== "login" || rows.some((row) => row.login));
    return (
      <Section
        title={`最近一次批次 · ${selectedBatch.date}`}
        aside={selectedBatch.report?.png && <span className="muted-text" title={selectedBatch.report.png}>汇总图已生成</span>}
      >
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>券商</th>
                {columns.map(({ key, short }) => <th key={key}>{short}</th>)}
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.broker_id}>
                  <td>{row.broker_name}</td>
                  {columns.map(({ key }) => {
                    const cell = row[key];
                    const badge = stageBadge(cell?.status);
                    const workflowId = item.stages?.[key]?.workflow_id;
                    return (
                      <td key={key}>
                        {cell?.run_id && workflowId ? (
                          <button type="button" className={`badge ${badge.tone} as-link`} title="查看这次运行" onClick={() => onOpenRun(workflowId, cell.run_id!)}>
                            {badge.text}
                            <Icon name="chevronRight" size={11} />
                          </button>
                        ) : (
                          <span className={`badge ${badge.tone}`}>{badge.text}</span>
                        )}
                        {cell?.failure_reason && <p className="cell-note">{cell.failure_reason}</p>}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Section>
    );
  };

  const renderSchedule = (item: ScheduleItem) => {
    const stages = item.kind === "staged_broker_inspection" ? item.stages : undefined;
    return (
      <>
        <div className="sched-title-row">
          <div>
            <input
              className="sched-title-input"
              aria-label="计划名称"
              value={item.name}
              onChange={(e) => updateSelected((i) => void (i.name = e.target.value))}
            />
            <p className="sched-meta">
              {[
                stages ? "券商巡检" : "通用工作流",
                CALENDAR_OPTIONS.find((c) => c.value === item.calendar)?.label,
                selectedState?.next_day && item.enabled && `下次运行 ${selectedState.next_day}`,
                item.id,
              ]
                .filter(Boolean)
                .join(" · ")}
            </p>
          </div>
          <Switch checked={item.enabled} onChange={(v) => updateSelected((i) => void (i.enabled = v))} label={item.enabled ? "已启用" : "已停用"} />
          <button type="button" className="icon-btn" title="删除计划" aria-label="删除计划" onClick={() => setConfirm("delete")}>
            <Icon name="trash" />
          </button>
        </div>

        {selectedState?.paused_for_review && (
          <div className="callout danger" role="alert">
            <Icon name="alert" />
            <div className="callout-main">
              <strong>已熔断暂停</strong>
              <p>{selectedState.pause_reason || "存在未确认的副作用，已阻止后续自动运行。"}</p>
            </div>
            <button type="button" className="btn btn-danger sm" onClick={() => setConfirm("resume")}>
              核账完成，解除暂停
            </button>
          </div>
        )}

        {stages && (
          <DayTrack stages={stages} onPick={(key) => document.getElementById(`stage-${key}`)?.scrollIntoView({ block: "center" })} />
        )}
        <div className="sched-cols">
          <div>{stages ? renderStages(stages, item.brokers?.length ?? 0) : renderJobs(item)}</div>
          <div>
            {stages && renderQueue(item.brokers ?? [])}
            {renderWhen(item)}
          </div>
        </div>
        {renderBatch(item)}
      </>
    );
  };

  const renderNotifier = () => (
    <div className="sched-narrow">
      <div className="sched-title-row">
        <div>
          <h2 className="sched-title-static">通知推送</h2>
          <p className="sched-meta">所有计划共用。每次批次结束后推送汇总图，出现未知结果时推送告警。</p>
        </div>
        <Switch
          checked={draft.notifier.enabled}
          onChange={(v) => updateDraft((cfg) => void (cfg.notifier.enabled = v))}
          label={draft.notifier.enabled ? "已开启" : "已关闭"}
        />
      </div>
      <Field label="推送脚本路径" htmlFor="push-path" hint="本地私有脚本，例如 push_pic.py">
        <input
          id="push-path"
          className="inp"
          value={draft.notifier.module_path}
          placeholder="/path/to/push_pic.py"
          onChange={(e) => updateDraft((cfg) => void (cfg.notifier.module_path = e.target.value))}
        />
      </Field>
      <Field label="汇总群 ID" htmlFor="push-summary" hint="多个用逗号分隔">
        <input
          id="push-summary"
          className="inp"
          value={draft.notifier.summary_groups.join(", ")}
          placeholder="group_id_1, group_id_2"
          onChange={(e) => updateDraft((cfg) => void (cfg.notifier.summary_groups = splitCsv(e.target.value)))}
        />
      </Field>
      <Field label="告警群 ID" htmlFor="push-alert" hint="留空则发往汇总群">
        <input
          id="push-alert"
          className="inp"
          value={draft.notifier.alert_groups.join(", ")}
          onChange={(e) => updateDraft((cfg) => void (cfg.notifier.alert_groups = splitCsv(e.target.value)))}
        />
      </Field>
    </div>
  );

  const planTone = (item: ScheduleItem): Tone => (payload.states[item.id]?.paused_for_review ? "danger" : item.enabled ? "ok" : "idle");

  return (
    <div className="page" hidden={hidden}>
      <header className="page-tabs">
        <div className="tabs" role="group" aria-label="计划">
          {draft.schedules.map((item) => (
            <button key={item.id} type="button" aria-pressed={item.id === selectedId} onClick={() => setSelectedId(item.id)}>
              <StatusDot tone={planTone(item)} /> {item.name}
            </button>
          ))}
          <button type="button" aria-pressed={selectedId === NOTIFIER_KEY} onClick={() => setSelectedId(NOTIFIER_KEY)}>
            <Icon name="bell" size={14} /> 通知推送
          </button>
        </div>
        <div className="menu-anchor">
          <button type="button" className="btn btn-ghost sm" aria-haspopup="menu" aria-expanded={addMenu} onClick={() => setAddMenu(true)}>
            <Icon name="plus" size={14} /> 新建计划
          </button>
          {addMenu && (
            <Menu className="menu-right" label="新建计划" onClose={() => setAddMenu(false)}>
              <button type="button" role="menuitem" className="menu-item tall" onClick={() => addSchedule("staged_broker_inspection")}>
                <Icon name="layers" size={16} />
                <span>券商巡检<small>按时间窗依次下单、撤单、核验</small></span>
              </button>
              <button type="button" role="menuitem" className="menu-item tall" onClick={() => addSchedule("workflow")}>
                <Icon name="clock" size={16} />
                <span>通用工作流<small>在固定时间依次运行</small></span>
              </button>
            </Menu>
          )}
        </div>
      </header>

      <div className="page-scroll" data-scroll>
        <div className="page-inner">
          {!daemon.running && (
            <div className="callout warn">
              <Icon name="alert" />
              <div className="callout-main">
                <strong>调度进程未运行，计划不会自动执行</strong>
                <p>在服务器上运行 <code>{START_CMD}</code></p>
              </div>
              <button type="button" className="btn btn-ghost sm" onClick={copyStartCmd}>{copiedCmd ? "已复制" : "复制命令"}</button>
            </div>
          )}
          {selectedId === NOTIFIER_KEY ? (
            renderNotifier()
          ) : selected ? (
            renderSchedule(selected)
          ) : (
            <div className="empty-state">
              <p className="empty-title">还没有计划</p>
              <p>新建一个计划，让工作流在固定时间自动运行。</p>
            </div>
          )}
        </div>
      </div>

      {dirty && (
        <footer className="savebar">
          <span>有未保存的更改，保存到 {payload.config_path}</span>
          <button type="button" className="btn btn-plain" disabled={saving} onClick={discard}>放弃更改</button>
          <button type="button" className="btn btn-primary" disabled={saving} title="⌘S / Ctrl+S" onClick={() => void save()}>
            {saving ? "保存中…" : "保存"}
          </button>
        </footer>
      )}

      {confirm === "delete" && selected && (
        <Dialog
          title={`删除「${selected.name}」？`}
          description="删除会在点击「保存」后生效。"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setConfirm(null)}>取消</button>
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => {
                  setConfirm(null);
                  removeSelected();
                }}
              >
                删除
              </button>
            </>
          }
        />
      )}
      {confirm === "resume" && selected && (
        <Dialog
          title="解除熔断暂停？"
          description="请确认已人工核对账户（持仓、委托、资金）并处理了未知结果。解除后计划将在下个运行日自动执行。"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setConfirm(null)}>取消</button>
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => {
                  setConfirm(null);
                  void onResume(selected.id);
                }}
              >
                已核账，解除暂停
              </button>
            </>
          }
        />
      )}
    </div>
  );
}

function splitCsv(raw: string): string[] {
  return raw
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}
