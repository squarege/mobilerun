import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import type { Tone } from "../runs";

/* ---------- Dialog ---------- */

/** Native modal: the browser supplies the focus trap, inert background and focus return. */
export function Modal({
  onClose,
  className,
  style,
  children,
  ...aria
}: {
  onClose: () => void;
  className: string;
  style?: CSSProperties;
  children: ReactNode;
  "aria-label"?: string;
  "aria-labelledby"?: string;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);
  // Closed while still on the page, or the browser cannot hand focus back.
  useLayoutEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      {...aria}
      ref={ref}
      className={className}
      style={style}
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
      onKeyDown={(e) => {
        if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }}
      onCancel={(e) => {
        if (e.target !== e.currentTarget) return;
        e.preventDefault();
        onClose();
      }}
      onClose={(e) => {
        // Browsers may force-close on a repeated Escape; the owner still decides (unsaved changes).
        if (e.target !== e.currentTarget || !ref.current) return;
        ref.current.showModal();
        onClose();
      }}
    >
      {children}
    </dialog>
  );
}

interface DialogProps {
  title: ReactNode;
  description?: ReactNode;
  onClose: () => void;
  children?: ReactNode;
  footer?: ReactNode;
  width?: number;
}

export function Dialog({ title, description, onClose, children, footer, width = 420 }: DialogProps) {
  const titleId = useId();
  return (
    <Modal className="dialog" aria-labelledby={titleId} style={{ width }} onClose={onClose}>
      <div className="dialog-head">
        <h2 id={titleId}>{title}</h2>
        {description && <p className="dialog-desc">{description}</p>}
      </div>
      {children && <div className="dialog-body">{children}</div>}
      {footer && <div className="dialog-foot">{footer}</div>}
    </Modal>
  );
}

/* ---------- Menu ---------- */

/** Popup list with arrow-key movement. Escape or a click outside closes it and returns focus. */
export function Menu({
  onClose,
  className = "",
  style,
  role = "menu",
  label,
  children,
}: {
  onClose: () => void;
  className?: string;
  style?: CSSProperties;
  role?: "menu" | "dialog";
  label: string;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const items = () =>
    Array.from(ref.current?.querySelectorAll<HTMLElement>("[role=menuitem]:not(:disabled), [role=option]") ?? []);
  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    const input = ref.current?.querySelector("input");
    (input ?? items()[0])?.focus();
    input?.select();
    return () => opener?.focus?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <>
      <div className="catcher" onMouseDown={onClose} />
      <div
        ref={ref}
        className={`menu ${className}`}
        style={style}
        role={role}
        aria-label={label}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing) return;
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            onClose();
          } else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !(e.target as Element).matches("select, input[type=number]")) {
            e.preventDefault();
            const list = items();
            const at = list.indexOf(document.activeElement as HTMLElement);
            list[at < 0 ? 0 : (at + (e.key === "ArrowDown" ? 1 : -1) + list.length) % list.length]?.focus();
          }
        }}
      >
        {children}
      </div>
    </>
  );
}

/** Detailed settings stay one click away. */
export function Disclosure({ label, open, children }: { label: ReactNode; open?: boolean; children: ReactNode }) {
  return (
    <details className="disclosure" open={open}>
      <summary>
        <Icon name="chevronRight" size={14} />
        {label}
      </summary>
      <div className="disclosure-body">{children}</div>
    </details>
  );
}

/* ---------- Reordering ---------- */

/**
 * Drag rows by a handle. Rows carry `data-index` inside a `[data-reorder]` list; `range` limits where a row may land.
 * The new order stays on screen until `onMove` settles, so the list never jumps back while saving.
 */
