import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { classifyTrialState, formatClock, formatDay, formatDuration, formatWhen, isOpenStep, isProblemStep, recoveredText, recoveryStatus, runDays, runStatusLabel, runTone } from "../runs";
import type { RunDetail, RunStepEvidence, RunSummary, StepCard, TrialInfo, TrialLogEntry } from "../types";
import { RecoveryTimeline } from "./RecoveryTimeline";
import { StepFacts, StepHead } from "./StepPanel";
import { Disclosure, Icon, Menu, Segmented, StatusDot } from "./ui";

/** Seconds since `from`, ticking only while mounted. */
export function Elapsed({ from }: { from: number }) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, []);
  return <>{formatDuration(now - from)}</>;
}

const STEP_LABELS: Record<string, string> = {
  VERIFIED: "通过",
  FAILED: "失败",
  SKIPPED: "未经过",
  BLOCKED: "被拦截",
  UNKNOWN_OUTCOME: "结果未知",
};

interface RunPanelProps {
  runs: RunSummary[];
  run: RunDetail | null;
  /** Why no run is shown although some exist. */
  mismatch: string | null;
  step: StepCard | null;
  live: boolean;
  tab: "result" | "log";
  setTab: (tab: "result" | "log") => void;
  onSelectRun: (runId: string) => void;
  onSelectStep: (index: number) => void;
  trial: TrialInfo | null;
  trials: TrialInfo[];
  logs: TrialLogEntry[];
  onSelectTrial: (trialId: string) => void;
  onClearLogs: () => void;
}

export function RunPanel(props: RunPanelProps) {
  const { runs, run, mismatch, step, live, tab, setTab, onSelectRun, onSelectStep, trials } = props;
  const [picking, setPicking] = useState(false);
  const summary = runs.find((r) => r.run_id === run?.run_id);
  const evidence = run?.steps.find((s) => s.index === step?.index);
  const problem = live ? undefined : run?.steps.find(isProblemStep);
  const why = summary?.failure_reason || problem?.reason;

  return (
    <>
      <div className="run-head">
        {summary ? (
          <div className="menu-anchor">
            <button type="button" className="run-pick" aria-haspopup="dialog" aria-expanded={picking} onClick={() => setPicking(true)}>
              <RunLine run={summary} live={live} />
              <Icon name="chevronDown" size={14} />
            </button>
            {picking && (
              <Menu className="run-menu" role="dialog" label="选择运行记录" onClose={() => setPicking(false)}>
                <RunList
                  runs={runs}
                  current={summary.run_id}
                  onSelect={(runId) => {
                    setPicking(false);
                    onSelectRun(runId);
                  }}
                />
              </Menu>
            )}
          </div>
        ) : (
          <p className="run-none">{mismatch ?? "还没有运行记录"}</p>
        )}
        {(live || trials.length > 0) && (
          <Segmented
            ariaLabel="运行信息"
            value={tab}
            onChange={setTab}
            options={[
              { value: "result", label: "结果" },
              { value: "log", label: "日志" },
            ]}
          />
        )}
      </div>

      {tab === "log" && (live || trials.length > 0) ? (
        <TrialLog {...props} />
      ) : (
        <div className="panel-scroll">
          {!run && runs.length > 0 && (
            <div className="run-list">
              <RunList runs={runs} onSelect={onSelectRun} />
            </div>
          )}
          {!run && !runs.length && <p className="muted-text">选好设备，点右上角「试跑」。每一步的画面和结果都会留在这里。</p>}

          {run && problem && !(step?.index === problem.index && why === problem.reason) && (
            <button type="button" className="callout danger as-button" onClick={() => onSelectStep(problem.index)}>
              <Icon name="alert" />
              <span className="callout-main">
                <strong>第 {problem.index + 1} 步未通过</strong>
                <span>{why}</span>
              </span>
              <Icon name="chevronRight" size={14} />
            </button>
          )}

          {run?.steps.filter((s) => s.recoveries.length && s.index !== step?.index).map((s) => {
            const last = s.recoveries[s.recoveries.length - 1];
            const status = recoveryStatus(last, live);
            return (
              <button key={s.index} type="button" className={`callout ${status.tone === "danger" ? "danger" : "info"} as-button`} onClick={() => onSelectStep(s.index)}>
                <Icon name="sparkles" />
                <span className="callout-main">
                  <strong>第 {s.index + 1} 步 AI 恢复：{status.text}</strong>
                  <span>{last.trigger}</span>
                </span>
                <Icon name="chevronRight" size={14} />
              </button>
            );
          })}

          {run && step && (
            <>
              <StepHead step={step} />
              {evidence ? <StepResult evidence={evidence} live={live} /> : <p className="muted-text">{live ? "还没执行到这一步" : "这次运行没有到达这一步"}</p>}
              {evidence?.recoveries.map((r) => (
                <RecoveryTimeline key={r.started_at} recovery={r} live={live} url={(path) => api.artifactUrl(run.workflow_id, run.run_id, path)} />
              ))}
              <Disclosure label="步骤参数">
                <StepFacts step={step} />
              </Disclosure>
            </>
          )}

          {run && summary && (
            <dl className="kv run-facts">
              <div><dt>设备</dt><dd>{summary.device ?? "未记录"}</dd></div>
              {!live && <div><dt>完成步骤</dt><dd>{summary.steps_completed} / {summary.total_steps}</dd></div>}
              {summary.recovery_attempts > 0 && <div><dt>恢复次数</dt><dd>{summary.recovery_attempts}</dd></div>}
              {summary.llm_calls > 0 && <div><dt>模型调用</dt><dd>{summary.llm_calls} 次</dd></div>}
            </dl>
          )}
        </div>
      )}
    </>
  );
}

