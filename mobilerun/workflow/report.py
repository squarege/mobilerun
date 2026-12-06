"""Generate a reviewable, keyboard-driven paged HTML report for a workflow run."""

from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_UTC8 = timezone(timedelta(hours=8))

_KIND_LABELS = {"step": "步骤", "interruption": "中断"}


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _read_journal(path: Path) -> list[dict[str, Any]]:
    events = []
    if not path.exists():
        return events
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _relative_asset(run_dir: Path, output_path: Path, value: str | None) -> str | None:
    if not value:
        return None
    candidate = run_dir.parent.parent / value if not Path(value).is_absolute() else Path(value)
    if not candidate.exists():
        candidate = run_dir / value
    if not candidate.exists():
        return None
    return os.path.relpath(candidate, output_path.parent)


def _utc8(timestamp: float | None) -> str:
    moment = datetime.fromtimestamp(timestamp or 0, tz=_UTC8)
    return f"{moment.year}年{moment.month:02d}月{moment.day:02d}日 {moment:%H:%M:%S}（UTC+8）"


def _decision_reason(event: dict[str, Any]) -> str:
    reason = event.get("reason") or event.get("match_reason")
    if reason:
        return str(reason)
    if event.get("event") == "recovery_llm":
        content = str(event.get("content") or "")
        match = re.search(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL)
        try:
            payload = json.loads(match.group(1) if match else content)
            if isinstance(payload, dict):
                return str(payload.get("reason") or "")
        except (ValueError, TypeError):
            pass
        return content[:300]
    return ""


def _action_summary(event: dict[str, Any]) -> str:
    action = event.get("action")
    if isinstance(action, dict):
        action_type = action.get("action_type", action.get("type", ""))
        target = action.get("selector")
        if isinstance(target, dict):
            target = target.get("text") or target.get("resource_id")
        detail = target or action.get("x")
        if detail is not None and detail != "":
            return f"{action_type} {detail}"
        return str(action_type)
    return str(event.get("action_type") or "")


def _esc(value: Any) -> str:
    """Escape for safe embedding; pages render client-side without re-escaping."""
    return html.escape(str(value))


def _detail(page: dict[str, Any], label: str, value: Any) -> None:
    if value is None or value == "":
        return
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    page["details"].append([_esc(label), _esc(value)])


def _image(page: dict[str, Any], src: str | None, caption: str) -> None:
    if src:
        page["images"].append({"src": html.escape(src, quote=True), "caption": _esc(caption)})


