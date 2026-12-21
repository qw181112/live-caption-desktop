const BRIDGE = "http://127.0.0.1:18765";
const statusBox = document.getElementById("statusBox");
const goBtn = document.getElementById("goBtn");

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

async function refresh() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const tabUrl = tab && tab.url ? tab.url : "";
  const vid = extractVideoId(tabUrl);

  // Ensure content script is active on this video tab even right after an extension reload
  if (tab && tab.id && vid) {
    chrome.runtime.sendMessage({ type: "REINJECT_TAB", tabId: tab.id }, () => {
      void chrome.runtime.lastError;
    });
  }

  try {
    const q = vid ? `?video_id=${encodeURIComponent(vid)}` : "";
    const r = await fetch(`${BRIDGE}/status${q}`);
    const d = await r.json();

    if (!vid) {
      statusBox.innerHTML = "✅ 已連線電腦版<br>ℹ️ 目前分頁不是 YouTube／B站影片頁";
      goBtn.disabled = true;
      goBtn.className = "secondary";
      goBtn.textContent = "請先開啟影片分頁";
      return;
    }

    if (d.tab_video_is_running) {
      const done = d.tab_video_translated || 0;
      const tot = d.tab_video_cues || 0;
      const progressTxt = done > 0 ? `邊翻邊看：${done} / ${tot} 句` : `進度：${d.job_progress || 0}%`;
      statusBox.innerHTML = `✅ 已連線電腦版<br>⏳ <b>本片預翻進行中</b><br>${progressTxt}`;
      goBtn.disabled = true;
      goBtn.className = "secondary";
      goBtn.textContent = "⏳ 本片預翻中...";
    } else if (d.tab_video_cached) {
      statusBox.innerHTML = `✅ 已連線電腦版<br>🟢 <b>本片已預翻完成</b>（${d.tab_video_cues || 0} 句）<br>播放影片即可享 0 延遲字幕`;
      goBtn.disabled = false;
      goBtn.className = "secondary";
      goBtn.textContent = "🔄 重新預翻本片";
    } else {
      statusBox.innerHTML = "✅ 已連線電腦版<br>⚪ <b>本片尚未預翻</b>";
      goBtn.disabled = false;
      goBtn.className = "";
      goBtn.textContent = "🚀 預翻目前這部影片";
    }
  } catch (e) {
    statusBox.innerHTML = "⚠️ 尚未連線電腦版<br>請先啟動 <b>Live Caption 電腦版（start.bat）</b>";
    goBtn.disabled = true;
    goBtn.className = "secondary";
  }
}

goBtn.addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !tab.url) return;
  try {
    await fetch(`${BRIDGE}/start_pretranslate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: tab.url, title: tab.title || "" })
    });
    statusBox.innerHTML = "🚀 已送出給電腦版開始預翻！";
    goBtn.disabled = true;
    goBtn.className = "secondary";
    goBtn.textContent = "⏳ 已送出預翻...";
  } catch (e) {
    statusBox.innerHTML = "⚠️ 送出失敗，請先確認電腦版已啟動。";
  }
});

refresh();
