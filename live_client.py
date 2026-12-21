# live_client.py - Pure Free Tier Unlimited Gemini Live API WebSocket client with 8.5m Make-Before-Break handoff

import asyncio
import base64
import json
import re
import threading
import time
import urllib.request
import urllib.parse
import websockets

HANDOFF_INTERVAL_SEC = 510.0  # 8.5 minutes (seamless handoff before 10-min limit)
MAX_UNPUNCTUATED_LEN = 65

# 100% Free Tier Unlimited Live API models ONLY (no rate-limited text models!)
UNLIMITED_LIVE_MODELS = [
    ("gemini-4-live-translate", "Gemini 4 Live Translate (最新正式版・推薦首選)"),
    ("gemini-3.5-live-translate-preview", "Gemini 3.5 Live Translate (前代連續口譯)"),
    ("gemini-4-live", "Gemini 4 Live (新一代低延遲對話)"),
    ("gemini-3.8-live", "Gemini 3.8 Live (對話口譯)"),
    ("gemini-3.8-live-extended-thinking", "Gemini 3.8 Live Extended Thinking"),
    ("gemini-3.1-flash-live-preview", "Gemini 3 Flash Live (3.1 Preview)"),
    ("gemini-2.5-flash-native-audio-preview-12-2025", "Gemini 2.5 Flash Native Audio Dialog"),
    ("gemini-3.5-transcribe-live", "Gemini 3.5 Transcribe Live (僅原文轉錄)"),
]

MODEL_FALLBACK_ORDER = [
    "gemini-4-live-translate",
    "gemini-3.5-live-translate-preview",
    "gemini-4-live",
    "gemini-3.8-live",
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-preview-12-2025",
    "gemini-3.8-live-extended-thinking",
]

LANG_HINT_MAP = {
    "ja": {"label": "日文", "bcp47": ["ja-JP"]},
    "en": {"label": "英文", "bcp47": ["en-US"]},
    "auto": {"label": "自動偵測", "bcp47": []},
    "ko": {"label": "韓文", "bcp47": ["ko-KR"]},
    "fr": {"label": "法文", "bcp47": ["fr-FR"]},
    "de": {"label": "德文", "bcp47": ["de-DE"]},
    "es": {"label": "西班牙文", "bcp47": ["es-ES"]},
}



FILLER_ONLY_SET = {
    "啊", "嗯", "喔", "哦", "呃", "唉", "嘿", "哈", "對", "哇", "喂", "欸",
    "嗯嗯", "啊啊", "喔喔", "哈哈", "呵呵", "呃呃", "對對", "好", "好的", "嗯哼",
}



def redact_api_key(text: str) -> str:
    """Ensure API keys never appear in logs or diagnostics."""
    s = str(text or "")
    s = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "***API_KEY***", s)
    s = re.sub(r"(key=)[^&\s'\"]+", r"\1***", s)
    return s


def _parse_version_tuple(model_id: str):
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", model_id.lower())
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2) or 0))


def discover_live_models(api_key: str, timeout: float = 8.0):
    """
    Query official GET /v1beta/models (metadata directory, zero inference quota)
    and return sorted list of (model_id, display_label) supporting bidiGenerateContent.
    Priority:
      Tier 0: *-live-translate* (highest version first, stable before preview)
      Tier 1: *-live* (non-transcribe, highest version first)
      Tier 2: *-transcribe-live*
    Excludes deprecated 1.5 / 2.0 models.
    """
    key = (api_key or "").strip()
    if not key:
        return []
    url = f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=100&key={urllib.parse.quote(key)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))

    candidates = []
    for item in data.get("models", []):
        methods = item.get("supportedGenerationMethods") or []
        if "bidiGenerateContent" not in methods:
            continue
        raw_name = item.get("name", "")
        mid = raw_name.replace("models/", "").strip()
        low = mid.lower()
        if not mid or "gemini-1.5" in low or "gemini-2.0" in low:
            continue

        ver = _parse_version_tuple(mid)
        is_preview = ("preview" in low) or ("exp" in low)
        if "translate" in low:
            tier = 0
            tag = "連續口譯"
        elif "transcribe" in low:
            tier = 2
            tag = "僅原文轉錄"
        else:
            tier = 1
            tag = "對話口譯"

        disp_name = item.get("displayName") or mid
        label = f"{disp_name} ({tag})"
        # Sort key: tier ASC, version DESC, stable before preview, mid ASC
        sort_key = (tier, -ver[0], -ver[1], 1 if is_preview else 0, mid)
        candidates.append((sort_key, mid, label))

    candidates.sort(key=lambda x: x[0])
    return [(mid, label) for _, mid, label in candidates]

