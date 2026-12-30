import assert from "node:assert/strict";
import test from "node:test";
import { nextPlayed, savedPace } from "../src/playback.ts";

test("playback passes over the branch not taken and stops where the run stopped", () => {
  const tones = ["ok", "info", "skipped", "skipped", "ok", "danger", "none", "none"];
  assert.equal(nextPlayed(tones, 1), 4);
  assert.equal(nextPlayed(tones, 5), -1);
  assert.equal(nextPlayed(tones, -1), 0);
});

test("a saved interval is used only when it is a number playback can keep to", () => {
  const saved = (value) => {
    globalThis.window = { localStorage: { getItem: () => value } };
    return savedPace();
  };
  assert.equal(saved("2.35"), 2.35);
  for (const bad of [null, "", "0", "-1", "61", "abc"]) assert.equal(saved(bad), 0.7);
});