def _build_pages(
    events: list[dict[str, Any]], run_dir: Path, output_path: Path
) -> list[dict[str, Any]]:
    """Aggregate the journal into one continuous page per executed step.

    Flipping through pages reads as the workflow's story: each page carries the
    step's action, its before/after screenshots, code-side verification
    results, any divergence, and the full recovery session that belonged to it.
    Events without a step (interruption) become trailing pages.
    """
    asset = lambda value: _relative_asset(run_dir, output_path, value)  # noqa: E731
    buckets: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    trailing: list[dict[str, Any]] = []
    current: int | None = None

    def bucket(step_number: int | None) -> dict[str, Any] | None:
        if step_number is None:
            return None
        if step_number not in buckets:
            buckets[step_number] = {
                "kind": "step",
                "step": step_number,
                "title": f"步骤 {step_number}",
                "status": None,
                "images": [],
                "details": [],
                "recovery": False,
                "raws": [],
            }
            order.append(step_number)
        return buckets[step_number]

    def attach(page: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any] | None:
        if page is not None:
            page["raws"].append(_esc(json.dumps(event, ensure_ascii=False)))
        return page

    def recovery_page(event: dict[str, Any]) -> dict[str, Any] | None:
        page = bucket(
            event.get("step_index", current) + 1
            if isinstance(event.get("step_index", current), int)
            else current
        )
        if page is not None:
            page["recovery"] = True
        return attach(page, event)

    pending_recovery: dict[str, dict[str, Any]] = {}
    for event in events:
        name = event.get("event")
        if name == "step":
            index = event.get("index")
            step_number = int(index) + 1 if index is not None else None
            status = event.get("status")
            if status == "PENDING":
                continue
            page = bucket(step_number)
            if page is None:
                continue
            attach(page, event)
            current = step_number
            if status == "STARTED":
                page["title"] = _esc(_action_summary(event))
                action = event.get("action") or {}
                for key, label in (
                    ("intent", "意图"),
                    ("notes", "备注"),
                    ("recovery_notes", "恢复提示"),
                ):
                    if action.get(key):
                        _detail(page, label, action[key])
                _detail(page, "动作", {k: v for k, v in action.items() if k != "pre_state"} or None)
            else:
                page["status"] = _esc(status)
            continue

        page = None
        if name == "branch_decision":
            page = bucket(int(event["index"]) + 1)
            if page is not None:
                choice = {"then": "满足", "else": "否则"}.get(event.get("taken"), "待人工核对")
                _detail(page, "分支结果", choice)
                _detail(page, "判断依据", event.get("reason"))
                _image(page, asset(event.get("screenshot_path")), "条件判断时的屏幕")
        elif name == "observation":
            page = bucket(current)
            if page is not None:
                phase = "前置" if event.get("phase") == "pre" else "后置"
                _image(page, asset(event.get("screenshot_path")), f"步骤 {current} · {phase}屏幕")
                _detail(page, f"{phase}匹配分", event.get("match_score"))
                _detail(page, f"{phase}匹配说明", event.get("match_reason"))
        elif name in {
            "money_verification",
            "order_status_verification",
            "node_text_verification",
            "cancel_target",
            "broker_session",
        }:
            page = bucket(current)
            if page is not None:
                labels = {
                    "money_verification": event.get("label") or "资金核对",
                    "order_status_verification": f"订单状态核对（{event.get('phase')}）",
                    "node_text_verification": event.get("label") or "节点文本核对",
                    "cancel_target": "撤单目标",
                    "broker_session": "券商会话",
                }
                label = labels.get(name, name)
                verified = event.get("verified")
                outcome = (
                    ("通过" if verified else "未通过")
                    if verified is not None
                    else ("已选中" if event.get("selected") else None)
                )
                observed = event.get("observed_statuses") or event.get("observed_candidates")
                pieces = [piece for piece in [outcome, observed] if piece not in (None, "", [])]
                _detail(page, label, " · ".join(str(piece) for piece in pieces) or None)
                if name == "money_verification":
                    _detail(page, f"{label}差值", event.get("difference"))
        elif name == "divergence":
            page = bucket(
                event.get("step_index", current) + 1
                if isinstance(event.get("step_index", current), int)
                else current
            )
            if page is not None:
                _image(
                    page, asset(event.get("screenshot_path")), f"步骤 {page['step']} · 分岔时屏幕"
                )
                _detail(page, "分岔原因", event.get("reason"))
                _detail(page, "分岔匹配分", event.get("score"))
        elif name == "recovery_llm":
            page = recovery_page(event)
            if page is not None:
                _detail(page, f"恢复决策 #{event.get('call')}", _decision_reason(event))
        elif name in {"recovery_action_started", "recovery_action"}:
            page = recovery_page(event)
            if page is not None:
                key = f"{event.get('recovery_id')}#{event.get('action_number')}"
                number = event.get("action_number")
                if name == "recovery_action_started":
                    _image(
                        page, asset(event.get("before_screenshot_path")), f"恢复动作 #{number} · 前"
                    )
                    _detail(
                        page,
                        f"恢复动作 #{number}",
                        {"动作": event.get("action"), "决策": event.get("reason")} or None,
                    )
                    pending_recovery[key] = page
                else:
                    _image(
                        page, asset(event.get("before_screenshot_path")), f"恢复动作 #{number} · 前"
                    )
                    _image(page, asset(event.get("screenshot_path")), f"恢复动作 #{number} · 后")
                    _detail(
                        page, f"恢复动作 #{number} 结果", "成功" if event.get("success") else "失败"
                    )
                    if event.get("error"):
                        _detail(page, f"恢复动作 #{number} 错误", event.get("error"))
                    if event.get("outcome"):
                        _detail(page, f"恢复动作 #{number} 说明", event.get("outcome"))
        elif name == "recovery_verified":
            page = recovery_page(event)
            if page is not None:
                _image(
                    page,
                    asset(event.get("screenshot_path")),
                    f"步骤 {page['step']} · 恢复交回验证屏幕",
                )
                _detail(page, "恢复交回验证", "通过" if event.get("verified") else "未通过")
                _detail(page, "完成申报", event.get("completed_step"))
                _detail(page, "交回原因", event.get("reason"))
        elif name in {"recovery", "recovery_timeout"}:
            page = recovery_page(event)
            if page is not None:
                _detail(page, "恢复结果", event.get("status"))
                _detail(page, "恢复说明", event.get("reason"))
        elif name == "recovery_action_rejected":
            page = recovery_page(event)
            if page is not None:
                _detail(page, "恢复动作被拒", event.get("reason"))
        elif name == "recovery_lesson_saved":
            page = recovery_page(event)
            if page is not None:
                _detail(page, "已保存经验", event.get("lesson"))
        elif name == "interruption":
            page = {
                "kind": "interruption",
                "step": None,
                "title": "运行中断",
                "status": _esc(event.get("status") or ""),
                "images": [],
                "details": [],
                "recovery": False,
                "raws": [_esc(json.dumps(event, ensure_ascii=False))],
            }
            _image(page, asset(event.get("screenshot_path")), "中断时屏幕")
            _detail(page, "原因", event.get("reason"))
            trailing.append(page)

    pages = []
    for step_number in order:
        page = buckets[step_number]
        if page["recovery"]:
            _detail(page, "—", "本步骤包含 AI 恢复，见下方恢复条目与截图")
        pages.append(page)
    pages.extend(trailing)
    return pages


