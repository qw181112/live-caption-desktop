const BRIDGE = "http://127.0.0.1:18765";
const VIDEO_URL_PATTERNS = [
  "https://www.youtube.com/*",
  "https://m.youtube.com/*",
  "https://www.bilibili.com/*"
];

async function reinjectTab(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content.js"]
    });
    return true;
  } catch (e) {
    return false;
  }
}

async function reinjectAllVideoTabs() {
  try {
    const tabs = await chrome.tabs.query({ url: VIDEO_URL_PATTERNS });
    for (const tab of tabs) {
      if (tab.id) reinjectTab(tab.id);
    }
  } catch (e) {
    // Ignore permission or startup errors
  }
}

chrome.runtime.onInstalled.addListener(() => {
  reinjectAllVideoTabs();
});

chrome.runtime.onStartup.addListener(() => {
  reinjectAllVideoTabs();
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg) return false;

  if (msg.type === "REINJECT_TAB" && msg.tabId) {
    reinjectTab(msg.tabId).then((ok) => sendResponse({ ok }));
    return true;
  }

  if (msg.type === "CAPTURE_AND_SEND_FRAME") {
    const tab = sender && sender.tab;
    if (!tab || !tab.active || typeof tab.windowId !== "number") {
      sendResponse({ ok: false, error: "tab_not_active" });
      return false;
    }
    chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 80 }, (dataUrl) => {
      if (chrome.runtime.lastError || !dataUrl) {
        sendResponse({ ok: false, error: chrome.runtime.lastError ? chrome.runtime.lastError.message : "capture_failed" });
        return;
      }
      fetch(`${BRIDGE}/game_dialogue_frame`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          image: dataUrl,
          rect: msg.rect || {},
          video_id: msg.video_id || "",
          title: msg.title || ""
        })
      })
        .then(async (resp) => {
          const data = await resp.json().catch(() => ({}));
          sendResponse({ ok: resp.ok, status: resp.status, data });
        })
        .catch((err) => {
          sendResponse({ ok: false, error: err ? err.message : "network_error" });
        });
    });
    return true;
  }

  if (msg.type !== "BRIDGE_FETCH") return false;
  const opts = {
    method: msg.method || "GET",
    headers: { "Content-Type": "application/json" }
  };
  if (msg.body !== undefined) {
    opts.body = typeof msg.body === "string" ? msg.body : JSON.stringify(msg.body);
  }
  fetch(`${BRIDGE}${msg.path}`, opts)
    .then(async (resp) => {
      const data = await resp.json().catch(() => ({}));
      sendResponse({ ok: resp.ok, status: resp.status, data });
    })
    .catch((err) => {
      sendResponse({ ok: false, error: err ? err.message : "network_error" });
    });
  return true;
});
