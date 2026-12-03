/* PC 원격제어 PWA — PC 에이전트 직통 (WebSocket + HTTP fallback) */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var DEFAULT_TOKEN = "3EvSGuDhlG1AumjiIjE2_O1Jbkao-4oBM0rI9fIewFc";
  var AI_KEY = "ci_live_5454f4587719a4fc786ed9b45c78b6e7ba2e8bb5c97f489b";
  var NTFY = "https://ntfy.sh";
  var TOPIC = "picklepc-12d8482474ea5078d2ced3191557ec316d06";
  var AI_MODELS_URL = "https://api.cheaperinference.com/v1/models";

  var FALLBACK_MODELS = [
    "claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5-fast",
    "gpt-4o-mini", "gpt-4.1-mini-fast", "gpt-5.4-mini-fast",
    "gpt-6.2-sol-fast", "gpt-6.2-astra-fast",
    "gemini-2.5-flash-lite", "gemini-3.8-flash", "gemini-4-neon-fast",
    "deepseek-v4.1-flash-1017-fast", "glm-5.3-flash", "glm-5.4",
    "grok-4.1-fast-non-reasoning", "qwen3.8-flash", "kimi-k3-fast",
    "llama-4-maverick"
  ];

  var store = {
    get: function (k, d) {
      try { var v = localStorage.getItem("pcrm." + k); return v === null ? d : v; } catch (e) { return d; }
    },
    set: function (k, v) { try { localStorage.setItem("pcrm." + k, String(v)); } catch (e) {} }
  };

  var S = {
    url: store.get("url", ""),
    token: store.get("token", "") || DEFAULT_TOKEN,
    mode: store.get("mode", "turbo"),
    fps: Number(store.get("fps", "1.7")),
    tap: store.get("tap", "left"),
    padSens: Math.min(4, Math.max(1, Number(store.get("sens", "2.2")) || 2.2)),
    model: store.get("model", "claude-haiku-5.5"),
    zoom: 1,
    ws: null,
    wsReady: false,
    online: false,
    connecting: false,
    hash: "",
    imgW: 0,
    imgH: 0,
    objUrl: "",
    latency: 0,
    screenW: 0,
    screenH: 0,
    curX: 0,
    curY: 0,
    lastFrame: 0,
    frames: 0,
    fpsAt: 0,
    fpsVal: 0,
    actId: 0,
    reconnectStep: 0,
    reconnectTimer: 0,
    httpTimer: 0,
    pingTimer: 0,
    pingSent: 0,
    connectingUrl: "",
    files: { root: "downloads", path: "" },
    uploading: false,
    ai: { running: false, stop: false, step: 0, history: [] },
    models: [],
    health: {},
    paused: false
  };

  /* ------------------------------------------------------------ 유틸 */
  var toastTimer = 0;
  function toast(msg, isErr) {
    var el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (isErr ? " err" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.className = "toast"; }, isErr ? 3800 : 2000);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
  }
  function fmtDur(sec) {
    if (!isFinite(sec) || sec <= 0) return "";
    if (sec < 60) return Math.ceil(sec) + "초";
    if (sec < 3600) return Math.floor(sec / 60) + "분 " + Math.ceil(sec % 60) + "초";
    return Math.floor(sec / 3600) + "시간 " + Math.floor((sec % 3600) / 60) + "분";
  }
  function haptic(ms) {
    try { if (navigator.vibrate) navigator.vibrate(ms || 8); } catch (e) {}
  }
  function setBar(id, pct) {
    var el = $(id);
    if (el) el.style.width = Math.max(0, Math.min(100, Number(pct) || 0)) + "%";
  }
  function setText(id, text) {
    var el = $(id);
    if (el) el.textContent = text;
  }

  /* ------------------------------------------------------------ 연결 */
  function setPill(text, cls) {
    var p = $("statusPill");
    p.textContent = text;
    p.className = "pill" + (cls ? " " + cls : "");
  }

  function setOnline(ok) {
    S.online = !!ok;
    if (ok) {
      S.reconnectStep = 0;
      setPill(S.wsReady ? "직통 연결" : "연결됨", "ok");
    } else {
      setPill("연결 끊김", "err");
    }
    $("latencyPill").className = "pill" + (ok ? " ok" : "");
  }

  async function api(path, opts) {
    opts = opts || {};
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, opts.timeout || 12000) : 0;
    var headers = { "Authorization": "Bearer " + S.token };
    var body = opts.body;
    if (body && typeof body !== "string") {
      body = JSON.stringify(body);
      headers["Content-Type"] = "application/json";
    }
    if (opts.headers) { for (var k in opts.headers) headers[k] = opts.headers[k]; }
    try {
      var res = await fetch(S.url + path, {
        method: opts.method || "GET",
        headers: headers,
        body: body,
        cache: "no-store",
        signal: ctrl ? ctrl.signal : undefined
      });
      var data = null;
      try { data = await res.json(); } catch (e) { data = null; }
      if (!res.ok || !data || data.ok === false) {
        var msg = (data && (data.error || data.detail)) || ("HTTP " + res.status);
        var err = new Error(msg);
        err.payload = data;
        err.status = res.status;
        throw err;
      }
      return data;
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async function fetchEndpoint() {
    var res = await fetch(NTFY + "/" + TOPIC + "/json?poll=1&since=all&t=" + Date.now(), { cache: "no-store" });
    if (!res.ok) throw new Error("주소 저장소 응답 오류 (HTTP " + res.status + ")");
    var text = await res.text();
    var best = null;
    text.split("\n").forEach(function (line) {
      if (!line.trim()) return;
      try {
        var m = JSON.parse(line);
        if (m && m.event === "message" && (!best || (m.time || 0) > (best.time || 0))) best = m;
      } catch (e) {}
    });
    if (!best) throw new Error("PC가 아직 주소를 올리지 않았어요. PC 전원과 pc-agent.py 실행을 확인해 주세요.");
    var payload = {};
    try { payload = JSON.parse(best.message || "{}"); } catch (e) {}
    var url = String(payload.url || "").trim().replace(/\/+$/, "");
    if (!url) throw new Error("PC 주소가 비어 있어요(터널이 꺼졌을 수 있어요).");
    return url;
  }

  async function health() {
    var h = await api("/health", { timeout: 7000 });
    S.health = h;
    S.online = true;
    if (h.screen && h.screen.w) {
      S.screenW = h.screen.w;
      S.screenH = h.screen.h;
    }
    setPill("연결됨 · " + (h.host || "PC"), "ok");
    $("latencyPill").className = "pill ok";
    setText("connStatus", "연결됨: " + (h.host || "PC") + " · " + (h.os || "") + " · 에이전트 " + (h.agent_version || h.version || "?"));
    $("connStatus").className = "statusline ok";
    setText("agentVer", (h.agent_version || h.version || "?") + " (" + (h.version || "?") + ")");
    var major = parseInt(String(h.version || "0").split(".")[0], 10) || 0;
    var legacy = $("legacyBox");
    if (legacy) legacy.classList.toggle("hide", major >= 3);
    setText("agentHost", h.host || "–");
    setText("infoUrl", S.url);
    setText("dashHost", h.host || "–");
    if (h.downloads) setText("upWhere", "저장 위치: " + h.downloads);
    return h;
  }

  async function connect(manual) {
    if (S.connecting) return;
    S.connecting = true;
    try {
      if (manual) S.url = String(manual).trim().replace(/\/+$/, "");
      if (!S.url) {
        setPill("주소 찾는 중…", "warn");
        try {
          S.url = await fetchEndpoint();
          store.set("url", S.url);
        } catch (e) {
          setPill("PC 꺼짐 · 대기", "warn");
          showEmpty(e.message);
          scheduleReconnect();
          return;
        }
      }
      setPill("연결 확인 중…", "warn");
      try {
        await health();
      } catch (e) {
        // 저장한 주소가 낡았으면 주소 저장소에서 새 주소를 한 번 더 찾는다.
        try {
          var fresh = await fetchEndpoint();
          if (fresh && fresh !== S.url) {
            S.url = fresh;
            store.set("url", S.url);
            await health();
          } else { throw e; }
        } catch (e2) {
          S.online = false;
          setPill("연결 안 됨", "err");
          $("connStatus").className = "statusline err";
          setText("connStatus", e2.message || e.message || "연결 실패");
          showEmpty(e2.message || e.message);
          scheduleReconnect();
          return;
        }
      }
      var major = parseInt(String((S.health.version || "0")).split(".")[0], 10) || 0;
      if (major >= 3) {
        showEmpty("");
        openWS();
        if (S.fps) startHttpLoop(); else stopHttpLoop();
      } else {
        S.wsReady = false;
        setPill("에이전트 업데이트 필요", "warn");
        showEmpty("PC 에이전트가 " + (S.health.version || "2.2") + "예요. 설정 → PC 에이전트에서 새 파일을 한 번만 덮어쓰면 바로 연결돼요.");
      }
      loadWindows();
    } finally {
      S.connecting = false;
    }
  }

  function scheduleReconnect() {
    clearTimeout(S.reconnectTimer);
    var steps = [1200, 2500, 5000, 9000, 15000, 22000];
    var wait = steps[Math.min(S.reconnectStep, steps.length - 1)];
    S.reconnectStep += 1;
    S.reconnectTimer = setTimeout(function () {
      if (document.hidden) { scheduleReconnect(); return; }
      connect();
    }, wait);
  }

  /* ------------------------------------------------------------ WebSocket */
  function openWS() {
    closeWS();
    if (!S.url) return;
    var wsUrl = S.url.replace(/^http/, "ws") + "/ws?token=" + encodeURIComponent(S.token);
    var ws;
    try { ws = new WebSocket(wsUrl); } catch (e) { startHttpLoop(); return; }
    ws.binaryType = "blob";
    S.ws = ws;
    var guard = setTimeout(function () { try { ws.close(); } catch (e) {} }, 6000);
    ws.onopen = function () {
      clearTimeout(guard);
      S.wsReady = true;
      S.wsFails = 0;
      S.online = true;
      setOnline(true);
      sendCfg();
      startPing();
      stopHttpLoop();
      $("shotInfo").textContent = "실시간 직통 · " + (S.mode === "turbo" ? "터보" : S.mode === "balanced" ? "균형" : "선명");
    };
    ws.onmessage = function (ev) {
      if (typeof ev.data === "string") { handleWsJson(ev.data); return; }
      applyBlob(ev.data);
    };
    ws.onclose = function () {
      S.wsReady = false;
      S.pingSent = 0;
      stopPing();
      S.wsFails = (S.wsFails || 0) + 1;
      if (S.online) startHttpLoop();
      if (S.wsFails < 3) scheduleReconnect();
      else setPill("HTTP 모드", "warn");
    };
    ws.onerror = function () {};
  }

  function closeWS() {
    if (S.ws) {
      try { S.ws.onclose = null; S.ws.close(); } catch (e) {}
      S.ws = null;
    }
    S.wsReady = false;
  }

  function sendCfg() {
    if (!S.wsReady || !S.ws || S.ws.readyState !== 1) return;
    try {
      S.ws.send(JSON.stringify({
        t: "cfg",
        mode: S.mode,
        fps: S.fps || 0,
        paused: !screenVisible() || !S.fps
      }));
    } catch (e) {}
  }

  function handleWsJson(text) {
    var m;
    try { m = JSON.parse(text); } catch (e) { return; }
    if (!m || !m.t) return;
    if (m.t === "hello") {
      $("agentVer").textContent = (m.agent_version || m.version || "?") + " (" + (m.version || "?") + ")";
      return;
    }
    if (m.t === "stat") {
      renderStat(m);
      return;
    }
    if (m.t === "pong") {
      if (m.ts) {
        S.latency = Math.max(1, Date.now() - Number(m.ts));
        $("latencyPill").textContent = S.latency + " ms";
      }
      return;
    }
    if (m.t === "act_result") {
      if (m.ms != null) {
        S.latency = m.ms;
        $("latencyPill").textContent = m.ms + " ms";
      }
      if (m.ok === false && m.error) toast(m.error, true);
      var r = m.result || {};
      if (typeof r.x === "number" && S.screenW) {
        S.curX = r.x; S.curY = r.y;
        setGhost(r.x / Math.max(1, S.screenW - 1), r.y / Math.max(1, S.screenH - 1));
      }
      return;
    }
    if (m.t === "cfg") return;
  }

  function startPing() {
    stopPing();
    S.pingTimer = setInterval(function () {
      if (!S.wsReady || !S.ws || S.ws.readyState !== 1) return;
      try { S.ws.send(JSON.stringify({ t: "ping", ts: Date.now() })); } catch (e) {}
    }, 4000);
  }
  function stopPing() {
    if (S.pingTimer) { clearInterval(S.pingTimer); S.pingTimer = 0; }
  }

  /* ------------------------------------------------------------ 프레임 */
  function applyBlob(blob) {
    var url = URL.createObjectURL(blob);
    var prev = S.objUrl;
    S.objUrl = url;
    var img = $("screen");
    img.src = url;
    S.lastFrame = performance.now();
    S.frames += 1;
    if (prev) setTimeout(function () { try { URL.revokeObjectURL(prev); } catch (e) {} }, 2500);
  }

  function b64ToBlob(b64) {
    var bin = atob(b64);
    var arr = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i += 1) arr[i] = bin.charCodeAt(i);
    return new Blob([arr], { type: "image/jpeg" });
  }

  function applyB64(b64, w, h) {
    if (!b64) return;
    if (w && h) { S.imgW = w; S.imgH = h; }
    applyBlob(b64ToBlob(b64));
  }

  function showEmpty(msg) {
    var box = $("screenEmpty");
    if (!msg) { box.classList.add("hide"); return; }
    box.classList.remove("hide");
    setText("emptyTitle", S.online ? "화면을 기다리는 중이에요" : "PC에 연결하는 중이에요");
    if (msg) setText("emptySub", msg);
  }

  var img = $("screen");
  img.addEventListener("load", function () {
    showEmpty("");
    if (img.naturalWidth && img.naturalHeight) {
      S.imgW = img.naturalWidth;
      S.imgH = img.naturalHeight;
      var w = img.naturalWidth, h = img.naturalHeight;
      $("shotInfo").textContent = w + "×" + h + " · " +
        new Date().toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      if (!S.screenW) { S.screenW = w; S.screenH = h; }
    }
    if (!S.online) setOnline(true);
  });
  img.addEventListener("error", function () {
    if (!S.online) showEmpty("화면을 받지 못했어요. PC가 꺼졌거나 주소가 바뀌었을 수 있어요.");
  });

  /* ------------------------------------------------------------ HTTP 프레임 루프 */
  function startHttpLoop() {
    if (S.httpTimer || S.wsReady) return;
    httpTick();
  }
  function stopHttpLoop() {
    if (S.httpTimer) { clearTimeout(S.httpTimer); S.httpTimer = 0; }
  }
  async function httpTick() {
    S.httpTimer = 0;
    if (S.wsReady || !S.url) return;
    if (!screenVisible() || !S.fps) {
      if (!S.paused) { S.paused = true; }
      return;
    }
    S.paused = false;
    var t0 = performance.now();
    try {
      var r = await api("/screenshot?mode=" + encodeURIComponent(S.mode) + "&since=" + encodeURIComponent(S.hash), { timeout: 9000 });
      S.online = true;
      if (r.hash) S.hash = r.hash;
      if (r.unchanged) {
        $("shotInfo").textContent = (S.imgW || r.w) + "×" + (S.imgH || r.h) + " · 변화 없음 · " + Math.round(performance.now() - t0) + "ms";
      } else if (r.image_b64) {
        S.frames += 1;
        S.lastFrame = performance.now();
        applyB64(r.image_b64, r.w, r.h);
      }
      setPill("연결됨 · " + (S.health.host || "PC"), "ok");
    } catch (e) {
      if (/없는 경로|not found|404/i.test(e.message || "")) {
        setPill("에이전트 업데이트 필요", "warn");
        showEmpty("PC 에이전트가 예전 버전이에요. 설정 → PC 에이전트에서 새 파일을 한 번만 덮어써 주세요.");
        return;
      }
      S.online = false;
      setPill("연결 끊김", "err");
      showEmpty(e.message);
      scheduleReconnect();
    }
    var gap = Math.max(120, 1000 / Math.max(0.3, S.fps));
    if (!document.hidden && screenVisible()) S.httpTimer = setTimeout(httpTick, gap);
  }

  /* ------------------------------------------------------------ 상태 표시 */
  function renderStat(d) {
    if (d.cpu != null) {
      $("vCpu").innerHTML = Math.round(d.cpu) + "<small>%</small>";
      setBar("barCpu", d.cpu);
    }
    if (d.ram != null) {
      $("vRam").innerHTML = Math.round(d.ram) + "<small>%</small>";
      setBar("barRam", d.ram);
      setText("tRam", (d.ram_used != null ? d.ram_used : "?") + " / " + (d.ram_total != null ? d.ram_total : "?") + " GB");
    }
    if (d.battery_present) {
      $("vBat").innerHTML = (d.battery != null ? d.battery : "?") + "<small>%</small>";
      setBar("barBat", d.battery);
      setText("tBat", d.plugged ? "충전 중" : "배터리");
    } else if (d.battery_present === false) {
      $("vBat").textContent = "없음";
      $("tBat").textContent = "데스크톱";
      $("chipBat").classList.remove("warn", "err");
    }
    if (d.window != null) {
      setText("vWin", d.window || "–");
      setText("tWin", d.proc || "");
    }
    if (d.capture_error) {
      $("shotInfo").textContent = "캡처 불가: " + d.capture_error;
    }
    S.framesLabel = d.mode;
  }

  function renderSys(info) {
    var flat = {
      cpu: info.cpu && info.cpu.percent,
      ram: info.ram && info.ram.percent,
      ram_used: info.ram && info.ram.used_gb,
      ram_total: info.ram && info.ram.total_gb,
      battery: info.battery && info.battery.percent,
      battery_present: info.battery && info.battery.present,
      plugged: info.battery && info.battery.plugged,
      window: info.window && info.window.title,
      proc: info.window && info.window.proc
    };
    renderStat(flat);
    if (info.disk) {
      $("vDisk").innerHTML = Math.round(info.disk.percent || 0) + "<small>%</small>";
      setBar("barDisk", info.disk.percent);
      setText("tDisk", "여유 " + (info.disk.free_gb || 0) + " GB");
    }
    if (info.screen && info.screen.w) { S.screenW = info.screen.w; S.screenH = info.screen.h; }
    if (info.host) {
      setText("dashHost", info.host);
      var up = info.uptime ? Math.floor(info.uptime / 3600) + "시간 " + Math.floor((info.uptime % 3600) / 60) + "분" : "";
      var parts = [info.host, info.os || "", up ? "켜진 지 " + up : "", info.screen ? info.screen.w + "×" + info.screen.h : ""];
      $("hostLine").innerHTML = parts.filter(Boolean).map(function (p) { return "<span>" + esc(p) + "</span>"; }).join("<span>·</span>");
      setText("dashAge", "LIVE");
    }
  }

  async function loadSysinfo() {
    if (!S.url) return;
    try {
      var info = await api("/sysinfo", { timeout: 9000 });
      renderSys(info);
      setOnline(true);
    } catch (e) {
      // 상태 조회 실패는 연결 끊김으로 단정하지 않는다(프레임이 오고 있으면 살아 있는 것).
    }
  }

  /* ------------------------------------------------------------ 탭 */
  var WIDE = window.matchMedia("(min-width:1080px)");
  function setTab(name) {
    document.body.dataset.tab = name;
    var btns = document.querySelectorAll("#tabs button");
    for (var i = 0; i < btns.length; i += 1) btns[i].classList.toggle("on", btns[i].dataset.tab === name);
    var panes = document.querySelectorAll(".pane");
    for (var j = 0; j < panes.length; j += 1) panes[j].classList.toggle("active", panes[j].id === "pane-" + name);
    if (WIDE.matches) {
      if (name === "screen") window.scrollTo({ top: 0, behavior: "smooth" });
      else {
        var el = $("pane-" + name);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
    if (name === "windows") loadWindows();
    if (name === "files" && !$("fileList").dataset.loaded) loadFiles(S.files.root, S.files.path);
    if (name === "ai" && !S.models.length) loadModels(false);
    syncStreamState();
  }
  document.querySelectorAll("#tabs button").forEach(function (b) {
    b.addEventListener("click", function () { setTab(b.dataset.tab); });
  });
  WIDE.addEventListener("change", function () { setTab(document.body.dataset.tab || "screen"); });

  function screenVisible() {
    if (WIDE.matches) return !document.hidden;
    return document.body.dataset.tab === "screen" && !document.hidden;
  }
  function syncStreamState() {
    var want = screenVisible() && S.fps > 0;
    if (S.wsReady && S.ws && S.ws.readyState === 1) {
      try { S.ws.send(JSON.stringify({ t: want ? "resume" : "pause" })); } catch (e) {}
    }
    if (!want) stopHttpLoop();
    else if (!S.wsReady && S.online) startHttpLoop();
  }
  document.addEventListener("visibilitychange", function () {
    syncStreamState();
    if (!document.hidden && !S.wsReady && S.online) openWS();
  });

  /* ------------------------------------------------------------ 화면 조작 */
  var wrap = $("screenWrap");
  var ghost = $("ghost");
  var rippleA = $("rippleA");
  var rippleB = $("rippleB");
  var dragLine = $("dragLine");

  function imgArea() {
    var r = img.getBoundingClientRect();
    var wr = wrap.getBoundingClientRect();
    var nw = img.naturalWidth || 16, nh = img.naturalHeight || 9;
    if (!r.width || !r.height) return null;
    var scale = Math.min(r.width / nw, r.height / nh);
    var dw = nw * scale, dh = nh * scale;
    return {
      ox: r.left - wr.left + wrap.scrollLeft + (r.width - dw) / 2,
      oy: r.top - wr.top + wrap.scrollTop + (r.height - dh) / 2,
      dw: dw, dh: dh
    };
  }

  function relPoint(ev) {
    var r = img.getBoundingClientRect();
    var nw = img.naturalWidth, nh = img.naturalHeight;
    if (!nw || !nh || !r.width || !r.height) return null;
    var scale = Math.min(r.width / nw, r.height / nh);
    var dw = nw * scale, dh = nh * scale;
    var ox = r.left + (r.width - dw) / 2;
    var oy = r.top + (r.height - dh) / 2;
    var x = ev.clientX - ox, y = ev.clientY - oy;
    if (x < 0 || y < 0 || x > dw || y > dh) return null;
    return { rx: x / dw, ry: y / dh, cx: ev.clientX, cy: ev.clientY };
  }

  var ghostTimer = 0;
  function setGhost(fx, fy) {
    var m = imgArea();
    if (!m) return;
    ghost.style.left = (m.ox + fx * m.dw) + "px";
    ghost.style.top = (m.oy + fy * m.dh) + "px";
    ghost.classList.add("show");
    clearTimeout(ghostTimer);
    ghostTimer = setTimeout(function () { ghost.classList.remove("show"); }, 1800);
  }

  function ripple(p, which) {
    var el = which === "b" ? rippleB : rippleA;
    var wr = wrap.getBoundingClientRect();
    el.style.left = (p.cx - wr.left + wrap.scrollLeft) + "px";
    el.style.top = (p.cy - wr.top + wrap.scrollTop) + "px";
    el.classList.remove("show");
    void el.offsetWidth;
    el.classList.add("show");
    setTimeout(function () { el.classList.remove("show"); }, 700);
  }

  function drawDragLine(a, b) {
    var wr = wrap.getBoundingClientRect();
    var x1 = a.cx - wr.left + wrap.scrollLeft, y1 = a.cy - wr.top + wrap.scrollTop;
    var x2 = b.cx - wr.left + wrap.scrollLeft, y2 = b.cy - wr.top + wrap.scrollTop;
    var len = Math.sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1));
    var ang = Math.atan2(y2 - y1, x2 - x1) * 180 / Math.PI;
    dragLine.style.left = x1 + "px";
    dragLine.style.top = y1 + "px";
    dragLine.style.width = Math.max(1, len) + "px";
    dragLine.style.transform = "rotate(" + ang + "deg)";
    dragLine.classList.add("show");
    setTimeout(function () { dragLine.classList.remove("show"); }, 800);
  }

  function sendAct(obj) {
    if (!S.url) { toast("먼저 PC에 연결해 주세요.", true); return; }
    obj.mode = obj.mode || S.mode;
    if (S.wsReady && S.ws && S.ws.readyState === 1) {
      obj.id = ++S.actId;
      try { S.ws.send(JSON.stringify(Object.assign({ t: "act" }, obj))); return; } catch (e) {}
    }
    actHttp(obj).catch(function (e) { toast(e.message || "조작 실패", true); });
  }

  async function actHttp(obj) {
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, 9000) : 0;
    try {
      var res = await fetch(S.url + "/act?fmt=jpeg", {
        method: "POST",
        headers: { "Authorization": "Bearer " + S.token, "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ mode: S.mode }, obj)),
        cache: "no-store",
        signal: ctrl ? ctrl.signal : undefined
      });
      var ctype = res.headers.get("Content-Type") || "";
      if (res.ok && ctype.indexOf("image") >= 0) {
        var blob = await res.blob();
        applyBlob(blob);
        var h = res.headers.get("X-Image-Hash");
        if (h) S.hash = h;
        var ms = res.headers.get("X-Act-Ms");
        if (ms) { S.latency = Number(ms); $("latencyPill").textContent = ms + " ms"; }
        S.online = true;
        showEmpty("");
        return { ok: true };
      }
      var data = {};
      try { data = await res.json(); } catch (e) {}
      throw new Error(data.error || ("조작 실패 (HTTP " + res.status + ")"));
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  /* ---- 화면 터치 제스처 (정밀) ---- */
  var TP = {
    pointers: new Map(),
    start: null, last: null, t0: 0, moved: 0,
    dragging: false, longFired: false, longTimer: 0,
    two: false, twoY: 0, twoMoved: 0, twoT0: 0, scrAcc: 0, scrTimer: 0,
    moveTimer: 0, lastMove: 0, lastTapAt: 0
  };
  var LONG_PRESS = 350;
  var DRAG_START = 6;

  function applyTouchAction() {
    wrap.style.touchAction = S.zoom > 1 ? "pan-x pan-y" : "none";
  }

  function twoAvgScreenY() {
    var sum = 0, n = 0;
    TP.pointers.forEach(function (p) { sum += p.y; n += 1; });
    return n ? sum / n : 0;
  }

  function cancelLongPress() {
    clearTimeout(TP.longTimer);
    TP.longTimer = 0;
  }

  function screenDragStart(p) {
    TP.dragging = true;
    sendAct({ type: "move", rx: p.rx, ry: p.ry });
    sendAct({ type: "mouse_btn", button: "left", action: "down" });
    haptic(12);
    setGhost(p.rx, p.ry);
  }
  function screenDragMove(p) {
    var now = Date.now();
    if (now - TP.lastMove < 28) { TP.last = p; return; }
    TP.lastMove = now;
    sendAct({ type: "move", rx: p.rx, ry: p.ry });
    setGhost(p.rx, p.ry);
  }
  function screenDragEnd() {
    if (!TP.dragging) return;
    TP.dragging = false;
    sendAct({ type: "mouse_btn", button: "left", action: "up" });
    haptic(8);
  }

  wrap.addEventListener("pointerdown", function (ev) {
    if (ev.pointerType === "mouse" && ev.button !== 0) return;
    var p = relPoint(ev);
    if (!p) return;
    if (ev.pointerType !== "mouse") ev.preventDefault();
    try { wrap.setPointerCapture(ev.pointerId); } catch (e) {}
    TP.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    ripple(p, "a");
    setGhost(p.rx, p.ry);

    if (TP.pointers.size === 1) {
      TP.start = p; TP.last = p; TP.t0 = Date.now(); TP.moved = 0;
      TP.dragging = false; TP.longFired = false; TP.two = false;
      cancelLongPress();
      TP.longTimer = setTimeout(function () {
        if (TP.dragging || TP.moved >= DRAG_START || TP.pointers.size !== 1) return;
        TP.longFired = true;
        ripple(TP.start, "b");
        sendAct({ type: "mouse_btn", button: "right", action: "click" });
        haptic(30);
      }, LONG_PRESS);
    } else if (TP.pointers.size === 2) {
      cancelLongPress();
      if (TP.dragging) screenDragEnd();
      TP.two = true;
      TP.twoY = twoAvgScreenY();
      TP.twoMoved = 0;
      TP.twoT0 = Date.now();
      TP.scrAcc = 0;
    }
  });

  wrap.addEventListener("pointermove", function (ev) {
    if (!TP.pointers.has(ev.pointerId)) return;
    if (ev.pointerType !== "mouse") ev.preventDefault();
    TP.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });

    if (TP.two && TP.pointers.size >= 2) {
      var y = twoAvgScreenY();
      var d = y - TP.twoY;
      TP.twoY = y;
      TP.twoMoved += Math.abs(d);
      TP.scrAcc += d * 12;
      if (!TP.scrTimer) {
        TP.scrTimer = setTimeout(function () { TP.scrTimer = 0; flushScreenScroll(); }, 28);
      }
      return;
    }

    if (!TP.start || ev.pointerId !== TP.pointers.keys().next().value) return;
    var p = relPoint(ev);
    if (!p) return;
    var step = Math.abs(p.cx - TP.last.cx) + Math.abs(p.cy - TP.last.cy);
    TP.moved += step;
    TP.last = p;
    if (!TP.dragging && TP.moved >= DRAG_START) {
      cancelLongPress();
      screenDragStart(TP.start);
    }
    if (TP.dragging) screenDragMove(p);
  });

  function flushScreenScroll() {
    var dy = Math.round(TP.scrAcc);
    if (!dy) return;
    TP.scrAcc -= dy;
    if (S.wsReady && S.ws && S.ws.readyState === 1) {
      try { S.ws.send(JSON.stringify({ t: "act", id: ++S.actId, type: "scroll", dy: dy })); return; } catch (e) {}
    }
    actHttp({ type: "scroll", dy: dy }).catch(function () {});
  }

  function screenRelease(ev, canceled) {
    if (ev && ev.pointerId != null) TP.pointers.delete(ev.pointerId);
    if (ev && ev.pointerType !== "mouse") { try { ev.preventDefault(); } catch (e) {} }
    cancelLongPress();

    if (TP.pointers.size === 1 && TP.two) {
      TP.two = false;
      var rest = null;
      TP.pointers.forEach(function (q, id) { rest = { id: id, x: q.x, y: q.y }; });
      if (rest) {
        TP.start = null; TP.moved = 999;
      }
      return;
    }
    if (TP.pointers.size > 0) return;

    if (TP.two) {
      flushScreenScroll();
      clearTimeout(TP.scrTimer); TP.scrTimer = 0;
      TP.two = false;
    }

    if (TP.dragging) { screenDragEnd(); }
    else if (!TP.longFired && TP.start && TP.moved < DRAG_START && !canceled) {
      var p = TP.last || TP.start;
      var now = Date.now();
      var isDouble = now - TP.lastTapAt < 320 &&
        Math.abs(p.cx - (TP.lastTapCx || 0)) < 30 && Math.abs(p.cy - (TP.lastTapCy || 0)) < 30;
      var button = S.tap || "left";
      if (isDouble) {
        // 첫 탭이 이미 좌클릭으로 들어갔으므로 두 번째 탭까지 같은 자리에서 빠르게 오면
        // Windows 가 더블클릭으로 이어 받는다. (더블 모드면 두 번을 한 번에 보낸다)
        if (button === "double") button = "double";
        TP.lastTapAt = 0;
      } else {
        TP.lastTapAt = now; TP.lastTapCx = p.cx; TP.lastTapCy = p.cy;
      }
      sendAct({ type: "click", rx: p.rx, ry: p.ry, button: button });
      haptic(8);
    }
    TP.start = null;
    TP.moved = 0;
    TP.longFired = false;
  }

  wrap.addEventListener("pointerup", function (ev) { screenRelease(ev, false); });
  wrap.addEventListener("pointercancel", function (ev) { screenRelease(ev, true); });
  wrap.addEventListener("contextmenu", function (ev) { ev.preventDefault(); });
  ["touchstart", "touchmove", "touchend"].forEach(function (name) {
    wrap.addEventListener(name, function (ev) {
      if (S.zoom <= 1 && ev.cancelable) ev.preventDefault();
    }, { passive: false });
  });

  /* ------------------------------------------------------------ 키 */
  var KEYS = [
    ["Win", ["win"]], ["Esc", ["esc"]], ["Tab", ["tab"]], ["Enter", ["enter"]], ["⌫", ["backspace"]],
    ["Del", ["delete"]], ["↑", ["up"]], ["↓", ["down"]], ["←", ["left"]], ["→", ["right"]],
    ["F5", ["f5"]], ["Ctrl+C", ["ctrl", "c"]], ["Ctrl+V", ["ctrl", "v"]], ["Ctrl+X", ["ctrl", "x"]],
    ["Ctrl+Z", ["ctrl", "z"]], ["Ctrl+A", ["ctrl", "a"]], ["Ctrl+W", ["ctrl", "w"]],
    ["Alt+Tab", ["alt", "tab"]], ["Alt+F4", ["alt", "f4"]], ["Win+D", ["win", "d"]]
  ];
  (function buildKeys() {
    var box = $("keyBar");
    KEYS.forEach(function (k) {
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = k[0];
      b.addEventListener("click", function () {
        sendAct({ type: "hotkey", keys: k[1] });
        haptic();
      });
      box.appendChild(b);
    });
  })();

  /* ------------------------------------------------------------ 마우스 패드 */
  var pad = $("pad"), padDot = $("padDot"), padPos = $("padPos");
  var PAD = {
    on: false, id: null, pointers: new Map(), lastX: 0, lastY: 0, accX: 0, accY: 0,
    moved: 0, t0: 0, timer: 0, sending: false, lock: false,
    scroll: false, scrAcc: 0, scrTimer: 0, twoY: 0, twoMoved: 0, twoT0: 0
  };

  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function padGain() { return clamp(Number(S.padSens) || 2.2, 1, 4); }

  function schedulePadFlush() {
    if (PAD.timer) return;
    PAD.timer = setTimeout(function () { PAD.timer = 0; flushPad(); }, 30);
  }

  function sendMove(dx, dy) {
    if (S.wsReady && S.ws && S.ws.readyState === 1) {
      try {
        S.ws.send(JSON.stringify({ t: "act", id: ++S.actId, type: "move", dx: dx, dy: dy }));
        return;
      } catch (e) {}
    }
    if (PAD.sending) { PAD.accX += dx; PAD.accY += dy; return; }
    PAD.sending = true;
    actHttp({ type: "move", dx: dx, dy: dy }).catch(function () {}).then(function () {
      PAD.sending = false;
      if (Math.abs(PAD.accX) >= 1 || Math.abs(PAD.accY) >= 1) schedulePadFlush();
    });
  }

  function flushPad() {
    var dx = Math.round(PAD.accX), dy = Math.round(PAD.accY);
    if (!dx && !dy) return;
    PAD.accX -= dx; PAD.accY -= dy;
    if (S.screenW) {
      S.curX = clamp(S.curX + dx, 0, S.screenW - 1);
      S.curY = clamp(S.curY + dy, 0, S.screenH - 1);
      setGhost(S.curX / Math.max(1, S.screenW - 1), S.curY / Math.max(1, S.screenH - 1));
    }
    sendMove(dx, dy);
  }

  function flushScroll() {
    var dy = Math.round(PAD.scrAcc);
    if (!dy) return;
    PAD.scrAcc -= dy;
    if (S.wsReady && S.ws && S.ws.readyState === 1) {
      try { S.ws.send(JSON.stringify({ t: "act", id: ++S.actId, type: "scroll", dy: dy })); return; } catch (e) {}
    }
    actHttp({ type: "scroll", dy: dy }).catch(function () {});
  }

  function padDotAt(ev) {
    var r = pad.getBoundingClientRect();
    padDot.style.left = (ev.clientX - r.left) + "px";
    padDot.style.top = (ev.clientY - r.top) + "px";
    padDot.classList.add("show");
  }

  function twoAvgY() {
    var sum = 0, n = 0;
    PAD.pointers.forEach(function (p) { sum += p.y; n += 1; });
    return n ? sum / n : 0;
  }

  pad.addEventListener("pointerdown", function (ev) {
    if (ev.pointerType === "mouse" && ev.button !== 0) return;
    if (ev.pointerType !== "mouse") ev.preventDefault();
    PAD.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    try { pad.setPointerCapture(ev.pointerId); } catch (e) {}
    pad.classList.add("on");
    if (PAD.pointers.size === 1) {
      PAD.on = true; PAD.id = ev.pointerId;
      PAD.lastX = ev.clientX; PAD.lastY = ev.clientY;
      PAD.accX = 0; PAD.accY = 0; PAD.moved = 0; PAD.t0 = Date.now();
      PAD.scroll = false;
      padDotAt(ev);
    } else if (PAD.pointers.size === 2) {
      PAD.scroll = true;
      PAD.scrAcc = 0;
      PAD.twoY = twoAvgY();
      PAD.twoMoved = 0;
      PAD.twoT0 = Date.now();
      padDotAt(ev);
    }
  });

  pad.addEventListener("pointermove", function (ev) {
    if (!PAD.pointers.has(ev.pointerId)) return;
    if (ev.pointerType !== "mouse") ev.preventDefault();
    PAD.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });

    if (PAD.scroll && PAD.pointers.size >= 2) {
      var y = twoAvgY();
      var d = y - PAD.twoY;
      PAD.twoY = y;
      PAD.twoMoved += Math.abs(d);
      PAD.scrAcc += d * 12;
      if (!PAD.scrTimer) {
        PAD.scrTimer = setTimeout(function () { PAD.scrTimer = 0; flushScroll(); }, 30);
      }
      padDotAt(ev);
      return;
    }

    if (!PAD.on || ev.pointerId !== PAD.id) return;
    var dx = ev.clientX - PAD.lastX;
    var dy = ev.clientY - PAD.lastY;
    PAD.lastX = ev.clientX; PAD.lastY = ev.clientY;
    PAD.moved += Math.abs(dx) + Math.abs(dy);
    // 감도(1.0~4.0) × 속도 가속(빠르게 끌수록 더 크게)
    var speed = Math.sqrt(dx * dx + dy * dy);
    var accel = 1 + Math.min(1.6, speed / 16);
    var g = padGain() * accel;
    PAD.accX = clamp(PAD.accX + dx * g, -2000, 2000);
    PAD.accY = clamp(PAD.accY + dy * g, -2000, 2000);
    schedulePadFlush();
    padDotAt(ev);
  });

  function padRelease(ev) {
    if (ev && ev.pointerId != null) PAD.pointers.delete(ev.pointerId);
    if (ev && ev.pointerType !== "mouse") { try { ev.preventDefault(); } catch (e) {} }

    if (PAD.pointers.size === 1 && PAD.scroll) {
      // 두 손가락 중 하나만 떼면 남은 손가락으로 이동 모드 복귀
      PAD.scroll = false;
      var rest = null;
      PAD.pointers.forEach(function (p, id) { rest = { id: id, x: p.x, y: p.y }; });
      if (rest) {
        PAD.on = true; PAD.id = rest.id;
        PAD.lastX = rest.x; PAD.lastY = rest.y;
        PAD.accX = 0; PAD.accY = 0; PAD.moved = 999;
      }
      return;
    }
    if (PAD.pointers.size > 0) return;

    pad.classList.remove("on");
    padDot.classList.remove("show");
    clearTimeout(PAD.timer); PAD.timer = 0;

    if (PAD.scroll) {
      flushScroll();
      clearTimeout(PAD.scrTimer); PAD.scrTimer = 0;
      if (PAD.twoMoved < 14 && Date.now() - PAD.twoT0 < 400 && !PAD.lock) {
        sendMouse("right", "click");
      }
      PAD.scroll = false;
    } else {
      if (Math.abs(PAD.accX) >= 1 || Math.abs(PAD.accY) >= 1) flushPad();
      var tap = PAD.moved < 10 && (Date.now() - PAD.t0) < 500 && !PAD.lock;
      if (tap) { sendMouse("left", "click"); haptic(); }
    }
    PAD.on = false; PAD.id = null;
  }
  pad.addEventListener("pointerup", padRelease);
  pad.addEventListener("pointercancel", padRelease);
  pad.addEventListener("contextmenu", function (ev) { ev.preventDefault(); });
  // 모바일 브라우저가 패드 터치를 스크롤/새로고침으로 가로채지 않게
  ["touchstart", "touchmove", "touchend"].forEach(function (name) {
    pad.addEventListener(name, function (ev) {
      if (ev.touches && ev.touches.length >= 1) ev.preventDefault();
    }, { passive: false });
  });

  function padBtn(button, action) {
    sendAct({ type: "mouse_btn", button: button, action: action });
    haptic();
  }
  function sendMouse(button, action) { padBtn(button, action); }
  $("btnPadLeft").addEventListener("click", function () { padBtn("left", "click"); });
  $("btnPadDouble").addEventListener("click", function () { padBtn("left", "double"); });
  $("btnPadRight").addEventListener("click", function () { padBtn("right", "click"); });
  $("btnPadWheelUp").addEventListener("click", function () { sendAct({ type: "scroll", dy: 420 }); });
  $("btnPadWheelDown").addEventListener("click", function () { sendAct({ type: "scroll", dy: -420 }); });
  $("btnPadDrag").addEventListener("click", function () {
    var want = !PAD.lock;
    PAD.lock = want;
    sendAct({ type: "mouse_btn", button: "left", action: want ? "down" : "up" });
    $("btnPadDrag").classList.toggle("on", want);
    pad.classList.toggle("locked", want);
    toast(want ? "드래그 고정 · 다시 누르면 놓아요" : "드래그를 놓았어요");
  });

  /* ------------------------------------------------------------ 바로가기 */
  var SC_DEFAULT = [
    { name: "eClass", url: "https://eclass3.cau.ac.kr/", ic: "🎓" },
    { name: "중앙대 포털", url: "https://mportal.cau.ac.kr/", ic: "🏫" },
    { name: "YouTube", url: "https://www.youtube.com/", ic: "▶️" }
  ];
  var SC = { list: [], editing: false };

  function loadShortcuts() {
    var raw = store.get("shortcuts", "");
    if (raw) {
      try {
        var arr = JSON.parse(raw);
        if (Array.isArray(arr)) {
          SC.list = arr.filter(function (x) { return x && x.name && x.url; }).slice(0, 9);
          return;
        }
      } catch (e) {}
    }
    SC.list = SC_DEFAULT.slice();
  }
  function saveShortcuts() { store.set("shortcuts", JSON.stringify(SC.list)); }

  function openUrl(url) {
    sendAct({ type: "open_url", url: url });
    toast("PC 브라우저에서 열어요");
    haptic();
  }

  function renderShortcuts() {
    var box = $("scList");
    box.innerHTML = "";
    box.classList.toggle("editing", SC.editing);
    SC.list.forEach(function (item, idx) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "sc";
      var ic = document.createElement("span");
      ic.className = "ic";
      ic.textContent = item.ic || "🌐";
      var nm = document.createElement("span");
      nm.textContent = item.name;
      nm.style.overflow = "hidden";
      nm.style.textOverflow = "ellipsis";
      nm.style.whiteSpace = "nowrap";
      nm.style.maxWidth = "100%";
      b.appendChild(ic);
      b.appendChild(nm);
      b.addEventListener("click", function () { if (!SC.editing) openUrl(item.url); });
      if (SC.editing) {
        var x = document.createElement("button");
        x.type = "button";
        x.className = "x";
        x.textContent = "✕";
        x.setAttribute("aria-label", item.name + " 삭제");
        x.addEventListener("click", function (ev) {
          ev.stopPropagation();
          SC.list.splice(idx, 1);
          saveShortcuts();
          renderShortcuts();
          toast("삭제했어요");
        });
        b.appendChild(x);
      }
      box.appendChild(b);
    });
    if (SC.list.length < 9) {
      var add = document.createElement("button");
      add.type = "button";
      add.className = "sc add";
      var ai = document.createElement("span");
      ai.className = "ic";
      ai.textContent = "＋";
      var an = document.createElement("span");
      an.textContent = "사이트 추가";
      add.appendChild(ai);
      add.appendChild(an);
      add.addEventListener("click", function () {
        $("scForm").classList.remove("hide");
        $("scName").focus();
      });
      box.appendChild(add);
    }
    setText("scHint", SC.list.length + "개 · 편집으로 삭제");
  }

  $("btnScEdit").addEventListener("click", function () {
    SC.editing = !SC.editing;
    $("btnScEdit").textContent = SC.editing ? "완료" : "편집";
    renderShortcuts();
  });
  $("btnScSave").addEventListener("click", function () {
    var name = $("scName").value.trim();
    var url = $("scUrl").value.trim();
    if (!name || !url) { toast("이름과 주소를 입력해 주세요.", true); return; }
    if (!/^https?:\/\//i.test(url)) url = "https://" + url;
    if (!/^https?:\/\/[^\s]{3,2000}$/i.test(url)) { toast("주소 형식이 올바르지 않아요.", true); return; }
    if (SC.list.length >= 9) { toast("최대 9개까지 넣을 수 있어요.", true); return; }
    SC.list.push({ name: name.slice(0, 20), url: url, ic: "🌐" });
    saveShortcuts();
    renderShortcuts();
    $("scForm").classList.add("hide");
    $("scName").value = "";
    $("scUrl").value = "";
    toast("바로가기를 추가했어요");
  });
  $("btnScCancel").addEventListener("click", function () {
    $("scForm").classList.add("hide");
  });

  /* ------------------------------------------------------------ 세그먼트 */
  function bindSeg(id, attr, fn) {
    var box = $(id);
    box.querySelectorAll("button").forEach(function (b) {
      b.addEventListener("click", function () {
        box.querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
        fn(b.dataset[attr], b);
      });
    });
  }
  bindSeg("modeSeg", "mode", function (mode) {
    S.mode = mode; store.set("mode", mode); sendCfg(); refreshFrameNow();
  });
  bindSeg("fpsSeg", "fps", function (fps) {
    S.fps = Number(fps); store.set("fps", S.fps); sendCfg();
    if (S.fps) { if (!S.wsReady) startHttpLoop(); } else stopHttpLoop();
  });
  bindSeg("tapSeg", "tap", function (tap) {
    S.tap = tap; store.set("tap", tap);
    var t = { left: "좌클릭", right: "우클릭", double: "더블클릭" }[tap] || "좌클릭";
    $("tapHint").textContent = "톡 = " + t + " · 길게(0.35초) = 우클릭 · 끌기 = 드래그 · 두 손가락 = 스크롤";
    applyTouchAction();
  });

  // 저장된 값 복원
  (function restoreSegs() {
    var modeBtns = $("modeSeg").querySelectorAll("button");
    modeBtns.forEach(function (b) { b.classList.toggle("on", b.dataset.mode === S.mode); });
    var fpsBtns = $("fpsSeg").querySelectorAll("button");
    fpsBtns.forEach(function (b) { b.classList.toggle("on", Number(b.dataset.fps) === Number(S.fps)); });
    var tapBtns = $("tapSeg").querySelectorAll("button");
    tapBtns.forEach(function (b) { b.classList.toggle("on", b.dataset.tap === S.tap); });
    applyTouchAction();
    var range = $("padSensRange");
    if (range) {
      range.value = String(clamp(Number(S.padSens) || 2.2, 1, 4));
      setText("padSensVal", Number(range.value).toFixed(1) + "x");
      range.addEventListener("input", function () {
        S.padSens = Number(range.value) || 2.2;
        store.set("sens", S.padSens);
        setText("padSensVal", Number(S.padSens).toFixed(1) + "x");
      });
    }
  })();

  /* ------------------------------------------------------------ 줌 / 전체화면 */
  $("zoomSeg").querySelectorAll("button").forEach(function (b) {
    b.addEventListener("click", function () {
      S.zoom = Number(b.dataset.zoom) || 1;
      $("zoomSeg").querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
      if (S.zoom > 1) {
        wrap.classList.add("zoom");
        img.style.width = (S.zoom * 100) + "%";
        img.style.height = "auto";
      } else {
        wrap.classList.remove("zoom");
        img.style.width = "100%";
        img.style.height = "100%";
      }
      applyTouchAction();
    });
  });

  function setFull(on) {
    var stage = $("screenStage");
    stage.classList.toggle("fs", on);
    $("btnFsClose").style.display = on ? "block" : "none";
    document.documentElement.style.overflow = on ? "hidden" : "";
    if (!on) {
      try { if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen(); } catch (e) {}
      try { if (screen.orientation && screen.orientation.unlock) screen.orientation.unlock(); } catch (e) {}
    }
  }
  async function goFullscreen(landscape) {
    try {
      if (!document.fullscreenElement && document.documentElement.requestFullscreen) {
        await document.documentElement.requestFullscreen();
      }
    } catch (e) {}
    if (landscape) {
      try { if (screen.orientation && screen.orientation.lock) await screen.orientation.lock("landscape"); } catch (e) {}
    }
    setFull(true);
  }
  $("btnFull").addEventListener("click", function () { goFullscreen(false); });
  $("btnLand").addEventListener("click", function () { goFullscreen(true); toast("가로 전체화면"); });
  $("btnFsClose").addEventListener("click", function () { setFull(false); });

  /* ------------------------------------------------------------ 창 */
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  async function loadWindows() {
    if (!S.url) return;
    var box = $("winList");
    try {
      var d = await api("/windows", { timeout: 8000 });
      var list = d.windows || [];
      setText("winCount", d.count != null ? d.count + "개" : "");
      box.innerHTML = "";
      if (!list.length) {
        box.appendChild(el("div", "empty", d.note || "보이는 창이 없어요."));
        return;
      }
      list.forEach(function (w) {
        var row = el("div", "item" + (w.fore ? " fore" : "") + (w.min ? " min" : ""));
        var main = el("div", "main");
        var t = el("div", "t", w.title || "(제목 없음)");
        t.title = w.title || "";
        var s = el("div", "s", (w.proc || "?") + (w.pid ? " · PID " + w.pid : ""));
        main.appendChild(t);
        main.appendChild(s);
        var tag = el("span", "tag" + (w.fore ? " on" : ""), w.fore ? "앞" : (w.min ? "최소화" : ""));
        var acts = el("div", "act");
        var go = el("button", "small primary", "전환");
        go.addEventListener("click", function () {
          sendAct({ type: "window_action", id: w.id, action: "focus" });
          setTimeout(loadWindows, 350);
        });
        var min = el("button", "small", "최소화");
        min.addEventListener("click", function () {
          sendAct({ type: "window_action", id: w.id, action: "minimize" });
          setTimeout(loadWindows, 350);
        });
        var close = el("button", "small danger", "닫기");
        close.addEventListener("click", function () {
          if (close.dataset.armed) {
            sendAct({ type: "window_action", id: w.id, action: "close" });
            setTimeout(loadWindows, 450);
          } else {
            close.dataset.armed = "1";
            close.textContent = "정말?";
            setTimeout(function () { close.dataset.armed = ""; close.textContent = "닫기"; }, 2500);
          }
        });
        acts.appendChild(tag);
        acts.appendChild(go);
        acts.appendChild(min);
        acts.appendChild(close);
        row.appendChild(main);
        row.appendChild(acts);
        box.appendChild(row);
      });
    } catch (e) {
      box.innerHTML = "";
      box.appendChild(el("div", "empty", e.message || "창 목록을 불러오지 못했어요."));
    }
  }
  $("btnWinRefresh").addEventListener("click", loadWindows);

  /* ------------------------------------------------------------ 파일 */
  function joinPath(a, b) {
    a = String(a || "").replace(/^\/+|\/+$/g, "");
    b = String(b || "").replace(/^\/+/g, "");
    if (!a) return b;
    if (!b) return a;
    return a + "/" + b;
  }
  function parentPath(p) {
    var parts = String(p || "").split("/").filter(Boolean);
    parts.pop();
    return parts.join("/");
  }

  $("fileRoots").querySelectorAll("button").forEach(function (b) {
    b.addEventListener("click", function () {
      $("fileRoots").querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
      S.files.root = b.dataset.root;
      S.files.path = "";
      loadFiles(S.files.root, "");
    });
  });

  async function loadFiles(root, path) {
    if (!S.url) { setText("filePath", "연결 후 볼 수 있어요"); return; }
    S.files.root = root;
    S.files.path = path || "";
    $("filePath").textContent = "/" + S.files.path;
    var box = $("fileList");
    box.innerHTML = "";
    box.appendChild(el("div", "empty", "불러오는 중…"));
    try {
      var d = await api("/files/list?root=" + encodeURIComponent(root) + "&path=" + encodeURIComponent(S.files.path), { timeout: 9000 });
      var entries = d.entries || [];
      box.dataset.loaded = "1";
      setText("fileCount", d.count != null ? d.count + "개" : "");
      box.innerHTML = "";
      if (!entries.length) {
        box.appendChild(el("div", "empty", "이 폴더가 비어 있어요."));
        return;
      }
      entries.forEach(function (f) {
        var row = el("div", "item file-item");
        var nic = el("div", "nic", f.dir ? "📁" : (f.ext === "jpg" || f.ext === "png" ? "🖼️" : f.ext === "pdf" ? "📄" : f.ext === "zip" ? "🗜️" : "📦"));
        var main = el("div", "main");
        var t = el("div", "t", f.name);
        t.title = f.name;
        var s = el("div", "s", (f.dir ? "폴더" : fmtBytes(f.size)) + " · " + (f.mtime || ""));
        main.appendChild(t);
        main.appendChild(s);
        var acts = el("div", "act");
        if (f.dir) {
          var open = el("button", "small primary", "열기");
          open.addEventListener("click", function () { loadFiles(root, joinPath(S.files.path, f.name)); });
          acts.appendChild(open);
        } else {
          var dl = el("button", "small primary", "받기");
          dl.addEventListener("click", function () { downloadFile(f.name); });
          var op = el("button", "small", "PC에서 열기");
          op.addEventListener("click", function () {
            api("/files/open", { method: "POST", body: { root: root, path: joinPath(S.files.path, f.name) } })
              .then(function () { toast("PC에서 열었어요"); })
              .catch(function (e) { toast(e.message, true); });
          });
          acts.appendChild(dl);
          acts.appendChild(op);
        }
        row.appendChild(nic);
        row.appendChild(main);
        row.appendChild(acts);
        box.appendChild(row);
      });
    } catch (e) {
      box.innerHTML = "";
      box.appendChild(el("div", "empty", e.message || "폴더를 읽지 못했어요."));
    }
  }

  $("btnFileRefresh").addEventListener("click", function () { loadFiles(S.files.root, S.files.path); });
  $("btnFileUp").addEventListener("click", function () { loadFiles(S.files.root, parentPath(S.files.path)); });

  function downloadFile(name) {
    var rel = joinPath(S.files.path, name);
    var url = S.url + "/files/raw?root=" + encodeURIComponent(S.files.root) + "&path=" + encodeURIComponent(rel);
    var xhr = new XMLHttpRequest();
    var t0 = Date.now();
    $("dlBox").classList.remove("hide");
    setText("dlName", name);
    setBar("dlBar", 0);
    setText("dlPct", "0%");
    xhr.open("GET", url);
    xhr.setRequestHeader("Authorization", "Bearer " + S.token);
    xhr.responseType = "blob";
    xhr.onprogress = function (e) {
      if (e.lengthComputable) {
        var pct = e.total ? (e.loaded / e.total) * 100 : 0;
        setBar("dlBar", pct);
        var secs = (Date.now() - t0) / 1000;
        var speed = secs > 0 ? e.loaded / secs : 0;
        setText("dlPct", Math.round(pct) + "% · " + (speed ? (speed / 1048576).toFixed(1) + " MB/s" : ""));
      }
    };
    xhr.onload = function () {
      if (xhr.status === 200) {
        var a = document.createElement("a");
        var u = URL.createObjectURL(xhr.response);
        a.href = u;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(u); }, 30000);
        toast("받았어요 · " + fmtBytes(xhr.response.size));
        setTimeout(function () { $("dlBox").classList.add("hide"); }, 1200);
      } else {
        toast("다운로드 실패 (HTTP " + xhr.status + ")", true);
      }
    };
    xhr.onerror = function () { toast("다운로드 실패 · 네트워크", true); };
    xhr.send();
  }

  /* ------------------------------------------------------------ 업로드 (직통) */
  var CHUNK = 4 * 1024 * 1024;
  var UP = { sess: null, cancel: false, results: [] };

  $("btnUpload").addEventListener("click", function () { $("uploadInput").click(); });
  $("uploadInput").addEventListener("change", function () {
    var files = Array.prototype.slice.call($("uploadInput").files || []);
    $("uploadInput").value = "";
    if (files.length) uploadFiles(files);
  });
  $("btnUploadCancel").addEventListener("click", function () {
    if (!UP.sess) return;
    UP.cancel = true;
    setText("upSummary", "취소하는 중…");
  });

  function newId() {
    try { if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, ""); } catch (e) {}
    var s = "";
    for (var i = 0; i < 24; i += 1) s += "0123456789abcdef".charAt(Math.floor(Math.random() * 16));
    return s;
  }

  function putChunk(file, offset, uploadId, onProgress) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      xhr.open("POST", S.url + "/upload_raw");
      xhr.setRequestHeader("Authorization", "Bearer " + S.token);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
      xhr.setRequestHeader("X-Upload-Id", uploadId);
      xhr.setRequestHeader("X-Offset", String(offset));
      xhr.setRequestHeader("X-Total", String(file.size));
      xhr.timeout = 120000;
      xhr.upload.onprogress = function (e) {
        if (e.lengthComputable && onProgress) onProgress(e.loaded, e.total);
      };
      xhr.onload = function () {
        var d = {};
        try { d = JSON.parse(xhr.responseText); } catch (e) {}
        if (xhr.status === 200 && d.ok) resolve(d);
        else reject(new Error(d.error || ("HTTP " + xhr.status)));
      };
      xhr.onerror = function () { reject(new Error("네트워크 오류")); };
      xhr.ontimeout = function () { reject(new Error("시간 초과")); };
      xhr.send(file.slice(offset, Math.min(file.size, offset + CHUNK)));
    });
  }

  async function uploadFiles(files) {
    if (UP.sess) { toast("지금 보내는 중이에요."); return; }
    if (!S.url) { toast("먼저 PC에 연결해 주세요.", true); return; }
    UP.sess = { files: files, index: 0 };
    UP.cancel = false;
    UP.results = [];
    $("upDone").innerHTML = "";
    $("upProgBox").classList.remove("hide");
    $("btnUploadCancel").disabled = false;
    $("btnUpload").disabled = true;
    var totalBytes = files.reduce(function (n, f) { return n + f.size; }, 0);
    var sentBase = 0;

    for (var fi = 0; fi < files.length && !UP.cancel; fi += 1) {
      var f = files[fi];
      var uploadId = newId();
      var offset = 0;
      var t0 = Date.now();
      var lastT = t0, lastLoaded = 0;
      setText("upName", (fi + 1) + "/" + files.length + " · " + f.name);

      while (offset < f.size && !UP.cancel) {
        var startOffset = offset;
        try {
          var res = await putChunk(f, offset, uploadId, function (loaded) {
            var overall = sentBase + startOffset + loaded;
            var pct = totalBytes ? (overall / totalBytes) * 100 : 0;
            setBar("upBar", pct);
            setText("upPct", Math.round(pct) + "%");
            var now = Date.now();
            if (now - lastT > 300) {
              var speed = (overall - lastLoaded) / ((now - lastT) / 1000);
              lastLoaded = overall; lastT = now;
              var remain = speed > 0 ? (totalBytes - overall) / speed : NaN;
              setText("upSpeed", fmtBytes(overall) + " / " + fmtBytes(totalBytes) + " · " + (speed / 1048576).toFixed(1) + " MB/s");
              setText("upEta", isFinite(remain) ? "남은 " + fmtDur(remain) : "");
            }
          });
          offset = res.received || (offset + CHUNK);
          if (res.done) {
            UP.results.push({ name: res.name || f.name, size: res.size || f.size, path: res.saved_path || "" });
            break;
          }
        } catch (e) {
          toast(f.name + ": " + e.message, true);
          break;
        }
      }
      sentBase += f.size;
      if (UP.cancel) break;
    }

    var done = UP.results.length;
    $("upProgBox").classList.add("hide");
    $("btnUpload").disabled = false;
    $("btnUploadCancel").disabled = true;
    var box = $("upDone");
    box.innerHTML = "";
    UP.results.forEach(function (r) {
      var row = el("div", "item");
      var main = el("div", "main");
      main.appendChild(el("div", "t", "✓ " + r.name));
      main.appendChild(el("div", "s", fmtBytes(r.size) + (r.path ? " · " + r.path : "")));
      row.appendChild(main);
      box.appendChild(row);
    });
    if (UP.cancel) toast("전송을 취소했어요");
    else if (done) { toast(done + "개 파일을 PC에 저장했어요"); loadFiles("pickleremote", ""); }
    else toast("전송에 실패했어요", true);
    setText("upSummary", done ? done + "개 완료 · Downloads\\PickleRemote" : "큰 파일도 4MB 청크로 직통 전송");
    UP.sess = null;
  }

  /* ------------------------------------------------------------ 리모컨 */
  document.querySelectorAll("[data-quick]").forEach(function (b) {
    b.addEventListener("click", function () {
      sendAct({ type: "quick", cmd: b.dataset.quick });
      haptic();
      toast(b.textContent.trim() + " 보냈어요");
    });
  });

  $("btnType").addEventListener("click", function () { sendType(false); });
  $("btnTypeEnter").addEventListener("click", function () { sendType(true); });
  $("typeText").addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); sendType(true); }
  });
  function sendType(enter) {
    var text = $("typeText").value;
    if (!text) { $("typeText").focus(); return; }
    sendAct({ type: "type", text: text, enter: !!enter });
    $("typeText").value = "";
    toast(enter ? "입력 + Enter" : "입력 보냈어요");
    $("typeText").focus();
  }

  $("btnClipGet").addEventListener("click", async function () {
    try {
      var d = await api("/clipboard", { timeout: 8000 });
      $("clipText").value = d.text || "";
      setText("clipInfo", (d.length || 0) + "자" + (d.truncated ? " · 일부만" : ""));
      toast("PC 클립보드를 가져왔어요");
    } catch (e) { toast(e.message, true); }
  });
  async function clipSend(paste) {
    var text = $("clipText").value;
    try {
      await api("/clipboard", { method: "POST", body: { text: text, paste: !!paste } });
      toast(paste ? "붙여넣기까지 보냈어요" : "PC 클립보드에 넣었어요");
    } catch (e) { toast(e.message, true); }
  }
  $("btnClipSet").addEventListener("click", function () { clipSend(false); });
  $("btnClipPaste").addEventListener("click", function () { clipSend(true); });
  $("btnClipPhone").addEventListener("click", async function () {
    try { await navigator.clipboard.writeText($("clipText").value || ""); toast("폰 클립보드에 복사했어요"); }
    catch (e) { toast("복사할 수 없어요. 길게 눌러 복사해 주세요.", true); }
  });
  $("btnClipRead").addEventListener("click", async function () {
    try { $("clipText").value = await navigator.clipboard.readText(); toast("폰 클립보드를 읽었어요"); }
    catch (e) { toast("폰 클립보드를 읽을 수 없어요. 직접 붙여넣어 주세요.", true); }
  });

  /* ------------------------------------------------------------ AI */
  var aiLog = $("aiLog");
  function aiAdd(step, thought, label, res, cls, b64) {
    var item = el("div", "ai-item" + (cls ? " " + cls : ""));
    var head = el("div", "head");
    head.appendChild(el("span", "n", "STEP " + step));
    head.appendChild(el("span", "act", label || ""));
    item.appendChild(head);
    if (thought) item.appendChild(el("div", "th", thought));
    if (res) item.appendChild(el("div", "res", res));
    if (b64) {
      var im = document.createElement("img");
      im.src = "data:image/jpeg;base64," + b64;
      im.alt = "step " + step;
      item.appendChild(im);
    }
    aiLog.appendChild(item);
    aiLog.scrollTop = aiLog.scrollHeight;
  }

  function fillModels() {
    var sel = $("aiModel");
    var list = S.models.length ? S.models.slice() : FALLBACK_MODELS.slice();
    sel.innerHTML = "";
    list.forEach(function (m) {
      var o = document.createElement("option");
      o.value = m; o.textContent = m;
      sel.appendChild(o);
    });
    var custom = document.createElement("option");
    custom.value = "__custom";
    custom.textContent = "직접 입력…";
    sel.appendChild(custom);
    var want = S.model || "claude-haiku-5.5";
    if (list.indexOf(want) < 0) {
      var o2 = document.createElement("option");
      o2.value = want; o2.textContent = want + " (저장됨)";
      sel.insertBefore(o2, sel.firstChild);
    }
    sel.value = want;
    if (want === "__custom") { $("aiCustom").classList.remove("hide"); }
  }

  async function loadModels(force) {
    var cached = null;
    try { cached = JSON.parse(store.get("models", "null")); } catch (e) {}
    if (!force && cached && cached.at && Date.now() - cached.at < 6 * 3600 * 1000 && cached.ids && cached.ids.length) {
      S.models = cached.ids;
      fillModels();
      $("aiHint").textContent = "모델 " + S.models.length + "개 (캐시)";
      return;
    }
    $("aiHint").textContent = "모델 목록 불러오는 중…";
    var ids = null;
    // 1) CheaperInference 직접 조회 (CORS 허용)
    try {
      var res = await fetch(AI_MODELS_URL, {
        headers: { "Authorization": "Bearer " + AI_KEY },
        cache: "no-store"
      });
      if (res.ok) {
        var data = await res.json();
        var items = data.data || data || [];
        var seen = {};
        var list = [];
        items.forEach(function (m) {
          if (!m || !m.id) return;
          var caps = m.capabilities || {};
          if (caps.vision && !seen[m.id]) { seen[m.id] = 1; list.push(m.id); }
        });
        if (list.length) ids = list.sort();
      }
    } catch (e) {}
    // 2) PC 에이전트 경유
    if (!ids && S.url) {
      try {
        var d = await api("/ai/models", { timeout: 20000 });
        if (d.models && d.models.length) ids = d.models;
      } catch (e) {}
    }
    // 3) 폴백
    if (!ids) ids = FALLBACK_MODELS.slice();
    ids = ids.slice().sort(function (a, b) {
      var ia = FALLBACK_MODELS.indexOf(a), ib = FALLBACK_MODELS.indexOf(b);
      if (ia >= 0 && ib >= 0) return ia - ib;
      if (ia >= 0) return -1;
      if (ib >= 0) return 1;
      return a.localeCompare(b);
    });
    S.models = ids;
    store.set("models", JSON.stringify({ at: Date.now(), ids: ids }));
    fillModels();
    $("aiHint").textContent = "모델 " + ids.length + "개 · 기본 " + (S.model || "claude-haiku-5.5");
  }

  $("aiModel").addEventListener("change", function () {
    var v = $("aiModel").value;
    if (v === "__custom") { $("aiCustom").classList.remove("hide"); $("aiCustom").focus(); return; }
    $("aiCustom").classList.add("hide");
    S.model = v; store.set("model", v);
  });
  $("btnAiModels").addEventListener("click", function () { loadModels(true); });

  function resolveModel() {
    if ($("aiModel").value === "__custom") return ($("aiCustom").value || "").trim() || "claude-haiku-5.5";
    return $("aiModel").value || "claude-haiku-5.5";
  }

  function fmtAction(a) {
    if (!a) return "";
    if (a.type === "click") return "click " + a.rx + "," + a.ry + " (" + (a.button || "left") + ")";
    if (a.type === "type") return "type '" + String(a.text || "") + "'" + (a.enter ? " +Enter" : "");
    if (a.type === "hotkey") return "hotkey " + (a.keys || []).join("+");
    if (a.type === "scroll") return "scroll " + a.dy;
    if (a.type === "exec") return "exec " + String(a.cmd || "");
    if (a.type === "done") return "done";
    return String(a.type || "");
  }

  $("btnAiRun").addEventListener("click", aiRun);
  $("btnAiStop").addEventListener("click", function () {
    if (!S.ai.running) return;
    S.ai.stop = true;
    $("btnAiStop").disabled = true;
    $("btnAiStop").textContent = "멈추는 중…";
  });
  $("aiGoal").addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); aiRun(); }
  });

  async function aiRun() {
    if (S.ai.running) return;
    var goal = $("aiGoal").value.trim();
    if (!goal) { $("aiGoal").focus(); toast("목표를 적어 주세요.", true); return; }
    if (!S.url) { toast("PC에 연결해 주세요.", true); return; }
    var model = resolveModel();
    S.model = model; store.set("model", model);
    S.ai.running = true; S.ai.stop = false; S.ai.step = 0; S.ai.history = [];
    aiLog.innerHTML = "";
    $("btnAiRun").disabled = true;
    $("btnAiStop").disabled = false;
    $("btnAiStop").textContent = "중지";
    $("aiState").innerHTML = '<span class="live-dot"></span> 실행 중';
    var ended = "";
    var isErr = false;

    while (S.ai.step < 15 && !S.ai.stop) {
      S.ai.step += 1;
      $("aiHint").textContent = "스텝 " + S.ai.step + " / 15 · 판단 중…";
      var r = null, failMsg = "";
      try {
        r = await api("/ai/step", {
          method: "POST",
          timeout: 60000,
          body: { goal: goal, model: model, history: S.ai.history.slice(-5), step: S.ai.step }
        });
      } catch (e) {
        failMsg = e.message || "AI 스텝 실패";
        r = e.payload || null;
      }
      if (!r || r.ok === false) {
        var msg = failMsg || (r && r.error) || "AI 스텝 실패";
        aiAdd(S.ai.step, (r && r.thought) || "", r && r.action ? fmtAction(r.action) : "", msg, "err");
        S.ai.history.push({ action: { type: "failed" }, thought: "", result: "실패: " + msg });
        if (/액션을 주지 않았|JSON/.test(msg)) { await sleep(300); continue; }
        ended = msg; isErr = true; break;
      }
      if (r.image_b64) applyB64(r.image_b64, r.w, r.h);
      var label = fmtAction(r.action);
      var resText = "";
      if (r.action && r.action.type === "exec") {
        var er = r.exec_result || {};
        resText = er.bg ? "백그라운드 실행" : "exit " + (er.exit_code == null ? "?" : er.exit_code);
        var out = er.stdout || er.stderr;
        if (out) resText += " · " + String(out).replace(/\s+/g, " ").slice(0, 100);
      } else if (r.exec_result && r.exec_result.ok === false) {
        resText = r.exec_result.error || "실행 실패";
      }
      aiAdd(S.ai.step, r.thought, label, resText + (r.elapsed ? " · " + r.elapsed + "s" : ""), r.done ? "done" : "", r.image_b64);
      S.ai.history.push({ action: r.action, thought: r.thought, result: resText || "ok" });
      $("aiHint").textContent = "스텝 " + S.ai.step + " · " + (r.thought || label);
      if (r.done) { ended = r.message || "완료했어요."; break; }
      await sleep(250);
    }
    if (!ended) ended = S.ai.stop ? "중지했어요 (스텝 " + S.ai.step + ")." : "15스텝을 다 썼어요.";
    S.ai.running = false; S.ai.stop = false;
    $("btnAiRun").disabled = false;
    $("btnAiStop").disabled = true;
    $("aiState").textContent = "";
    $("aiHint").textContent = ended;
    toast(ended, !!isErr);
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  /* ------------------------------------------------------------ 터미널 */
  var shellKind = "cmd";
  $("shellSeg").querySelectorAll("button").forEach(function (b) {
    b.addEventListener("click", function () {
      shellKind = b.dataset.shell;
      $("shellSeg").querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
      $("cmdInput").placeholder = shellKind === "cmd" ? "ipconfig /all" : "Get-Date";
    });
  });
  $("btnRun").addEventListener("click", runCmd);
  $("cmdInput").addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); runCmd(); }
  });
  function setOut(html) { $("termOut").innerHTML = html; }
  async function runCmd() {
    var cmd = $("cmdInput").value.trim();
    if (!cmd) { $("cmdInput").focus(); return; }
    $("btnRun").disabled = true;
    setOut('<span class="spin"></span>실행 중… ' + esc(cmd));
    try {
      var r = await api("/shell", {
        method: "POST", timeout: 15000,
        body: { cmd: cmd, shell: shellKind, timeout: 7 }
      });
      var code = r.exit_code;
      var cls = code === 0 ? "ok" : "err";
      var html = '<div class="meta">' + esc(cmd) + '<span class="badge ' + cls + '">exit ' + esc(code == null ? "?" : code) + "</span>" +
        (r.elapsed != null ? " · " + r.elapsed + "s" : "") + "</div>";
      if (r.stdout) html += esc(r.stdout);
      if (r.stderr) html += (r.stdout ? "\n" : "") + '<span class="err">' + esc(r.stderr) + "</span>";
      if (!r.stdout && !r.stderr) html += '<span style="color:#7d8ea3">(출력 없음)</span>';
      setOut(html);
    } catch (e) {
      setOut('<div class="meta">' + esc(cmd) + '<span class="badge err">실패</span></div><span class="err">' + esc(e.message) + "</span>");
    } finally {
      $("btnRun").disabled = false;
      refreshFrameNow();
    }
  }

  /* ------------------------------------------------------------ 설정/진단 */
  $("setUrl").value = store.get("url", "");
  $("setToken").value = "";
  $("setToken").placeholder = "기본 토큰 내장 · 바꿀 때만 입력";

  $("btnSave").addEventListener("click", function () {
    var url = $("setUrl").value.trim();
    var token = $("setToken").value.trim();
    if (token) { S.token = token; store.set("token", token); $("setToken").value = ""; }
    if (url) store.set("url", url);
    S.url = url || "";
    closeWS();
    connect(url);
    toast("저장했어요 · 연결합니다");
  });

  $("btnDiscover").addEventListener("click", async function () {
    try {
      var url = await fetchEndpoint();
      S.url = url;
      store.set("url", url);
      $("setUrl").value = url;
      toast("PC 주소를 찾았어요");
      connect(url);
    } catch (e) { toast(e.message, true); }
  });

  async function diagnose() {
    var log = $("diagLog");
    log.style.display = "block";
    log.textContent = "";
    function line(s) { log.textContent += s + "\n"; }
    line("[1/4] 주소 저장소 확인…");
    var url = "";
    try {
      url = await fetchEndpoint();
      line("  OK " + url);
      S.url = url; store.set("url", url); $("setUrl").value = url;
    } catch (e) {
      line("  실패: " + e.message);
      line("  → PC에서 python pc-agent.py 가 실행 중인지 확인하세요.");
      return;
    }
    line("[2/4] 에이전트 /health…");
    try {
      var h = await api("/health", { timeout: 8000 });
      line("  OK " + (h.host || "PC") + " · " + (h.os || "") + " · v" + (h.agent_version || h.version));
      if (h.version && Number(h.version.split(".")[0]) < 3) line("  ! 에이전트가 3.0 미만입니다. 업데이트하세요.");
    } catch (e) {
      line("  실패: " + e.message);
      return;
    }
    line("[3/4] 화면 프레임…");
    try {
      var t0 = performance.now();
      var s = await api("/screenshot?mode=turbo", { timeout: 9000 });
      line("  OK " + (s.w || "?") + "×" + (s.h || "?") + " · " + (s.bytes || 0) + " bytes · " + Math.round(performance.now() - t0) + "ms");
      if (s.capture_error) line("  ! 화면 캡처 오류: " + s.capture_error);
      if (s.image_b64) applyB64(s.image_b64, s.w, s.h);
    } catch (e) { line("  실패: " + e.message); }
    line("[4/4] WebSocket…");
    try {
      openWS();
      await sleep(800);
      line(S.wsReady ? "  OK 실시간 직통" : "  대기 · HTTP 모드로 계속 동작");
    } catch (e) { line("  실패: " + e.message); }
    line("진단 끝.");
  }
  $("btnDiag").addEventListener("click", diagnose);
  $("btnEmptyDiag").addEventListener("click", function () { setTab("settings"); diagnose(); });
  $("btnEmptySettings").addEventListener("click", function () { setTab("settings"); $("setUrl").focus(); });

  $("btnReconnect").addEventListener("click", function () {
    closeWS();
    S.reconnectStep = 0;
    connect();
    toast("다시 연결합니다");
  });

  $("btnUpdateCheck").addEventListener("click", async function () {
    var info = $("updateInfo");
    info.style.display = "block";
    info.className = "statusline";
    info.innerHTML = '<span class="spin"></span>확인 중…';
    try {
      var d = await api("/update_check?check=1", { timeout: 12000 });
      setText("updateState", d.newer ? "새 버전 " + d.remote : "최신 " + d.current);
      info.className = "statusline " + (d.newer ? "warn" : "ok");
      info.textContent = d.newer
        ? "새 버전 " + d.remote + " 이 있어요. [지금 업데이트]를 누르면 PC가 받아서 재시작해요."
        : "이미 최신 버전입니다 (" + d.current + ")";
    } catch (e) {
      info.className = "statusline err";
      info.textContent = e.message;
    }
  });
  $("btnUpdateApply").addEventListener("click", async function () {
    var info = $("updateInfo");
    info.style.display = "block";
    info.className = "statusline";
    info.innerHTML = '<span class="spin"></span>업데이트 받는 중… (PC가 잠시 재시작해요)';
    try {
      var d = await api("/self_update", { method: "POST", body: {}, timeout: 30000 });
      if (d.updated) {
        info.className = "statusline ok";
        info.textContent = d.from + " → " + d.to + " 업데이트 완료 · 재시작 중이에요. 10초 뒤 자동으로 다시 붙어요.";
        setTimeout(function () { closeWS(); connect(); }, 9000);
      } else {
        info.className = "statusline ok";
        info.textContent = "이미 최신 버전이에요 (" + d.current + ").";
      }
    } catch (e) {
      info.className = "statusline err";
      info.textContent = e.message;
    }
  });

  $("btnScreenshotWhat").addEventListener("click", function () {
    toast("터보: 720p q35 (가장 빠름) · 균형: 900p q55 · 선명: 1080p q75");
  });

  // 설치
  var installEvent = null;
  window.addEventListener("beforeinstallprompt", function (e) {
    e.preventDefault();
    installEvent = e;
    $("btnInstall").textContent = "앱 설치";
  });
  $("btnInstall").addEventListener("click", async function () {
    var st = $("installState");
    st.style.display = "block";
    if (installEvent) {
      installEvent.prompt();
      var res = await installEvent.userChoice.catch(function () { return {}; });
      st.className = "statusline ok";
      st.textContent = res && res.outcome === "accepted" ? "설치했어요. 홈 화면에서 열어 보세요." : "설치를 취소했어요. 브라우저 메뉴에서 언제든 추가할 수 있어요.";
      installEvent = null;
      return;
    }
    st.className = "statusline";
    st.textContent = "브라우저 메뉴(⋮ 또는 공유) → '홈 화면에 추가'를 누르면 앱처럼 설치돼요. iPhone은 공유 → 홈 화면에 추가.";
  });

  /* ------------------------------------------------------------ 시작 */
  function refreshFrameNow() {
    if (S.wsReady) { sendCfg(); return; }
    if (S.online) { stopHttpLoop(); startHttpLoop(); }
  }

  (async function boot() {
    var params = new URLSearchParams(location.search);
    var tab = params.get("tab");
    var qUrl = params.get("url");
    var qToken = params.get("token");
    if (qToken) { S.token = qToken; store.set("token", qToken); }
    S.token = S.token || DEFAULT_TOKEN;
    if (qUrl) { S.url = String(qUrl).replace(/\/+$/, ""); store.set("url", S.url); }
    loadShortcuts();
    renderShortcuts();
    fillModels();
    setTab(tab && document.getElementById("pane-" + tab) ? tab : "screen");
    if ("serviceWorker" in navigator) {
      try { navigator.serviceWorker.register("./sw.js"); } catch (e) {}
    }
    if (S.url) { $("setUrl").value = S.url; }
    await connect();
    loadSysinfo();
    setInterval(function () {
      if (document.hidden) return;
      if (screenVisible()) {
        var now = performance.now();
        if (now - S.lastFrame < 1500) loadSysinfo();
      }
      $("latencyPill").textContent = S.latency ? S.latency + " ms" : "– ms";
    }, 5000);
    setInterval(function () {
      if (!S.online && !document.hidden) connect();
    }, 45000);
  })();
})();
