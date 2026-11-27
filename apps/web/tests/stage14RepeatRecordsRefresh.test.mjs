import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const source=fs.readFileSync(new URL("../app/recordings/page.js",import.meta.url),"utf8");
const load=source.slice(source.indexOf("  async function loadRecordings("),source.indexOf("  async function loadRecorderStatus("));
const refresh=source.slice(source.indexOf("  async function refresh()"),source.indexOf("  function toggleSelected("));
const key=camera=>JSON.stringify([camera,"",1,20,"created_at","desc"]);
const requestIdRef={current:0},currentQueryKeyRef={current:key("A")},archiveSummaryRef={current:null};
const requests=[], errors=[];let resolveCameras;
const state={items:[],loadedQueryKey:"",loadState:"idle"};
function context(camera,cameraItems=[]){
  const ctx={cameraItems,selectedCamera:camera,selectedDate:"",currentPage:1,pageSize:20,sortBy:"created_at",sortDir:"desc",currentQueryKey:key(camera),
    currentQueryKeyRef,requestIdRef,loadedQueryKey:"",URLSearchParams,
    archiveSummaryRef,productTimezone:"UTC",exportSession:"fixture-session",
    apiFetch:path=>new Promise(resolve=>requests.push({path,resolve})),
    setRecordingsLoadState:value=>state.loadState=value,setSelectedPaths:()=>{},setItems:value=>state.items=value,
    setRecordingsSummary:()=>{},setRecordingsPagination:()=>{},setProductTimezone:()=>{},setError:()=>{},
    setLoadedQueryKey:value=>state.loadedQueryKey=value,normalizeRecordingError:x=>x,showRecordingActionError:error=>errors.push(error),
    productDateFilterParam:x=>x,loadCameras:()=>new Promise(resolve=>resolveCameras=resolve),loadRecorderStatus:async()=>{},
    resolveEffectiveRecordingCamera:(selected,options)=>options.includes(selected)?selected:"__all__",
    setSelectedCamera:()=>{},setCurrentPage:()=>{}};
  vm.runInNewContext(load+refresh+"\nthis.load=loadRecordings;this.refresh=refresh;",ctx);return ctx;
}
const a=context("A");const refreshing=a.refresh();
currentQueryKeyRef.current=key("B");
const b=context("B");const latest=b.load("B","",1);
assert.equal(requests.length,1);
requests[0].resolve({items:[{camera:"B"}],pagination:{total_count:1}});await latest;
resolveCameras(["A","B"]);await refreshing;
assert.equal(requests.length,1,"stale Refresh(A) must not issue a later A request after B");
assert.equal(state.items[0].camera,"B");
assert.equal(state.loadedQueryKey,currentQueryKeyRef.current);
assert.equal(state.loadState,"loaded");assert.deepEqual(errors,[]);
console.log("Real Records refresh/filter chain keeps newest rows, query identity and enabled actions PASS");
currentQueryKeyRef.current=key("camera:9");
const typed=context("camera:9",[{id:"9",value:"camera:9",name:"Yard",byId:true}]);
const typedLoad=typed.load("camera:9","",1);
assert.equal(requests.length,2);
assert.equal(new URL("http://nas"+requests[1].path).searchParams.get("camera_id"),"9");
assert.equal(new URL("http://nas"+requests[1].path).searchParams.has("camera"),false);
requests[1].resolve({items:[{camera_id:9}],pagination:{total_count:1}});await typedLoad;
assert.equal(state.items[0].camera_id,9);assert.deepEqual(errors,[]);
const summary = {count:40,size_bytes:960};
archiveSummaryRef.current={filterKey:"camera_id=9",zone:"UTC",session:"fixture-session",revision:"version-a",summary};
currentQueryKeyRef.current=JSON.stringify(["camera:9","",2,20,"created_at","desc"]);
const next=typed.load("camera:9","",2);
assert.equal(new URL("http://nas"+requests[2].path).searchParams.get("include_summary"),"false");
assert.equal(new URL("http://nas"+requests[2].path).searchParams.get("summary_revision"),"version-a");
requests[2].resolve({items:[{camera_id:9}],summary:null,
  pagination:{offset:20,limit:20,returned_count:1,total_count:null,has_more:false}});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(new URL("http://nas"+requests[3].path).searchParams.has("include_summary"),false);
requests[3].resolve({items:[{camera_id:9}],summary:{count:21,size_bytes:430},summary_revision:"version-b",
  pagination:{offset:20,limit:20,returned_count:1,total_count:21,has_more:false}});
await next;
assert.equal(archiveSummaryRef.current.summary.count,21);
const stable=typed.load("camera:9","",2);
assert.equal(new URL("http://nas"+requests[4].path).searchParams.get("summary_revision"),"version-b");
requests[4].resolve({items:[{camera_id:9}],summary:null,summary_revision:"version-b",
  pagination:{offset:20,limit:20,returned_count:1,total_count:null,has_more:false}});
await stable;
assert.equal(requests.length,5,"same archive revision makes one page request");
const updated=typed.load("camera:9","",2);
requests[5].resolve({items:[{camera_id:9}],summary:{count:21,size_bytes:1024},summary_revision:"version-c",
  pagination:{offset:20,limit:20,returned_count:1,total_count:21,has_more:false}});
await updated;
assert.equal(archiveSummaryRef.current.summary.size_bytes,1024,"size-only updates replace cached totals");
assert.equal(requests.length,6,"changed archive revision returns totals with the page");
