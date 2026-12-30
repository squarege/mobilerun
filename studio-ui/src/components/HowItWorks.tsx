import { useEffect, useState, type CSSProperties } from "react";
import { Icon, Modal, Segmented, type IconName } from "./ui";

type NodeId = "define" | "start" | "engine" | "phone" | "ai" | "record";
type SceneId = "run" | "recover" | "improve";

interface Screen {
  quantity: number;
  popup?: boolean;
  done?: boolean;
  touch?: "buy" | "quantity" | "close";
}

interface Beat {
  at: NodeId;
  /** The wire that lights up, as "from>to". */
  via?: string;
  tone?: "warn" | "ok";
  text: string;
  /** What the phone shows from this beat on. */
  phone?: Screen;
  /** How far the engine's steps have come. */
  step?: number;
}

const NODES: Record<NodeId, { icon: IconName; title: string; sub: string; box: [number, number, number, number]; more: string; made: string[] }> = {
  define: {
    icon: "layers", title: "定义", sub: "步骤存为 JSON", box: [0, 40, 168, 76],
    more: "工作流是一个 JSON 文件，可在 Studio 中编辑，发布后锁定为一个版本。", made: ["macro.json", "workflow.json"],
  },
  start: {
    icon: "play", title: "启动", sub: "手动或定时触发", box: [232, 40, 176, 76],
    more: "通过 Studio、定时任务或命令行触发，三种方式运行同一套流程。", made: ["Studio", "schedules.yaml", "CLI"],
  },
  engine: {
    icon: "terminal", title: "执行", sub: "Python 引擎", box: [472, 28, 192, 100],
    more: "引擎先核对画面再操作，按顺序逐步执行。下单和撤单这类点击只执行一次，绝不重复。", made: ["MacroPlayer"],
  },
  phone: {
    icon: "phone", title: "Android 手机", sub: "", box: [792, 12, 176, 380],
    more: "实际运行的 App。引擎通过 ADB 和手机上的 Portal 读取画面、点击和输入。", made: ["ADB", "Portal"],
  },
  ai: {
    icon: "sparkles", title: "AI 恢复", sub: "只修复当前步骤", box: [472, 276, 192, 100],
    more: "读取画面，每次选择一个安全操作。默认每次最多 20 次操作、5 分钟，修复结果由代码校验。", made: ["LlamaIndex"],
  },
  record: {
    icon: "history", title: "记录", sub: "日志、截图、报告", box: [232, 288, 176, 76],
    more: "每次运行都单独留存。发现的问题会转为新草稿，经人工审核后发布。", made: ["journal.jsonl", "HTML 报告"],
  },
};

/** Drawn on the same 968 × 404 stage as the boxes above. `head` is the arrow tip and the way it points, in degrees. */
const WIRES: Array<{ id: string; d: string; head: [number, number, number]; label?: string[]; at?: [number, number, "start" | "middle" | "end"] }> = [
  { id: "define>start", d: "M174 78H220", head: [226, 78, 0] },
  { id: "start>engine", d: "M414 78H460", head: [466, 78, 0] },
  { id: "engine>phone", d: "M670 62H780", head: [786, 62, 0], label: ["点击、输入"], at: [727, 50, "middle"] },
  { id: "phone>engine", d: "M786 94H676", head: [670, 94, 180], label: ["读取画面"], at: [729, 114, "middle"] },
  { id: "engine>ai", d: "M544 134V264", head: [544, 270, 90], label: ["画面不符", "交给 AI"], at: [532, 212, "end"] },
  { id: "ai>engine", d: "M592 270V140", head: [592, 134, -90], label: ["代码校验", "通过后继续"], at: [604, 212, "start"] },
  { id: "ai>phone", d: "M670 326H780", head: [786, 326, 0], label: ["安全操作"], at: [727, 314, "middle"] },
  { id: "engine>record", d: "M500 134V146Q500 162 484 162H336Q320 162 320 178V276", head: [320, 282, 90], label: ["留下证据"], at: [410, 152, "middle"] },
  { id: "record>define", d: "M226 326H100Q84 326 84 310V128", head: [84, 122, -90], label: ["转为新草稿", "人工审核后发布"], at: [96, 212, "start"] },
];