export function useReorder(
  onMove: (from: number, to: number) => Promise<unknown> | void,
  range: (from: number) => [number, number]
) {
  const [drag, setDrag] = useState<{ from: number; to: number; dy: number; size: number } | null>(null);

  const handle = (from: number) => ({
    onPointerDown: (e: PointerEvent<HTMLElement>) => {
      if (e.button !== 0 || drag) return;
      e.preventDefault();
      const grip = e.currentTarget;
      const list = grip.closest<HTMLElement>("[data-reorder]")!;
      const scroller = grip.closest<HTMLElement>("[data-scroll]") ?? list;
      const rows = Array.from(list.querySelectorAll<HTMLElement>("[data-index]"));
      const tops = new Map(rows.map((row) => [Number(row.dataset.index), row.getBoundingClientRect()]));
      const own = tops.get(from)!;
      const next = tops.get(from + 1) ?? tops.get(from - 1);
      const size = next ? Math.abs(next.top - own.top) : own.height;
      const [lo, hi] = range(from);
      const startY = e.clientY;
      const startScroll = scroller.scrollTop;
      let y = startY;
      let to = from;
      grip.setPointerCapture(e.pointerId);

      const update = () => {
        const dy = y - startY + scroller.scrollTop - startScroll;
        const middle = own.top + own.height / 2 + dy;
        to = lo;
        for (let i = lo; i <= hi; i++) {
          const r = tops.get(i);
          if (i !== from && r && r.top + r.height / 2 < middle) to = i < from ? i + 1 : i;
        }
        setDrag({ from, to, dy, size });
      };
      const timer = window.setInterval(() => {
        const box = scroller.getBoundingClientRect();
        const push = y < box.top + 48 ? -10 : y > box.bottom - 48 ? 10 : 0;
        if (push && scroller.scrollHeight > scroller.clientHeight) {
          scroller.scrollBy({ top: push, behavior: "instant" });
          update();
        }
      }, 16);
      const move = (ev: globalThis.PointerEvent) => {
        y = ev.clientY;
        update();
      };
      const finish = async (ev: globalThis.PointerEvent) => {
        window.clearInterval(timer);
        grip.removeEventListener("pointermove", move);
        grip.removeEventListener("pointerup", finish);
        grip.removeEventListener("pointercancel", finish);
        if (ev.type === "pointerup" && to !== from) {
          setDrag({ from, to, dy: 0, size });
          await onMove(from, to);
        }
        setDrag(null);
      };
      grip.addEventListener("pointermove", move);
      grip.addEventListener("pointerup", finish);
      grip.addEventListener("pointercancel", finish);
    },
    onKeyDown: async (e: KeyboardEvent<HTMLElement>) => {
      const step = e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
      if (!step) return;
      e.preventDefault();
      e.stopPropagation();
      const list = e.currentTarget.closest<HTMLElement>("[data-reorder]")!;
      const [lo, hi] = range(from);
      const to = from + step;
      if (to < lo || to > hi) return;
      await onMove(from, to);
      requestAnimationFrame(() => list.querySelector<HTMLElement>(`[data-index="${to}"] .grip`)?.focus());
    },
  });

  const shift = (index: number): CSSProperties | undefined => {
    if (!drag) return undefined;
    const { from, to, dy, size } = drag;
    if (index === from) return { transform: `translateY(${dy || (to - from) * size}px)`, zIndex: 3, transition: "none" };
    if (index > from && index <= to) return { transform: `translateY(${-size}px)` };
    if (index < from && index >= to) return { transform: `translateY(${size}px)` };
    return { transform: "translateY(0)" };
  };

  return { dragging: drag?.from ?? null, handle, shift };
}

/* ---------- Form primitives ---------- */

export function Field({
  label,
  hint,
  htmlFor,
  children,
  className = "",
}: {
  label: ReactNode;
  hint?: ReactNode;
  htmlFor?: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div className={`fld ${className}`}>
      <label className="fld-label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {hint && <div className="fld-hint">{hint}</div>}
    </div>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  disabled,
  id,
}: {
  checked: boolean;
  onChange: (value: boolean) => void;
  label?: ReactNode;
  disabled?: boolean;
  id?: string;
}) {
  return (
    <label className={`switch${disabled ? " disabled" : ""}`}>
      <input
        id={id}
        type="checkbox"
        role="switch"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span className="switch-track" aria-hidden="true">
        <span className="switch-thumb" />
      </span>
      {label && <span className="switch-label">{label}</span>}
    </label>
  );
}

