import { useEffect, useRef, useState } from "react";
import type { AgentProposalResponse } from "../types";
import { Icon } from "./ui";

export interface ChatItem {
  id: string;
  role: "user" | "agent";
  text: string;
  proposal?: AgentProposalResponse;
  applied?: boolean;
  discarded?: boolean;
}

const SUGGESTIONS = [
  "加上允许状态「待取件」，超时改成 15 秒，刷新 2 次",
  "在当前步骤后面插入一个检查核对项，允许「已生效」「已完成」",
];

/** Sits under the steps it changes. A proposal is previewed on the track before anything is written. */
export function AgentDock({
  items,
  target,
  thinking,
  busy,
  onSend,
  onApply,
  onDiscard,
}: {
  items: ChatItem[];
  /** What the request applies to, in words. */
  target: string;
  thinking: boolean;
  busy: boolean;
  onSend: (prompt: string) => Promise<void>;
  onApply: (chatId: string, proposal: AgentProposalResponse) => Promise<void>;
  onDiscard: (chatId: string) => void;
}) {
  const [input, setInput] = useState("");
  const [open, setOpen] = useState(false);
  const listRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
  }, [items.length, thinking, open]);

  const send = async () => {
    const text = input.trim();
    if (!text || busy) return;
    setInput("");
    setOpen(true);
    await onSend(text);
  };

  return (
    <section
      className={`agent-dock${open ? " is-open" : ""}`}
      aria-label="用 Agent 修改"
      onKeyDown={(e) => {
        if (e.key === "Escape" && !e.nativeEvent.isComposing) setOpen(false);
      }}
    >
      {open && (
        <>
          <header className="agent-head">
            <span>先生成预览并标在步骤上，应用后才写入草稿</span>
            <button type="button" className="icon-btn" title="收起" aria-label="收起对话" onClick={() => setOpen(false)}>
              <Icon name="chevronDown" size={15} />
            </button>
          </header>
          <div className="agent-chat" ref={listRef} aria-live="polite">
            {!items.length &&
              SUGGESTIONS.map((s) => (
                <button
                  key={s}
                  type="button"
                  className="suggest"
                  onClick={() => {
                    setInput(s);
                    inputRef.current?.focus();
                  }}
                >
                  {s}
                </button>
              ))}
            {items.map((item) => {
              const p = item.proposal;
              return (
                <div key={item.id} className={`msg ${item.role}`}>
                  {p && p.status !== "proposal" && (
                    <p className={`msg-kind ${p.status}`}>
                      {p.status === "rejected" ? `已拦截 · ${p.guardrail_code || "安全护栏"}` : "需要补充信息"}
                    </p>
                  )}
                  <p className="msg-text">{item.text}</p>
                  {p?.status === "proposal" && p.diff && <p className="msg-diff">{p.diff.summary}</p>}
                  {p?.status === "proposal" && !item.applied && !item.discarded && (
                    <div className="msg-actions">
                      <button type="button" className="btn btn-primary sm" disabled={busy} onClick={() => onApply(item.id, p)}>
                        应用到草稿
                      </button>
                      <button type="button" className="btn btn-plain sm" onClick={() => onDiscard(item.id)}>
                        放弃
                      </button>
                    </div>
                  )}
                  {item.applied && <p className="msg-state ok"><Icon name="check" size={12} /> 已应用</p>}
                  {item.discarded && <p className="msg-state">已放弃</p>}
                </div>
              );
            })}
            {thinking && <p className="msg agent thinking">正在生成预览…</p>}
          </div>
        </>
      )}
      <div className="agent-box">
        <Icon name="sparkles" size={16} />
        <textarea
          ref={inputRef}
          rows={1}
          name="agent-prompt"
          aria-label="描述你想怎么改"
          placeholder={`描述怎么改${target}`}
          value={input}
          onFocus={() => setOpen(true)}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void send();
            }
          }}
        />
        <button type="button" className="icon-btn send" title="发送 (Enter)" aria-label="发送" disabled={busy || !input.trim()} onClick={send}>
          <Icon name="arrowUp" size={16} />
        </button>
      </div>
    </section>
  );
}
