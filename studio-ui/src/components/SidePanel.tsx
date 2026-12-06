import type { ReactNode } from "react";

interface SidePanelProps {
  side: "left" | "right";
  title: string;
  collapsed: boolean;
  onToggle: () => void;
  children: ReactNode;
}

export function SidePanel({ side, title, collapsed, onToggle, children }: SidePanelProps) {
  const contentId = `studio-panel-${side}`;
  const toggleLabel = `${collapsed ? "展开" : "折叠"}${title}`;
  const pointsLeft = side === "left" ? !collapsed : collapsed;

  return (
    <aside className={`side-panel panel-${side}${collapsed ? " panel-collapsed" : ""}`} aria-label={title}>
      <div className="panel-toolbar">
        {!collapsed && <strong>{title}</strong>}
        <button
          type="button"
          className="panel-toggle"
          title={toggleLabel}
          aria-label={toggleLabel}
          aria-controls={contentId}
          aria-expanded={!collapsed}
          onClick={onToggle}
        >
          <span className={pointsLeft ? "chevron-left" : "chevron-right"} aria-hidden="true" />
        </button>
      </div>
      {collapsed && <span className="panel-rail-label" aria-hidden="true">{title}</span>}
      <div id={contentId} className="panel-content" hidden={collapsed}>
        {children}
      </div>
    </aside>
  );
}
