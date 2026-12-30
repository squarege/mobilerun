import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { loadScreen, nextPlayed, PACE, savedPace, savePace } from "../playback";
import { viewStep } from "../stepView";
import type { RunStepEvidence, StepCard } from "../types";
import { SecondsInput } from "./fields";
import { Icon, Menu, Segmented } from "./ui";

export interface Shot {
  phase: string;
  url: string;
}

const PHASES: Record<string, string> = {
  pre: "执行前",
  branch: "判断条件时",
  divergence: "偏离时",
  recovery: "AI 操作后",
  "manual-review": "停下待核对时",
  post: "执行后",
};
export const phaseLabel = (phase: string) => PHASES[phase] ?? phase;

export function shotsOf(evidence: RunStepEvidence | undefined, url: (path: string) => string): Shot[] {
  // The server lists them as they were taken: a step that went off course is seen "before" only once it is back.
  return Object.entries(evidence?.screenshots ?? {}).map(([phase, path]) => ({ phase, url: url(path) }));
}

/** Where the step touches the screen. Only recorded coordinates are drawn; selectors resolve at run time. */
function touchOf(step: StepCard | null): { x: number; y: number; toX?: number; toY?: number } | null {
  const a = step?.action ?? {};
  const [x, y] = step?.action_type === "swipe" ? [a.start_x, a.start_y] : step?.action_type === "tap" ? [a.x, a.y] : [];
  if (typeof x !== "number" || typeof y !== "number") return null;
  return typeof a.end_x === "number" && typeof a.end_y === "number" ? { x, y, toX: a.end_x, toY: a.end_y } : { x, y };
}

