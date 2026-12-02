import assert from "node:assert/strict";
import test from "node:test";
import { promoteExportTracks, selectedArchiveCameraIds } from "../lib/archiveExportSelection.js";

test("the package selection is bounded to the workspace and follows its order", () => {
  const cameras = Array.from({ length: 16 }, (_, index) => ({ id: index + 1 }));
  assert.deepEqual(selectedArchiveCameraIds(cameras, [13, "5", 1, 23, "1", "9"]), ["1", "5", "9", "13"]);
  assert.deepEqual(selectedArchiveCameraIds(cameras, []), []);
});

test("preview moves selected tracks to the top without changing either base order", () => {
  const original = Object.freeze([...Array(16)].map((_, index) => index + 1));
  assert.deepEqual(promoteExportTracks(original, [13, "1", "9", 5]), [1, 5, 9, 13, 2, 3, 4, 6, 7, 8, 10, 11, 12, 14, 15, 16]);
  assert.equal(promoteExportTracks(original, []), original);
  assert.deepEqual(promoteExportTracks(original, original), original);
});
