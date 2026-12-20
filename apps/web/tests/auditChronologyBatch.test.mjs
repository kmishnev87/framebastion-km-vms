import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = fs.readFileSync(new URL("../app/chronology/page.js", import.meta.url), "utf8");
const methods = source.slice(source.indexOf("  async function startQuickDownloadForCamera("),
  source.indexOf("  function revealFullscreenControls("));
for (const switchSession of [false, true]) test("batch retains click time and roots; switch=" + switchSession, async () => {
  const calls = [], busy = [], second = {cameraId:2,hasVideo:true,segmentId:21,archiveRootId:"A"};
  let valid = true;
  const run = vm.runInNewContext(methods + "\nstartQuickDownloadForAllCameras", {
    workspaceSession: "A", workspaceGenerationRef:{current:1}, isWorkspaceCurrent:()=>valid,
    quickDownloadCameraIds:["1","2"], quickDownloadBusy:false, quickDownloadCameraNames:{1:"a",2:"b"},
    visibleTiles:[{id:1},{id:2}], playbackMapRef:{current:{1:{cameraId:1,hasVideo:true,segmentId:11},2:second}},
    quickDownloadTimestamp:()=>calls.length?"after":"before", setTimeout:fn=>fn(),
    setQuickDownloadBusy:value=>busy.push(value),setDownloadChooserOpen:()=>{},setDownloadResults:()=>{},
    startChronologyCurrentRecordingDownload:async (id, ts, row)=>{
      calls.push([ts,row.segmentId,row.archiveRootId]); second.segmentId=22; second.archiveRootId="B";
      valid=!switchSession;
    }
  });
  await run();
  assert.equal(calls.length,switchSession?1:2);
  if (!switchSession) assert.deepEqual(calls[1],["before",21,"A"]);
  assert.deepEqual(busy,switchSession?[true]:[true,false]);
});
