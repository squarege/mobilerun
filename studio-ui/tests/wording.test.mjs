import assert from "node:assert/strict";
import test from "node:test";
import { formatDuration, isOpenStep, isProblemStep, runFits, runTone } from "../src/runs.ts";
import { viewStep } from "../src/stepView.ts";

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
  assert.equal(runFits(run(["start_app"], { workflow_version: 2 }), wf), false);
});
