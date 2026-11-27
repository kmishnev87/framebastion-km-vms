import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source=fs.readFileSync(new URL('../app/recordings/page.js',import.meta.url),'utf8');
const watch=source.slice(source.indexOf('async function handleWatch('),source.indexOf('async function toggleViewerFrameFullscreen('));
const refresh=source.slice(source.indexOf('async function refreshViewerUrlAfterMediaError('),source.indexOf('function restoreViewerPlaybackState('));
const restore=source.slice(source.indexOf('function restoreViewerPlaybackState('),source.indexOf('function markViewerPlaybackHealthy('));
const requests=[],state={};
const context={clearTimeout,viewerRecoveryStableTimerRef:{current:null},isRecordingAvailable:()=>true,viewerSelectionRef:{current:{revision:0,item:null}},viewerFrameRef:{current:null},
  viewerRestoreStateRef:{current:null},viewerRefreshInFlightRef:{current:false},viewerItem:null,viewerRefreshAttempted:false,viewerEventPlayback:false,
  eventPlaybackRef:{current:null},captureAuthSession:()=>()=>true,
  viewerVideoRef:{current:{currentTime:8,playbackRate:2,paused:false,ended:false}},document:{fullscreenElement:null},
  buildRecordingStreamUrl:item=>new Promise((resolve,reject)=>requests.push({item,resolve,reject})),
  showRecordingActionError:error=>{state.error=error;},setError:()=>{},
};
for(const name of ['ViewerTitle','ViewerUrl','ViewerItem','ViewerPlaybackError','ViewerRefreshAttempted','ViewerResolution','ViewerRect','ViewerFullscreen','ViewerOpen','ViewerEventPlayback']){
  context['set'+name]=value=>{state[name]=value;if(name==='ViewerItem')context.viewerItem=value;if(name==='ViewerRefreshAttempted')context.viewerRefreshAttempted=value;if(name==='ViewerEventPlayback')context.viewerEventPlayback=value;};
}
vm.runInNewContext(watch+refresh+restore+';this.watch=handleWatch;this.close=closeViewer;this.refresh=refreshViewerUrlAfterMediaError;this.restore=restoreViewerPlaybackState;',context);
const a={id:1,filename:'A'},b={id:2,filename:'B'};
const first=context.watch(a),second=context.watch(b);
requests[1].resolve('url-b');await second;requests[0].resolve('url-a');await first;
assert.equal(state.ViewerItem,b);assert.equal(state.ViewerUrl,'url-b');assert.equal(state.ViewerTitle,'B');
const closed=context.watch(a);context.close();requests[2].resolve('late-a');await closed;
assert.equal(state.ViewerOpen,false);assert.equal(state.ViewerItem,null);
const reopened=context.watch(b);requests[3].resolve('url-b');await reopened;
const oldRefresh=context.refresh();
const newer=context.watch(a);requests[5].resolve('url-a');await newer;
const newRefresh=context.refresh();
requests[4].resolve('late-refresh-b');await oldRefresh;
assert.equal(context.viewerRefreshInFlightRef.current,true);
assert.equal(state.ViewerUrl,'url-a');
requests[6].resolve('fresh-a');await newRefresh;
assert.equal(state.ViewerUrl,'fresh-a');assert.equal(state.ViewerItem,a);

// Choosing an event from fullscreen must restore its offset without tearing down the frame.
state.ViewerFullscreen=true;
const lead={id:3,filename:'Lead',offset_sec:5}, incident={id:4,filename:'Incident',offset_sec:0};
const fromEvent=context.watch(lead,{stillCurrent:()=>true, remaining:[incident]});
requests[7].resolve('lead');await fromEvent;
assert.equal(state.ViewerFullscreen,true);assert.equal(state.ViewerEventPlayback,true);
assert.equal(context.viewerRestoreStateRef.current.currentTime,5);
assert.equal(context.eventPlaybackRef.current.remaining[0],incident);
assert.equal(context.eventPlaybackRef.current.selection,context.viewerSelectionRef.current);

let plays=0;
context.viewerRecoveryProgressRef={current:null};
context.setTimeout=()=>null;
const sought=context.viewerVideoRef.current={currentTime:0,duration:40,readyState:1,seeking:true,muted:false,
  play:()=>{plays++;return plays===1 ? Promise.reject({name:"NotAllowedError"}) : Promise.resolve();}};
context.restore();
assert.equal(sought.currentTime,5);
assert.equal(plays,0,"event playback waits for the selected frame, not just metadata");
sought.readyState=2;sought.seeking=true;
context.restore();
assert.equal(plays,0);
sought.seeking=false;
context.restore();
await Promise.resolve();
assert.equal(plays,2,"blocked audible autoplay retries once muted");
assert.equal(sought.muted,true);
assert.equal(context.viewerRestoreStateRef.current,null);
context.restore();
assert.equal(plays,2,"further media notifications don't restart a paused viewer");
