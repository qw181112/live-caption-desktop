# PROJECT_MEMORY.md — Live Caption Desktop 專案記憶總帳（SSOT）

> 最後更新：2026-12-21  
> 當前版本：桌面端 **`v2.8.6`** ｜ Chrome 擴充功能 **`v2.3.5`** ｜ 行動版 PWA **`v1.9`**

---

## 1. 專案定位與目標

打造一套**完全免費、高精準度、低延遲**的 Windows 11 桌面即時翻譯與 VOD 預翻雙軌字幕套件，特別針對 **日本 VTuber《崩壞：星穹鐵道》（HSR）生肉直播／長片 VOD** 優化：
- **上方金色軌道（遊戲官方原句）**：本機 RapidOCR 辨識遊戲對話框日文 → 直接比對 360,694 筆 HoYoverse 官方繁中 `hsr_official_textmap.db`，毫秒級顯示 100% 準確的官方劇情翻譯，不受變聲器或 BGM 干擾。
- **下方白色軌道（VTuber 主播語音）**：透過 `yt-dlp` + `faster-whisper (large-v3, CUDA float16)` 精準轉錄日文語音 → 自動過濾混入音軌的遊戲官方台詞避免雙軌重複 → 由本機 RTX Ollama (`gemma2:9b`) 搭配崩鐵專有名詞庫離線零失真翻譯為台灣繁體中文。

---

## 2. 使用者硬體與執行環境

- **作業系統**：Windows 11 (26300)，介面語言：繁體中文（台灣）。
- **硬體規格**：Intel i5-12400F、NVIDIA GeForce RTX 3070 Ti（**8GB VRAM**）、32GB RAM。
- **Python 環境**：Python 3.13（`.venv`），CUDA 12，`imageio-ffmpeg==0.8.2`（供 `yt-dlp` 處理 HLS/`m3u8` 直播存檔）。
- **本機 LLM 環境**：Ollama（`C:\Users\Rick\AppData\Local\Programs\Ollama\ollama.exe`）
  - 主力模型：**`gemma2:9b`**（5.4 GB，100% 駐留 8GB VRAM，零簡體、零無故英文夾雜，5h15m VOD 翻譯約 12～14 分鐘）。
  - 備用模型：`qwen2.5:7b`（4.7 GB，留存備用但會有簡體與英文洩漏，待使用者決定是否刪除）。
  - 已淘汰：`gemma3:12b`（8.1 GB，超出 8GB VRAM 溢出至 CPU 慢 9.6 倍，已刪除）。
- **行動裝置**：iPhone（Dynamic Island），行動版 PWA 託管於 GitHub Pages（`Live-Translate_Mobile`）。

---

## 3. 核心架構與交付物現況

### A. 桌面主程式（`v2.8.6`，PySide6 Win11 Fluent Mica Dark）
- **`app.py`**：
  - 預設 Tab 0 為「影片預翻（YT / B站）」，搭配深色 `QScrollArea`（`#202020`，預設視窗 `560×680`）與可折疊進階設定區，以及一行即時設定摘要 `vod_summary_lbl`。
  - 全域 `_NoWheelGuard` 事件過濾器，防止滑鼠滾輪誤改 `QComboBox` / `QSlider` 設定（自動轉發給外層捲動區）。
  - 一鍵場景預設 `🌟 崩鐵日文 Vtuber`：自動依序偵測本機 Ollama 模型（`gemma2:9b → qwen3:8b → gemma3:12b → qwen2.5:7b → live_api`）並套用最佳去 BGM、詞庫與雙軌參數。
  - `🌿 護卡降溫節流（每批喘氣 0.35s）` 預設開啟（`vod_ollama_cooldown: true`），實測 RTX 3070 Ti 負載呈規律鋸齒波、溫度穩在 ~72 °C、顯存鎖在 7.5/8.0 GB。
  - `_restoring_ui` 保護旗標避免啟動還原 UI 時覆寫 `config.json`。