def is_meaningless_filler(text: str) -> bool:
    cleaned = re.sub(r"[\s。！？!?.,，、~～…]+", "", text or "")
    return (not cleaned) or (cleaned in FILLER_ONLY_SET)

def normalize_chinese_punctuation(text: str) -> str:
    text = re.sub(r"([\u4e00-\u9fff\u3000-\u303f]),\s*", r"\1，", text)
    text = re.sub(r",([\u4e00-\u9fff])", r"，\1", text)
    return text


def build_language_prompt_hints(src_lang: str) -> dict:
    if src_lang == "ja":
        return {
            "en": (
                "Source audio is Japanese (日本語) livestream/game/video speech. "
                "Pay special attention to omitted subjects, Japanese S-O-V word order, and VTuber slang "
                "(e.g. えっ->欸, マジで->真的假的, やばい->太扯了/糟了, 草->笑死). "
                "Always use full-width Chinese punctuation (，。！？) and natural Taiwan Traditional Chinese."
            ),
            "zh": (
                "來源為「日文實況／遊戲／影片語音」。請特別留意日文省略主詞與動詞在後的語序，"
                "自然翻成道地台灣繁體中文口語，並一律使用全形中文標點（，。！？）。"
            ),
        }
    if src_lang == "en":
        return {
            "en": (
                "Source audio is English speech/movie/livestream. Reorder long English clauses into "
                "natural Taiwan Traditional Chinese word order (avoid awkward trailing prepositional phrases). "
                "Always use full-width Chinese punctuation (，。！？) instead of half-width commas."
            ),
            "zh": (
                "來源為「英文演講／電影／實況語音」。請依台灣繁體中文自然語序重整長句，"
                "避免英文倒裝直譯，並一律使用全形中文標點（，。！？）。"
            ),
        }
    label = LANG_HINT_MAP.get(src_lang, LANG_HINT_MAP["auto"])["label"]
    return {
        "en": f"Source audio language: {label}. Translate naturally into Taiwan Traditional Chinese with full-width punctuation (，。！？).",
        "zh": f"來源語言：{label}。請翻成自然台灣繁體中文並使用全形標點（，。！？）。",
    }




PRESET_VOICES = [
    ("", "🎭 自動模仿原講者聲線（預設）"),
    ("Aoede", "👩 Aoede（溫柔自然女聲）"),
    ("Kore", "👩 Kore（知性清晰女聲）"),
    ("Leda", "👩 Leda（清亮活潑女聲）"),
    ("Zephyr", "👩 Zephyr（輕快柔美聲音）"),
    ("Puck", "👨 Puck（活潑親切男聲）"),
    ("Charon", "👨 Charon（沉穩磁性男聲）"),
    ("Fenrir", "👨 Fenrir（低沉有力男聲）"),
    ("Orus", "👨 Orus（清晰專業男聲）"),
]

TARGET_LANG_LABELS = {
    "zh-Hant": ("Taiwan Traditional Chinese (繁體中文、台灣慣用語)", "繁體中文"),
    "en-US": ("natural, fluent conversational English", "英文"),
    "ja-JP": ("natural, polite conversational Japanese (日本語)", "日文"),
    "ko-KR": ("natural, polite conversational Korean (한국어)", "韓文"),
}

