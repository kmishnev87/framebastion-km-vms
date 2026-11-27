import assert from "node:assert/strict";
import { Worker as NodeWorker } from "node:worker_threads";
import test from "node:test";
import { createFrameLayoutClient, makeFrameRequest, mergeFrameGeometry } from "../lib/frameLayoutClient.js";
import { createFrameLayoutAttemptCache, createFrameLayoutJob } from "../lib/frameLayoutJob.js";
import { frameLayoutSearch, frameTradeAllowed } from "../lib/liveAspectLayout.js";

const tile = i => ({ id: "t"+i, cameraId: String(i), stream: "sub", z: i, xPct:0, yPct:0, wPct:.3, hPct:.3 });
const request = (n,width=1800,height=720) => makeFrameRequest(
  Array.from({length:n},(_,i)=>tile(i)),new Map(),{width,height},{headerHeight:34,minimumWidth:220}
);

test("late messages, queued state updates, hide/show and manual cancellation use the latest version", () => {
  const messages=[], reports=[];
  const worker={ postMessage: m=>messages.push(m), terminate(){this.terminated=true;} };
  const client=createFrameLayoutClient((result,current)=>reports.push([result,current]),()=>worker);
  client.submit(request(3));
  const first=messages.at(-1);
  client.submit(request(3,1500));
  const latest=messages.at(-1);
  worker.onmessage({ data:{id:first.id,result:{status:"stale"}} });
  worker.onmessage({ data:{id:latest.id,result:{status:"optimal-numeric"}} });
  assert.ok(!reports.some(([r])=>r.status==="stale"));
  assert.ok(reports.at(-1)[1]());
  client.submit(request(3,0,0));
  assert.equal(reports.at(-1)[0].status,"hidden");
  assert.equal(reports.at(-2)[1](),false);
  client.submit(request(0));
  assert.equal(reports.at(-1)[0].status,"empty");
  client.submit(request(3));
  const before=reports.length, id=messages.at(-1).id;
  client.stop();
  worker.onmessage({data:{id,result:{status:"late after unmount"}}});
  assert.equal(reports.length,before);
  assert.ok(worker.terminated);
});

test("a same-shape stream switch reuses the job and commits only geometry to current tiles", () => {
  let posts=0;
  const client=createFrameLayoutClient(()=>{},()=>({postMessage:()=>posts++,terminate(){}}));
  const cams=new Map([["7",{stream_dimensions:{main:{width:1920,height:1080},sub:{width:640,height:360}}}]]);
  const a=tile(7), b={...a,stream:"main",z:42,tag:"new metadata"};
  const from=t=>makeFrameRequest([t],cams,{width:1280,height:720},{headerHeight:34});
  client.submit(from(a));client.submit(from(b));
  assert.equal(posts,1);
  const other=tile(1), rect={...a,wPct:.52};
  const next=mergeFrameGeometry([other,b],[rect]);
  assert.equal(next[0],other);
  assert.deepEqual(next[1],{...b,wPct:.52});
  assert.equal(mergeFrameGeometry(next,[rect]),next);
  const changed=[other,{...b,cameraId:"replacement"}];
  assert.equal(mergeFrameGeometry(changed,[rect]),changed);
  const removed=[other];
  assert.equal(mergeFrameGeometry(removed,[rect]),removed);
  client.stop();
});

test("an unrelated view cannot supply dimensions and two views of one source can have different shapes", () => {
  const a=tile(2), b={...a,id:"duplicate"};
  const measures=new Map([[a.id,{cameraId:"wrong",stream:"sub",width:4,height:1}],
    [b.id,{cameraId:a.cameraId,stream:a.stream,width:1,height:2}]]);
  const options={measuredFrames:measures};
  const r=makeFrameRequest([a,b],new Map(),{width:900,height:700},options);
  assert.equal(r.options.measuredFrames.get(a.id).width,16/9);
  assert.equal(r.options.measuredFrames.get(b.id).width,.5);
  assert.equal(r.key,makeFrameRequest([b,{...a,z:99}],new Map(),{width:900,height:700},options).key);
});

test("a worker startup failure reports an error and does not commit any tiles", () => {
  const reports=[];
  const client=createFrameLayoutClient(result=>reports.push(result),()=>{throw new Error("worker unavailable");});
  client.submit(request(4));
  assert.deepEqual(reports.map(r=>r.status),["error"]);
  assert.equal(reports.at(-1).tiles,undefined);
  client.stop();
});