/** A new screen fades in over the old one, which stays put underneath: nothing dims, jumps or goes blank between them. */
function Phone({ shot, step }: { shot: Shot; step: StepCard | null }) {
  const [size, setSize] = useState({ w: 1080, h: 2400 });
  const next = { url: shot.url, label: `第 ${(step?.index ?? 0) + 1} 步${phaseLabel(shot.phase)}的手机画面`, touch: shot.phase === "pre" ? touchOf(step) : null };
  const [layers, setLayers] = useState([next]);
  const shown = layers[layers.length - 1].url;

  useEffect(() => {
    if (shown === shot.url) return;
    let current = true;
    void loadScreen(shot.url).then(() => {
      // Two stay underneath: when steps pass quickly, the newer one may not have painted yet.
      if (current) setLayers((prev) => [...prev.slice(-2).filter((layer) => layer.url !== next.url), next]);
    });
    return () => {
      current = false;
    };
    // `next` only describes this url.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shot.url, shown]);

  return (
    <figure className="phone" style={{ "--ratio": size.w / size.h } as CSSProperties}>
      <a href={shot.url} target="_blank" rel="noreferrer" title="查看原图">
        {layers.map((layer, i) => {
          const top = i === layers.length - 1;
          const { url, label, touch } = layer.url === shot.url ? next : layer;
          return (
            <div key={url} className={`screen${top && i > 0 ? " fade-in" : ""}`} aria-hidden={!top}>
              <img src={url} alt={label} onLoad={(e) => setSize({ w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight })} />
              {touch && (
                <svg className="touch" viewBox={`0 0 ${size.w} ${size.h}`} aria-hidden="true">
                  {touch.toX != null && <line x1={touch.x} y1={touch.y} x2={touch.toX} y2={touch.toY} />}
                  <circle className="touch-wave" cx={touch.x} cy={touch.y} r={size.w * 0.075} />
                  <circle className="touch-dot" cx={touch.x} cy={touch.y} r={size.w * 0.032} />
                </svg>
              )}
            </div>
          );
        })}
      </a>
    </figure>
  );
}

interface StageProps {
  step: StepCard | null;
  shots: Shot[];
  empty: ReactNode;
}

/** Compose view: what the step saw last time and what it left behind, side by side. */
export function ScreenPreview({ step, shots, empty, source }: StageProps & { source: string }) {
  const pair = shots.length > 1 ? [shots.find((s) => s.phase === "pre") ?? shots[0], shots[shots.length - 1]] : shots;
  return (
    <section className="stage" aria-label="手机画面">
      <div className="stage-floor" style={{ "--count": Math.max(1, pair.length) } as CSSProperties}>
        {pair.length ? (
          pair.map((shot) => (
            <div key={shot.phase} className="stage-shot">
              <Phone shot={shot} step={step} />
              <span>{phaseLabel(shot.phase)}</span>
            </div>
          ))
        ) : (
          <div className="stage-empty">{empty}</div>
        )}
      </div>
      {pair.length > 0 && <footer className="stage-foot muted-text">{source}</footer>}
    </section>
  );
}

interface ReplayProps {
  steps: StepCard[];
  shotsAt: (index: number) => Shot[];
  empty: ReactNode;
  count: number;
  index: number | null;
  /** One colour per step, for the ticks under the scrubber. */
  tones: string[];
  onSeek: (index: number) => void;
  live: boolean;
  following: boolean;
  onFollow: () => void;
}

/** Screens to have ready ahead of the one playing. */
const AHEAD = 3;

/** Run view: one phone that plays the run back, with the whole run under a scrubber. */
export function RunReplay({ steps, shotsAt, empty, count, index, tones, onSeek, live, following, onFollow }: ReplayProps) {
  const [playing, setPlaying] = useState(false);
  const [pace, setPace] = useState(savedPace);
  const [settingPace, setSettingPace] = useState(false);
  const [pick, setPick] = useState<{ at: number; frame: number } | null>(null);
  const at = index ?? 0;
  const step = steps[at] ?? null;
  const shots = shotsAt(at);
  const nextAt = nextPlayed(tones, at);

  // Opened by hand, a step shows what it was about to act on. The newest screen matters more while running or after a
  // failure. Playing needs only the last screen of each step: the next one starts from it.
  const end = Math.max(0, shots.length - 1);
  const frame = Math.min(end, pick?.at === at ? pick.frame : playing || live || tones[at] === "danger" ? end : 0);
  const shot = shots[frame];

  // Some steps have no screenshot, or not yet. Keep the last one up instead of blinking to an empty phone.
  const seen = useRef<{ shot: Shot; step: StepCard | null } | null>(null);
  useEffect(() => {
    if (shot) seen.current = { shot, step };
  }, [shot, step]);
  const shown = shot ? { shot, step } : playing || (live && following) ? seen.current : null;

  const soon = shots.map((s) => s.url);
  for (let i = nextAt, n = 0; i >= 0 && n < (playing ? AHEAD : 1); i = nextPlayed(tones, i), n++) {
    soon.push(...shotsAt(i).slice(playing ? -1 : 0).map((s) => s.url));
  }
  const ahead = soon.join("|");
  useEffect(() => {
    for (const url of ahead.split("|")) if (url) void loadScreen(url);
  }, [ahead]);

  // The step moves on only once its screen is ready, so the list, the caption and the phone change together.
  const upNext = (frame < end ? shots : shotsAt(nextAt)).at(-1)?.url;
  useEffect(() => {
    if (!playing) return;
    if (frame >= end && nextAt < 0) {
      setPick({ at, frame });
      setPlaying(false);
      return;
    }
    let current = true;
    const beat = new Promise((done) => window.setTimeout(done, pace * 1000));
    void Promise.all([beat, upNext && loadScreen(upNext)]).then(() => {
      if (!current) return;
      if (frame < end) setPick({ at, frame: end });
      else onSeek(nextAt);
    });
    return () => {
      current = false;
    };
  }, [playing, pace, at, frame, end, nextAt, upNext, onSeek]);

  const toggle = () => {
    const over = !playing && frame >= end && nextAt < 0;
    const from = over ? { at: nextPlayed(tones, -1), frame: 0 } : { at, frame };
    setPick(from);
    if (over) onSeek(from.at);
    setPlaying(!playing);
  };

  return (
    <section className="stage is-replay" aria-label="运行画面">
      <div className="stage-floor" style={{ "--count": 1 } as CSSProperties}>
        {shown ? <Phone shot={shown.shot} step={shown.step} /> : <div className="stage-empty">{empty}</div>}
      </div>
      <div className="stage-phase">
        {live && tones[at] === "live" ? (
          <span><span className="sdot live" /> 执行中</span>
        ) : playing ? (
          <span className="stage-caption">{step && viewStep(step).title}</span>
        ) : shots.length > 1 ? (
          <Segmented
            ariaLabel="画面时刻"
            value={shot.phase}
            onChange={(phase) => setPick({ at, frame: shots.findIndex((s) => s.phase === phase) })}
            options={shots.map((s) => ({ value: s.phase, label: phaseLabel(s.phase) }))}
          />
        ) : (
          shot && <span>{phaseLabel(shot.phase)}</span>
        )}
      </div>
      {count > 0 && nextPlayed(tones, -1) >= 0 && (
        <footer className="stage-foot scrub">
          {live ? (
            <button type="button" className={`btn sm follow${following ? " on" : ""}`} aria-pressed={following} onClick={onFollow}>
              <span className="sdot live" /> {following ? "正在跟随" : "回到实时"}
            </button>
          ) : (
            <button
              type="button"
              className="icon-btn play"
              aria-label={playing ? "暂停回放" : "连续回放"}
              title={playing ? "暂停回放" : "连续回放"}
              onClick={toggle}
            >
              <Icon name={playing ? "pause" : "play"} size={15} />
            </button>
          )}
          <div className="scrubber" style={{ "--at": (at + 0.5) / count } as CSSProperties}>
            <div className="ticks" aria-hidden="true">
              {tones.map((tone, i) => (
                <i key={i} className={tone} />
              ))}
            </div>
            <span className={`playhead ${tones[at]}`} aria-hidden="true" />
            <input
              type="range"
              min={1}
              max={count}
              value={at + 1}
              aria-label="回放位置"
              aria-valuetext={`第 ${at + 1} 步，共 ${count} 步`}
              onChange={(e) => {
                setPlaying(false);
                onSeek(Number(e.target.value) - 1);
              }}
            />
          </div>
          <span className="scrub-at">
            <strong>{at + 1}</strong> / {count}
          </span>
          {!live && (
            <div className="menu-anchor">
              <button
                type="button"
                className="icon-btn"
                aria-label="回放设置"
                title={`回放设置：每步 ${pace} 秒`}
                aria-haspopup="dialog"
                aria-expanded={settingPace}
                onClick={() => setSettingPace(true)}
              >
                <Icon name="gear" size={15} />
              </button>
              {settingPace && (
                <Menu className="menu-right menu-up" role="dialog" label="回放设置" onClose={() => setSettingPace(false)}>
                  <form
                    className="pace"
                    noValidate
                    onSubmit={(e) => {
                      e.preventDefault();
                      setSettingPace(false);
                    }}
                  >
                    <span>
                      <label className="fld-label" htmlFor="playback-pace">每步间隔（秒）</label>
                      <span className="fld-hint">可填 {PACE.min} 到 {PACE.max}</span>
                    </span>
                    <SecondsInput
                      id="playback-pace"
                      {...PACE}
                      value={pace}
                      onChange={(seconds) => {
                        setPace(seconds);
                        savePace(seconds);
                      }}
                    />
                  </form>
                </Menu>
              )}
            </div>
          )}
        </footer>
      )}
    </section>
  );
}
