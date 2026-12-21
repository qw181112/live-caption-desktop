# 🎬 Live Caption Desktop（v2.8.6）

> **100% Free, Local-First Windows 11 AI Subtitle & Dual-Track Translation Suite** — combining CUDA `faster-whisper`, 8GB-VRAM-tuned Ollama (`gemma2:9b`), local RapidOCR + official game dialogue TextMap matching, and a zero-latency Chrome MV3 sync extension.

[![CI](https://github.com/qw181112/live-caption-desktop/actions/workflows/ci.yml/badge.svg)](https://github.com/qw181112/live-caption-desktop/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/Desktop-v2.8.6-60cdff?style=flat-square)](app.py)
[![Chrome Extension](https://img.shields.io/badge/Chrome%20MV3-v2.3.5-10b981?style=flat-square)](chrome_sync_bridge/manifest.json)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white)](requirements.txt)
[![License](https://img.shields.io/badge/License-MIT-f59e0b?style=flat-square)](LICENSE)

---

<!-- 待補上 assets/demo.gif（10–15 秒雙軌字幕實機畫面）後取消下方註解：
## 🎥 Demo

![Live Caption Desktop Dual-Track Demo](assets/demo.gif)

> **上方金色軌道**：`RapidOCR` + 360K SQLite FTS5 官方台詞比對｜**下方白色軌道**：`faster-whisper` + 本機 Ollama（`gemma2:9b`）語音翻譯，支援 Chrome 進度條零延遲同步。

---
-->

## ✨ 為什麼做這個工具？（Problem & Solution）

看日本 VTuber 玩《崩壞：星穹鐵道》等劇情向遊戲生肉直播／長片 VOD 時，傳統即時翻譯通常會同時踩到 3 個痛點：
1. **遊戲配音、BGM、變聲器與主播聲音混在一起**，語音辨識容易幻覺或漏句。
2. **遊戲專有名詞大量誤譯**（例如把「希佩」翻錯、把「量子屬性」翻成「漁師」）。
3. **8GB VRAM 消費級顯卡**同時跑 Whisper 與本機大模型會爆顯存溢到 CPU，速度暴跌 10 倍且高溫滿載。

**Live Caption Desktop** 以「**雙軌分離 + 8GB 顯存錯峰調度**」徹底解決這 3 個問題：

- **🎮 上方金色軌道（遊戲官方原句）**：Chrome 擴充擷取影片對話框 → 本機 `RapidOCR` 辨識日文 → 毫秒級查詢 360,694 筆官方繁中 `SQLite FTS5` 台詞庫，直接顯示 **100% 精準官方劇情翻譯**，完全無視變聲器與 BGM。
- **💬 下方白色軌道（主播語音翻譯）**：`yt-dlp`（內建 `imageio-ffmpeg` 支援 `m3u8` 直播檔）→ `faster-whisper (large-v3, CUDA float16)` + 去 BGM 降噪 → 自動比對官方台詞庫**濾除混入音軌的遊戲配音**（避免上下重複）→ 卸載 Whisper 顯存後，啟動本機 **Ollama `gemma2:9b`**（5.4GB 全顯卡駐留 + 每批 10 句 `0.35s` 護卡降溫喘氣）搭配 300+ 專有名詞庫離線翻譯，**5 小時 15 分鐘長片零錯誤完翻**，且支援「邊翻邊看」。
- **⚡ 零延遲瀏覽器同步**：Chrome MV3 擴充功能（`chrome_sync_bridge/`）透過本機 HTTP 橋接（`127.0.0.1:18765`）達成暫停、倍速、拖曳進度條 0ms 同步，並內建瀏覽器端遠端日誌串流（`logs/chrome_bridge.log`）方便精準診斷。

---

## 🏗️ 系統架構（Architecture）

```mermaid
%%{init: {'flowchart': {'htmlLabels': false, 'padding': 16}}}%%
flowchart TB
    subgraph Browser["🌐 Chrome 瀏覽器（YouTube / B站）"]
        EXT["chrome_sync_bridge (MV3 v2.3.5)<br/>時間軸同步 + 對話框截圖 + 遠端日誌"]
        BAR["雙軌字幕顯示層<br/>金色：遊戲官方原句<br/>白色：主播語音翻譯"]
    end

    subgraph Bridge["🔌 本機橋接服務（127.0.0.1:18765）"]
        SRV["sync_bridge_server.py<br/>/sync · /subtitles<br/>/game_dialogue_frame · /client_log"]
    end

    subgraph TrackA["🎮 金色軌道：遊戲官方劇情（~80–150ms）"]
        OCR["screen_translator.py<br/>RapidOCR 日文辨識 (diff >= 0.8)"]
        TM["hsr_textmap_sync.py<br/>SQLite FTS5 (360,694 筆官方對照)"]
    end

    subgraph TrackB["💬 白色軌道：VOD 預翻管線（8GB VRAM 錯峰調度）"]
        WHISPER["vod_pipeline.py<br/>yt-dlp + 去 BGM<br/>faster-whisper large-v3"]
        DEDUP["雙軌去重過濾<br/>剔除音軌混入的遊戲台詞"]
        LLM["本機 Ollama gemma2:9b (5.4GB)<br/>num_ctx=2048 · 0.35s 護卡喘氣<br/>結束自動釋放 VRAM"]
    end

    EXT <-->|"0ms 同步"| SRV
    SRV --> OCR --> TM -->|"官方繁中原句"| BAR
    WHISPER -->|"釋放 GPU 記憶體"| DEDUP --> LLM -->|"快取熱更新"| SRV
    SRV -->|"主播繁中翻譯"| BAR
```

---

## 🎯 核心特色與工程細節

| 模組 | 技術實作 | 解決的實戰問題 |
| :--- | :--- | :--- |
| **8GB VRAM 錯峰調度** | Whisper 完轉釋放顯存後才啟動 Ollama，結束自動送出 `keep_alive: 0` | 防止 8GB 顯卡（如 RTX 3070 Ti）顯存溢出至 CPU 導致翻譯慢 10 倍 |
| **護卡降溫節流** | Ollama 每批 10 句強制喘氣 `0.35s`（`vod_ollama_cooldown`） | GPU 負載呈規律鋸齒波、溫度穩壓在 ~72°C 以下，長時間轉翻不傷卡 |
| **雙軌台詞去重** | `_filter_in_game_hsr_dialogue()` 比對官方 FTS5 庫剔除純遊戲台詞與混合句 | 實測 5h15m VOD 自動濾除 545 句遊戲台詞，徹底消除金白雙軌重複 |
| **同背景連句秒換** | 同步快速路徑 RapidOCR + 畫面差異門檻 `diff >= 0.8` + 拖曳 450ms 解碼等待 | 解決 RPG 遊戲同背景換台詞時金字卡死或殘留上一句的問題 |
| **多引擎優雅降級** | 支援本機 Ollama 離線翻譯與免費 Gemini Live API WebSocket（無 REST 限速） | 未填 API Key 或未裝 Ollama 皆可清楚引導或自動切換，零付費、零崩潰 |
| **Win11 原生質感** | PySide6 Fluent Mica Dark、全域 `_NoWheelGuard` 防滾輪誤改設定、一鍵場景預設 | 避免捲動視窗時誤改下拉選單設定，複雜參數一鍵切換 |

---

## 🚀 快速開始（Quick Start）

### 1. 環境需求
- **作業系統**：Windows 11（64-bit）
- **Python**：3.11 ～ 3.13
- **（選配推薦）本機離線翻譯**：安裝 [Ollama](https://ollama.com/) 並拉取 8GB 顯存主力模型：
  ```powershell
  ollama pull gemma2:9b
  ```
- **（選配推薦）NVIDIA CUDA**：若有 RTX 顯卡可讓 `faster-whisper` 達 ~20× 即時轉錄速度。

### 2. 安裝與啟動
```powershell
git clone https://github.com/qw181112/live-caption-desktop.git
cd live-caption-desktop
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```
> 亦可直接雙擊根目錄的 `start.bat`（純 ASCII + CRLF 防吃行）一鍵啟動。

### 3. 安裝 Chrome 零延遲同步擴充功能
1. 在 Chrome 開啟 `chrome://extensions/`，打開右上角 **開發人員模式**。
2. 點選 **載入未封裝項目**，選擇本專案內的 [`chrome_sync_bridge/`](chrome_sync_bridge/) 資料夾即可。

### 4. 同步官方遊戲台詞庫（選配）
於桌面程式「影片預翻」分頁的進階設定中點選同步，或直接執行 `hsr_textmap_sync.py`，即可於本機建立 `glossaries/hsr_official_textmap.db`（約 200MB，已列入 `.gitignore` 絕不佔用 Git 空間）。

---

## 🧪 測試與品質把關

本專案採用純標準庫自動化測試與靜態檢查，並透過 GitHub Actions CI 於每次 Push / PR 自動驗證：

```powershell
# Python 語法編譯檢查 + 單元測試
python -m unittest discover -s tests -v

# Chrome 擴充功能 JS 靜態語法檢查
node --check chrome_sync_bridge/content.js
node --check chrome_sync_bridge/background.js
node --check chrome_sync_bridge/popup.js
```

---

## 🔗 相關生態系專案（Companion Suite）

- **🖥️ Windows 桌面端套件（本專案）**：[`live-caption-desktop`](https://github.com/qw181112/live-caption-desktop) — 長片 VOD 預翻、遊戲雙軌官方字幕與即時桌面翻譯。
- **📱 行動版單檔 PWA**：[`live-translate-mobile`](https://github.com/qw181112/live-translate-mobile)（[線上體驗](https://qw181112.github.io/live-translate-mobile/)）— 零後端 iPhone 隨身雙向語音口譯、180° 面對面溝通與打字回譯校對。

---

## 📄 License

MIT License — 詳見 [LICENSE](LICENSE)。
