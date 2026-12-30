import assert from "node:assert/strict";
import test from "node:test";
import { formatDuration, formatWhen, isOpenStep, isProblemStep, recoveryStatus, runDays, runFits, runTone } from "../src/runs.ts";
import { viewAction, viewStep } from "../src/stepView.ts";

const wait = (action) => viewStep({ action_type: "wait", title: "", summary: "", expected_values: [], action });

test("a stock name never hides the real parameters, a typed one stays", () => {
  assert.equal(wait({ label: "等待 2 秒", duration: 5 }).title, "等待 5 秒");
  const named = wait({ label: "等撤单列表加载", duration: 5 });
  assert.deepEqual([named.title, named.detail], ["等撤单列表加载", "等待 5 秒"]);
});

test("only a step with a bad outcome counts as the problem", () => {
  const problems = ["PENDING", "STARTED", "SKIPPED", "VERIFIED", "FAILED", "UNKNOWN_OUTCOME"].filter((status) => isProblemStep({ status }));
  assert.deepEqual(problems, ["FAILED", "UNKNOWN_OUTCOME"]);
  assert.ok(isOpenStep({ status: "STARTED" }));
  assert.equal(runTone("UNKNOWN_OUTCOME"), "danger");
});

test("durations read naturally", () => {
  assert.deepEqual([45, 120, 126].map(formatDuration), ["45 秒", "2 分", "2 分 6 秒"]);
});

test("a run is matched to a version by its steps, not only its number", () => {
  const wf = { version: 3, revision: "new", nodes: [{ action_type: "start_app" }, { action_type: "tap" }] };
  const run = (types, manifest = {}) => ({ manifest: { workflow_version: 3, workflow_revision: "old", draft_validation: false, ...manifest }, steps: types.map((action_type, index) => ({ index, action_type })) });
  assert.equal(runFits(run(["start_app", "tap"]), wf), true);
  assert.equal(runFits(run(["start_app", "wait"]), wf), false);
  assert.equal(runFits(run(["start_app", "tap", "wait"]), wf), false);
  assert.equal(runFits(run(["start_app", "tap"], { draft_validation: true }), wf), false);
  assert.equal(runFits(run(["start_app", "tap"], { draft_validation: true }), { ...wf, status: "active" }), true);
  assert.equal(runFits(run(["start_app", "wait"], { draft_validation: true }), { ...wf, status: "active" }), false);
  assert.equal(runFits(run(["start_app"], { workflow_version: 2 }), wf), false);
});

test("a recovery counts as done only once code has checked it", () => {
  const status = (status, events = [], live = false) => recoveryStatus({ status, events }, live).text;
  const verified = (success) => ({ type: "verified", success });
  assert.equal(status("RUNNING", [], true), "进行中");
  assert.equal(status("RUNNING"), "已中断");
  assert.equal(status("RECOVERED_TO_SAME_STEP"), "未核验");
  assert.equal(status("RECOVERED_TO_SAME_STEP", [verified(false)]), "核验未通过");
  assert.equal(status("RECOVERED_TO_SAME_STEP", [verified(false), verified(true)]), "已恢复");
  assert.equal(status("NEEDS_HUMAN", [verified(false)]), "需要人工处理");
});

test("what the recovery AI did is put into words, refused replies too", () => {
  assert.equal(viewAction({ action_type: "set_order_quantity", quantity: 100 }).title, "把委托数量改为 100 股");
  assert.equal(viewAction({ action: "tap", x: 1, y: 2 }).title, "点击坐标 (1, 2)");
  assert.equal(viewAction({ action: "made_up" }).title, "made_up");
});

test("runs are grouped by the same day their row shows", () => {
  const at = (...time) => new Date(...time).getTime() / 1000;
  const year = new Date().getFullYear() - 1;
  const runs = [at(year, 11, 5, 0, 10), at(year, 11, 4, 23, 50), at(year, 11, 4, 9, 0)].map((started_at) => ({ started_at }));
  assert.deepEqual(runDays(runs), [[`${year}-12-05`, 1], [`${year}-12-04`, 2]]);
  assert.equal(formatWhen(runs[1].started_at), `${year}-12-04 23:50`);
  const now = new Date();
  assert.equal(runDays([{ started_at: now.getTime() / 1000 }])[0][0], "今天");
});