export function Segmented<T extends string>({
  value,
  options,
  onChange,
  ariaLabel,
}: {
  value: T;
  options: Array<{ value: T; label: ReactNode; title?: string }>;
  onChange: (value: T) => void;
  ariaLabel?: string;
}) {
  return (
    <div
      className="segmented"
      role="radiogroup"
      aria-label={ariaLabel}
      style={{ "--n": options.length, "--i": options.findIndex((opt) => opt.value === value) } as CSSProperties}
    >
      {options.map((opt, i) => (
        <button
          key={opt.value}
          type="button"
          role="radio"
          aria-checked={value === opt.value}
          tabIndex={value === opt.value ? 0 : -1}
          title={opt.title}
          className={value === opt.value ? "on" : ""}
          onClick={() => onChange(opt.value)}
          onKeyDown={(e) => {
            const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
            if (!step) return;
            e.preventDefault();
            const next = (i + step + options.length) % options.length;
            (e.currentTarget.parentElement?.children[next] as HTMLElement | undefined)?.focus();
            onChange(options[next].value);
          }}
        >
          {opt.label}
        </button>
      ))}
    </div>
  );
}

export function StatusDot({ tone }: { tone: Tone }) {
  return <span className={`sdot ${tone}`} aria-hidden="true" />;
}

export function Icon({ name, size = 16 }: { name: IconName; size?: number }) {
  const d = ICON_PATHS[name];
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className="icon"
    >
      {d.map((p, i) => (
        <path key={i} d={p} />
      ))}
    </svg>
  );
}

