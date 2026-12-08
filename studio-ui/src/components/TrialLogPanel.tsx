import React, { useEffect, useMemo, useRef, useState } from "react";
import type { TrialInfo, TrialLogEntry } from "../types";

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

  const stepSummary =
    trial && trial.steps_completed != null && trial.total_steps != null
      ? ` · ${trial.steps_completed}/${trial.total_steps} 步`
      : "";

  const statusText =
    state === "running"
      ? "运行中"
      : state === "success"
        ? `已完成 (${trial?.status})`
        : state === "interrupted"
          ? `已中断 (${trial?.status})`
          : "空闲";

  if (!open) {
    return (
      <section className="trial-log-dock collapsed" aria-label="真机试跑实时日志">
        <button
          type="button"
          className={`trial-log-collapsed-bar state-${state}`}
          onClick={onToggleOpen}
        >
          <span className="trial-log-collapsed-left">
            <span className="trial-status-dot" aria-hidden="true" />
            <strong>试跑日志</strong>
            <span className="trial-collapsed-status">{statusText}</span>
            {elapsedText && <span className="trial-collapsed-meta">{elapsedText}</span>}
            {logs.length > 0 && <span className="log-count-badge">{logs.length}</span>}
          </span>
          <span className="trial-collapsed-chevron">展开</span>
        </button>
      </section>
    );
  }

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
    <section
      className="trial-log-dock"
      style={{ height: `${height}px` }}
      aria-label="真机试跑实时日志"
    >
      {onResizeStart && (
        <div
          className={`trial-log-v-resizer${resizing ? " active" : ""}`}
          role="separator"
          aria-orientation="horizontal"
          aria-label="拖动调整试跑日志窗口高度"
          title="上下拖动调整日志区高度；双击恢复默认高度"
          onPointerDown={onResizeStart}
          onDoubleClick={onResizeReset}
        />
      )}

      <div className="trial-log-header">
        <div className="trial-log-title-group">
          <span className={`trial-status-pill state-${state}`}>
            <span className="trial-status-dot" aria-hidden="true" />
            {state === "running"
              ? "试跑运行中"
              : state === "success"
                ? "试跑完成"
                : state === "interrupted"
                  ? "试跑已中断"
                  : "试跑日志"}
          </span>
          {elapsedText && (
            <span className="trial-log-elapsed">
              {state === "running" ? `已跑 ${elapsedText}` : elapsedText}
              {stepSummary}
            </span>
          )}
        </div>

        <div className="trial-log-actions">
          {state === "running" && trial && (
            <button
              type="button"
              className="trial-log-btn danger"
              disabled={cancelling}
              onClick={() => onCancelTrial(trial.trial_id)}
            >
              {cancelling ? "正在中止…" : "中止试跑"}
            </button>
          )}
          <button
            type="button"
            className={`trial-log-btn${autoScroll ? " active" : ""}`}
            title="切换自动滚动到底部"
            onClick={() => (autoScroll ? setAutoScroll(false) : scrollToBottom())}
          >
            自动滚动
          </button>
          <button
            type="button"
            className="trial-log-btn"
            disabled={logs.length === 0}
            onClick={handleCopy}
          >
            {copied ? "已复制" : "复制"}
          </button>
          <button
            type="button"
            className="trial-log-btn"
            disabled={logs.length === 0}
            onClick={onClearLogs}
          >
            清空
          </button>
          <button type="button" className="trial-log-btn" title="收起日志窗口" onClick={onToggleOpen}>
            收起
          </button>
        </div>
      </div>

      {trial && (
        <div className="trial-log-subbar">
          <span
            className="trial-log-meta"
            title={`${trial.workflow_id} v${trial.version} · ${trial.device}${
              trial.profile_label ? ` · ${trial.profile_label}` : ""
            }`}
          >
            <strong>
              {trial.workflow_id} v{trial.version}
            </strong>
            <span>· {trial.device}</span>
            {trial.profile_label && <span>· {trial.profile_label}</span>}
          </span>
          {trials.length > 1 && (
            <select
              className="trial-log-select"
              aria-label="切换历史试跑日志"
              value={trial.trial_id}
              onChange={(e) => {
                if (e.target.value) onSelectTrial(e.target.value);
              }}
            >
              {trials.map((item) => (
                <option key={item.trial_id} value={item.trial_id}>
                  {item.trial_id} · v{item.version} · {item.status}
                </option>
              ))}
            </select>
          )}
        </div>
      )}

      {state === "interrupted" && trial && (
        <div className="trial-log-callout interrupted" role="alert">
          <span className="trial-log-callout-text">
            <strong>试跑已中断（{trial.status}）</strong>
            {trial.failure_reason ? `：${trial.failure_reason}` : "：执行未能完成，请查看日志。"}
          </span>
          {trial.run_id && onViewEvidence && (
            <button type="button" className="trial-log-btn" onClick={onViewEvidence}>
              查看证据
            </button>
          )}
        </div>
      )}

      {state === "success" && trial && (
        <div className="trial-log-callout success">
          <span className="trial-log-callout-text">
            <strong>试跑完成（{trial.status}）</strong>
            {stepSummary}
          </span>
          {trial.run_id && onViewEvidence && (
            <button type="button" className="trial-log-btn" onClick={onViewEvidence}>
              查看证据
            </button>
          )}
        </div>
      )}

      <div className="trial-log-body-wrap">
        <div
          ref={bodyRef}
          className="trial-log-body"
          onScroll={handleScroll}
          role="log"
          aria-live="polite"
        >
          {logs.length === 0 ? (
            <div className="trial-log-empty">
              {state === "running"
                ? "正在连接设备并初始化执行器，实时日志即将输出..."
                : "暂无试跑日志。选择设备并点击顶部「试跑」后，这里会实时显示执行过程。"}
            </div>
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
                <div key={`${entry.trial_id}-${entry.seq}`} className={`trial-log-line ${lvlClass}`}>
                  <span className="trial-log-time">{formatLogTime(entry.ts)}</span>
                  <span className="trial-log-level">{shortLvl}</span>
                  <span className="trial-log-msg">{entry.message}</span>
                </div>
              );
            })
          )}
        </div>

        {!autoScroll && logs.length > 0 && (
          <button type="button" className="trial-scroll-pill" onClick={scrollToBottom}>
            ↓ 回到底部
          </button>
        )}
      </div>
    </section>
  );
};
