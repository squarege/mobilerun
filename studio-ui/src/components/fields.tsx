import { useEffect, useId, useState } from "react";
import type { FieldMeta } from "../stepView";
import { Field, Icon, Switch } from "./ui";

export const SELECTOR_KINDS = { text: "文本", resource_id: "控件 ID", content_description: "描述" } as const;
type SelectorKind = keyof typeof SELECTOR_KINDS;

/** A control must match every row. `single` keeps it to one row, as branch conditions need. */
export function SelectorInput({
  id,
  label,
  value,
  single,
  onChange,
}: {
  id?: string;
  label: string;
  value: unknown;
  single?: boolean;
  onChange: (value: Record<string, string>) => void;
}) {
  const saved = Object.entries((value ?? {}) as Record<string, unknown>).map(([kind, text]) => [kind, String(text ?? "")]);
  const rows = saved.length ? saved : [["text", ""]];
  const free = Object.keys(SELECTOR_KINDS).filter((kind) => !rows.some(([used]) => used === kind));
  const commit = (next: string[][]) => onChange(Object.fromEntries(next));
  return (
    <>
      {rows.map(([kind, text], i) => (
        <div key={i} className="selector-input">
          <select
            className="inp"
            aria-label={`${label}：匹配方式`}
            value={kind}
            onChange={(e) => commit(rows.map((row, j) => (j === i ? [e.target.value, text] : row)))}
          >
            {Object.entries(SELECTOR_KINDS).map(([key, name]) => (
              <option key={key} value={key} disabled={key !== kind && !free.includes(key)}>
                {name}
              </option>
            ))}
          </select>
          <input
            id={i === 0 ? id : undefined}
            aria-label={i === 0 ? undefined : `${label}：${SELECTOR_KINDS[kind as SelectorKind]}`}
            className="inp"
            title={text}
            required
            value={text}
            onChange={(e) => commit(rows.map((row, j) => (j === i ? [kind, e.target.value] : row)))}
          />
          {rows.length > 1 && (
            <button type="button" className="icon-btn" title="移除" aria-label={`移除 ${SELECTOR_KINDS[kind as SelectorKind]} 条件`} onClick={() => commit(rows.filter((_, j) => j !== i))}>
              <Icon name="x" size={13} />
            </button>
          )}
        </div>
      ))}
      {!single && free.length > 0 && rows.every(([, text]) => text.trim()) && (
        <button type="button" className="linkish self-start" onClick={() => commit([...rows, [free[0], ""]])}>
          添加匹配条件
        </button>
      )}
    </>
  );
}

function TagsInput({ id, value, onChange }: { id: string; value: string[]; onChange: (value: string[]) => void }) {
  const [pending, setPending] = useState("");
  const add = () => {
    const text = pending.trim();
    setPending("");
    if (text && !value.includes(text)) onChange([...value, text]);
  };
  return (
    <div className="tags-input">
      {value.map((item) => (
        <span key={item} className="tag">
          {item}
          {value.length > 1 && (
            <button type="button" aria-label={`移除 ${item}`} onClick={() => onChange(value.filter((v) => v !== item))}>
              <Icon name="x" size={12} />
            </button>
          )}
        </span>
      ))}
      <input
        id={id}
        placeholder="添加，回车确认"
        value={pending}
        onChange={(e) => setPending(e.target.value)}
        onBlur={add}
        onKeyDown={(e) => {
          if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
          e.preventDefault();
          add();
        }}
      />
    </div>
  );
}

function JsonInput({
  id,
  value,
  onChange,
  onValidity,
}: {
  id: string;
  value: unknown;
  onChange: (value: unknown) => void;
  onValidity: (ok: boolean) => void;
}) {
  const [text, setText] = useState(() => (value == null ? "" : JSON.stringify(value, null, 2)));
  const [broken, setBroken] = useState(false);
  return (
    <>
      <textarea
        id={id}
        className={`inp mono${broken ? " invalid" : ""}`}
        rows={Math.min(10, Math.max(2, text.split("\n").length))}
        spellCheck={false}
        aria-invalid={broken}
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          try {
            onChange(e.target.value.trim() ? JSON.parse(e.target.value) : null);
            setBroken(false);
            onValidity(true);
          } catch {
            setBroken(true);
            onValidity(false);
          }
        }}
      />
      {broken && <div className="fld-error">JSON 格式不正确，修正后才能保存</div>}
    </>
  );
}

