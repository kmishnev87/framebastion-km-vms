(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const language = navigator.language.startsWith("ru") ? "ru" : navigator.language.startsWith("zh") ? "zh" : "en";
  const words = {
    en: {
      title: "Export timeline", cameras: "Cameras", play: "Play", pause: "Pause", grid: "Align to grid", time: "Selected time", speed: "Playback speed",
      back: "Back 10 seconds", forward: "Forward 10 seconds", cols: "Columns", addAll: "Add all cameras", removeAll: "Remove all cameras",
      add: "Add", show: "Show", added: "On the workspace", waiting: "Not on the workspace", remove: "Remove camera",
      gap: "No recording at this time", loading: "Loading recording…", broken: "This export’s video file is missing or cannot be played", audio: "Sound",
      gapShort: "No recording", loadingShort: "Loading…", brokenShort: "Video unavailable",
      full: "Fullscreen", exit: "Exit fullscreen", empty: "Add a camera from the list.", invalid: "The export index is invalid.",
      fullWorkspace: "Fullscreen workspace", exitWorkspace: "Exit workspace fullscreen",
      hideCameras: "Hide camera panel", showCameras: "Show camera panel", hideTimeline: "Hide timeline", showTimeline: "Show timeline",
      local: "Extract the entire ZIP and open this HTML from the extracted folder.",
    },
    ru: {
      title: "Хронология экспорта", cameras: "Камеры", play: "Пуск", pause: "Пауза", grid: "Выровнять по сетке", time: "Выбранное время", speed: "Скорость воспроизведения",
      back: "На 10 секунд назад", forward: "На 10 секунд вперёд", cols: "Колонки", addAll: "Добавить все камеры", removeAll: "Убрать все камеры",
      add: "Добавить", show: "Показать", added: "В рабочей области", waiting: "Не добавлена", remove: "Убрать камеру",
      gap: "Нет записи на это время", loading: "Загрузка записи…", broken: "Файл из этого экспорта отсутствует или не воспроизводится", audio: "Звук",
      gapShort: "Нет записи", loadingShort: "Загрузка…", brokenShort: "Видео недоступно",
      full: "Во весь экран", exit: "Выйти из полноэкранного режима", empty: "Добавьте камеру из списка.", invalid: "Паспорт экспорта не читается.",
      fullWorkspace: "Рабочая область во весь экран", exitWorkspace: "Выйти из общего полноэкранного режима",
      hideCameras: "Скрыть панель камер", showCameras: "Открыть панель камер", hideTimeline: "Скрыть таймлайн", showTimeline: "Показать таймлайн",
      local: "Распакуйте ZIP целиком и откройте этот HTML из распакованной папки.",
    },
    zh: {
      title: "导出时间轴", cameras: "摄像机", play: "播放", pause: "暂停", grid: "网格排列", time: "选定时间", speed: "播放速度",
      back: "后退 10 秒", forward: "前进 10 秒", cols: "列数", addAll: "添加所有摄像机", removeAll: "移除所有摄像机",
      add: "添加", show: "显示", added: "在工作区中", waiting: "未添加", remove: "移除摄像机",
      gap: "此时没有录像", loading: "正在加载录像…", broken: "此导出包中的视频缺失或无法播放", audio: "声音",
      gapShort: "没有录像", loadingShort: "正在加载…", brokenShort: "视频不可用",
      full: "全屏", exit: "退出全屏", empty: "从列表添加摄像机。", invalid: "无法读取导出信息。",
      fullWorkspace: "全屏工作区", exitWorkspace: "退出工作区全屏",
      hideCameras: "隐藏摄像机面板", showCameras: "显示摄像机面板", hideTimeline: "隐藏时间轴", showTimeline: "显示时间轴",
      local: "请解压整个 ZIP 文件，然后打开解压目录中的此 HTML。",
    },
  };
  const text = words[language];
  document.documentElement.lang = language;

  const clamp = (value,min,max) => Math.min(max,Math.max(min,value));
  const make = (tag,kind,text) => {
    const node = document.createElement(tag);
    if (kind) node.className = kind;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const timeMs = value => typeof value === "string" && /Z$/.test(value) ? Date.parse(value) : NaN;
  function labelButton(button, label) {
    button.setAttribute("aria-label",label);
    button.title=label;
  }
  function appendAudioIcon(button) {
    // Same paths as LiveAudioIcon in the web UI.
    const paths = [
      ["liveWorkspaceAudioSpeaker", "M4 9.5v5h4l5 4.5V5L8 9.5H4Z"],
      ["liveWorkspaceAudioWave one", "M16 9c.9.9 1.4 1.9 1.4 3s-.5 2.1-1.4 3"],
      ["liveWorkspaceAudioWave two", "M18.7 6.5c1.6 1.5 2.5 3.4 2.5 5.5s-.9 4-2.5 5.5"],
    ];
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("viewBox","0 0 24 24");
    svg.setAttribute("aria-hidden","true");
    svg.setAttribute("focusable","false");
    svg.setAttribute("class","liveWorkspaceAudioIcon");
    for (const [kind, d] of paths) {
      const path=document.createElementNS(svg.namespaceURI,"path");
      path.setAttribute("class",kind);
      path.setAttribute("d",d);
      svg.append(path);
    }
    button.append(svg);
  }
  const packageId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
  const sha = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
  function localMedia(raw, camera) {
    if (typeof camera.file !== "string") return false;
    const prefix = "video-" + raw.package_id.replace(/-/g, "") + "/" + String(camera.camera_id).padStart(2, "0") + "-";
    const suffix = "-" + camera.sha256.slice(0, 16) + ".mp4";
    return camera.file.startsWith(prefix) && camera.file.endsWith(suffix)
      && /^[\p{L}\p{N}_-]{1,48}$/u.test(camera.file.slice(prefix.length, -suffix.length));
  }
  function parse(raw) {
    if (raw?.viewer_version !== 1 || typeof raw.package_id !== "string" || !packageId.test(raw.package_id)) throw Error("version");
    const from = timeMs(raw.requested?.start_utc), to = timeMs(raw.requested?.end_utc);
    const zone = raw.requested?.timezone;
    if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from || to-from > 86400000
      || typeof zone !== "string" || zone.length > 64 || !Array.isArray(raw.cameras) || raw.cameras.length > 16) throw Error("bounds");
    const ids = new Set(), files = new Set();
    const entries = raw.cameras.filter(camera => camera.status === "ready").map(camera => {
      if (!Number.isSafeInteger(camera.camera_id) || camera.camera_id <= 0 || ids.has(camera.camera_id)
        || !sha(camera.sha256) || !localMedia(raw,camera) || files.has(camera.file)
        || !Number.isSafeInteger(camera.output_size_bytes) || camera.output_size_bytes <= 0
        || !Number.isFinite(camera.output_duration_seconds) || camera.output_duration_seconds<=0 || camera.output_duration_seconds>86405
        || typeof camera.label !== "string" || camera.label.length > 255) throw Error("camera");
      ids.add(camera.camera_id); files.add(camera.file);
      let end = from, lastMedia = 0;
      const specs = camera.coverage?.episodes;
      if (!Array.isArray(specs) || !specs.length || specs.length > 100000) throw Error("episodes");
      const parts = specs.map(spec => {
        const start = timeMs(spec.start_utc), stop = timeMs(spec.end_utc);
        const lo = spec.output_start_seconds, hi = spec.output_end_seconds;
        if (!Number.isFinite(start) || !Number.isFinite(stop) || start < end || stop <= start || stop > to
          || !Number.isFinite(lo) || !Number.isFinite(hi) || lo < lastMedia || hi <= lo || hi > 86405) throw Error("episode");
        end = stop; lastMedia = hi;
        return {start, stop, lo, hi};
      });
      if (lastMedia-camera.output_duration_seconds>.20) throw Error("duration");
      return {id:camera.camera_id, name:camera.label, file:camera.file, duration:camera.output_duration_seconds, parts};
    });
    if (!entries.length) throw Error("empty");
    return {from,to,zone,entries,id:raw.package_id};
  }
  function firstAfter(parts, when) {
    let low = 0, high = parts.length;
    while (low < high) {
      const middle = (low + high) >>> 1;
      if (parts[middle].start <= when) low = middle + 1; else high = middle;
    }
    return low;
  }
  function at(parts, when) {
    const part = parts[firstAfter(parts,when)-1];
    if (!part || when >= part.stop) return null;
    return {part, media:part.lo + (when-part.start) * (part.hi-part.lo) / (part.stop-part.start)};
  }

  let index, timeFormat, dateFormat, shortFormat;
  if (location.protocol !== "file:") {
    $("fatal").textContent=text.local;
    $("fatal").hidden=false;
    return;
  }
  try {
    index = parse(JSON.parse($("case-passport").textContent));
    timeFormat = new Intl.DateTimeFormat(language,{timeZone:index.zone, year:"numeric",month:"2-digit",
      day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
    dateFormat = new Intl.DateTimeFormat(language,{timeZone:index.zone, year:"2-digit",month:"2-digit",day:"2-digit"});
    shortFormat = new Intl.DateTimeFormat(language,{timeZone:index.zone,hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
  } catch {
    $("fatal").textContent = text.invalid;
    $("fatal").hidden = false;
    return;
  }
  $("page-title").textContent = text.title;
  $("page-icon").title = text.title;
  document.title = text.title + " — KM VMS";
  $("camera-heading").textContent = text.cameras;
  $("seek-label").textContent = text.time;
  $("rate").setAttribute("role","group");
  $("rate").setAttribute("aria-label",text.speed);
  for (const [id,label] of [["back",text.back],["forward",text.forward],["auto",text.grid],
    ["add-all",text.addAll],["remove-all",text.removeAll],["fullscreen-exit",text.exit]]) labelButton($(id),label);
  const layoutButtons = [...$("camera-panel").querySelectorAll("[data-layout]")];
  for (const button of layoutButtons) {
    if (button.id !== "auto") labelButton(button, `${text.cols}: ${button.dataset.layout}`);
  }
  $("surface").hidden = false;
  const packageTime = $("package-time");
  packageTime.append(make("span","",timeFormat.format(index.from)),make("span","",timeFormat.format(index.to)));
  packageTime.title = index.zone;
  packageTime.hidden = false;
  const span = index.to-index.from, seek = $("seek"), play = $("play"), grid = $("tiles"), shell = $("shell");
  const workspaceButton = $("workspace-fullscreen"), workspaceExit = $("workspace-exit");
  const sidebarTab = $("workspace-sidebar-toggle"), timelineTab = $("workspace-timeline-toggle");
  seek.max = String(span);
  for (let i=0;i<5;i++) {
    const mark = make("div",`chronologyTimelineAxisMark major${i===0?" first":i===4?" last":""}`);
    mark.style.left = `${i*25}%`;
    mark.append(make("i","chronologyTimelineAxisLine"),make("span","chronologyTimelineAxisLabel",shortFormat.format(index.from + span*i/4)));
    $("ticks").append(mark);
  }
  const chosen = new Set(index.entries.map(camera=>camera.id));
  const tiles = new Map(), cards = new Map();
  const openingFiles = new Set();
  const FILES_OPENING_LIMIT = 4, FILE_WAIT_MS = 5000;
  const camerasById = new Map(index.entries.map(camera => [camera.id,camera]));
  let audible = null, position = index.from, layout = "auto", shouldPlay = false;
  let fullTile = null, wasNativeFullscreen = false, focusOnExit = null, draggedCamera = null;
  let workspaceFullscreen = false, sidebarCollapsed = false, timelineCollapsed = false;
  let clockAt = performance.now(), clockWall = position, clockRunning = false, speed = 1, frame = 0, stamp = 0;
  let repaintQueued = false;
  let lastRenderedSecond = null;
  const empty = make("div","chronologyEmpty");
  empty.append(make("span","chronologyEmptyTitle",text.empty));

  function point(now=performance.now()) {
    return clockRunning ? Math.min(index.to,clockWall + (now-clockAt)*speed) : position;
  }
  function navigate(when) {
    position = clamp(when,index.from,index.to);
    clockRunning=false; stamp++;
    if (position === index.to) shouldPlay = false;
    paint(true);
    schedule();
  }
  function setLayout() {
    grid.dataset.layout = layout;
    if (layout === "auto") {
      const active = index.entries.filter(camera => chosen.has(camera.id));
      const bounds = { width:grid.clientWidth, height:grid.clientHeight };
      for (const tile of layoutWorkspaceGrid(active,bounds)) {
        if (tile.xPct === undefined) continue;
        const node = tiles.get(tile.id).node;
        node.style.setProperty("--tile-left",`${tile.xPct*100}%`);
        node.style.setProperty("--tile-top",`${tile.yPct*100}%`);
        node.style.setProperty("--tile-width",`${tile.wPct*100}%`);
        node.style.setProperty("--tile-height",`${tile.hPct*100}%`);
      }
    } else {
      grid.style.setProperty("--columns",layout);
    }
    for (const button of layoutButtons) {
      button.setAttribute("aria-pressed",String(button.dataset.layout===layout));
      button.disabled=!chosen.size;
    }
  }
  function state(tile,key) {
    if (tile.viewport.dataset.state === key) return;
    tile.viewport.dataset.state = key;
    const message = key==="gap" ? "gap" : key==="error" ? "broken" : key==="loading" ? "loading" : null;
    tile.placeholderFull.textContent=message?text[message]:"";
    tile.placeholderShort.textContent=message?text[`${message}Short`]:"";
    tile.viewport.title=tile.placeholderFull.textContent;
    tile.placeholder.classList.toggle("archiveCenterHintError",key === "error");
    tile.placeholder.hidden = key === "ready";
  }

  function paintSound() {
    for (const [id,tile] of tiles) {
      tile.video.muted = audible !== id;
    }
    const sound = $("fullscreen-audio");
    const active = Boolean(fullTile && audible === fullTile.camera.id);
    sound.setAttribute("aria-pressed",String(active));
    sound.classList.toggle("isActive",active);
    if (fullTile) labelButton(sound,`${text.audio}: ${fullTile.camera.name}`);
  }

  function toggleSound(camera) {
    audible=audible===camera.id?null:camera.id;
    paintSound();
  }

  function useFullscreenTransport(full) {
    for (const id of ["back","play","forward"]) {
      $(id).classList.toggle("chronologyIconButton",!full);
      $(id).classList.toggle("chronologyFullscreenControlButton",full);
    }
    play.classList.toggle("primary",full);
    for (const button of rates) button.classList.toggle("chronologyFullscreenControlButton",full);
  }

  function applyWorkspaceFullscreen() {
    const showTabs = workspaceFullscreen && !fullTile;
    shell.classList.toggle("systemFullscreen",workspaceFullscreen);
    shell.classList.toggle("sidebarCollapsed",workspaceFullscreen && sidebarCollapsed);
    shell.classList.toggle("sidebarOpen",workspaceFullscreen && !sidebarCollapsed);
    shell.classList.toggle("timelineCollapsed",workspaceFullscreen && timelineCollapsed);
    document.documentElement.classList.toggle("portableWorkspaceFullscreen",workspaceFullscreen);
    document.body.classList.toggle("chronologySystemFullscreenBody",workspaceFullscreen);
    $("top-nav").inert = Boolean(fullTile);
    $("camera-panel").hidden = Boolean(fullTile) || showTabs && sidebarCollapsed;
    $("timeline-panel").hidden = Boolean(fullTile);
    $("timeline-home").hidden = workspaceFullscreen && timelineCollapsed;
    sidebarTab.hidden = timelineTab.hidden = !showTabs;
    workspaceExit.hidden = !showTabs || !sidebarCollapsed;
    sidebarTab.textContent = sidebarCollapsed ? "›" : "‹";
    timelineTab.textContent = timelineCollapsed ? "▾" : "▴";
    sidebarTab.setAttribute("aria-expanded",String(!sidebarCollapsed));
    timelineTab.setAttribute("aria-expanded",String(!timelineCollapsed));
    workspaceButton.setAttribute("aria-pressed",String(workspaceFullscreen));
    workspaceButton.querySelector("path").setAttribute("d",workspaceFullscreen
      ? "M3 8h5V3m8 0v5h5M3 16h5v5m8 0v-5h5" : "M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5");
    labelButton(workspaceButton,workspaceFullscreen ? text.exitWorkspace : text.fullWorkspace);
    labelButton(workspaceExit,text.exitWorkspace);
    labelButton(sidebarTab,sidebarCollapsed ? text.showCameras : text.hideCameras);
    labelButton(timelineTab,timelineCollapsed ? text.showTimeline : text.hideTimeline);
  }

  function refreshWorkspaceLayout() {
    applyWorkspaceFullscreen();
    alignRuler();
    setLayout();
  }

  function requestNativeFullscreen() {
    if (document.fullscreenElement) return;
    // The full-window CSS mode still works if native fullscreen is refused.
    try { shell.requestFullscreen?.()?.catch(()=>{}); } catch {}
  }

  function exitNativeFullscreen() {
    if (document.fullscreenElement !== shell) return;
    wasNativeFullscreen = false;
    try { document.exitFullscreen?.()?.catch(()=>{}); } catch {}
  }

  function enterWorkspaceFullscreen() {
    if (workspaceFullscreen || fullTile) return;
    workspaceFullscreen = true;
    sidebarCollapsed = timelineCollapsed = false;
    refreshWorkspaceLayout();
    requestNativeFullscreen();
  }

  function leaveWorkspaceFullscreen(exitNative=true) {
    if (!workspaceFullscreen) return;
    workspaceFullscreen = sidebarCollapsed = timelineCollapsed = false;
    if (fullTile) leaveTileFullscreen(false,false);
    else refreshWorkspaceLayout();
    if (exitNative) exitNativeFullscreen();
    workspaceButton.focus({preventScroll:true});
  }

  let gridScrollBeforeFullscreen = 0;
  function leaveTileFullscreen(exitNative=true, restoreFocus=true) {
    if (!fullTile) return;
    const focused = focusOnExit;
    fullTile.node.classList.remove("fullscreen");
    fullTile = focusOnExit = null;
    shell.removeAttribute("data-tile-fullscreen");
    $("fullscreen-controls").hidden = true;
    document.body.append($("fullscreen-controls"));
    $("timeline-home").append($("timeline"));
    $("timeline-header").prepend($("toolbar"));
    $("timeline").classList.remove("fullscreenScrubber");
    useFullscreenTransport(false);
    applyWorkspaceFullscreen();
    renderTracks(); setLayout(); paint(true);
    grid.scrollTop = gridScrollBeforeFullscreen;
    if (exitNative && !workspaceFullscreen) exitNativeFullscreen();
    if (restoreFocus && focused?.isConnected) focused.focus({preventScroll:true});
  }

  function toggleTileFullscreen(tile) {
    if (!tiles.has(tile.camera.id) || fullTile && fullTile !== tile) return;
    if (fullTile) { leaveTileFullscreen(); return; }
    focusOnExit = tile.full;
    gridScrollBeforeFullscreen = grid.scrollTop;
    fullTile = tile;
    for (const other of tiles.values()) {
      if (other !== tile) closeMedia(other);
    }
    shell.dataset.tileFullscreen = "true";
    applyWorkspaceFullscreen();
    tile.node.classList.add("fullscreen");
    $("fullscreen-camera").textContent = tile.camera.name;
    $("fullscreen-actions").prepend($("toolbar"));
    $("fullscreen-panel").prepend($("timeline"));
    $("timeline").classList.add("fullscreenScrubber");
    useFullscreenTransport(true);
    tile.viewport.append($("fullscreen-controls"));
    $("fullscreen-controls").hidden = false;
    renderTracks(); paintSound(); paint(true);
    $("fullscreen-exit").focus({preventScroll:true});
    requestNativeFullscreen();
  }

  function addTile(camera) {
    const node=make("article","chronologyTile"), head=make("header","chronologyTileBar");
    const full=make("button","chronologyTileTitle portableTileTitle",camera.name);
    const close=make("button","chronologyTileButton","×");
    const viewport=make("div","chronologyTileVideo"), video=make("video"), placeholder=make("div","archiveCenterHint");
    const placeholderFull=make("span","portableHintFull"), placeholderShort=make("span","portableHintShort");
    placeholder.append(placeholderFull,placeholderShort);
    node.dataset.camera = String(camera.id);
    node.tabIndex = -1;
    node.setAttribute("aria-label",camera.name);
    video.muted = audible!==camera.id;
    video.playsInline=true;
    full.type=close.type="button";
    labelButton(full,`${text.full}: ${camera.name}`);
    labelButton(close,`${text.remove}: ${camera.name}`);
    close.onclick=()=> {
      updateSelection(()=>chosen.delete(camera.id));
      cards.get(camera.id).button.focus();
    };
    head.append(full,close);
    viewport.append(video,placeholder);
    node.append(head,viewport);
    const tile={node,video,viewport,placeholder,placeholderFull,placeholderShort,camera,full,failed:false,retried:false,
      part:null,stamp:-1,pendingPlay:null,lastSeek:0,wait:null};
    full.onclick=()=>toggleTileFullscreen(tile);
    viewport.ondblclick=event=> {
      if (event.target.closest(".chronologyFullscreenPanel")) return;
      event.preventDefault();
      toggleTileFullscreen(tile);
    };
    tiles.set(camera.id,tile);
    for (const name of ["loadedmetadata","loadeddata","canplay","seeked","waiting"]) video.addEventListener(name,refreshMedia);
    video.addEventListener("error",()=>{
      if (tiles.get(camera.id)!==tile || !video.error || !video.hasAttribute("src")) return;
      failMedia(tile,[2,3].includes(video.error.code));
      refreshMedia();
    });
    return node;
  }
  function refreshMedia() {
    if (repaintQueued || frame) return; // A running (or waiting) group already has a frame scheduled.
    repaintQueued=true;
    queueMicrotask(()=>{
      repaintQueued=false;
      if (!frame) paint();
    });
  }
  function stopWaiting(tile) {
    if (tile.wait!==null) clearTimeout(tile.wait);
    tile.wait=null;
  }
  function closeMedia(tile) {
    stopWaiting(tile);
    openingFiles.delete(tile);
    tile.pendingPlay=null; tile.part=null; tile.stamp=-1; tile.lastSeek=0;
    tile.video.pause();
    if (tile.video.hasAttribute("src")) {
      tile.video.removeAttribute("src");
      tile.video.load();
    }
  }
  function failMedia(tile,retry) {
    closeMedia(tile);
    if (!retry || tile.retried) tile.failed=true;
    else tile.retried=true;
  }
  function waitForMedia(tile) {
    if (tile.wait===null && tile.video.hasAttribute("src")) {
      tile.wait=setTimeout(()=>{
        failMedia(tile,true);
        refreshMedia();
      },FILE_WAIT_MS);
    }
    return "loading";
  }
  function openMedia(tile) {
    if (openingFiles.size>=FILES_OPENING_LIMIT) return;
    openingFiles.add(tile);
    tile.video.preload="auto";
    tile.video.src=new URL(tile.camera.file.split("/").map(encodeURIComponent).join("/"),location.href).href;
  }
  function removeTile(camera) {
    const tile=tiles.get(camera.id);
    if (!tile) return;
    if (fullTile === tile) leaveTileFullscreen(true,false);
    tiles.delete(camera.id);
    closeMedia(tile);
    tile.node.remove();
    if (audible===camera.id) audible=null;
  }
  function prepareTile(tile,when,now) {
    const mapped=at(tile.camera.parts,when), video=tile.video;
    if (!mapped) {
      if (openingFiles.has(tile)) closeMedia(tile);
      else stopWaiting(tile);
      tile.part=null;
      return "gap";
    }
    if (tile.failed) return "error";
    if (!video.hasAttribute("src")) openMedia(tile);
    if (video.error) return waitForMedia(tile); // Let the media error handler classify the failed open.
    if (video.readyState<1) return waitForMedia(tile);
    if (!Number.isFinite(video.duration) || Math.abs(video.duration-tile.camera.duration)>.20) {
      failMedia(tile,false);
      return "error";
    }
    const target=Math.min(mapped.media, Math.max(mapped.part.lo, video.duration-.01));
    const changed=tile.part!==mapped.part || tile.stamp!==stamp;
    const drift=Math.abs(video.currentTime-target);
    const resync=shouldPlay && (clockRunning ? drift>.28 && now-tile.lastSeek>650 : drift>.08);
    if (!video.seeking && (changed || resync)) {
      tile.part=mapped.part; tile.stamp=stamp; tile.lastSeek=now;
      if (drift>.002) {
        video.pause(); video.currentTime=target;
      }
    }
    // At the last frame there may be no future frame to buffer.
    const required=shouldPlay && video.duration-target>.12 ? 3 : 2;
    if (video.seeking || video.readyState<required) return waitForMedia(tile);
    stopWaiting(tile);
    tile.retried=false;
    openingFiles.delete(tile);
    return "ready";
  }
  function playTile(tile) {
    const video=tile.video;
    if (video.playbackRate!==speed) video.playbackRate=speed;
    if (!video.paused || video.ended || tile.pendingPlay) return;
    const attempt=video.play();
    tile.pendingPlay=attempt;
    attempt.catch(error=>{
      if (tile.pendingPlay!==attempt || tiles.get(tile.camera.id)!==tile || error.name==="AbortError") return;
      failMedia(tile,false);
      refreshMedia();
    }).finally(()=>{if (tile.pendingPlay===attempt) tile.pendingPlay=null;});
  }
  function paint(force=false,now=performance.now()) {
    const second = Math.floor(position/1000);
    if (force || second!==lastRenderedSecond) {
      const label=timeFormat.format(position);
      $("current-date").textContent=dateFormat.format(position);
      $("current-clock").textContent=shortFormat.format(position);
      seek.setAttribute("aria-valuetext",label);
      lastRenderedSecond=second;
    }
    seek.value=String(Math.round(position-index.from));
    $("ruler-cursor").style.left=((position-index.from)/span*100)+"%";
    let loading=false;
    for (const tile of tiles.values()) {
      if (fullTile && tile !== fullTile) continue;
      const prepared=prepareTile(tile,position,now);
      state(tile,prepared);
      loading ||= prepared==="loading";
    }
    // Keep real gaps on the timeline; only a camera with expected media can
    // hold the clock. A file that fails explicitly must not stall the rest.
    const run=shouldPlay&&!loading;
    if (clockRunning!==run) {
      clockRunning=run; clockAt=now; clockWall=position;
    }
    for (const tile of tiles.values()) {
      if (run && (!fullTile || tile === fullTile) && tile.viewport.dataset.state==="ready") playTile(tile);
      else if (!tile.video.paused) tile.video.pause();
    }
    if (play.getAttribute("aria-pressed") !== String(shouldPlay) || !play.title) {
      play.firstElementChild.textContent=shouldPlay?"❚❚":"▶";
      labelButton(play,shouldPlay?text.pause:text.play);
      play.setAttribute("aria-pressed",String(shouldPlay));
    }
    play.disabled=!chosen.size;
    $("back").disabled=position<=index.from;
    $("forward").disabled=position>=index.to;
  }
  function tick(now) {
    frame=0;
    position=point(now);
    if (position===index.to) shouldPlay=false;
    paint(false,now);
    schedule();
  }
  function schedule() {
    if (shouldPlay && !frame) frame=requestAnimationFrame(tick);
    if (!shouldPlay && frame) { cancelAnimationFrame(frame); frame=0; }
  }
  function renderTracks() {
    const parent=$("tracks"), trackViewport=$("track-viewport");
    const cameras=fullTile ? [fullTile.camera] : index.entries.filter(camera=>chosen.has(camera.id));
    parent.replaceChildren();
    trackViewport.classList.toggle("isScrollLimited",cameras.length>5);
    const fragment=document.createDocumentFragment();
    for (const camera of cameras) {
      const line=make("div","chronologyTimelineTrackRow"), name=make("span","chronologyTimelineTrackLabel",camera.name);
      const bar=make("div","chronologyTimelineTrackLane");
      name.title=camera.name;
      // The exact intervals remain in the player. Collapse marks that land
      // on the same display cell instead of creating thousands of DOM nodes.
      const cells = new Uint8Array(1024);
      for (const part of camera.parts) {
        const left=Math.floor((part.start-index.from)/span*cells.length);
        const right=Math.ceil((part.stop-index.from)/span*cells.length);
        cells.fill(1,left,right);
      }
      for (let cell=0;cell<cells.length;) {
        if (!cells[cell]) { cell++; continue; }
        const start=cell;
        while (cells[cell]) cell++;
        const segment=make("i","chronologyTimelineRange");
        segment.style.left=(start/cells.length*100)+"%";
        segment.style.width=((cell-start)/cells.length*100)+"%";
        bar.append(segment);
      }
      bar.onclick=event=>{
        const box=bar.getBoundingClientRect();
        if (box.width) navigate(index.from + span*(event.clientX-box.left)/box.width);
      };
      if (fullTile) name.hidden = true;
      line.append(name,bar); fragment.append(line);
    }
    parent.append(fragment);
    alignRuler();
  }
  function alignRuler() {
    const tracks=$("track-viewport");
    $("timeline-frame").style.setProperty("--chronology-track-gutter",`${tracks.offsetWidth-tracks.clientWidth}px`);
  }
  function renderCameras() {
    empty.remove();
    let previous=null;
    for (const camera of index.entries) {
      if (!chosen.has(camera.id)) { removeTile(camera); continue; }
      const node=tiles.get(camera.id)?.node || addTile(camera);
      const edge=previous ? previous.nextElementSibling :grid.firstElementChild;
      if (node!==edge) grid.insertBefore(node,edge);
      previous=node;
    }
    if (!chosen.size) {
      position=point();
      shouldPlay=false;
      grid.append(empty);
    }
    for (const [id,{button,meta}] of cards) {
      const added = chosen.has(id), camera = camerasById.get(id);
      labelButton(button,`${added?text.show:text.add}: ${camera.name}`);
      meta.textContent=added?text.added:text.waiting;
    }
    $("add-all").disabled=chosen.size===index.entries.length;
    $("remove-all").disabled=!chosen.size;
    renderTracks(); setLayout(); paintSound(); paint(true); schedule();
  }
  function updateSelection(update) {
    position=point();
    update();
    renderCameras();
  }
  for (const camera of index.entries) {
    const button=make("button","chronologyCameraItem"), name=make("span","chronologyCameraName",camera.name);
    const meta=make("span","chronologyCameraMeta");
    button.type="button";
    button.draggable=true;
    button.dataset.camera=String(camera.id);
    button.onclick=()=> {
      if (!chosen.has(camera.id)) updateSelection(()=>chosen.add(camera.id));
      const tile = tiles.get(camera.id)?.node;
      tile?.scrollIntoView({block:"nearest",inline:"nearest"});
      tile?.focus({preventScroll:true});
    };
    button.ondragstart=event=> {
      if (chosen.has(camera.id) || !event.dataTransfer) { event.preventDefault(); return; }
      draggedCamera=camera.id;
      event.dataTransfer.effectAllowed="copy";
      event.dataTransfer.setData("application/x-km-vms-portable-camera",String(camera.id));
    };
    button.ondragend=()=> { draggedCamera=null; grid.removeAttribute("data-camera-drop"); };
    button.append(name,meta);
    cards.set(camera.id,{button,meta});
    $("camera-list").append(button);
  }
  grid.ondragover=event=> {
    if (draggedCamera===null || !event.dataTransfer) return;
    event.preventDefault(); event.dataTransfer.dropEffect="copy"; grid.dataset.cameraDrop="true";
  };
  grid.ondragleave=event=> {
    if (!grid.contains(event.relatedTarget)) grid.removeAttribute("data-camera-drop");
  };
  grid.ondrop=event=> {
    if (draggedCamera===null) return;
    event.preventDefault();
    const id=draggedCamera;
    draggedCamera=null; grid.removeAttribute("data-camera-drop");
    if (camerasById.has(id)) updateSelection(()=>chosen.add(id));
  };
  for (const button of layoutButtons) {
    button.onclick=()=> { layout=button.dataset.layout; setLayout(); };
  }
  $("add-all").onclick=()=>updateSelection(()=>index.entries.forEach(camera=>chosen.add(camera.id)));
  $("remove-all").onclick=()=>updateSelection(()=>chosen.clear());
  $("back").onclick=()=>navigate(point()-10000);
  $("forward").onclick=()=>navigate(point()+10000);
  appendAudioIcon($("fullscreen-audio"));
  $("fullscreen-audio").onclick=()=> { if (fullTile) toggleSound(fullTile.camera); };
  $("fullscreen-exit").onclick=()=>leaveTileFullscreen();
  workspaceButton.onclick=()=>workspaceFullscreen ? leaveWorkspaceFullscreen() : enterWorkspaceFullscreen();
  workspaceExit.onclick=()=>leaveWorkspaceFullscreen();
  sidebarTab.onclick=()=> {
    if (!workspaceFullscreen || fullTile) return;
    sidebarCollapsed = !sidebarCollapsed;
    refreshWorkspaceLayout();
  };
  timelineTab.onclick=()=> {
    if (!workspaceFullscreen || fullTile) return;
    timelineCollapsed = !timelineCollapsed;
    refreshWorkspaceLayout();
  };
  document.addEventListener("fullscreenchange",()=> {
    if (document.fullscreenElement===shell) {
      if (workspaceFullscreen || fullTile) wasNativeFullscreen=true;
      else exitNativeFullscreen();
    } else if (wasNativeFullscreen) {
      wasNativeFullscreen = false;
      if (workspaceFullscreen) leaveWorkspaceFullscreen(false);
      else if (fullTile) leaveTileFullscreen(false);
    }
  });
  play.onclick=()=> {
    position=point();
    if (!shouldPlay && position===index.to) navigate(index.from);
    shouldPlay=!shouldPlay;
    paint(true); schedule();
  };
  const rates=[...$("rate").querySelectorAll("[data-rate]")];
  for (const button of rates) {
    button.onclick=()=> {
      position=point(); speed=Number(button.dataset.rate); clockWall=position; clockAt=performance.now();
      for (const choice of rates) {
        choice.classList.toggle("active",choice===button);
        choice.setAttribute("aria-pressed",String(choice===button));
      }
      paint(true);
    };
  }
  seek.addEventListener("input",()=>navigate(index.from+Number(seek.value)));
  document.addEventListener("keydown",event=>{
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key==="Escape" && (fullTile || workspaceFullscreen)) {
      event.preventDefault();
      if (fullTile) leaveTileFullscreen();
      else leaveWorkspaceFullscreen();
      return;
    }
    if (event.target.closest?.("button,input,select")) return;
    if (event.code==="Space") { event.preventDefault(); play.click(); }
    else if (["ArrowLeft","ArrowRight"].includes(event.code)) {
      event.preventDefault(); navigate(point()+(event.code==="ArrowLeft"?-10000:10000));
    }
  });
  if ("ResizeObserver" in window) {
    new ResizeObserver(()=> { alignRuler(); setLayout(); }).observe($("track-viewport"));
    new ResizeObserver(setLayout).observe(grid);
  }
  window.addEventListener("resize",setLayout);
  applyWorkspaceFullscreen();
  renderCameras();
})();