const ICON_PATHS = {
  play: ["M7 4.5l12.5 7.5L7 19.5z"],
  pause: ["M8 5v14", "M16 5v14"],
  grip: ["M9 6h.01", "M15 6h.01", "M9 12h.01", "M15 12h.01", "M9 18h.01", "M15 18h.01"],
  history: ["M3 12a9 9 0 109-9 9.7 9.7 0 00-6.7 2.7L3 8", "M3 3v5h5", "M12 7v5l3.5 2"],
  chat: ["M21 12a8.5 8.5 0 01-12.4 7.6L3 21l1.4-5.6A8.5 8.5 0 1121 12z"],
  stop: ["M6 6h12v12H6z"],
  plus: ["M12 5v14", "M5 12h14"],
  x: ["M18 6L6 18", "M6 6l12 12"],
  check: ["M20 6L9 17l-5-5"],
  chevronDown: ["M6 9l6 6 6-6"],
  chevronUp: ["M18 15l-6-6-6 6"],
  chevronRight: ["M9 18l6-6-6-6"],
  more: ["M12 12h.01", "M19 12h.01", "M5 12h.01"],
  clock: ["M12 22a10 10 0 100-20 10 10 0 000 20z", "M12 6v6l4 2"],
  phone: ["M7 2h10a2 2 0 012 2v16a2 2 0 01-2 2H7a2 2 0 01-2-2V4a2 2 0 012-2z", "M11 18h2"],
  refresh: ["M23 4v6h-6", "M1 20v-6h6", "M3.5 9a9 9 0 0114.9-3.4L23 10", "M1 14l4.6 4.4A9 9 0 0020.5 15"],
  sparkles: ["M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z", "M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"],
  sliders: ["M21 4h-7", "M10 4H3", "M21 12h-9", "M8 12H3", "M21 20h-5", "M12 20H3", "M14 2v4", "M8 10v4", "M16 18v4"],
  gear: [
    "M12.2 2h-.4a2 2 0 00-2 2v.2a2 2 0 01-1 1.7l-.4.3a2 2 0 01-2 0l-.2-.1a2 2 0 00-2.7.7l-.2.4a2 2 0 00.7 2.7l.2.1a2 2 0 011 1.7v.6a2 2 0 01-1 1.7l-.2.1a2 2 0 00-.7 2.7l.2.4a2 2 0 002.7.7l.2-.1a2 2 0 012 0l.4.3a2 2 0 011 1.7v.2a2 2 0 002 2h.4a2 2 0 002-2v-.2a2 2 0 011-1.7l.4-.3a2 2 0 012 0l.2.1a2 2 0 002.7-.7l.2-.4a2 2 0 00-.7-2.7l-.2-.1a2 2 0 01-1-1.7v-.6a2 2 0 011-1.7l.2-.1a2 2 0 00.7-2.7l-.2-.4a2 2 0 00-2.7-.7l-.2.1a2 2 0 01-2 0l-.4-.3a2 2 0 01-1-1.7V4a2 2 0 00-2-2z",
    "M12 15a3 3 0 100-6 3 3 0 000 6z",
  ],
  sidebar: ["M5 4h14a2 2 0 012 2v12a2 2 0 01-2 2H5a2 2 0 01-2-2V6a2 2 0 012-2z", "M9 4v16"],
  tap: ["M9 9l5 12 1.8-5.2L21 14z", "M7.2 2.2L8 5.1", "M5.1 8L2.2 7.2", "M14 4.1L12 6", "M6 12l-1.9 2"],
  input: ["M5 4h1a3 3 0 013 3 3 3 0 013-3h1", "M13 20h-1a3 3 0 01-3-3 3 3 0 01-3 3H5", "M5 16H4a2 2 0 01-2-2v-4a2 2 0 012-2h1", "M13 8h7a2 2 0 012 2v4a2 2 0 01-2 2h-7", "M9 7v10"],
  open: ["M15 3h6v6", "M10 14L21 3", "M18 13v6a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h6"],
  power: ["M12 2v10", "M18.4 6.6a9 9 0 11-12.8 0"],
  user: ["M19 21v-2a4 4 0 00-4-4H9a4 4 0 00-4 4v2", "M12 11a4 4 0 100-8 4 4 0 000 8z"],
  swipe: ["M8 18l4 4 4-4", "M8 6l4-4 4 4", "M12 2v20"],
  skip: ["M5 5l9 7-9 7z", "M19 5v14"],
  undo: ["M9 14L4 9l5-5", "M4 9h10.5a5.5 5.5 0 010 11H11"],
  repeat: ["M17 2l4 4-4 4", "M3 11v-1a4 4 0 014-4h14", "M7 22l-4-4 4-4", "M21 13v1a4 4 0 01-4 4H3"],
  verify: ["M22 11.1V12a10 10 0 11-5.9-9.1", "M22 4L12 14l-3-3"],
  key: ["M15.5 7.5l3 3L22 7l-3-3", "M21 2l-9.6 9.6", "M7.5 21a5.5 5.5 0 100-11 5.5 5.5 0 000 11z"],
  branch: ["M16 3h5v5", "M8 3H3v5", "M12 22v-8.3a4 4 0 00-1.2-2.9L3 3", "M15 9l6-6"],
  file: ["M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z", "M14 2v6h6"],
  terminal: ["M4 17l6-6-6-6", "M12 19h8"],
  rotate: ["M1 4v6h6", "M3.5 15a9 9 0 102.1-9.4L1 10"],
  upload: ["M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4", "M17 8l-5-5-5 5", "M12 3v12"],
  shield: ["M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"],
  copy: ["M9 9h11v11H9z", "M5 15H4a1 1 0 01-1-1V4a1 1 0 011-1h10a1 1 0 011 1v1"],
  trash: ["M3 6h18", "M8 6V4h8v2", "M19 6l-1 14H6L5 6"],
  arrowUp: ["M12 19V5", "M5 12l7-7 7 7"],
  arrowDown: ["M12 5v14", "M19 12l-7 7-7-7"],
  bell: ["M18 8a6 6 0 00-12 0c0 7-3 9-3 9h18s-3-2-3-9", "M13.7 21a2 2 0 01-3.4 0"],
  search: ["M11 19a8 8 0 100-16 8 8 0 000 16z", "M21 21l-4.3-4.3"],
  layers: ["M12 2L2 7l10 5 10-5z", "M2 17l10 5 10-5", "M2 12l10 5 10-5"],
  edit: ["M12 20h9", "M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z"],
  alert: ["M10.3 3.9L1.8 18a2 2 0 001.7 3h17a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z", "M12 9v4", "M12 17h.01"],
} as const;

export type IconName = keyof typeof ICON_PATHS;
