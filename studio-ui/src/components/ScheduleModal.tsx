import React, { useEffect, useRef, useState } from "react";
import type {
  DeviceInfo,
  ScheduleItem,
  SchedulesConfig,
  SchedulesPayload,
  WorkflowListItem,
} from "../types";
import { Dialog, Disclosure, Field, Icon, Menu, Modal, Segmented, StatusDot, Switch } from "./ui";

interface ScheduleModalProps {
  payload: SchedulesPayload | null;
  loading: boolean;
  error: string | null;
  devices: DeviceInfo[];
  workflows: WorkflowListItem[];
  saving: boolean;
  onClose: () => void;
  onRefresh: () => void;
  onSave: (config: SchedulesConfig) => Promise<boolean>;
  onResume: (scheduleId: string) => Promise<void>;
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
  aside?: React.ReactNode;
  children: React.ReactNode;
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

/* ---------- Main ---------- */

export const ScheduleModal: React.FC<ScheduleModalProps> = ({
  payload,
  loading,
  error,
  devices,
  workflows,
  saving,
  onClose,
  onRefresh,
  onSave,
  onResume,
}) => {
  const [draft, setDraft] = useState<SchedulesConfig | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [copiedCmd, setCopiedCmd] = useState(false);
  const [addMenu, setAddMenu] = useState(false);
  const [confirm, setConfirm] = useState<null | { kind: "close" } | { kind: "delete" } | { kind: "resume" }>(
    null
  );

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

  const requestClose = () => {
    if (dirty) setConfirm({ kind: "close" });
    else onClose();
  };

  const save = async () => {
    if (draft && dirty && !saving && (await onSave(draft))) setDirty(false);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (confirm || !(e.metaKey || e.ctrlKey) || e.key.toLowerCase() !== "s") return;
      e.preventDefault();
      void save();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  if (!payload || !draft) {
    return (
      <Dialog
        title="定时巡检"
        onClose={onClose}
        footer={
          <>
            <button type="button" className="btn btn-ghost" onClick={onClose}>
              关闭
            </button>
            <button type="button" className="btn btn-primary" disabled={loading} onClick={onRefresh}>
              {loading ? "加载中…" : "重试"}
            </button>
          </>
        }
      >
        {loading ? (
          <p className="muted-text">正在加载定时巡检配置与调度进程状态…</p>
        ) : (
          <div className="callout danger" role="alert">
            <Icon name="alert" />
            <div className="callout-main">
              <strong>无法加载定时巡检配置</strong>
              <p>{error || "请确认 Studio 后端已重启为最新版本，然后点击「重试」。"}</p>
            </div>
          </div>
        )}
      </Dialog>
    );
  }

  const selected = draft.schedules.find((s) => s.id === selectedId) ?? null;
  const selectedState = selected ? payload.states[selected.id] : undefined;
  const selectedBatch = selected ? payload.latest_batches[selected.id] : null;
  const daemon = payload.daemon;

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

  const addSchedule = (kind: "staged_broker_inspection" | "workflow") => {
    setAddMenu(false);
    const existing = new Set(draft.schedules.map((s) => s.id));
    const defaultDev = devices[0]?.serial || "";
    const item =
      kind === "staged_broker_inspection"
        ? createBlankMorningSchedule(defaultDev, payload.broker_profiles.map((b) => b.id), existing)
        : createBlankWorkflowSchedule(defaultDev, workflows[0]?.id || "", existing);
    updateDraft((cfg) => {
      cfg.schedules.push(item);
    });
    setSelectedId(item.id);
  };

  const removeSelected = () => {
    if (!selected) return;
    const remaining = draft.schedules.filter((s) => s.id !== selected.id);
    updateDraft((cfg) => {
      cfg.schedules = cfg.schedules.filter((s) => s.id !== selected.id);
    });
    setSelectedId(remaining[0]?.id ?? null);
  };

  const toggleBroker = (brokerId: string) => {
    updateSelected((item) => {
      const cur = item.brokers ?? [];
      item.brokers = cur.includes(brokerId) ? cur.filter((id) => id !== brokerId) : [...cur, brokerId];
    });
  };

  const moveBroker = (brokerId: string, delta: -1 | 1) => {
    updateSelected((item) => {
      const cur = [...(item.brokers ?? [])];
      const idx = cur.indexOf(brokerId);
      const nextIdx = idx + delta;
      if (idx < 0 || nextIdx < 0 || nextIdx >= cur.length) return;
      [cur[idx], cur[nextIdx]] = [cur[nextIdx], cur[idx]];
      item.brokers = cur;
    });
  };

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

  const batchStages = STAGES.filter(({ key }) => key !== "login" || Object.values(selectedBatch?.brokers ?? {}).some((row) => row.login));
  const deviceKnown = selected ? devices.some((d) => d.serial === selected.device) : true;
  const calendarHint = (cal: ScheduleItem["calendar"]) =>
    CALENDAR_OPTIONS.find((c) => c.value === cal)?.label ?? cal;
  const brokerName = (id: string) => payload.broker_profiles.find((p) => p.id === id)?.broker_name || id;

  /* ---------- Render pieces ---------- */

  const renderStaged = (item: ScheduleItem) => {
    const stages = item.stages!;
    const chosen = item.brokers ?? [];
    const available = payload.broker_profiles.filter((bp) => !chosen.includes(bp.id));

    return (
      <>
        <Section
          title="券商队列"
          aside={<span className="muted-text">按顺序依次执行，共 {chosen.length} 家</span>}
        >
          {chosen.length === 0 ? (
            <div className="empty-inline">尚未选择券商。从下方添加。</div>
          ) : (
            <ol className="queue">
              {chosen.map((bid, idx) => (
                <li key={bid} className="queue-row">
                  <span className="queue-idx">{idx + 1}</span>
                  <span className="queue-name">{brokerName(bid)}</span>
                  <span className="queue-id">{bid}</span>
                  <span className="queue-actions">
                    <button
                      type="button"
                      className="icon-btn"
                      title="上移"
                      aria-label={`上移 ${brokerName(bid)}`}
                      disabled={idx === 0}
                      onClick={() => moveBroker(bid, -1)}
                    >
                      <Icon name="arrowUp" size={14} />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      title="下移"
                      aria-label={`下移 ${brokerName(bid)}`}
                      disabled={idx === chosen.length - 1}
                      onClick={() => moveBroker(bid, 1)}
                    >
                      <Icon name="arrowDown" size={14} />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      title="移出队列"
                      aria-label={`移出 ${brokerName(bid)}`}
                      onClick={() => toggleBroker(bid)}
                    >
                      <Icon name="x" size={14} />
                    </button>
                  </span>
                </li>
              ))}
            </ol>
          )}
          {available.length > 0 && (
            <div className="queue-available">
              <span className="muted-text">可添加：</span>
              {available.map((bp) => (
                <button key={bp.id} type="button" className="chip-add" onClick={() => toggleBroker(bp.id)}>
                  <Icon name="plus" size={12} />
                  {bp.broker_name}
                </button>
              ))}
            </div>
          )}
        </Section>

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
          <ol className="timeline">{STAGES.filter(({ key }) => stages[key]).map((def, idx) => renderStage(stages, def, idx + 1))}</ol>
        </Section>
      </>
    );
  };

  const renderStage = (stages: NonNullable<ScheduleItem["stages"]>, def: (typeof STAGES)[number], number: number) => {
    const { key, title, times } = def;
    const stage = stages[key]!;
    const set = (patch: Record<string, unknown>) => updateSelected((i) => void Object.assign(i.stages![key]!, patch));
    const id = (name: string) => `stage-${key}-${name}`;
    return (
      <li key={key} className="tl-item">
        <div className="tl-marker">{number}</div>
        <div className="tl-body">
          <div className="tl-head">
            <strong>{title}</strong>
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
        </div>
      </li>
    );
  };

  const renderGeneric = (item: ScheduleItem) => (
    <Section
      title="工作流任务"
      aside={
        <button
          type="button"
          className="btn btn-ghost sm"
          onClick={() =>
            updateSelected((i) => {
              i.jobs = [
                ...(i.jobs ?? []),
                { workflow_id: workflows[0]?.id || "", on_divergence: "stop", params: {}, timeout_s: 300 },
              ];
            })
          }
        >
          <Icon name="plus" size={14} /> 添加工作流
        </button>
      }
    >
      <div className="grid g4" style={{ marginBottom: 12 }}>
        <Field label="触发时间">
          <TimeInput
            ariaLabel="触发时间"
            value={item.time || "10:00:00"}
            onChange={(v) => updateSelected((i) => void (i.time = v))}
          />
        </Field>
      </div>
      {(item.jobs ?? []).length === 0 ? (
        <div className="empty-inline">还没有任务。点击右上角「添加工作流」。</div>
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

  const renderNotifier = () => (
    <div className="sched-editor-inner">
      <div className="sched-title-row">
        <div>
          <h2 className="sched-title-static">通知推送</h2>
          <p className="muted-text">所有计划共用。每次批次结束后推送汇总图，出现未知结果时推送告警。</p>
        </div>
        <Switch
          checked={draft.notifier.enabled}
          onChange={(v) => updateDraft((cfg) => void (cfg.notifier.enabled = v))}
          label={draft.notifier.enabled ? "已开启" : "已关闭"}
        />
      </div>
      <Section title="推送设置">
        <div className="grid g2">
          <Field label="推送脚本路径" hint="本地私有脚本，例如 push_pic.py" className="span2">
            <input
              className="inp"
              value={draft.notifier.module_path}
              placeholder="/path/to/push_pic.py"
              onChange={(e) => updateDraft((cfg) => void (cfg.notifier.module_path = e.target.value))}
            />
          </Field>
          <Field label="汇总群 ID" hint="多个用逗号分隔">
            <input
              className="inp"
              value={draft.notifier.summary_groups.join(", ")}
              placeholder="group_id_1, group_id_2"
              onChange={(e) =>
                updateDraft((cfg) => void (cfg.notifier.summary_groups = splitCsv(e.target.value)))
              }
            />
          </Field>
          <Field label="告警群 ID" hint="留空则发往汇总群">
            <input
              className="inp"
              value={draft.notifier.alert_groups.join(", ")}
              placeholder="留空 = 同汇总群"
              onChange={(e) => updateDraft((cfg) => void (cfg.notifier.alert_groups = splitCsv(e.target.value)))}
            />
          </Field>
        </div>
      </Section>
    </div>
  );

  const renderSchedule = (item: ScheduleItem) => (
    <div className="sched-editor-inner">
      {selectedState?.paused_for_review && (
        <div className="callout danger" role="alert">
          <Icon name="alert" />
          <div className="callout-main">
            <strong>已熔断暂停</strong>
            <p>{selectedState.pause_reason || "存在未确认的副作用，已阻止后续自动运行。"}</p>
          </div>
          <button type="button" className="btn btn-danger sm" onClick={() => setConfirm({ kind: "resume" })}>
            核账完成，解除暂停
          </button>
        </div>
      )}

      <div className="sched-title-row">
        <div className="sched-title-wrap">
          <input
            className="sched-title-input"
            aria-label="计划名称"
            value={item.name}
            onChange={(e) => updateSelected((i) => void (i.name = e.target.value))}
          />
          <div className="sched-meta">
            <span className="mono">{item.id}</span>
            <span>·</span>
            <span>{item.kind === "staged_broker_inspection" ? "券商巡检" : "通用工作流"}</span>
            {selectedState?.next_day && (
              <>
                <span>·</span>
                <span>
                  下次运行 <strong>{selectedState.next_day}</strong>
                </span>
              </>
            )}
          </div>
        </div>
        <div className="sched-title-actions">
          <Switch
            checked={item.enabled}
            onChange={(v) => updateSelected((i) => void (i.enabled = v))}
            label={item.enabled ? "已启用" : "已停用"}
          />
          <button
            type="button"
            className="icon-btn danger"
            title="删除计划"
            aria-label="删除计划"
            onClick={() => setConfirm({ kind: "delete" })}
          >
            <Icon name="trash" />
          </button>
        </div>
      </div>

      <Section title="运行时间与设备">
        <div className="grid g2">
          <Field label="运行日" hint={CALENDAR_OPTIONS.find((c) => c.value === item.calendar)?.hint}>
            <select
              className="inp"
              value={item.calendar}
              onChange={(e) =>
                updateSelected((i) => void (i.calendar = e.target.value as ScheduleItem["calendar"]))
              }
            >
              {CALENDAR_OPTIONS.map((c) => (
                <option key={c.value} value={c.value}>
                  {c.label}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label="执行设备"
            hint={
              devices.length === 0
                ? "当前未检测到在线设备，可手动输入 serial"
                : !deviceKnown && item.device
                  ? "该设备当前不在线"
                  : undefined
            }
          >
            <input
              className="inp"
              list="sched-device-list"
              value={item.device}
              placeholder="ADB serial，如 <device-serial>"
              onChange={(e) => updateSelected((i) => void (i.device = e.target.value))}
            />
            <datalist id="sched-device-list">
              {devices.map((d) => (
                <option key={d.serial} value={d.serial} />
              ))}
            </datalist>
          </Field>
        </div>
        <Disclosure label="跳过或补跑的日期" open={item.exclude_dates.length + item.include_dates.length > 0}>
          <div className="grid g2">
            <Field label="额外跳过">
              <DateList label="额外跳过的日期" values={item.exclude_dates} onChange={(v) => updateSelected((i) => void (i.exclude_dates = v))} />
            </Field>
            <Field label="额外补跑">
              <DateList label="额外补跑的日期" values={item.include_dates} onChange={(v) => updateSelected((i) => void (i.include_dates = v))} />
            </Field>
          </div>
        </Disclosure>
      </Section>

      {item.kind === "staged_broker_inspection" && item.stages ? renderStaged(item) : renderGeneric(item)}

      {selectedBatch && (
        <Section
          title={`最近一次批次 · ${selectedBatch.date}`}
          aside={
            selectedBatch.report?.png ? (
              <span className="muted-text mono" title={selectedBatch.report.png}>
                汇总图已生成
              </span>
            ) : undefined
          }
        >
          <table className="table">
            <thead>
              <tr>
                <th>券商</th>
                {batchStages.map(({ key, short }) => <th key={key}>{short}</th>)}
              </tr>
            </thead>
            <tbody>
              {Object.values(selectedBatch.brokers).map((row) => (
                <tr key={row.broker_id}>
                  <td>{row.broker_name}</td>
                  {batchStages.map(({ key: k }) => {
                    const b = stageBadge(row[k]?.status);
                    return (
                      <td key={k}>
                        <span className={`badge ${b.tone}`} title={row[k]?.failure_reason || ""}>
                          {b.text}
                        </span>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </Section>
      )}
    </div>
  );

  return (
    <Modal className="sheet" aria-label="定时巡检" onClose={requestClose}>
        <header className="sheet-head">
          <h2>定时巡检</h2>
          {daemon.running && (
            <span className="daemon-state">
              <StatusDot tone="ok" /> 调度进程运行中 · PID {daemon.pid}
            </span>
          )}
          <button type="button" className="icon-btn" aria-label="刷新" title="重新读取配置与运行状态" disabled={loading} onClick={onRefresh}>
            <Icon name="refresh" size={15} />
          </button>
          <button type="button" className="icon-btn" aria-label="关闭" title="关闭 (Esc)" onClick={requestClose}>
            <Icon name="x" />
          </button>
        </header>

        {!daemon.running && (
          <div className="sheet-notice">
            <Icon name="alert" size={15} />
            <span>调度进程未运行，计划不会自动执行。在服务器上运行：</span>
            <code>{START_CMD}</code>
            <button type="button" className="btn btn-ghost sm" onClick={copyStartCmd}>
              {copiedCmd ? "已复制" : "复制"}
            </button>
          </div>
        )}

        <div className="sheet-body">
          {/* Sidebar */}
          <nav className="sched-nav" aria-label="定时计划">
            <div className="sched-nav-head">
              <span className="nav-label">计划</span>
              <div className="menu-anchor">
                <button
                  type="button"
                  className="btn btn-ghost sm"
                  aria-haspopup="menu"
                  aria-expanded={addMenu}
                  onClick={() => setAddMenu(true)}
                >
                  <Icon name="plus" size={14} /> 新建
                </button>
                {addMenu && (
                  <Menu label="新建计划" onClose={() => setAddMenu(false)}>
                    <button type="button" role="menuitem" className="menu-item" onClick={() => addSchedule("staged_broker_inspection")}>
                      券商巡检：下单、撤单、核验
                    </button>
                    <button type="button" role="menuitem" className="menu-item" onClick={() => addSchedule("workflow")}>
                      通用工作流：固定时间依次运行
                    </button>
                  </Menu>
                )}
              </div>
            </div>

            <div className="sched-nav-list">
              {draft.schedules.length === 0 && <div className="empty-inline">暂无计划</div>}
              {draft.schedules.map((item) => {
                const st = payload.states[item.id];
                const tone = st?.paused_for_review ? "danger" : item.enabled ? "ok" : "idle";
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`nav-item${item.id === selectedId ? " on" : ""}`}
                    onClick={() => setSelectedId(item.id)}
                  >
                    <StatusDot tone={tone} />
                    <span className="nav-item-main">
                      <span className="nav-item-title">{item.name}</span>
                      <span className="nav-item-sub">
                        {st?.paused_for_review
                          ? "熔断暂停中"
                          : !item.enabled
                            ? "已停用"
                            : `${calendarHint(item.calendar)}${st?.next_day ? ` · 下次 ${st.next_day.slice(5)}` : ""}`}
                      </span>
                    </span>
                  </button>
                );
              })}
            </div>

            <div className="sched-nav-foot">
              <button
                type="button"
                className={`nav-item${selectedId === NOTIFIER_KEY ? " on" : ""}`}
                onClick={() => setSelectedId(NOTIFIER_KEY)}
              >
                <Icon name="bell" size={15} />
                <span className="nav-item-main">
                  <span className="nav-item-title">通知推送</span>
                  <span className="nav-item-sub">{draft.notifier.enabled ? "已开启" : "已关闭"}</span>
                </span>
              </button>
            </div>
          </nav>

          {/* Editor */}
          <div className="sched-editor">
            {selectedId === NOTIFIER_KEY ? (
              renderNotifier()
            ) : selected ? (
              renderSchedule(selected)
            ) : (
              <div className="empty-state">
                <p>选择左侧计划，或新建一个</p>
              </div>
            )}
          </div>
        </div>

        {/* Save bar */}
        <footer className={`savebar${dirty ? " dirty" : ""}`}>
          <span className="savebar-status">
            {dirty ? (
              <>
                <StatusDot tone="warn" /> 有未保存的更改
              </>
            ) : (
              <>
                已与 {payload.config_path} 同步
              </>
            )}
          </span>
          <span className="savebar-actions">
            <button type="button" className="btn btn-ghost" disabled={!dirty || saving} onClick={discard}>
              放弃更改
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={!dirty || saving}
              onClick={() => void save()}
              title="⌘S / Ctrl+S"
            >
              {saving ? "保存中…" : "保存"}
            </button>
          </span>
        </footer>

      {confirm?.kind === "close" && (
        <Dialog
          title="放弃未保存的更改？"
          description="关闭后，本次对定时计划的修改将丢失。"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setConfirm(null)}>
                继续编辑
              </button>
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => {
                  setConfirm(null);
                  discard();
                  onClose();
                }}
              >
                放弃并关闭
              </button>
            </>
          }
        />
      )}
      {confirm?.kind === "delete" && selected && (
        <Dialog
          title={`删除「${selected.name}」？`}
          description="删除会在点击「保存」后生效。"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setConfirm(null)}>
                取消
              </button>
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
      {confirm?.kind === "resume" && selected && (
        <Dialog
          title="解除熔断暂停？"
          description="请确认已人工核对账户（持仓、委托、资金）并处理了未知结果。解除后计划将在下个运行日自动执行。"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setConfirm(null)}>
                取消
              </button>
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
    </Modal>
  );
};

function splitCsv(raw: string): string[] {
  return raw
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}