/** Every run of the workflow, narrowed to one day on request. */
function RunList({ runs, current, onSelect }: { runs: RunSummary[]; current?: string; onSelect: (runId: string) => void }) {
  const [day, setDay] = useState("");
  const days = runDays(runs);
  return (
    <>
      {days.length > 1 && (
        <select className="inp run-day" aria-label="按日期筛选" value={day} onChange={(e) => setDay(e.target.value)}>
          <option value="">全部日期（{runs.length} 次）</option>
          {days.map(([name, count]) => (
            <option key={name} value={name}>{name}（{count} 次）</option>
          ))}
        </select>
      )}
      <div role="listbox" aria-label="运行记录">
        {runs.filter((r) => !day || formatDay(r.started_at) === day).map((r) => (
          <button
            key={r.run_id}
            type="button"
            role="option"
            aria-selected={r.run_id === current}
            className={`run-row${r.run_id === current ? " on" : ""}`}
            onClick={() => onSelect(r.run_id)}
          >
            <RunLine run={r} />
          </button>
        ))}
      </div>
    </>
  );
}

function RunLine({ run, live }: { run: RunSummary; live?: boolean }) {
  return (
    <span className="run-line">
      <StatusDot tone={runTone(run.status)} />
      <span>
        <strong>{runStatusLabel(run.status)}{run.broker_name && ` · ${run.broker_name}`}</strong>
        <span className="muted-text">
          {formatWhen(run.started_at)} · v{run.workflow_version}
          {live ? <> · <Elapsed from={run.started_at} /></> : run.finished_at ? ` · ${formatDuration(run.finished_at - run.started_at)}` : ""}
        </span>
      </span>
    </span>
  );
}