def generate_report(run_dir: str | Path, output: str | Path) -> Path:
    """Write the paged HTML report and return its path."""
    run_dir = Path(run_dir)
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = _read_json(run_dir / "manifest.json", {})
    result = _read_json(run_dir / "result.json", {})
    events = _read_journal(run_dir / "journal.jsonl")
    pages = _build_pages(events, run_dir, output_path)

    finished_at = manifest.get("finished_at")
    if not finished_at and events:
        finished_at = events[-1].get("timestamp")
    proposal_link = None
    if (run_dir / "repair_proposal.json").exists():
        proposal_link = os.path.relpath(run_dir / "repair_proposal.json", output_path.parent)
    status = result.get("status") or manifest.get("status") or "UNKNOWN"
    pages_json = json.dumps(
        [
            {
                "kind": page["kind"],
                "kindLabel": _KIND_LABELS.get(page["kind"], page["kind"]),
                "step": page.get("step"),
                "title": page["title"],
                "status": page.get("status"),
                "images": page["images"],
                "details": page["details"],
                "raw": json.dumps(page.get("raw", {}), ensure_ascii=False),
            }
            for page in pages
        ],
        ensure_ascii=False,
    )
    proposal_html = (
        f"<a href='{html.escape(proposal_link, quote=True)}'>查看 repair_proposal</a>"
        if proposal_link
        else "—"
    )
    html_text = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mobilerun 运行 {html.escape(str(manifest.get("run_id", run_dir.name)))}</title>