- **`vod_pipeline.py`**：
  - 路線 A（`yt-dlp` CC 字幕）＋路線 B（`yt-dlp` 音軌 → `faster-whisper` `large-v3` CUDA float16，2 分鐘開場＋20 分鐘分段，去 BGM 降噪＋緊縮 Silero VAD `threshold=0.55`＋低信心幻覺過濾）。
  - `_resolve_ffmpeg_exe()` 自動掛載 `imageio-ffmpeg` 給 `yt-dlp`，解決 `m3u8` 直播存檔下載錯誤。
  - `_filter_in_game_hsr_dialogue()` 在翻譯前自動比對官方 TextMap 剔除整句遊戲台詞並裁切混合句（實測 5h15m 長片濾除 545 句純遊戲台詞＋裁切 28 句混合句）。
  - 本機 Ollama 翻譯前預檢 `check_ollama_model_ready()`、每批 10 句 / `num_ctx=2048` / `timeout=90s` / 0.35s 護卡喘氣 / 完成自動 `keep_alive: 0` 釋放顯存。
  - `_needs_retranslation()` 自動偵測遺漏與 `>= 3` 連續日文假名殘留並自動補翻。
- **`hsr_textmap_sync.py` & `glossaries/`**：
  - 本地 SQLite FTS5 官方台詞庫 `glossaries/hsr_official_textmap.db`（360,694 筆官方日中對照），含 `strip_official_ja_dialogue()` 與 `lookup_dialogue_lines()`（過濾 `< 7` 字 UI 選單按鈕、長句比對門檻 `0.56`）。
  - 整合詞庫 `glossaries/崩壞星穹鐵道.json`（307 詞，含驗證過之同音誤聽修復：`シペン/シュペ/メシペ→希佩`、`漁師→量子`、`銀胴→銀狼`、`10突→十凸`、`帰寂の残滓→歸寂的殘渣` 等）。
- **`screen_translator.py` & `sync_bridge_server.py`**：
  - 本機 HTTP 同步橋接（`127.0.0.1:18765`），支援 `cues_version` 熱更新、多視窗優先權鎖定。
  - `POST /game_dialogue_frame` 採用同步快速路徑（~80–150ms）：裁切區域 `x: 6%~94%, y: 65%~85%`、畫面差異門檻 `diff < 0.8`（確保 RPG 同背景換句不漏抓）、未命中畫面立即清空金字不殘留。
  - `POST /client_log` 端點：接收 Chrome 擴充功能批次日誌並寫入獨立輪轉檔 `logs/chrome_bridge.log`（2MB × 3 份）。

### B. Chrome 擴充功能（`chrome_sync_bridge/`，`v2.3.5`，MV3）
- 僅前景分頁同步 `/sync`，修正全螢幕 `video.closest` 掛載。
- 拖曳進度條（seek `> 1.5s`）立即清空舊金字並延遲 `450ms` 待解碼後截圖，暫停狀態允許最多 2 次擷取避免鎖定舊緩衝幀。
- 內建 1.5 秒輕量批次日誌回報（`init`、`video_change`、`subs_loaded`、`seek`、`ocr_text`/`ocr_fail`、`sub_show`、`fullscreen`）。

### C. 行動版 PWA（`live-translate-mobile/`，`v1.9`）
- 單檔 `index.html` 託管於 GitHub Pages：雙向語音＋180° 面對面＋打字校對回譯（`[TRANSLATION]` + `[BACK]`，支援 `casual`/`polite` 語氣）。

---

## 4. 版本演進摘要

