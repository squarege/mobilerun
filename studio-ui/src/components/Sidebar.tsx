import { useState } from "react";
import { formatWhen, runStatusLabel, runTone, type Tone } from "../runs";
import type { WorkflowListItem } from "../types";
import { Icon, StatusDot } from "./ui";

export function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 142 121" aria-hidden="true">
      <path d="M0 61 27 30H57V61H27V91L0 121ZM57 61 84 30H114L142 0V62L114 91V61H84V91L57 121ZM114 91H142V121H114Z" />
    </svg>
  );
}

export function Sidebar({
  workflows,
  selectedId,
  runningId,
  schedule,
  onSelect,
  onCreate,
  onOpenGuide,
  onToggleSchedule,
}: {
  workflows: WorkflowListItem[];
  /** Null while the schedule page is open. */
  selectedId: string | null;
  runningId: string | null;
  schedule: { active: boolean; tone: Tone; text: string; dirty: boolean };
  onSelect: (id: string) => void;
  onCreate: () => void;
  onOpenGuide: () => void;
  onToggleSchedule: () => void;
}) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  const shown = workflows.filter((w) => !q || w.name.toLowerCase().includes(q) || w.id.toLowerCase().includes(q));

  return (
    <nav className="sidebar" aria-label="导航">
      <button type="button" className="brand" title="查看工作原理" aria-haspopup="dialog" onClick={onOpenGuide}>
        <BrandMark /> Mobilerun Studio
      </button>

      <button type="button" className={`side-item${schedule.active ? " on" : ""}`} aria-expanded={schedule.active} onClick={onToggleSchedule}>
        <Icon name="clock" size={16} />
        <span className="side-text">
          <span className="side-name">定时计划</span>
          <span className="side-sub">{schedule.dirty ? "有未保存的更改" : schedule.text}</span>
        </span>
        <StatusDot tone={schedule.dirty ? "warn" : schedule.tone} />
      </button>

      <div className="side-head">
        <h2>工作流</h2>
        <button type="button" className="icon-btn" title="新建工作流" aria-label="新建工作流" onClick={onCreate}>
          <Icon name="plus" size={16} />
        </button>
      </div>
      {workflows.length > 8 && (
        <label className="side-search">
          <Icon name="search" size={14} />
          <input name="workflow-search" aria-label="搜索工作流" placeholder="搜索" value={query} onChange={(e) => setQuery(e.target.value)} />
        </label>
      )}
      <div className="side-list">
        {shown.map((w) => {
          const running = w.id === runningId;
          const run = w.last_run;
          return (
            <button
              key={w.id}
              type="button"
              className={`side-item${w.id === selectedId ? " on" : ""}`}
              aria-current={w.id === selectedId || undefined}
              title={w.id}
              onClick={() => onSelect(w.id)}
            >
              <StatusDot tone={running ? "live" : run ? runTone(run.status) : "idle"} />
              <span className="side-text">
                <span className="side-name">{w.name}</span>
                <span className="side-sub">
                  {running ? "试跑中" : run ? `${runStatusLabel(run.status)} · ${formatWhen(run.started_at)}` : `${w.step_count} 步 · 还没运行过`}
                </span>
              </span>
              {(w.has_draft || w.active_version == null) && <span className="badge info">草稿</span>}
            </button>
          );
        })}
        {!shown.length && <p className="side-empty">{workflows.length ? "没有匹配的工作流" : "还没有工作流"}</p>}
      </div>
    </nav>
  );
}