def _extract_asr_vocab_tokens(glossary_clean: str, limit: int = 100) -> list:
    """Extracts pure source-language proper nouns (without -> target) for Live ASR customVocabulary."""
    import re
    seen = set()
    out = []
    for item in re.split(r"[,，\n;；]+", glossary_clean):
        item = item.strip()
        if not item:
            continue
        src_tok = re.split(r"\s*(?:->|=>|→|➔|⇒|=|＝|:|：)\s*", item, maxsplit=1)[0].strip()
        if not src_tok:
            continue
        k = src_tok.lower()
        if k not in seen:
            seen.add(k)
            out.append(src_tok)
            if len(out) >= limit:
                break
    return out


def build_setup_message(model_id: str, src_lang: str, glossary: str, target_lang: str = 'zh-Hant', voice_name: str = '') -> dict:
    lang_info = LANG_HINT_MAP.get(src_lang, LANG_HINT_MAP["auto"])
    hints = build_language_prompt_hints(src_lang)
    glossary_clean = (glossary or "").strip()

    tgt_en, tgt_zh = TARGET_LANG_LABELS.get(target_lang, TARGET_LANG_LABELS["zh-Hant"])

    if model_id in ("gemini-4-live-translate", "gemini-3.5-live-translate-preview"):
        if target_lang == "zh-Hant":
            si_parts = [
                f"Translate incoming speech concisely and naturally into {tgt_en}.",
                hints["en"],
                "Separate distinct speakers or reactions cleanly with sentence punctuation (。！？). Skip meaningless stutters or standalone filler sounds (ah, um, uh, あー, えーと).",
            ]
        else:
            si_parts = [
                f"Act as a real-time meeting interpreter. Translate incoming Traditional Chinese speech accurately and naturally into {tgt_en}.",
                "Keep tone professional and clear. Do not answer questions or add commentary; only translate what the speaker says.",
            ]
        if glossary_clean:
            si_parts.append(f"Reference glossary (use ONLY when the exact proper noun is clearly spoken; NEVER force-match ordinary words like ピンチ into glossary names): {glossary_clean}")
        return {
            "setup": {
                "model": f"models/{model_id}",
                "systemInstruction": {"parts": [{"text": " ".join(si_parts)}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "translationConfig": {
                        "targetLanguageCode": target_lang,
                        "echoTargetLanguage": False,
                    },
                    **({"speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}}} if voice_name else {}),
                },
            }
        }

    if model_id == "gemini-3.5-transcribe-live":
        cfg = {"languageCodes": lang_info["bcp47"]}
        if glossary_clean:
            cfg["customVocabulary"] = _extract_asr_vocab_tokens(glossary_clean, 100)
        return {
            "setup": {
                "model": f"models/{model_id}",
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": cfg,
            }
        }

    prompt_lines = [
        f"你是一個即時同步口譯員，請將聽到的語音直接翻譯為自然流暢的{tgt_zh}。",
        hints["zh"] if target_lang == "zh-Hant" else f"來源為中文發言，請直接翻成地道{tgt_zh}。",
        f"嚴格規則：絕對不要回答問題、不要寒暄或解釋，只輸出純粹的{tgt_zh}翻譯。",
    ]
    if glossary_clean:
        prompt_lines.append(f"專有名詞參考表（僅在明確聽到該專有名詞時才套用，切勿將一般日常詞彙硬湊成名詞）：{glossary_clean}")

    gen_cfg = {"responseModalities": ["AUDIO"]}
    if voice_name:
        gen_cfg["speechConfig"] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}}
    if model_id == "gemini-3.8-live-extended-thinking":
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "low"}

    input_tx = {}
    if glossary_clean and model_id in ("gemini-4-live", "gemini-3.8-live"):
        input_tx["customVocabulary"] = _extract_asr_vocab_tokens(glossary_clean, 100)

    return {
        "setup": {
            "model": f"models/{model_id}",
            "systemInstruction": {"parts": [{"text": "\n".join(prompt_lines)}]},
            "inputAudioTranscription": input_tx,
            "outputAudioTranscription": {},
            "generationConfig": gen_cfg,
        }
    }