const BUY: Screen = { quantity: 100 };
const SCENES: Record<SceneId, { label: string; headline: string; beats: Beat[] }> = {
  run: {
    label: "正常运行",
    headline: "一切顺利时，全程不用 AI",
    beats: [
      { at: "define", text: "步骤写在 JSON 文件里", phone: BUY, step: 0 },
      { at: "start", via: "define>start", text: "从 Studio、定时任务或命令行启动", step: 0 },
      { at: "engine", via: "start>engine", text: "Python 引擎按顺序逐步执行", step: 1 },
      { at: "engine", via: "phone>engine", text: "每一步先读取画面，确认是预期的页面", step: 2 },
      { at: "phone", via: "engine>phone", text: "画面符合，才点击或输入", phone: { ...BUY, touch: "buy" }, step: 3 },
      { at: "record", via: "engine>record", text: "保存日志、截图和运行报告", phone: { ...BUY, done: true }, step: 5 },
    ],
  },
  recover: {
    label: "AI 恢复",
    headline: "画面不对时，AI 只修这一步",
    beats: [
      { at: "phone", via: "engine>phone", text: "流程点击“买入”，委托 300 股", phone: { quantity: 300, touch: "buy" }, step: 3 },
      { at: "engine", via: "phone>engine", tone: "warn", text: "App 提示资金不足，画面不符合预期", phone: { quantity: 300, popup: true }, step: 3 },
      { at: "ai", via: "engine>ai", tone: "warn", text: "引擎停在这一步，请 AI 处理", step: 3 },
      { at: "phone", via: "ai>phone", text: "AI 关闭弹窗", phone: { quantity: 300, popup: true, touch: "close" }, step: 3 },
      { at: "phone", via: "ai>phone", text: "AI 把数量改为 100 股", phone: { quantity: 100, touch: "quantity" }, step: 3 },
      { at: "engine", via: "ai>engine", tone: "ok", text: "代码校验：数量减少，资金足够，价格不变", phone: BUY, step: 3 },
      { at: "phone", via: "engine>phone", text: "由流程再次点击“买入”，AI 绝不下单", phone: { ...BUY, touch: "buy" }, step: 4 },
      { at: "record", via: "engine>record", text: "恢复过程的每一步都有记录", phone: { ...BUY, done: true }, step: 5 },
    ],
  },
  improve: {
    label: "持续改进",
    headline: "AI 提出修改，由人决定发布",
    beats: [
      { at: "record", via: "engine>record", text: "每次运行都留下完整证据", phone: { ...BUY, done: true }, step: 5 },
      { at: "ai", text: "AI 分析失败的运行，写出修复方案", step: 5 },
      { at: "define", via: "record>define", text: "修复方案成为一份新草稿", step: 0 },
      { at: "define", tone: "ok", text: "人工审核并发布后才会生效", phone: BUY, step: 0 },
      { at: "start", via: "define>start", text: "下一次运行就用新版本", step: 0 },
    ],
  },
};

