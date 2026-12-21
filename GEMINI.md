# GEMINI.md — Live Caption Desktop 專案協作與開發紀律

本文件為 `live-caption-desktop` 專案之 AI 協作與開發準則，結合個人跨專案「高紀律軟體開發 SOP」與本專案專屬硬規則。所有修改與決策皆須嚴格遵守。

---

## 1. 全域與專案硬規則（不可違反）

1. **一律使用繁體中文（台灣慣用語）**：所有回覆、步驟清單、工具摘要、介面文案與註解皆以台灣繁體中文為主；需要使用者按確認前，先用一句簡短白話中文說明指令目的與影響。
2. **先討論再動手**：修改任何架構、UI、核心邏輯、套件或排程前，必先說明計畫與影響範圍，**必須等使用者明確回覆同意（如「可以」）後才能動手**，不可擅自先改。
3. **100% 免費與低維運優先**：所有套件、AI 模型、API、資料庫與託管皆須採用完全免費或開源方案，絕不引入付費或強制綁卡服務；若有免費額度上限須事前主動提醒。
4. **雲端 LLM／翻譯限定免費 Gemini Live API WebSocket**：
   - 雲端呼叫一律使用免費不限速之 `wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`（模型：`gemini-4-live`、`gemini-4-live-translate`、`gemini-3.8-live`、`gemini-3.1-flash-live-preview`）。
   - **禁止**使用有速率限制之 REST `generateContent` 或舊版 1.5 / 2.0 / 2.5 模型（本機 Ollama 屬離線運算不在此限）。
   - 注意：Gemini API 配額以 GCP Project 為單位（非以 Key 為單位），且與使用者桌寵共用免費 Live 模型。
5. **每次改版同步升級可見版號 `vX.Y.Z`**：桌面端（`app.py` 標題與啟動日誌）與 Chrome 擴充功能（`chrome_sync_bridge/manifest.json`）每次有感改版皆須遞增版號，並同步更新 `PROJECT_MEMORY.md`。
6. **專有名詞零臆測原則**：涉及《崩壞：星穹鐵道》等遊戲官方繁體中文專有名詞時，**禁止憑空猜測**，一律以本機 `glossaries/hsr_official_textmap.db` 或官方資料查證為準。

---

## 2. 專案記憶、動靜分離與資安防呆

- **單一真相來源（SSOT）**：根目錄維護 `PROJECT_MEMORY.md`，記錄專案定位、核心架構、版本演進、實戰踩坑與長期規劃；每次重大定案後同步更新。
- **動靜分離**：穩定上線的核心模組（`app.py`、`vod_pipeline.py`、`sync_bridge_server.py`、`chrome_sync_bridge/`）修改前必先確認影響範圍；實驗性腳本、模型壓測與一次性驗證放獨立隔離目錄（如 `local_lab/` 或暫存 scratch）驗證通過再合併。
- **機密絕對隔離**：
  - `config.json`（含本機 API Key）、`logs/`、`subtitle_cache/`、`ocr_models/`、`glossaries/*.db`、`local_lab/` 與 `.agents/` 一律列入 `.gitignore`，絕不提交至任何遠端倉庫。
  - 所有 Log 輸出強制對 API Key 做遮罩（`redact_api_key`）。
- **無 Key 優雅降級**：未填寫 API Key 或本機 Ollama 未啟動時，程式須提供清楚的繁體中文引導或自動降級，絕不靜默崩潰或陷入無限重試迴圈。

---

## 3. 硬體護卡與 8GB VRAM 紀律（RTX 3070 Ti）

- **嚴守 8GB VRAM 天花板**：扣除 Windows 與 Chrome 佔用約 1.2 GB 後，可用顯存約 6.5 GB。本機 Ollama 模型大小須控制在 `<= 5.5 GB`（目前主力 `gemma2:9b`，`num_ctx=2048`），避免爆至 CPU 導致速度暴跌。
- **嚴格錯峰調度**：Whisper `large-v3` 與本機 Ollama 不可同時駐留顯存；須等 Whisper 轉錄完成並釋放 GPU 記憶體後，才啟動 Ollama 翻譯，翻譯結束後主動送出 `keep_alive: 0` 釋放 8GB VRAM。
- **護卡降溫節流**：維持每批 10 句喘氣 `0.35s`（`vod_ollama_cooldown` 預設開啟），避免顯卡長時間滿載高溫。

---

## 4. 測試驗證與品質把關

- **純標準庫優先**：優先使用 Python `py_compile` / `unittest` 與 `node --check` 進行語法檢查與自動化驗證，零額外依賴、跨機秒跑。
- **改完必驗證**：每次修改程式碼後必須通過：
  1. Python 語法編譯檢查（`py_compile`）與核心模組匯入驗證。
  2. Chrome 擴充功能 JS 靜態語法檢查（`node --check chrome_sync_bridge\content.js` 等）。
  3. 相關 HTTP 端點／單元邏輯實測全綠燈，才算完成。

---

## 5. Antigravity 模型省額度分工與對話管理

- **模型分層配置**：
  - 日常高頻開發、重構與排錯：`Gemini Neon (Medium)`。
  - 大範圍查檔、多檔對照、推送前校對子代理：`Gemini Helium (Medium)`。
  - 跨多檔大型重構或複雜架構設計：視需求提醒切換 `Orchestrator (Neon/Carbon)` 或 `Gemini Carbon`。
  - 稀缺跨陣營額度（`Claude`）：平時不主動消耗，僅於重大改版定案、防盲點審核或高難度卡關時經使用者同意才啟用。
- **主動換窗不硬撐**：對話歷經 `/compact` 後若又累積大量開發導致上下文臃腫，主動提醒先同步 `PROJECT_MEMORY.md`，再無縫開新對話並將舊對話加上分類前綴與標籤封存（絕不刪除）。

---

## 6. Windows 開發實戰避坑清單

- **PowerShell 5.1 語法**：不使用 `&&` / `||` 串接指令，改用 `;` 並檢查 `$LASTEXITCODE`；所有檔案讀寫與 Log 輸出明確指定 UTF-8，避免 CP950 中文亂碼。
- **`.bat` 一鍵啟動檔防吃行**：所有 `.bat` 檔必須維持**純 ASCII + CRLF（`\r\n`）**，繁體中文訊息一律交由 Python 程式印出，避免 `cmd.exe` 在 UTF-8 下吃行亂碼。
- **Windows 背景自動排程零黑窗**：若有背景排程需求，一律直接呼叫 `pythonw.exe` 執行（不透過 `powershell.exe -WindowStyle Hidden`），並做好單實例防重複與開機補跑（`StartWhenAvailable`）。
- **本機測試繞過代理**：沙盒或本機測試 `127.0.0.1` HTTP 端點時，使用 `urllib.request.build_opener(urllib.request.ProxyHandler({}))` 避免被系統環境代理攔截回傳 HTTP 400。
- **本機 Ollama 指令路徑**：若終端尚未重新載入 PATH，以 `& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"` 呼叫。

---

## 7. 收工結案強制檢查清單（全過才放行收工）

每次開發任務準備收工前，必須主動逐項核對：
1. 語法檢查（Python / JS）與自動化測試全綠燈。
2. 桌面端、Chrome 擴充功能、設定檔與版號口徑 100% 一致。
3. （若有啟用 Git）`git status` 乾淨、無漏推檔案、私密檔均受 `.gitignore` 保護。
4. `PROJECT_MEMORY.md`、`GEMINI.md`（及相關說明文件）已與本次決議同步。
5. 全部確認完畢後，明確向使用者回報：**「所有項目皆已確認完成，可以壓縮或換新對話了」**。