/** Keeps what is being typed; only a number in range takes effect, and one above `max` counts as `max`. */
export function SecondsInput({
  value,
  onChange,
  id,
  min = 1,
  max = Infinity,
  step,
}: {
  value: number;
  onChange: (v: number) => void;
  id?: string;
  min?: number;
  max?: number;
  step?: number;
}) {
  const [text, setText] = useState(String(value));
  useEffect(() => setText((prev) => (Number(prev) === value ? prev : String(value))), [value]);
  return (
    <input
      id={id}
      type="number"
      className="inp"
      min={min}
      max={max === Infinity ? undefined : max}
      step={step}
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        if (Number(e.target.value) >= min) onChange(Math.min(max, Number(e.target.value)));
      }}
      onBlur={() => setText(String(value))}
    />
  );
}

/** One editable parameter. `kind` picks the control; the value keeps the type it has in macro.json. */
export function ValueField({
  meta,
  value,
  onChange,
  onValidity,
}: {
  meta: FieldMeta;
  value: unknown;
  onChange: (value: unknown) => void;
  onValidity: (ok: boolean) => void;
}) {
  const id = useId();
  const { label, hint, kind } = meta;
  const shown = value ?? meta.fallback;

  if (kind === "bool") {
    return (
      <div className="fld fld-row">
        <span>
          <label className="fld-label" htmlFor={id}>{label}</label>
          {hint && <span className="fld-hint">{hint}</span>}
        </span>
        <Switch id={id} checked={Boolean(shown)} onChange={onChange} />
      </div>
    );
  }
  let control;
  if (kind === "number") {
    control = (
      <input
        id={id}
        type="number"
        className="inp"
        step="any"
        min={meta.min}
        max={meta.max}
        value={shown == null ? "" : String(shown)}
        onChange={(e) => {
          onChange(e.target.value === "" ? null : Number(e.target.value));
          onValidity(e.target.validity.valid);
        }}
      />
    );
  } else if (kind === "choice") {
    control = (
      <select id={id} className="inp" value={String(shown ?? "")} onChange={(e) => onChange(e.target.value)}>
        {meta.options!.map(([key, name]) => (
          <option key={key} value={key}>
            {name}
          </option>
        ))}
      </select>
    );
  } else if (kind === "selector") {
    control = (
      <SelectorInput
        id={id}
        label={label}
        value={shown}
        onChange={(next) => {
          onChange(next);
          onValidity(Object.values(next).every((text) => text.trim()));
        }}
      />
    );
  } else if (kind === "list") {
    control = <TagsInput id={id} value={(shown as string[] | undefined) ?? []} onChange={onChange} />;
  } else if (kind === "lines") {
    control = (
      <textarea
        id={id}
        className="inp"
        rows={3}
        value={((shown as string[] | undefined) ?? []).join("\n")}
        onChange={(e) => onChange(e.target.value ? e.target.value.split("\n") : null)}
      />
    );
  } else if (kind === "json") {
    control = <JsonInput id={id} value={shown} onChange={onChange} onValidity={onValidity} />;
  } else if (kind === "area") {
    control = <textarea id={id} className="inp" rows={2} value={String(shown ?? "")} onChange={(e) => onChange(e.target.value)} />;
  } else {
    control = <input id={id} className="inp" value={String(shown ?? "")} onChange={(e) => onChange(e.target.value)} />;
  }
  return (
    <Field label={label} hint={hint} htmlFor={id}>
      {control}
    </Field>
  );
}

/** The same parameter on a read-only version. */
export function ReadValue({ meta, value }: { meta: FieldMeta; value: unknown }) {
  const shown = value ?? meta.fallback;
  if (shown == null || shown === "") return <>未设置</>;
  if (typeof shown === "boolean") return <>{shown ? "是" : "否"}</>;
  if (meta.kind === "choice") return <>{meta.options?.find(([key]) => key === shown)?.[1] ?? String(shown)}</>;
  if (meta.kind === "selector") {
    return (
      <>
        {Object.entries(shown as Record<string, unknown>).map(([kind, text]) => (
          <div key={kind}>
            {SELECTOR_KINDS[kind as SelectorKind]} {String(text)}
          </div>
        ))}
      </>
    );
  }
  if (meta.kind === "list") return <>{(shown as string[]).join("、")}</>;
  if (meta.kind === "lines") return <span className="pre-line">{(shown as string[]).join("\n")}</span>;
  if (typeof shown === "object") return <pre className="code">{JSON.stringify(shown, null, 2)}</pre>;
  return <>{String(shown)}</>;
}
