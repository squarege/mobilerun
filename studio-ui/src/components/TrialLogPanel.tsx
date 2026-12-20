import React, { useEffect, useMemo, useRef, useState } from "react";
import type { TrialInfo, TrialLogEntry } from "../types";
import { Icon, StatusDot } from "./ui";

interface TrialLogPanelProps {
  open: boolean;
  height: number;
  resizing?: boolean;
  trial: TrialInfo | null;
  trials: TrialInfo[];
  logs: TrialLogEntry[];
  cancelling: boolean;
  onToggleOpen: () => void;
  onResizeStart?: (event: React.PointerEvent<HTMLDivElement>) => void;
  onResizeReset?: () => void;
  onSelectTrial: (trialId: string) => void;
  onCancelTrial: (trialId: string) => void;
  onClearLogs: () => void;
  onViewEvidence?: () => void;
}

const SUCCESS_STATUSES = new Set([
  "MACRO_SUCCESS",
  "RECOVERED_AND_RESUMED",
  "FALLBACK_COMPLETED",
]);

const RUN_LABELS: Record<string, string> = {
  MACRO_SUCCESS: "成功",
  RECOVERED_AND_RESUMED: "恢复后成功",
  FALLBACK_COMPLETED: "由 Agent 兜底完成",
  BLOCKED: "被拦截",
  FAILED: "失败",
  UNKNOWN_OUTCOME: "结果未知",
  INTERRUPTED: "已中断",
  RUNNING: "运行中",
};
export const runStatusLabel = (status: string) => RUN_LABELS[status] ?? status;

const STATE_TONES = { idle: "idle", running: "live", success: "ok", interrupted: "danger" } as const;