class GeminiLiveClient:
    def __init__(self, on_caption, on_status, on_interim=None, on_log=None, on_audio=None):
        """
        on_caption(translated: str, source: str): called whenever a clean sentence/clause is finalized
        on_status(status_type: str, text: str, model_id: str): status_type in ('idle','connecting','live','error')
        """
        self.on_caption = on_caption
        self.on_status = on_status
        self.on_interim = on_interim
        self.on_log = on_log
        self.on_audio = on_audio
        self._target_lang = 'zh-Hant'
        self._voice_name = ''
        self._dynamic_fallback_order = list(MODEL_FALLBACK_ORDER)
        self._discovered_once = False

        self._loop = None
        self._thread = None
        self._audio_queue = None
        self._running = False

        self._api_key = ""
        self._model_id = "gemini-4-live-translate"
        self._src_lang = "ja"
        self._glossary = ""
        self._seamless_handoff = True
        self._auto_fallback = True

        self._current_input = ""
        self._current_output = ""
        self._fallback_used = set()

    def _log(self, level: str, msg: str):
        if self.on_log:
            self.on_log(level, redact_api_key(msg))

    def set_fallback_order(self, model_ids):
        clean = [m for m in model_ids if "transcribe" not in m.lower()]
        if clean:
            self._dynamic_fallback_order = clean

    def start(self, api_key: str, model_id: str, src_lang: str, glossary: str,
              seamless_handoff: bool = True, auto_fallback: bool = True, target_lang: str = 'zh-Hant', voice_name: str = ''):
        self.stop()
        self._api_key = api_key.strip()
        self._model_id = model_id
        self._src_lang = src_lang
        self._target_lang = target_lang
        self._voice_name = (voice_name or '').strip()
        self._glossary = glossary
        self._seamless_handoff = seamless_handoff
        self._auto_fallback = auto_fallback
        self._current_input = ""
        self._current_output = ""
        self._fallback_used = set()
        self._discovered_once = False
        self._running = True
        self._log('INFO', f'啟動 Live 翻譯連線：{model_id}（語言：{src_lang}）')

        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_all_tasks)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._loop = None
        self._audio_queue = None
        self.on_status("idle", "未連線", self._model_id)

    def push_audio(self, pcm_bytes: bytes):
        if not self._running or not self._loop or not self._audio_queue:
            return

        def _enqueue():
            if not self._audio_queue:
                return
            if self._audio_queue.full():
                try:
                    self._audio_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                self._audio_queue.put_nowait(pcm_bytes)
            except asyncio.QueueFull:
                pass

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_enqueue)

    def _cancel_all_tasks(self):
        if not self._loop:
            return
        for task in asyncio.all_tasks(self._loop):
            task.cancel()

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._audio_queue = asyncio.Queue(maxsize=30)
        try:
            self._loop.run_until_complete(self._session_manager())
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if self._running:
                self.on_status("error", f"連線異常：{e}", self._model_id)
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    def _flush_clauses(self):
        out = normalize_chinese_punctuation(self._current_output)
        sentence_re = re.compile(r"^(.*?(?:[。！？!?\n]|\.(?=\s|$)))(.*)$", re.DOTALL)

        while True:
            m = sentence_re.match(out)
            if not m:
                break
            part = m.group(1).strip()
            rest = m.group(2)
            if len(part) >= 2:
                src = self._current_input.strip()
                self._current_input = ""
                if not is_meaningless_filler(part):
                    self.on_caption(part, src)
                out = rest.lstrip()
            else:
                break

        while len(out) >= 28:
            comma_idx = max(out.rfind("，"), out.rfind("；"), out.rfind("、"))
            if comma_idx >= 10:
                part = out[: comma_idx + 1].strip()
                src = self._current_input.strip()
                self._current_input = ""
                if not is_meaningless_filler(part):
                    self.on_caption(part, src)
                out = out[comma_idx + 1 :].lstrip()
            else:
                break

        if len(out) >= MAX_UNPUNCTUATED_LEN:
            sp_idx = out.rfind(" ")
            cut_idx = sp_idx + 1 if sp_idx > 15 else MAX_UNPUNCTUATED_LEN
            part = out[:cut_idx].strip()
            src = self._current_input.strip()
            self._current_input = ""
            self.on_caption(part, src)
            out = out[cut_idx:].lstrip()

        self._current_output = out
        if self.on_interim:
            self.on_interim(out.strip())

    def _commit_turn(self):
        out = normalize_chinese_punctuation(self._current_output).strip()
        src = self._current_input.strip()
        self._current_output = ""
        self._current_input = ""
        if out and not is_meaningless_filler(out):
            self.on_caption(out, src)
        if self.on_interim:
            self.on_interim('')

    def _handle_server_message(self, raw_msg: str):
        try:
            msg = json.loads(raw_msg)
        except Exception:
            return

        if "error" in msg:
            raise RuntimeError(msg["error"].get("message", str(msg["error"])))

        sc = msg.get("serverContent")
        if not sc:
            return

        in_tx = sc.get("inputTranscription")
        if in_tx and in_tx.get("text"):
            if self._model_id == "gemini-3.5-transcribe-live":
                self.on_caption(in_tx["text"].strip(), in_tx["text"].strip())
                return
            self._current_input = (self._current_input + " " + in_tx["text"]).strip()[-90:]

        out_tx = sc.get("outputTranscription")
        if out_tx and out_tx.get("text"):
            self._current_output += out_tx["text"]
            self._flush_clauses()

        model_turn = sc.get("modelTurn")
        if model_turn and model_turn.get("parts"):
            got = False
            for part in model_turn["parts"]:
                if part.get("text"):
                    self._current_output += part["text"]
                    got = True
                inline = part.get("inlineData")
                if inline and inline.get("data") and self.on_audio:
                    mime = (inline.get("mimeType") or "").lower()
                    if "audio/pcm" in mime or not mime:
                        try:
                            self.on_audio(base64.b64decode(inline["data"]))
                        except Exception:
                            pass
            if got:
                self._flush_clauses()

        if sc.get("turnComplete") or sc.get("generationComplete"):
            self._commit_turn()

    async def _open_and_setup(self, model_id: str):
        ws_url = (
            "wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
            f"?key={self._api_key}"
        )
        ws = await websockets.connect(ws_url, max_size=8 * 1024 * 1024, ping_interval=20, ping_timeout=20)
        setup_msg = build_setup_message(model_id, self._src_lang, self._glossary, target_lang=self._target_lang, voice_name=self._voice_name)
        await ws.send(json.dumps(setup_msg))

        # Wait for setupComplete
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            data = json.loads(raw)
            if "error" in data:
                await ws.close()
                raise RuntimeError(data["error"].get("message", str(data["error"])))
            if "setupComplete" in data:
                return ws

    async def _session_manager(self):
        reconnect_attempts = 0
        active_ws = None

        while self._running:
            try:
                if active_ws is None:
                    self.on_status("connecting", "連線中...", self._model_id)
                    active_ws = await self._open_and_setup(self._model_id)
                    reconnect_attempts = 0
                    self.on_status("live", "即時翻譯中", self._model_id)
                    self._log("INFO", f"WebSocket 連線就緒（{self._model_id}）")

                connected_at = time.monotonic()
                handoff_ws = None
                handoff_task = None

                async def sender():
                    nonlocal handoff_task, handoff_ws, active_ws
                    while self._running:
                        pcm = await self._audio_queue.get()
                        if not self._running:
                            break
                        b64 = base64.b64encode(pcm).decode("ascii")
                        payload = json.dumps({
                            "realtimeInput": {
                                "audio": {
                                    "data": b64,
                                    "mimeType": "audio/pcm;rate=16000",
                                }
                            }
                        })
                        await active_ws.send(payload)

                        # Trigger 8.5-min Make-Before-Break prewarm
                        if (
                            self._seamless_handoff
                            and handoff_task is None
                            and (time.monotonic() - connected_at) >= HANDOFF_INTERVAL_SEC
                        ):
                            handoff_task = asyncio.create_task(self._open_and_setup(self._model_id))

                        if handoff_task is not None and handoff_task.done():
                            try:
                                handoff_ws = handoff_task.result()
                                return "HANDOFF"
                            except Exception:
                                handoff_task = None

                async def receiver():
                    async for raw in active_ws:
                        if not self._running:
                            break
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="ignore")
                        self._handle_server_message(raw)
                    return "CLOSED"

                send_t = asyncio.create_task(sender())
                recv_t = asyncio.create_task(receiver())
                done, pending = await asyncio.wait(
                    {send_t, recv_t}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()

                result = None
                for d in done:
                    result = d.result()

                if result == "HANDOFF" and handoff_ws is not None:
                    self._log("INFO", f"完成 8.5 分鐘雙線無縫接力（{self._model_id}）")
                    self._commit_turn()
                    old_ws = active_ws
                    active_ws = handoff_ws
                    # Gracefully close old socket in background
                    async def _close_old(sock):
                        try:
                            await sock.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
                            await asyncio.sleep(1.5)
                            await sock.close()
                        except Exception:
                            pass
                    asyncio.create_task(_close_old(old_ws))
                    continue

                # Connection closed unexpectedly
                try:
                    await active_ws.close()
                except Exception:
                    pass
                active_ws = None
                if not self._running:
                    break
                raise RuntimeError("連線中斷")

            except asyncio.CancelledError:
                break
            except Exception as err:
                if active_ws is not None:
                    try:
                        await active_ws.close()
                    except Exception:
                        pass
                    active_ws = None
                if not self._running:
                    break

                self._commit_turn()

                self._log("WARN", f"連線異常（{self._model_id}）：{err}")

                # Try Unlimited Live model fallback (with automatic official model discovery!)
                if self._auto_fallback and "transcribe" not in self._model_id.lower():
                    self._fallback_used.add(self._model_id)
                    next_m = next((m for m in self._dynamic_fallback_order if m not in self._fallback_used), None)
                    if next_m is None and not self._discovered_once:
                        self._discovered_once = True
                        self._log("INFO", "備援清單已耗盡，正在向官方探索最新 Live 模型...")
                        try:
                            found = await asyncio.to_thread(discover_live_models, self._api_key)
                            new_ids = [m for m, _ in found if "transcribe" not in m.lower()]
                            if new_ids:
                                self._dynamic_fallback_order = new_ids
                                self._log("INFO", f"自動探索成功，找到 {len(new_ids)} 個可用 Live 模型")
                                next_m = next((m for m in new_ids if m not in self._fallback_used), None)
                        except Exception as de:
                            self._log("WARN", f"官方模型探索失敗：{de}")
                    if next_m:
                        self._model_id = next_m
                        self._log("INFO", f"自動切換備援模型 → {next_m}")
                        self.on_status("connecting", f"切換備援 {next_m}...", next_m)
                        await asyncio.sleep(0.5)
                        continue

                reconnect_attempts += 1
                if reconnect_attempts > 5:
                    self._log("ERROR", f"重連達上限，停止連線：{err}")
                    self.on_status("error", f"連線失敗：{err}", self._model_id)
                    self._running = False
                    break
                delay = min(8.0, 1.0 * (1.6 ** (reconnect_attempts - 1)))
                self.on_status("connecting", f"重連中 ({reconnect_attempts}/5)...", self._model_id)
                await asyncio.sleep(delay)

        if active_ws is not None:
            try:
                await active_ws.close()
            except Exception:
                pass