- **`v2.3.1`**：Win11 Fluent Mica Dark 介面、VOD 雙路線預翻、Chrome Sync Bridge `v2.2.6`。
- **`v2.7.0`～`v2.7.1`**：導入本機 Ollama 離線翻譯、修正 `QScrollArea` 深色背景與捲動排版、全域 `_NoWheelGuard` 防滾輪誤改下拉選單、預檢模型防 404 迴圈。
- **`v2.8.0`～`v2.8.3`**：鎖定 8GB VRAM 主力 **`gemma2:9b`**、新增 `0.35s` 護卡降溫節流、導入雙軌遊戲台詞去重與 3 假名殘留自動補翻、同步快速路徑 RapidOCR（`diff < 0.8`、裁切 `x: 6%~94%`）與 Chrome `v2.3.4` seek 防殘留。
- **`v2.8.4`**：內建 `imageio-ffmpeg` 解決 `yt-dlp` 下載 `m3u8` 直播存檔錯誤，完成 `yt_POoNMgWXoGw`（5h15m）全流程從零轉錄＋去重＋翻譯實測（Whisper 3,223 句 → 去重 545+28 句 → `gemma2:9b` 13 分鐘零錯誤完成 2,678 句）。
- **`v2.8.5` / Chrome `v2.3.5`**：新增 `POST /client_log` 與 `logs/chrome_bridge.log` 遠端日誌串流，方便精準診斷瀏覽器端字幕與 OCR 行為。
- **`v2.8.6`**：完成開源上架整備（移除 UI 中已淘汰的 `gemma3:12b` 選項、補齊 `requirements.txt` / `README.md` / `LICENSE` / 純標準庫 `tests/test_core.py` / `.github/workflows/ci.yml`、將重複舊備份目錄加入 `.gitignore`），並同步推送 `live-translate-mobile` 作品集 `README.md`。

---

## 5. 實戰踩坑與已解決問題紀錄

1. **8GB VRAM 硬上限**：`gemma3:12b`（8.1 GB）溢出至 CPU 導致 10 句耗時 29.94s（5h 長片需 126 分鐘）；改用 `gemma2:9b`（5.4 GB）+ `num_ctx=2048` 鎖在 VRAM 內，10 句僅 3.10s（12～14 分鐘完成）。
2. **滾輪誤改下拉選單導致全數 404**：滑鼠捲動時意外把引擎切成未安裝模型 → 加入全域 `_NoWheelGuard` 與啟動前 `check_ollama_model_ready()`。
3. **RPG 同背景連句金字不切換**：僅換白色字幕時 64×32 縮圖平均亮度差僅 `1.5–4.0`，原門檻 `5.2` 導致連句被跳過 → 降至 `0.8` 並改同步回傳即解決。
4. **`yt-dlp` 下載直播存檔報缺 `ffmpeg`**：透過 `.venv` 安裝 `imageio-ffmpeg` 並由 `_resolve_ffmpeg_exe()` 自動傳入 `ffmpeg_location`。
5. **沙盒測試 `127.0.0.1` 回傳 HTTP 400**：環境代理攔截所致 → 改用 `urllib.request.build_opener(urllib.request.ProxyHandler({}))`。

---

## 6. 後續待辦與長期規劃

- **短期優化（視實測需求）**：
  - 補齊 GitHub 門面視覺素材並取消兩處 `README.md` 註解：`live-caption-desktop` 錄製 10–15 秒雙軌字幕實機 GIF（`assets/demo.gif`），以及 `live-translate-mobile` 補上手機實機截圖（`assets/`，展示雙向語音、180° 面對面與打字回譯）。
  - 檢查偶發的說話者誤抓（例如 `app.log` 中曾見 `【還能是誰，你嗎？】` 取代 `【歸寂的殘渣】`），透過 `logs/chrome_bridge.log` 與 `hsr_textmap_sync.py` 進一步微調說話者過濾。
  - 若確認完全只用 `gemma2:9b`，可刪除備用 `qwen2.5:7b`（釋放 4.7 GB）並移除 UI 下拉選單中已刪除的 `gemma3:12b` 選項。
  - 視需求為核心模組（`sync_bridge_server.py`、`hsr_textmap_sync.py`、`vod_pipeline.py`）補齊純標準庫 `unittest` 自動化測試集。
- **長期規劃（待使用者確認方向後再啟動）**：
  - 本機 AI Agent 研究與設計（Win11 + RTX 3070 Ti + Ollama，方向待選：桌面／檔案／瀏覽器自動化、桌寵本機大腦、本機 RAG 知識庫、或寫碼除錯助手）。
