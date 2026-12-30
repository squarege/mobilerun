import type { ReactNode } from "react";
import { formatDuration, recoveryStatus } from "../runs";
import { viewAction } from "../stepView";
import type { RecoveryEvent, RecoverySession } from "../types";
import { Elapsed } from "./RunPanel";
import { Icon, type IconName } from "./ui";

function Entry({ icon, tone, title, aside, children }: { icon: IconName; tone?: string; title: string; aside?: ReactNode; children?: ReactNode }) {
  return (
    <li className={tone}>
      <span className="rec-mark"><Icon name={icon} size={13} /></span>
      <div>
        <p className="rec-title">
          <strong>{title}</strong>
          {aside && <span className="muted-text">{aside}</span>}
        </p>
        {children}
      </div>
    </li>
  );
}

function Screens({ event, url }: { event: Extract<RecoveryEvent, { type: "action" }>; url: (path: string) => string }) {
  const shots = [["操作前", event.before], ["操作后", event.after]].filter((shot): shot is [string, string] => Boolean(shot[1]));
  if (!shots.length) return null;
  return (
    <div className="rec-shots">
      {shots.map(([label, path]) => (
        <a key={label} href={url(path)} target="_blank" rel="noreferrer" title="查看原图">
          <img src={url(path)} alt={`AI ${label}的手机画面`} />
          <span>{label}</span>
        </a>
      ))}
    </div>
  );
}

interface Props {
  recovery: RecoverySession;
  live: boolean;
  url: (path: string) => string;
}

/** What the recovery AI saw, decided and did, and how code checked it before the macro went on. */
export function RecoveryTimeline({ recovery, live, url }: Props) {
  const { observed, events, started_at, finished_at } = recovery;
  const running = live && recovery.status === "RUNNING";
  const status = recoveryStatus(recovery, live);
  const lastDecision = events.findLast((e) => e.type === "decision");
  return (
    <section className="recovery" aria-label="AI 恢复过程">
      <header>
        <Icon name="sparkles" />
        <strong>AI 恢复</strong>
        <span className={`badge ${status.tone}`}>{status.text}</span>
        <span className="muted-text">
          {running ? <Elapsed from={started_at} /> : finished_at && formatDuration(finished_at - started_at)}
          {recovery.llm_calls > 0 && ` · 模型 ${recovery.llm_calls} 次`}
        </span>
      </header>
      <ol aria-live={running ? "polite" : "off"}>
        <Entry icon="alert" tone="warn" title="发现异常">{recovery.trigger && <p>{recovery.trigger}</p>}</Entry>
        <Entry icon="search" title="读取现场">
          <p>
            当前页面 {observed.nodes} 个控件，流程 {observed.steps} 个步骤的意图
            {observed.lessons > 0 && `，${observed.lessons} 条历史恢复经验`}
          </p>
        </Entry>
        {events.map((event, i) => {
          if (event.type === "decision") {
            return (
              <Entry key={i} icon="sparkles" tone="info" title="AI 判断" aside={event.seconds != null && `${event.seconds.toFixed(1)} 秒`}>
                <p>{event.reason ?? (running ? "正在分析…" : "没有得到模型回复")}</p>
              </Entry>
            );
          }
          if (event.type === "action") {
            const result = event.success == null ? (running ? "执行中" : "未完成") : event.success ? "已执行" : "未成功";
            return (
              <Entry key={i} icon={viewAction(event.action).icon} tone={event.success === false ? "danger" : "info"} title="AI 操作" aside={result}>
                <p>{viewAction(event.action).title}</p>
                <Screens event={event} url={url} />
              </Entry>
            );
          }
          if (event.type === "rejected") {
            return (
              <Entry key={i} icon="shield" tone="warn" title="护栏拦截">
                <p>{viewAction(event.action).title}</p>
                <p className="muted-text">{event.reason}</p>
              </Entry>
            );
          }
          return (
            <Entry key={i} icon="verify" tone={event.success ? "ok" : "danger"} title={event.success ? "代码核验通过" : "代码核验未通过"}>
              <p>{event.success ? `交回主流程，从第 ${recovery.index + (event.completed_step ? 2 : 1)} 步继续` : event.reason}</p>
            </Entry>
          );
        })}
        {status.tone === "danger" && (
          <Entry icon="stop" tone="danger" title={status.text}>
            {recovery.reason !== lastDecision?.reason && <p>{recovery.reason}</p>}
          </Entry>
        )}
        {recovery.lesson_saved && <Entry icon="history" title="经验已保存"><p>下次遇到同样的问题会提供给 AI 参考</p></Entry>}
      </ol>
    </section>
  );
}
