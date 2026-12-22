import { formatWhen } from "../runs";
import type { SemanticDiff, VersionSummary, WorkflowDetail } from "../types";
import { Icon } from "./ui";

export const versionState = (v: Pick<VersionSummary, "is_active" | "status">) => (v.is_active ? "线上" : v.status === "draft" ? "草稿" : "历史");

const CHANGE_ICON = { added: "plus", modified: "edit", removed: "trash" } as const;

export function VersionsView({
  workflow,
  diff,
  busy,
  onOpenVersion,
  onOpenStep,
  onRollback,
}: {
  workflow: WorkflowDetail;
  diff: SemanticDiff | null;
  busy: boolean;
  onOpenVersion: (version: number) => void;
  onOpenStep: (index: number) => void;
  onRollback: (version: number) => void;
}) {
  const versions = workflow.versions.slice().sort((a, b) => b.version - a.version);
  const current = versions.find((v) => v.version === workflow.version);
  const lines = diff ? (diff.summary_lines?.length ? diff.summary_lines : diff.has_changes ? [diff.summary] : []) : [];

  return (
    <div className="versions">
      <nav className="version-list" aria-label="版本">
        {versions.map((v) => (
          <button
            key={v.version}
            type="button"
            className={`version-row${v.version === workflow.version ? " on" : ""}`}
            aria-current={v.version === workflow.version || undefined}
            onClick={() => onOpenVersion(v.version)}
          >
            <span className="version-top">
              <strong>v{v.version}</strong>
              <span className={`badge ${v.is_active ? "ok" : v.status === "draft" ? "info" : "muted"}`}>{versionState(v)}</span>
              {v.created_at && <time>{formatWhen(v.created_at)}</time>}
            </span>
            {v.review_note && <span className="version-note">{v.review_note}</span>}
          </button>
        ))}
      </nav>

      <div className="version-detail" key={workflow.version}>
        <header>
          <div>
            <h2>{diff && diff.base_version !== diff.target_version ? `v${diff.base_version} 到 v${diff.target_version} 的改动` : `v${workflow.version}`}</h2>
            {current?.review_note && <p className="muted-text">{current.review_note}</p>}
          </div>
          {current && current.status === "active" && !current.is_active && (
            <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => onRollback(current.version)}>
              <Icon name="rotate" size={14} /> 回滚到 v{current.version}
            </button>
          )}
        </header>

        {!diff ? (
          <p className="muted-text">暂无对比信息</p>
        ) : lines.length ? (
          <ul className="changes">
            {lines.map((line) => {
              const change = diff.changes.find((c) => c.summary === line);
              const body = (
                <>
                  <span className={`change-mark ${change?.change ?? "modified"}`}>
                    <Icon name={change ? CHANGE_ICON[change.change] : "sliders"} size={13} />
                  </span>
                  <span>{line}</span>
                </>
              );
              return (
                <li key={line}>
                  {change && change.change !== "removed" ? (
                    <button type="button" title="在编排里查看这一步" onClick={() => onOpenStep(change.index)}>
                      {body}
                      <Icon name="chevronRight" size={14} />
                    </button>
                  ) : (
                    <div>{body}</div>
                  )}
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="muted-text">{diff.base_version === diff.target_version ? "这是最早的版本，没有可以对比的内容" : "还没有改动"}</p>
        )}

        {workflow.draft_history.length > 0 && (
          <section className="edits-log">
            <h3>修改记录</h3>
            <ol>
              {workflow.draft_history
                .slice()
                .reverse()
                .map((h, i) => (
                  <li key={i}>
                    <time>{formatWhen(h.ts)}</time>
                    <span>{h.rationale || "修改草稿"}</span>
                    {h.actor === "agent" && <span className="badge info">Agent</span>}
                  </li>
                ))}
            </ol>
          </section>
        )}
      </div>
    </div>
  );
}
