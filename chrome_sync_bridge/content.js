(() => {
  const MY_INSTANCE_ID = Date.now() + Math.random();
  window.__LC_VOD_SYNC_INSTANCE_ID = MY_INSTANCE_ID;

  // Clean up any stale overlay host left over from an earlier extension version
  document.querySelectorAll("#lc-vod-sync-host").forEach((el) => {
    try { el.remove(); } catch (e) {}
  });

  function isAlive() {
    try {
      if (!chrome || !chrome.runtime || !chrome.runtime.id) return false;
    } catch (e) {
      return false;
    }
    return window.__LC_VOD_SYNC_INSTANCE_ID === MY_INSTANCE_ID;
  }

  function cleanupSelf() {
    if (barHost) {
      try { barHost.remove(); } catch (e) {}
      barHost = null;
    }
  }

  function bridgeFetch(path, method = "GET", body = undefined) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: "BRIDGE_FETCH", path, method, body }, (res) => {
          if (chrome.runtime.lastError || !res || !res.ok) {
            resolve(null);
            return;
          }
          resolve(res.data || {});
        });
      } catch (e) {
        resolve(null);
      }
    });
  }

  const EXT_VER = (() => {
    try { return (chrome.runtime && chrome.runtime.getManifest && chrome.runtime.getManifest().version) || ""; }
    catch (e) { return ""; }
  })();
  let logQueue = [];
  let logFlushTimer = null;
  let lastLoggedCueKey = "";
  let lastLoggedGameText = "";

  function flushClientLogs() {
    if (logFlushTimer) {
      clearTimeout(logFlushTimer);
      logFlushTimer = null;
    }
    if (!logQueue.length || !isAlive()) return;
    const batch = logQueue.splice(0, 30);
    bridgeFetch("/client_log", "POST", { events: batch });
  }

  function logBridge(event, msg, level = "INFO", videoTime = null) {
    try {
      let t = videoTime;
      if (t === null || typeof t !== "number" || Number.isNaN(t)) {
        const v = findMainVideo();
        t = v ? Number(v.currentTime || 0) : null;
      }
      logQueue.push({
        level,
        ver: EXT_VER,
        vid: currentVideoId || "",
        t,
        event,
        msg: String(msg || "")
      });
      if (logQueue.length > 60) {
        logQueue = logQueue.slice(-40);
      }
      if (logQueue.length >= 8 || level === "ERROR") {
        flushClientLogs();
      } else if (!logFlushTimer) {
        logFlushTimer = setTimeout(flushClientLogs, 1500);
      }
    } catch (e) {}
  }

  let currentVideoId = "";
  let cues = [];
  let loadedCuesVersion = 0;
  let isPartial = false;
  let isFetchingSubs = false;
  let displayMode = "both"; // browser_bar | desktop_overlay | both
  let bilingual = false;
  let lastSyncSent = 0;
  let lastReportedTime = -1;
  let lastReportedPaused = null;
  let lastFetchAttempt = 0;
  let barHost = null;
  let gameDialogueEl = null;
  let transEl = null;
  let origEl = null;
  let lastCueIdx = -1;
  let lastIsFullscreen = false;

  // Dual-track game dialogue box OCR state
  let gameOcrEnabled = false;
  let gameDialogueText = "";
  let lastFrameCaptureAt = 0;
  let lastCapturedPausedTime = -1;
  let pausedCaptureCount = 0;
  let lastSeenVideoTime = -1;
  let seekDelayUntil = 0;
  let isCapturingFrame = false;

  function extractVideoId(url) {
    if (!url) return "";
    let m = url.match(/(?:v=|youtu\.be\/|youtube\.com\/(?:shorts|live|embed)\/)([A-Za-z0-9_-]{11})/);
    if (m) return "yt_" + m[1];
    m = url.match(/(BV[0-9A-Za-z]{10})/);
    if (m) return "bili_" + m[1];
    m = url.match(/bilibili\.com\/video\/(av\d+)/i);
    if (m) return "bili_" + m[1].toLowerCase();
    return "";
  }

  function getFullscreenEl() {
    return document.fullscreenElement || document.webkitFullscreenElement || null;
  }

  function findMainVideo() {
    const videos = Array.from(document.querySelectorAll("video")).filter((v) => {
      const rect = v.getBoundingClientRect();
      return rect.width > 120 && rect.height > 80;
    });
    if (!videos.length) return null;
    videos.sort((a, b) => {
      const ra = a.getBoundingClientRect();
      const rb = b.getBoundingClientRect();
      return (rb.width * rb.height) - (ra.width * ra.height);
    });
    return videos[0];
  }

  function findPlayerContainer(video) {
    const fsEl = getFullscreenEl();
    if (fsEl) {
      return fsEl.tagName === "VIDEO" ? (fsEl.parentElement || document.body) : fsEl;
    }
    if (!video) return document.body;
    // Always bind to THIS playing video's own player container (never a hidden/stale #movie_player)
    const ownPlayer = video.closest("#movie_player, .html5-video-player, .bpx-player-video-area, #bilibili-player");
    if (ownPlayer) return ownPlayer;
    return video.parentElement || document.body;
  }

  function applyLayoutMode(isFs) {
    if (!barHost || !transEl || !origEl) return;
    if (isFs) {
      barHost.style.position = "fixed";
      barHost.style.left = "0";
      barHost.style.top = "0";
      barHost.style.right = "0";
      barHost.style.bottom = "0";
      barHost.style.width = "100vw";
      barHost.style.height = "100vh";
      barHost.style.zIndex = "2147483647";
      barHost.style.padding = "12px 28px 26px 28px";
      if (gameDialogueEl) gameDialogueEl.style.fontSize = "25px";
      transEl.style.fontSize = "28px";
      origEl.style.fontSize = "15px";
    } else {
      barHost.style.position = "absolute";
      barHost.style.left = "0";
      barHost.style.top = "0";
      barHost.style.right = "0";
      barHost.style.bottom = "0";
      barHost.style.width = "100%";
      barHost.style.height = "100%";
      barHost.style.zIndex = "2147483640";
      barHost.style.padding = "8px 20px 18px 20px";
      if (gameDialogueEl) gameDialogueEl.style.fontSize = "18px";
      transEl.style.fontSize = "22px";
      origEl.style.fontSize = "13px";
    }
    lastIsFullscreen = isFs;
  }

  function ensureOverlayUI(video) {
    const isFs = Boolean(getFullscreenEl());
    const container = findPlayerContainer(video);
    if (!container) return;

    if (barHost && barHost.parentElement === container) {
      if (isFs !== lastIsFullscreen) {
        applyLayoutMode(isFs);
      }
      return;
    }
    if (barHost) {
      try { barHost.remove(); } catch (e) {}
    }

    if (!isFs) {
      const cs = window.getComputedStyle(container);
      if (cs.position === "static") {
        container.style.position = "relative";
      }
    }

    barHost = document.createElement("div");
    barHost.id = "lc-vod-sync-host";
    barHost.style.cssText = [
      "pointer-events: none",
      "display: flex",
      "flex-direction: column",
      "justify-content: flex-end",
      "align-items: center",
      "box-sizing: border-box",
      "font-family: 'Microsoft JhengHei UI', 'PingFang TC', 'Noto Sans TC', sans-serif"
    ].join(";");

    const subWrap = document.createElement("div");
    subWrap.style.cssText = [
      "max-width: 88%",
      "text-align: center",
      "display: flex",
      "flex-direction: column",
      "align-items: center",
      "gap: 4px"
    ].join(";");

    gameDialogueEl = document.createElement("div");
    gameDialogueEl.style.cssText = [
      "display: none",
      "background: rgba(20, 14, 4, 0.88)",
      "border: 1px solid rgba(251, 191, 36, 0.55)",
      "color: #fde68a",
      "font-size: 18px",
      "font-weight: 700",
      "line-height: 1.35",
      "padding: 4px 15px",
      "border-radius: 9px",
      "text-shadow: 0 2px 6px rgba(0,0,0,0.95)",
      "letter-spacing: 0.02em"
    ].join(";");

    transEl = document.createElement("div");
    transEl.style.cssText = [
      "display: none",
      "background: rgba(8, 12, 22, 0.82)",
      "color: #ffffff",
      "font-size: 22px",
      "font-weight: 700",
      "line-height: 1.35",
      "padding: 5px 15px",
      "border-radius: 9px",
      "text-shadow: 0 2px 6px rgba(0,0,0,0.95)",
      "letter-spacing: 0.02em"
    ].join(";");

    origEl = document.createElement("div");
    origEl.style.cssText = [
      "display: none",
      "background: rgba(8, 12, 22, 0.65)",
      "color: #cbd5e1",
      "font-size: 13px",
      "font-weight: 500",
      "line-height: 1.3",
      "padding: 2px 12px",
      "border-radius: 7px",
      "text-shadow: 0 1px 4px rgba(0,0,0,0.9)"
    ].join(";");

    subWrap.appendChild(gameDialogueEl);
    subWrap.appendChild(transEl);
    subWrap.appendChild(origEl);
    barHost.appendChild(subWrap);
    container.appendChild(barHost);
    applyLayoutMode(isFs);
  }

  async function fetchSubtitlesForCurrentVideo() {
    if (!currentVideoId || isFetchingSubs) return;
    isFetchingSubs = true;
    lastFetchAttempt = Date.now();
    const targetVid = currentVideoId;
    try {
      const data = await bridgeFetch(`/subtitles?video_id=${encodeURIComponent(targetVid)}`);
      if (!data || targetVid !== currentVideoId) return;
      if (data.display_mode) displayMode = data.display_mode;
      if (typeof data.bilingual === "boolean") bilingual = data.bilingual;
      if (typeof data.game_ocr_enabled === "boolean") {
        gameOcrEnabled = data.game_ocr_enabled;
        if (!gameOcrEnabled) {
          gameDialogueText = "";
        }
      }
      if (gameOcrEnabled && Date.now() >= seekDelayUntil && data.game_dialogue_video_id === currentVideoId && typeof data.game_dialogue_text === "string") {
        gameDialogueText = data.game_dialogue_text.trim();
      }
      if (data.found && Array.isArray(data.cues) && data.cues.length > 0) {
        cues = data.cues;
        loadedCuesVersion = Number(data.cues_version || loadedCuesVersion || 1);
        isPartial = Boolean(data.is_partial);
        lastCueIdx = -1;
        logBridge("subs_loaded", `cues=${cues.length} ver=${loadedCuesVersion} partial=${isPartial} ocr=${gameOcrEnabled}`);
      }
    } catch (e) {
      logBridge("subs_fetch_err", String(e), "WARN");
    } finally {
      isFetchingSubs = false;
    }
  }

  function findCueAt(t) {
    if (!cues.length) return -1;
    // Fast path near previous cue if non-overlapping
    if (lastCueIdx >= 0 && lastCueIdx < cues.length) {
      const cur = cues[lastCueIdx];
      const nxt = lastCueIdx + 1 < cues.length ? cues[lastCueIdx + 1] : null;
      if (t >= cur.start && t <= cur.end && (!nxt || t < nxt.start)) {
        return lastCueIdx;
      }
      if (nxt && t >= nxt.start && t <= nxt.end) {
        const nxt2 = lastCueIdx + 2 < cues.length ? cues[lastCueIdx + 2] : null;
        if (!nxt2 || t < nxt2.start) return lastCueIdx + 1;
      }
    }
    // Overlap-safe scan: pick the latest active cue at timestamp t
    let best = -1;
    for (let i = 0; i < cues.length; i++) {
      const c = cues[i];
      if (c.start <= t && t <= c.end) {
        best = i;
      } else if (c.start > t + 5 && best !== -1) {
        break;
      }
    }
    return best;
  }

  function renderGameDialogue() {
    if (!gameDialogueEl) return;
    const showInBrowser = (displayMode === "browser_bar" || displayMode === "both");
    if (!showInBrowser || !gameOcrEnabled || !gameDialogueText) {
      gameDialogueEl.style.display = "none";
      return;
    }
    gameDialogueEl.textContent = "🎮 " + gameDialogueText;
    gameDialogueEl.style.display = "inline-block";
  }

  function maybeCaptureGameFrame(video) {
    if (!gameOcrEnabled || document.hidden || !video || !currentVideoId || isCapturingFrame) return;
    const now = Date.now();
    const curT = video.currentTime || 0;

    // Detect timeline seek/jump: immediately clear stale gold dialogue & wait 450ms for YouTube frame decode
    if (lastSeenVideoTime >= 0 && Math.abs(curT - lastSeenVideoTime) > 1.5) {
      logBridge("seek", `${lastSeenVideoTime.toFixed(1)}s -> ${curT.toFixed(1)}s (paused=${video.paused})`, "INFO", curT);
      gameDialogueText = "";
      renderGameDialogue();
      lastCapturedPausedTime = -1;
      pausedCaptureCount = 0;
      seekDelayUntil = now + 450;
    }
    lastSeenVideoTime = curT;

    if (video.seeking || now < seekDelayUntil) return;

    if (video.paused) {
      // When paused at a timestamp, capture up to 2 times (after decode settles) then idle
      if (Math.abs(curT - lastCapturedPausedTime) < 0.25) {
        if (pausedCaptureCount >= 2) return;
        if (now - lastFrameCaptureAt < 650) return;
      } else {
        pausedCaptureCount = 0;
      }
    }
    if (now - lastFrameCaptureAt < 450) return;

    const r = video.getBoundingClientRect();
    if (r.width < 160 || r.height < 100) return;

    isCapturingFrame = true;
    lastFrameCaptureAt = now;
    if (video.paused) {
      lastCapturedPausedTime = curT;
      pausedCaptureCount += 1;
    }

    const rectPayload = {
      left: r.left,
      top: r.top,
      width: r.width,
      height: r.height,
      dpr: window.devicePixelRatio || 1
    };

    try {
      chrome.runtime.sendMessage(
        {
          type: "CAPTURE_AND_SEND_FRAME",
          rect: rectPayload,
          video_id: currentVideoId,
          title: document.title || ""
        },
        (res) => {
          isCapturingFrame = false;
          if (chrome.runtime.lastError || !res || !res.ok || !res.data) {
            const errMsg = chrome.runtime.lastError ? chrome.runtime.lastError.message : (res && res.error ? res.error : "no_response");
            logBridge("ocr_fail", errMsg, "WARN", curT);
            return;
          }
          if (typeof res.data.dialogue_text === "string") {
            const nextText = res.data.dialogue_text.trim();
            gameDialogueText = nextText;
            renderGameDialogue();
            if (nextText !== lastLoggedGameText) {
              lastLoggedGameText = nextText;
              const tag = res.data.official ? "official" : (res.data.cached ? "cached" : (res.data.skipped ? "skipped" : "vision"));
              logBridge("ocr_text", nextText ? `[${tag}] ${nextText}` : `[${tag}] (cleared)`, "INFO", curT);
            }
          }
        }
      );
    } catch (e) {
      isCapturingFrame = false;
      logBridge("ocr_exc", String(e), "ERROR", curT);
    }
  }

  function renderSubtitle(video) {
    renderGameDialogue();
    if (!transEl || !origEl) return;
    const showInBrowser = (displayMode === "browser_bar" || displayMode === "both");
    if (!showInBrowser || !cues.length || !video) {
      transEl.style.display = "none";
      origEl.style.display = "none";
      return;
    }
    const idx = findCueAt(video.currentTime);
    lastCueIdx = idx;
    if (idx === -1) {
      transEl.style.display = "none";
      origEl.style.display = "none";
      return;
    }
    const cue = cues[idx];
    const transText = (cue.trans || "").trim();
    const origText = (cue.orig || "").trim();
    const cueKey = `${currentVideoId}:${idx}:${transText.slice(0, 20)}`;
    if (cueKey !== lastLoggedCueKey && transText) {
      lastLoggedCueKey = cueKey;
      logBridge("sub_show", `#${idx} ${transText.slice(0, 60)}`, "INFO", video.currentTime);
    }
    if (transText) {
      transEl.style.color = "#ffffff";
      transEl.textContent = transText;
      transEl.style.display = "inline-block";
      if (bilingual && origText && origText !== transText) {
        origEl.textContent = origText;
        origEl.style.display = "inline-block";
      } else {
        origEl.style.display = "none";
      }
    } else if (isPartial) {
      transEl.style.color = "#94a3b8";
      transEl.textContent = "⏳ 翻譯中…";
      transEl.style.display = "inline-block";
      if (bilingual && origText) {
        origEl.textContent = origText;
        origEl.style.display = "inline-block";
      } else {
        origEl.style.display = "none";
      }
    } else {
      transEl.style.display = "none";
      if (bilingual && origText) {
        origEl.textContent = origText;
        origEl.style.display = "inline-block";
      } else {
        origEl.style.display = "none";
      }
    }
  }

  async function syncWithDesktop(video) {
    // Only the foreground visible tab syncs with the desktop app (prevents background tabs hijacking sync)
    if (document.hidden) return;
    const now = Date.now();
    const curT = video ? video.currentTime : 0;
    const curPaused = video ? video.paused : true;
    const unchangedPaused = curPaused && lastReportedPaused === true && Math.abs(curT - lastReportedTime) < 0.2;
    const minInterval = unchangedPaused ? 1500 : 160;
    if (now - lastSyncSent < minInterval) return;
    lastSyncSent = now;
    lastReportedTime = curT;
    lastReportedPaused = curPaused;

    try {
      const data = await bridgeFetch("/sync", "POST", {
        url: location.href,
        video_id: currentVideoId,
        title: document.title,
        currentTime: video ? video.currentTime : 0,
        paused: video ? video.paused : true,
        playbackRate: video ? video.playbackRate : 1
      });
      if (!data) return;
      if (data.display_mode) displayMode = data.display_mode;
      if (typeof data.bilingual === "boolean") bilingual = data.bilingual;
      if (typeof data.game_ocr_enabled === "boolean") {
        gameOcrEnabled = data.game_ocr_enabled;
        if (!gameOcrEnabled) {
          gameDialogueText = "";
        }
      }
      if (gameOcrEnabled && Date.now() >= seekDelayUntil && data.game_dialogue_video_id === currentVideoId && typeof data.game_dialogue_text === "string") {
        gameDialogueText = data.game_dialogue_text.trim();
      }

      const serverVid = data.active_video_id || "";
      const serverVer = Number(data.cues_version || 0);

      if (serverVid === currentVideoId && serverVer > loadedCuesVersion && !isFetchingSubs) {
        fetchSubtitlesForCurrentVideo();
      } else if (data.job_status === "ready" && serverVid === currentVideoId && (!cues.length || isPartial)) {
        fetchSubtitlesForCurrentVideo();
      } else if (!cues.length && (now - lastFetchAttempt > 2500)) {
        fetchSubtitlesForCurrentVideo();
      }
    } catch (e) {
      // Desktop app offline
    }
  }

  function tick() {
    if (!isAlive()) {
      cleanupSelf();
      return;
    }
    const vid = extractVideoId(location.href);
    if (vid !== currentVideoId) {
      const prevVid = currentVideoId;
      currentVideoId = vid;
      cues = [];
      loadedCuesVersion = 0;
      isPartial = false;
      lastCueIdx = -1;
      lastLoggedCueKey = "";
      lastLoggedGameText = "";
      gameDialogueText = "";
      lastCapturedPausedTime = -1;
      if (currentVideoId) {
        logBridge("video_change", `${prevVid || "none"} -> ${currentVideoId} (${(document.title || "").slice(0, 60)})`, "INFO", 0);
        fetchSubtitlesForCurrentVideo();
      }
    }

    const video = findMainVideo();
    if (video && currentVideoId) {
      ensureOverlayUI(video);
      renderSubtitle(video);
      syncWithDesktop(video);
      maybeCaptureGameFrame(video);
    }
    requestAnimationFrame(tick);
  }

  function onFsChange() {
    if (!isAlive()) return;
    const isFs = Boolean(getFullscreenEl());
    logBridge("fullscreen", `isFs=${isFs}`);
    const video = findMainVideo();
    if (video) ensureOverlayUI(video);
  }
  document.addEventListener("fullscreenchange", onFsChange);
  document.addEventListener("webkitfullscreenchange", onFsChange);

  // Immediately kick off subtitle fetch when tab becomes visible
  document.addEventListener("visibilitychange", () => {
    if (!isAlive() || document.hidden) return;
    if (currentVideoId && (!cues.length || isPartial)) {
      fetchSubtitlesForCurrentVideo();
    }
  });

  logBridge("init", `loaded on ${location.hostname}${location.pathname}`, "INFO", 0);
  requestAnimationFrame(tick);
})();