test("a real module worker cancels a 64-camera search and completes the replacement three-camera wall", {timeout:10000}, async t => {
  const entry = new URL("../lib/frameLayout.worker.js",import.meta.url).href;
  const bootstrap = [
    'import { parentPort } from "node:worker_threads";',
    'globalThis.self = { postMessage: value => parentPort.postMessage(value) };',
    'await import('+JSON.stringify(entry)+');',
    'parentPort.on("message", data => self.onmessage({data}));',
    'parentPort.postMessage({ready:true});'
  ].join("\n");
  const worker=new NodeWorker(new URL("data:text/javascript,"+encodeURIComponent(bootstrap)));
  t.after(()=>worker.terminate());
  const first=request(64), next=request(3), seen=[];
  const result=await new Promise((resolve,reject)=>{
    worker.on("error",reject);
    worker.on("message",({id,result,progress,ready})=>{
      if (ready) {
        worker.postMessage({id:1,request:first});
        setTimeout(() => worker.postMessage({id:2,request:next}), 25);
        return;
      }
      if (progress) {
        assert.ok(progress.referenceComplete, "only a checked result may be sent before the job ends");
        return;
      }
      if (result.status==="error") {reject(new Error(result.reason));return;}
      if (id===1 || result.status==="preview") seen.push(result.status);
      if (id===2 && result.status==="optimal-numeric") resolve(result);
    });
  });
  assert.deepEqual(seen,[]);
  assert.equal(result.tiles.length,3);
  assert.ok(result.referenceComplete);
  assert.ok(Math.abs(result.coverage-.9244787808641975)<1e-10);
});

test("the geometry key detects membership, source identity and changed ratios but ignores equal-shape stream names", () => {
  const a=tile(1), b=tile(2), c=tile(3);
  const cameras=new Map([["2",{stream_dimensions:{main:{width:1600,height:1200},sub:{width:640,height:360}}}]]);
  const key=tiles=>makeFrameRequest(tiles,cameras,{width:1280,height:720},{}).key;
  assert.equal(key([{...b,z:99},a]),key([a,b]));
  assert.equal(key([{...a,stream:"main"},b]),key([a,b]));
  assert.notEqual(key([a,b,c]),key([a,b]));
  assert.notEqual(key([a]),key([a,b]));
  assert.notEqual(key([a,{...b,stream:"main"}]),key([a,b]));
  assert.notEqual(key([a,{...b,cameraId:"other"}]),key([a,b]));
});

test("ending the budget before the reference never returns a speculative layout", () => {
  let tick = 0;
  const job = createFrameLayoutJob(request(3), { now: () => ++tick, cpuLimitMs: 7, wallLimitMs: 100 });
  assert.deepEqual(job.advance(100), { status:"unresolved", referenceComplete:false, searchLimited:true });
});

test("returning to the identical dense wall skips another expensive unresolved attempt briefly", () => {
  let time = 0;
  const cache = createFrameLayoutAttemptCache(() => time);
  const dense = request(16);
  const unresolved = { status: "unresolved", searchLimited: true, referenceComplete: false };
  cache.set(dense, unresolved);
  assert.equal(cache.get(request(16, 1500)), null);
  assert.equal(cache.get({ ...dense, tiles: dense.tiles.map((item, i) => i ? item : { ...item, xPct: .5 }) }), null);
  assert.equal(cache.get(request(16)), unresolved);
  time = 5001;
  assert.equal(cache.get(dense), null);
});

test("after the reference, a budget-limited result satisfies the same strict trade policy", () => {
  const input = request(3);
  const objective = frameLayoutSearch(input.tiles, [], input.bounds, input.options);
  let steps = 0, current;
  while (!current?.value?.referenceComplete) { current = objective.next(); assert.ok(!current.done); steps++; }
  objective.return();
  let tick=0;
  const job = createFrameLayoutJob(input, { now: () => ++tick, cpuLimitMs: 3 * steps + 1, wallLimitMs: 1e7 });
  const result = job.advance(1e7);
  assert.equal(result.status,"feasible");
  assert.ok(result.searchLimited && result.referenceComplete);
  assert.ok(frameTradeAllowed(Math.min(...result.frames.map(f => f.ratio)), Math.max(...result.frames.map(f => f.ratio))));
});