function formatLogTime(ts: number): string {
  const date = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function formatDuration(seconds: number): string {
  const safe = Math.max(0, seconds);
  if (safe < 60) return `${safe.toFixed(1)}s`;
  const mins = Math.floor(safe / 60);
  const rem = Math.floor(safe % 60);
  return `${mins}m ${rem}s`;
}

export function classifyTrialState(
  trial: TrialInfo | null
): "idle" | "running" | "success" | "interrupted" {
  if (!trial) return "idle";
  if (trial.status === "RUNNING") return "running";
  if (SUCCESS_STATUSES.has(trial.status) && !trial.interrupted) return "success";
  return "interrupted";
}

export const TrialLogPanel: React.FC<TrialLogPanelProps> = ({
  open,
  height,
  resizing = false,
  trial,
  trials,
  logs,
  cancelling,
  onToggleOpen,
  onResizeStart,
  onResizeReset,
  onSelectTrial,
  onCancelTrial,
  onClearLogs,
  onViewEvidence,
}) => {
  const [autoScroll, setAutoScroll] = useState(true);
  const [copied, setCopied] = useState(false);
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);
  const bodyRef = useRef<HTMLDivElement | null>(null);

  const state = classifyTrialState(trial);

  useEffect(() => {
    if (state !== "running") return;
    setNowSec(Date.now() / 1000);
    const timer = window.setInterval(() => setNowSec(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [state, trial?.trial_id]);

  useEffect(() => {
    if (!open || !autoScroll || !bodyRef.current) return;
    bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [logs, open, autoScroll, state]);

  const elapsedText = useMemo(() => {
    if (!trial) return "";
    const end = trial.finished_at ?? nowSec;
    return formatDuration(end - trial.started_at);
  }, [trial, nowSec]);

  const steps =
    trial && trial.steps_completed != null && trial.total_steps != null ? `${trial.steps_completed}/${trial.total_steps} 步` : "";
  const summary = trial
    ? [runStatusLabel(trial.status), steps, elapsedText, `${trial.workflow_id} v${trial.version}`, trial.device, trial.profile_label]
        .filter(Boolean)
        .join(" · ")
    : "空闲";

  const handleScroll = () => {
    const el = bodyRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setAutoScroll(distanceFromBottom < 28);
  };

  const scrollToBottom = () => {
    if (bodyRef.current) {
      bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
    }
    setAutoScroll(true);
  };

  const handleCopy = async () => {
    const text = logs
      .map((entry) => `${formatLogTime(entry.ts)} [${entry.level}] ${entry.message}`)
      .join("\n");
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard may be blocked in non-HTTPS contexts
    }
  };

  return (
    <section className="log-dock" style={open ? { height } : undefined} aria-label="试跑日志">
      {open && onResizeStart && (
        <div
          className={`row-resizer${resizing ? " active" : ""}`}
          title="拖动调整高度，双击恢复默认"
          onPointerDown={onResizeStart}
          onDoubleClick={onResizeReset}
        />
      )}

      <div className="log-head">
        <button type="button" className="log-toggle" aria-expanded={open} onClick={onToggleOpen}>
          <Icon name={open ? "chevronDown" : "chevronUp"} size={14} />
          <StatusDot tone={STATE_TONES[state]} />
          <strong>试跑日志</strong>
          <span className="log-summary" title={trial ? `${trial.status} · ${summary}` : undefined}>{summary}</span>
        </button>
        {state === "running" && trial && (
          <button type="button" className="btn btn-danger sm" disabled={cancelling} onClick={() => onCancelTrial(trial.trial_id)}>
            {cancelling ? "正在中止…" : "中止"}
          </button>
        )}
        {state !== "running" && trial?.run_id && onViewEvidence && (
          <button type="button" className="btn btn-plain sm" onClick={onViewEvidence}>
            查看结果
          </button>
        )}
        {open && trials.length > 1 && trial && (
          <select
            className="inp log-select"
            aria-label="切换历史试跑日志"
            value={trial.trial_id}
            onChange={(e) => e.target.value && onSelectTrial(e.target.value)}
          >
            {trials.map((item) => (
              <option key={item.trial_id} value={item.trial_id}>
                {formatLogTime(item.started_at)} · v{item.version} · {runStatusLabel(item.status)}
              </option>
            ))}
          </select>
        )}
        {open && logs.length > 0 && (
          <>
            <button type="button" className="btn btn-plain sm" onClick={handleCopy}>
              {copied ? "已复制" : "复制"}
            </button>
            <button type="button" className="btn btn-plain sm" onClick={onClearLogs}>
              清空
            </button>
          </>
        )}
      </div>

      {state === "interrupted" && trial && open && (
        <p className="log-error" role="alert">{trial.failure_reason || "执行未能完成，请查看日志。"}</p>
      )}

      {open && <div className="log-body-wrap">
        <div
          ref={bodyRef}
          className="log-body"
          onScroll={handleScroll}
          role="log"
          aria-live="polite"
        >
          {logs.length === 0 ? (
            <p className="log-empty">
              {state === "running" ? "正在连接设备…" : "选择设备并点击「试跑」后，这里实时显示执行过程"}
            </p>
          ) : (
            logs.map((entry) => {
              const lvl = (entry.level || "INFO").toUpperCase();
              const lvlClass =
                lvl === "ERROR" || lvl === "CRITICAL"
                  ? "level-error"
                  : lvl === "WARNING" || lvl === "WARN"
                    ? "level-warn"
                    : "level-info";
              const shortLvl =
                lvl === "WARNING" ? "WARN" : lvl === "ERROR" ? "ERR" : lvl === "CRITICAL" ? "CRIT" : "INFO";
              return (
                <div key={`${entry.trial_id}-${entry.seq}`} className={`log-line ${lvlClass}`}>
                  <span className="log-time">{formatLogTime(entry.ts)}</span>
                  <span className="log-level">{shortLvl}</span>
                  <span className="log-msg">{entry.message}</span>
                </div>
              );
            })
          )}
        </div>

        {!autoScroll && logs.length > 0 && (
          <button type="button" className="btn btn-secondary sm log-bottom" onClick={scrollToBottom}>
            <Icon name="arrowDown" size={13} /> 回到底部
          </button>
        )}
      </div>}
    </section>
  );
};