function StepResult({ evidence, live }: { evidence: RunStepEvidence; live: boolean }) {
  const open = isOpenStep(evidence);
  const tone = open ? (live ? "info" : "warn") : evidence.status === "VERIFIED" ? "ok" : evidence.status === "SKIPPED" ? "muted" : "danger";
  const label = open ? (live ? "进行中" : "未完成") : STEP_LABELS[evidence.status] ?? evidence.status;
  return (
    <section className="result" aria-label="步骤结果">
      <p className="result-status">
        <span className={`badge ${tone}`} title={evidence.status}>{label}</span>
        {evidence.recovered && <span className="badge info">{recoveredText(evidence)}</span>}
        {evidence.failure_code && evidence.failure_code !== "PASS" && <code>{evidence.failure_code}</code>}
      </p>
      {evidence.reason && !evidence.recoveries.length && <p className="result-reason">{evidence.reason}</p>}
      {(evidence.observed_value || !!evidence.expected_values?.length) && (
        <dl className="kv">
          {evidence.observed_value && <div><dt>实测值</dt><dd>{evidence.observed_value}</dd></div>}
          {!!evidence.expected_values?.length && <div><dt>允许的值</dt><dd>{evidence.expected_values.join("、")}</dd></div>}
        </dl>
      )}
      {evidence.failure_code === "VALUE_MISMATCH" && <p className="muted-text">先核对实测值与业务状态，再决定是否放宽允许值。</p>}
    </section>
  );
}

const LEVELS: Record<string, "warn" | "error"> = { WARN: "warn", WARNING: "warn", ERROR: "error", CRITICAL: "error" };

function TrialLog({ trial, trials, logs, onSelectTrial, onClearLogs }: RunPanelProps) {
  const [stick, setStick] = useState(true);
  const [copied, setCopied] = useState(false);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const state = classifyTrialState(trial);

  useEffect(() => {
    if (stick && bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [logs, stick]);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(logs.map((e) => `${formatClock(e.ts)} [${e.level}] ${e.message}`).join("\n"));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard may be blocked in non-HTTPS contexts
    }
  };

  return (
    <section className="log" aria-label="试跑日志">
      <div className="log-tools">
        {trials.length > 1 && trial ? (
          <select className="inp" aria-label="切换试跑" value={trial.trial_id} onChange={(e) => onSelectTrial(e.target.value)}>
            {trials.map((t) => (
              <option key={t.trial_id} value={t.trial_id}>
                {formatClock(t.started_at)} · {t.workflow_id} v{t.version} · {runStatusLabel(t.status)}
              </option>
            ))}
          </select>
        ) : (
          <span className="muted-text">{trial && [`${trial.workflow_id} v${trial.version}`, trial.profile_label].filter(Boolean).join(" · ")}</span>
        )}
        {logs.length > 0 && (
          <>
            <button type="button" className="icon-btn" title={copied ? "已复制" : "复制日志"} aria-label="复制日志" onClick={copy}>
              <Icon name={copied ? "check" : "copy"} size={15} />
            </button>
            <button type="button" className="icon-btn" title="清空显示" aria-label="清空显示" onClick={onClearLogs}>
              <Icon name="trash" size={15} />
            </button>
          </>
        )}
      </div>
      {state === "interrupted" && trial && (
        <p className="callout danger" role="alert">{trial.failure_reason || "执行未能完成，请查看日志。"}</p>
      )}
      <div
        ref={bodyRef}
        className="log-body"
        role="log"
        aria-live="off"
        tabIndex={0}
        onScroll={(e) => {
          const el = e.currentTarget;
          setStick(el.scrollHeight - el.scrollTop - el.clientHeight < 28);
        }}
      >
        {logs.length === 0 ? (
          <p className="muted-text">{state === "running" ? "正在连接设备…" : "没有日志"}</p>
        ) : (
          logs.map((entry) => (
            <div key={`${entry.trial_id}-${entry.seq}`} className={`log-line ${LEVELS[(entry.level || "").toUpperCase()] ?? ""}`}>
              <time>{formatClock(entry.ts)}</time>
              <span>{entry.message}</span>
            </div>
          ))
        )}
      </div>
      {!stick && logs.length > 0 && (
        <button type="button" className="btn btn-ghost sm log-bottom" onClick={() => setStick(true)}>
          <Icon name="arrowDown" size={13} /> 回到底部
        </button>
      )}
    </section>
  );
}