const BEAT_MS = 2600;
const stillPreferred = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/** The whole system on one stage. A sample run moves through it; any part can be opened for detail. */
export function HowItWorks({ model, onClose }: { model: string | null | undefined; onClose: () => void }) {
  const [scene, setScene] = useState<SceneId>("run");
  const [at, setAt] = useState(0);
  const [playing, setPlaying] = useState(() => !stillPreferred());
  const [picked, setPicked] = useState<NodeId | null>(null);
  const [hovered, setHovered] = useState<NodeId | null>(null);
  const { headline, beats } = SCENES[scene];
  const beat = beats[at];
  const phone = beats.slice(0, at + 1).findLast((b) => b.phone)?.phone ?? BUY;
  const focus = hovered ?? picked;
  const aiWorks = beat.via === "ai>phone";

  useEffect(() => {
    if (!playing) return;
    const timer = window.setTimeout(() => setAt((at + 1) % beats.length), BEAT_MS);
    return () => window.clearTimeout(timer);
  }, [playing, at, beats]);

  const show = (index: number) => {
    setPicked(null);
    setPlaying(false);
    setAt(index);
  };
  const pick = (id: NodeId) => {
    setPlaying(false);
    setPicked(picked === id ? null : id);
  };
  const nodeProps = (id: NodeId) => {
    const [left, top, width, height] = NODES[id].box;
    return {
      type: "button" as const,
      className: `how-node is-${id}${!picked && (beat.at === id || (id === "ai" && aiWorks)) ? ` on ${beat.tone ?? ""}` : ""}${picked === id ? " picked" : ""}`,
      style: { left, top, width, height } as CSSProperties,
      "aria-pressed": picked === id,
      onClick: () => pick(id),
      onPointerEnter: () => setHovered(id),
      onPointerLeave: () => setHovered(null),
    };
  };

  return (
    <Modal className="how" aria-labelledby="how-title" onClose={onClose}>
      <header className="how-head">
        <h2 id="how-title">Mobilerun 工作原理</h2>
        <Segmented
          ariaLabel="演示场景"
          value={scene}
          onChange={(id) => {
            setScene(id);
            setAt(0);
            setPicked(null);
            setPlaying(!stillPreferred());
          }}
          options={(Object.keys(SCENES) as SceneId[]).map((id) => ({ value: id, label: SCENES[id].label }))}
        />
        <button type="button" className="icon-btn" title="关闭" aria-label="关闭" onClick={onClose}>
          <Icon name="x" size={16} />
        </button>
      </header>

      <p className="how-headline" key={headline}>{headline}</p>

      <div className="how-scroll">
        <div className="how-stage">
          <svg className="how-wires" viewBox="0 0 968 404" aria-hidden="true">
            {WIRES.map(({ id, d, head: [x, y, turn], label, at: spot }, i) => {
              const on = !picked && beat.via === id;
              const linked = focus && id.split(">").includes(focus);
              return (
                <g key={id} className={`how-wire${on ? ` on ${beat.tone ?? ""}` : ""}${linked ? " linked" : ""}`} style={{ "--i": i } as CSSProperties}>
                  <path className="how-line" d={d} pathLength={100} />
                  {on && <path key={at} className="how-flow" d={d} pathLength={100} />}
                  <path className="how-tip" d="M0 0L-9 -5V5Z" transform={`translate(${x} ${y}) rotate(${turn})`} />
                  {label && spot && (
                    <text x={spot[0]} y={spot[1]} textAnchor={spot[2]}>
                      {label.map((line, n) => <tspan key={line} x={spot[0]} dy={n ? 17 : 0}>{line}</tspan>)}
                    </text>
                  )}
                </g>
              );
            })}
          </svg>

          {(["define", "start", "engine", "ai", "record"] as const).map((id) => (
            <button key={id} {...nodeProps(id)}>
              <span className="how-row">
                <span className="fstep-tile"><Icon name={NODES[id].icon} size={17} /></span>
                <span>
                  <strong>{NODES[id].title}</strong>
                  <small>{NODES[id].sub}</small>
                </span>
              </span>
              {id === "engine" && (
                <span className="how-steps" aria-hidden="true">
                  {[1, 2, 3, 4, 5].map((n) => (
                    <i key={n} className={n < (beat.step ?? 0) || beat.step === 5 ? "done" : n === beat.step ? beat.tone === "warn" || aiWorks ? "warn" : "live" : ""} />
                  ))}
                </span>
              )}
              {id === "ai" && <span className="how-model">{model ? `模型 ${model}` : "可接入任意模型"}</span>}
            </button>
          ))}

          <button {...nodeProps("phone")} aria-label={NODES.phone.title}>
            <span className="how-screen" aria-hidden="true">
              <b>委托买入</b>
              <span className="how-field"><small>股票</small>示例股票</span>
              <span className="how-field"><small>价格</small>跌停价</span>
              <span className={`how-field${phone.touch === "quantity" ? " edited" : ""}`}><small>数量</small><em key={phone.quantity}>{phone.quantity} 股</em></span>
              <span className="how-buy">买入</span>
              {phone.done && <span className="how-done"><Icon name="check" size={13} /> 委托已提交</span>}
              {phone.popup && <span className="how-popup"><b>资金不足</b><small>最多可买 100 股</small><i>知道了</i></span>}
              {phone.touch && <span key={`${scene}${at}`} className={`how-touch at-${phone.touch}`} />}
            </span>
          </button>
        </div>
      </div>

      <footer className="how-foot">
        <button
          type="button"
          className="icon-btn play"
          aria-label={playing ? "暂停演示" : "播放演示"}
          title={playing ? "暂停演示" : "播放演示"}
          onClick={() => {
            setPicked(null);
            setPlaying(!playing);
          }}
        >
          <Icon name={playing ? "pause" : "play"} size={15} />
        </button>
        <div className="how-say" aria-live={playing ? "off" : "polite"} key={picked ?? `${scene}${at}`}>
          {picked ? (
            <>
              <strong>{NODES[picked].title}</strong>
              <span>{NODES[picked].more}</span>
              <span className="how-made">{NODES[picked].made.map((name) => <code key={name}>{name}</code>)}</span>
            </>
          ) : (
            <strong>{beat.text}</strong>
          )}
        </div>
        <div className={`how-beats${playing ? " is-playing" : ""}`} role="group" aria-label="演示进度">
          {beats.map((b, i) => (
            <button
              key={`${scene}${i}`}
              type="button"
              className={i === at ? "on" : ""}
              aria-label={`第 ${i + 1} 步，共 ${beats.length} 步：${b.text}`}
              aria-current={i === at || undefined}
              onClick={() => show(i)}
            >
              <i />
            </button>
          ))}
        </div>
      </footer>
    </Modal>
  );
}
