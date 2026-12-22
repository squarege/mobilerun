import assert from "node:assert/strict";
import test from "node:test";
import { nextPlayed } from "../src/playback.ts";

test("playback passes over the branch not taken and stops where the run stopped", () => {
  const tones = ["ok", "info", "skipped", "skipped", "ok", "danger", "none", "none"];
  assert.equal(nextPlayed(tones, 1), 4);
  assert.equal(nextPlayed(tones, 5), -1);
  assert.equal(nextPlayed(tones, -1), 0);
});