<style>
:root {{ color-scheme: dark; font-family: ui-sans-serif, system-ui, sans-serif; background:#0b1220; color:#e5e7eb; }}
body {{ margin:0; }}
header {{ padding:14px 22px; border-bottom:1px solid #1f2a3d; display:flex; gap:14px; align-items:baseline; flex-wrap:wrap; }}
header h1 {{ font-size:17px; margin:0; }}
header .meta {{ color:#94a3b8; font-size:13px; }}
.badge {{ border-radius:999px; padding:2px 10px; font-size:12px; background:#1f2a3d; }}
.status-verified,.status-macro_success,.status-recovered_and_resumed {{ background:#065f46; }}
.status-failed,.status-unknown_outcome,.status-blocked {{ background:#991b1b; }}
.status-started {{ background:#1d4ed8; }}
main {{ display:flex; height:calc(100vh - 58px); }}
#stage-wrap {{ flex:1; display:flex; flex-direction:column; min-width:0; }}
#stage {{ flex:1; overflow:auto; padding:18px 26px; }}
.page-head {{ display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin-bottom:10px; }}
.page-head .step {{ color:#7dd3fc; font-size:13px; }}
.page-head .kind {{ color:#94a3b8; font-size:12px; border:1px solid #334155; border-radius:6px; padding:2px 8px; }}
.page-head h2 {{ font-size:19px; margin:0; flex:1; min-width:200px; }}
.shots {{ display:flex; gap:18px; flex-wrap:wrap; justify-content:center; }}
.shots.single figure {{ max-width:min(92vw, 560px); }}
.shots figure {{ margin:0; max-width:min(46vw, 640px); }}
.shots img {{ width:100%; max-height:72vh; object-fit:contain; border:1px solid #334155; border-radius:10px; background:#0f172a; }}
.shots figcaption {{ text-align:center; color:#94a3b8; font-size:12px; margin-top:4px; }}
.details {{ margin-top:14px; display:grid; grid-template-columns:max-content 1fr; gap:4px 14px; font-size:13px; }}
.details .label {{ color:#94a3b8; }}
.details .value {{ white-space:pre-wrap; overflow-wrap:anywhere; }}
.raw {{ margin-top:14px; color:#64748b; font-size:12px; }}
.raw pre {{ white-space:pre-wrap; overflow-wrap:anywhere; max-height:220px; overflow:auto; }}
nav#pager {{ border-top:1px solid #1f2a3d; padding:10px 22px; display:flex; gap:14px; align-items:center; }}
nav#pager button {{ background:#1f2a3d; color:#e5e7eb; border:none; border-radius:8px; padding:8px 18px; font-size:15px; cursor:pointer; }}
nav#pager button:disabled {{ opacity:.35; cursor:default; }}
#counter {{ color:#94a3b8; font-size:13px; }}
#hint {{ margin-left:auto; color:#64748b; font-size:12px; }}
aside#index {{ width:300px; border-left:1px solid #1f2a3d; overflow:auto; padding:12px; display:none; }}
aside#index.open {{ display:block; }}
#index .item {{ display:flex; gap:8px; padding:6px 8px; border-radius:6px; cursor:pointer; font-size:12.5px; color:#cbd5e1; }}
#index .item:hover {{ background:#1f2a3d; }}
#index .item.active {{ background:#1d4ed8; color:white; }}
#index .item .n {{ color:#64748b; min-width:30px; }}
#index .filters {{ display:flex; gap:8px; margin-bottom:10px; flex-wrap:wrap; align-items:center; font-size:12px; color:#94a3b8; }}
#index input[type=text] {{ background:#0f172a; color:#e5e7eb; border:1px solid #334155; border-radius:6px; padding:4px 8px; width:130px; }}
.muted {{ color:#64748b; font-size:13px; }}
a {{ color:#7dd3fc; }}
@media (max-width:900px) {{ aside#index {{ position:absolute; right:0; top:58px; bottom:0; background:#0b1220; z-index:5; }} }}
</style></head><body>
<header>
  <h1>Mobilerun 运行 {html.escape(str(manifest.get("run_id", run_dir.name)))}</h1>
  <span class="meta">{html.escape(str(manifest.get("workflow_id", "")))} v{html.escape(str(manifest.get("workflow_version", "")))}
   · 设备 {html.escape(str(manifest.get("device") or "auto"))}</span>
  <span class="badge status-{html.escape(str(status).lower())}">{html.escape(str(status))}</span>
  <span class="meta">步骤 {html.escape(str(result.get("steps_completed", 0)))}/{html.escape(str(result.get("total_steps", 0)))}
   · 恢复 {html.escape(str(result.get("recovery_attempts", 0)))} 次 · 模型调用 {html.escape(str(result.get("llm_calls", 0)))}</span>
  <span class="meta">巡检完成 {_utc8(finished_at)}</span>
  <span class="meta">修复提案 {proposal_html}</span>
</header>
<main>
  <div id="stage-wrap"><div id="stage"></div>
  <nav id="pager">
    <button id="prev">‹</button><button id="next">›</button>
    <span id="counter"></span>
    <button id="index-toggle">索引 (I)</button>
    <span id="hint">← / → 翻页 · Home/End 首尾页 · I 索引 · R 只看恢复</span>
  </nav></div>
  <aside id="index">
    <div class="filters">
      <input id="index-filter" type="text" placeholder="过滤标题/步骤">
      <label><input type="checkbox" id="only-recovery"> 只看恢复</label>
    </div>
    <div id="index-list"></div>
  </aside>
</main>
<script>
const PAGES = {pages_json};
const stage = document.getElementById('stage');
const counter = document.getElementById('counter');
const prevButton = document.getElementById('prev');
const nextButton = document.getElementById('next');
const indexPanel = document.getElementById('index');
const indexList = document.getElementById('index-list');
const indexFilter = document.getElementById('index-filter');
const onlyRecovery = document.getElementById('only-recovery');
let current = 0;

function render() {{
  const page = PAGES[current];
  const images = (page.images || []).map(item => (
    `<figure><img src='${{item.src}}' loading='lazy'><figcaption>${{item.caption}}</figcaption></figure>`));
  const details = (page.details || []).map(([label, value]) => (
    `<div class='detail'><span class='label'>${{label}}</span><span class='value'>${{value}}</span></div>`)).join('');
  const step = page.step ? `<span class='step'>步骤 ${{page.step}}</span>` : '';
  const status = page.status ? `<span class='badge status-${{String(page.status).toLowerCase()}}'>${{page.status}}</span>` : '';
  const kindLabel = page.kindLabel || page.kind;
  stage.innerHTML =
    `<div class='page-head'>${{step}}<span class='kind'>${{kindLabel}}</span><h2>${{page.title}}</h2>${{status}}</div>` +
    `<div class='shots ${{(page.images || []).length > 1 ? '' : 'single'}}'>${{images.join('') || "<span class=muted>本页无截图</span>"}}</div>` +
    `<div class='details'>${{details || "<span class=muted>无附加信息</span>"}}</div>` +
    `<details class='raw'><summary>原始 journal 事件</summary><pre>${{page.raw}}</pre></details>`;
  stage.scrollTop = 0;
  counter.textContent = `${{current + 1}} / ${{PAGES.length}}`;
  prevButton.disabled = current === 0;
  nextButton.disabled = current === PAGES.length - 1;
  history.replaceState(null, '', '#p' + (current + 1));
  (PAGES[current + 1] || {{images: []}}).images.forEach(item => {{ const img = new Image(); img.src = item.src; }});
  (PAGES[current - 1] || {{images: []}}).images.forEach(item => {{ const img = new Image(); img.src = item.src; }});
  renderIndex();
}}

function renderIndex() {{
  const query = indexFilter.value.trim().toLowerCase();
  const recoveryOnly = onlyRecovery.checked;
  indexList.innerHTML = '';
  PAGES.forEach((page, position) => {{
    if (recoveryOnly && !page.recovery) return;
    const haystack = `${{page.step || ''}} ${{page.title}} ${{page.status || ''}}`.toLowerCase();
    if (query && !haystack.includes(query)) return;
    const item = document.createElement('div');
    item.className = 'item' + (position === current ? ' active' : '');
    item.innerHTML = `<span class='n'>${{position + 1}}</span>` +
      `<span>${{page.kindLabel}}${{page.step ? ' · 步骤 ' + page.step : ''}} · ${{page.title}}</span>`;
    item.onclick = () => {{ current = position; render(); }};
    indexList.appendChild(item);
  }});
  if (!indexList.children.length) {{
    indexList.innerHTML = "<span class='muted'>没有匹配的页面</span>";
  }}
}}

function move(delta) {{
  const target = current + delta;
  if (target < 0 || target >= PAGES.length) return;
  current = target;
  render();
}}

prevButton.onclick = () => move(-1);
nextButton.onclick = () => move(1);
document.getElementById('index-toggle').onclick = () => indexPanel.classList.toggle('open');
indexFilter.oninput = renderIndex;
onlyRecovery.onchange = renderIndex;
document.addEventListener('keydown', event => {{
  if (event.target.tagName === 'INPUT') return;
  if (event.key === 'ArrowRight') {{ move(1); event.preventDefault(); }}
  else if (event.key === 'ArrowLeft') {{ move(-1); event.preventDefault(); }}
  else if (event.key === 'Home') {{ current = 0; render(); event.preventDefault(); }}
  else if (event.key === 'End') {{ current = PAGES.length - 1; render(); event.preventDefault(); }}
  else if (event.key === 'i' || event.key === 'I') {{ indexPanel.classList.toggle('open'); }}
  else if (event.key === 'r' || event.key === 'R') {{ onlyRecovery.checked = !onlyRecovery.checked; renderIndex(); }}
}});
const requested = parseInt((location.hash || '').replace('#p', ''), 10);
current = Number.isInteger(requested) && requested >= 1 && requested <= PAGES.length ? requested - 1 : 0;
render();
</script></body></html>
"""
    output_path.write_text(html_text, encoding="utf-8")
    return output_path
