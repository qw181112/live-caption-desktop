"""
Official Honkai: Star Rail TextMap (JP -> Traditional Chinese) Local Instant Lookup Engine.
- Downloads official TextMapJP.json & TextMapCHT.json from TurnBasedGameData (GitHub / GitLab).
- Builds a compact local SQLite + FTS5 trigram index (glossaries/hsr_official_textmap.db).
- Enables <15ms exact + fuzzy lookup of in-game Japanese dialogue boxes into 100% official
  HoYoverse Traditional Chinese text (0 API calls, 0 network latency).
"""

from __future__ import annotations

from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.request
from typing import Callable, List, Optional, Tuple


BASE_DIR = Path(__file__).resolve().parent
GLOSSARY_DIR = BASE_DIR / "glossaries"
TEXTMAP_DB_PATH = GLOSSARY_DIR / "hsr_official_textmap.db"

TEXTMAP_BASE_URLS = [
    "https://raw.githubusercontent.com/DimbreathBot/TurnBasedGameData/main/TextMap",
    "https://raw.githubusercontent.com/DimbreathBot/TurnBasedGameData/master/TextMap",
    "https://gitlab.com/Dimbreath/turnbasedgamedata/-/raw/main/TextMap",
    "https://gitlab.com/Dimbreath/turnbasedgamedata/-/raw/master/TextMap",
]

_TAG_RE = re.compile(r"<[^>]+>")
_GENDER_RE = re.compile(r"\{[FM]#([^}]*)\}")
_NORM_STRIP_RE = re.compile(r"[\s「」『』、。，．！？!?,.\-—―…・·:：;；()（）\[\]【】\"'‘’“”~～♪★☆]+")


def clean_game_text(raw: str) -> str:
    """Strips HoYoverse rich-text tags and normalizes placeholders cleanly."""
    if not isinstance(raw, str) or not raw:
        return ""
    s = raw.replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    s = _TAG_RE.sub("", s)
    # Handle {F#...}{M#...} gender variants by keeping the first branch
    s = re.sub(r"\{F#([^}]*)\}\{M#[^}]*\}", r"\1", s)
    s = re.sub(r"\{M#([^}]*)\}\{F#[^}]*\}", r"\1", s)
    s = _GENDER_RE.sub(r"\1", s)
    s = s.replace("{NICKNAME}", "開拓者")
    # Remove any leftover template braces like {RUBY_B#...}
    s = re.sub(r"\{[^}]*\}", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_jp_key(text: str) -> str:
    """Produces a punctuation-free, lowercase Japanese matching key for exact & trigram lookup."""
    s = clean_game_text(text)
    if not s:
        return ""
    s = _NORM_STRIP_RE.sub("", s).lower()
    return s


def _download_json_with_fallback(
    filename: str,
    log_cb: Callable[[str], None],
    timeout: int = 90,
) -> dict:
    last_err = None
    for base in TEXTMAP_BASE_URLS:
        url = f"{base}/{filename}"
        try:
            log_cb(f"🌐 正在下載官方 {filename}（{base.split('/')[2]}）...")
            req = urllib.request.Request(url, headers={"User-Agent": "LiveCaptionDesktop/2.6.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
            log_cb(f"📦 {filename} 下載完成（{len(raw_bytes) / 1024 / 1024:.1f} MB），正在解析...")
            return json.loads(raw_bytes.decode("utf-8"))
        except Exception as e:
            last_err = e
            log_cb(f"⚠️ 來源 {base.split('/')[2]} 不可用（{str(e)[:60]}），嘗試下一備援...")
    raise RuntimeError(f"無法下載官方 {filename}：{last_err}")


def sync_hsr_official_textmap(
    db_path: Path = TEXTMAP_DB_PATH,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Downloads official TextMapJP.json & TextMapCHT.json and builds a fast SQLite FTS5 trigram DB.
    Returns summary dict with total indexed dialogue/term count.
    """
    log = log_cb or (lambda _m: None)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    jp_map = _download_json_with_fallback("TextMapJP.json", log)
    cht_map = _download_json_with_fallback("TextMapCHT.json", log)

    log("🔧 正在建立本機崩鐵官方繁中秒查索引（SQLite FTS5 Trigram）...")
    tmp_db = db_path.with_suffix(".db.tmp")
    if tmp_db.exists():
        try:
            tmp_db.unlink()
        except Exception:
            pass

    conn = sqlite3.connect(str(tmp_db))
    try:
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA journal_mode = MEMORY")
        conn.execute(
            """
            CREATE TABLE entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                jp_norm TEXT NOT NULL,
                jp_raw TEXT NOT NULL,
                cht TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        seen_norm = set()
        batch: List[Tuple[str, str, str]] = []
        total_inserted = 0

        for hkey, jp_val in jp_map.items():
            cht_val = cht_map.get(hkey)
            if not isinstance(jp_val, str) or not isinstance(cht_val, str):
                continue
            jp_clean = clean_game_text(jp_val)
            cht_clean = clean_game_text(cht_val)
            if not jp_clean or not cht_clean:
                continue
            if len(jp_clean) < 2 or len(jp_clean) > 220:
                continue
            # Must contain Japanese/CJK characters
            if not re.search(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]", jp_clean):
                continue
            jp_norm = normalize_jp_key(jp_clean)
            if len(jp_norm) < 2 or jp_norm in seen_norm:
                continue
            seen_norm.add(jp_norm)
            batch.append((jp_norm, jp_clean, cht_clean))
            if len(batch) >= 5000:
                conn.executemany("INSERT INTO entries (jp_norm, jp_raw, cht) VALUES (?, ?, ?)", batch)
                total_inserted += len(batch)
                batch.clear()

        if batch:
            conn.executemany("INSERT INTO entries (jp_norm, jp_raw, cht) VALUES (?, ?, ?)", batch)
            total_inserted += len(batch)
            batch.clear()

        log(f"⚡ 已寫入 {total_inserted:,} 筆官方日→繁中對照，正在建立極速模糊索引...")
        conn.execute("CREATE INDEX idx_jp_norm ON entries(jp_norm)")
        conn.execute("CREATE VIRTUAL TABLE entries_fts USING fts5(jp_norm, content='entries', content_rowid='id', tokenize='trigram')")
        conn.execute("INSERT INTO entries_fts(entries_fts) VALUES('rebuild')")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('updated_at', ?)", (time.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('count', ?)", (str(total_inserted),))
        conn.commit()
    finally:
        conn.close()

    # Atomic swap
    _GLOBAL_INDEX.close()
    os.replace(str(tmp_db), str(db_path))
    _GLOBAL_INDEX.reload()
    log(f"✅ 崩鐵官方繁中秒查庫建置完成！共收錄 {total_inserted:,} 筆官方台詞與專有名詞。")
    return {"db_path": str(db_path), "count": total_inserted}


class HsrOfficialTextMapIndex:
    """Thread-safe local SQLite FTS5 trigram lookup for instant (<15ms) official HSR CHT dialogue."""

    def __init__(self, db_path: Path = TEXTMAP_DB_PATH):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._count: int = 0
        self._updated_at: str = ""

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def reload(self):
        self.close()
        self._ensure_open()

    def _ensure_open(self) -> Optional[sqlite3.Connection]:
        if not self.db_path.is_file():
            return None
        with self._lock:
            if self._conn is not None:
                return self._conn
            try:
                conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                row = conn.execute("SELECT value FROM meta WHERE key='count'").fetchone()
                self._count = int(row[0]) if row else 0
                row2 = conn.execute("SELECT value FROM meta WHERE key='updated_at'").fetchone()
                self._updated_at = str(row2[0]) if row2 else ""
                self._conn = conn
                return conn
            except Exception:
                return None

    def get_stats(self) -> dict:
        conn = self._ensure_open()
        return {
            "ready": conn is not None and self._count > 0,
            "count": self._count,
            "updated_at": self._updated_at,
        }

    def lookup_text(self, jp_text: str, min_ratio: float = 0.68) -> Optional[Tuple[str, float]]:
        """
        Looks up a single Japanese line or speaker name.
        Returns (official_cht, confidence_score) or None if not matched.
        """
        conn = self._ensure_open()
        if conn is None:
            return None
        norm = normalize_jp_key(jp_text)
        if len(norm) < 2:
            return None

        with self._lock:
            # 1. Exact O(log N) lookup (<0.2ms)
            row = conn.execute("SELECT cht FROM entries WHERE jp_norm = ? LIMIT 1", (norm,)).fetchone()
            if row:
                return (row[0], 1.0)

            if len(norm) < 4:
                return None

            # 2. FTS5 trigram candidate retrieval using multiple non-overlapping slices for OCR-error resilience
            n = len(norm)
            slices: List[str] = []
            if n <= 8:
                slices.append(norm[:4])
                if n >= 5:
                    slices.append(norm[-4:])
            else:
                step = max(4, n // 4)
                for pos in range(0, max(1, n - 4), step):
                    seg = norm[pos : pos + 5]
                    if len(seg) >= 3:
                        slices.append(seg)
                if len(norm) >= 5:
                    slices.append(norm[-5:])

            candidates: dict = {}
            for seg in dict.fromkeys(slices):
                safe_q = '"' + seg.replace('"', "") + '"'
                try:
                    rows = conn.execute(
                        """
                        SELECT e.id, e.jp_norm, e.cht
                        FROM entries_fts f
                        JOIN entries e ON e.id = f.rowid
                        WHERE entries_fts MATCH ?
                        LIMIT 25
                        """,
                        (safe_q,),
                    ).fetchall()
                    for eid, e_norm, e_cht in rows:
                        if eid not in candidates:
                            candidates[eid] = (e_norm, e_cht)
                except Exception:
                    continue

        if not candidates:
            return None

        best_cht = None
        best_score = 0.0
        for e_norm, e_cht in candidates.values():
            # Fast length pre-filter (also allow prefix match when RPG dialogue is still typing out!)
            len_diff_ratio = min(len(norm), len(e_norm)) / float(max(len(norm), len(e_norm)))
            if len_diff_ratio < 0.45:
                continue
            score = SequenceMatcher(None, norm, e_norm).ratio()
            # Boost when OCR captured a clean prefix of a longer typing-out official line
            if len(norm) >= 8 and e_norm.startswith(norm[: min(len(norm), 12)]):
                score = max(score, 0.85)
            if score > best_score:
                best_score = score
                best_cht = e_cht

        if best_cht and best_score >= min_ratio:
            return (best_cht, round(best_score, 3))
        return None

    def lookup_dialogue_lines(self, ocr_lines: List[str]) -> Optional[str]:
        """
        Matches 1~3 OCR lines from an in-game HSR dialogue box (speaker name + dialogue body)
        and returns formatted official Traditional Chinese: `【角色名】官方繁中台詞` or `官方繁中台詞`.
        """
        lines = [ln.strip() for ln in ocr_lines if ln and ln.strip()]
        if not lines:
            return None

        # Filter out pure ASCII/digit UI noise lines (e.g. "14:56 / 5:15:12")
        ja_lines = [ln for ln in lines if re.search(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]", ln)]
        if not ja_lines:
            return None

        if len(ja_lines) >= 2:
            # First short line is usually the speaker name; remaining lines are the dialogue body
            speaker_raw = ja_lines[0]
            body_raw = "".join(ja_lines[1:])
            if len(speaker_raw) <= 16 and len(body_raw) >= 5:
                body_min_r = 0.56 if len(normalize_jp_key(body_raw)) >= 14 else 0.64
                body_hit = self.lookup_text(body_raw, min_ratio=body_min_r)
                if body_hit:
                    body_cht, _ = body_hit
                    spk_hit = self.lookup_text(speaker_raw, min_ratio=0.75)
                    if spk_hit:
                        return f"【{spk_hit[0]}】{body_cht}"
                    return body_cht

        # Fallback: join all Japanese lines and lookup as one sentence (require >=7 chars to avoid UI menu buttons like '我的角色')
        joined = "".join(ja_lines)
        joined_len = len(normalize_jp_key(joined))
        if joined_len >= 7:
            hit = self.lookup_text(joined, min_ratio=0.56 if joined_len >= 14 else 0.66)
            if hit and len(hit[0].strip()) >= 5:
                return hit[0]

        # Try longest single line (handles cases where top/bottom UI bled into OCR)
        longest = max(ja_lines, key=len)
        longest_len = len(normalize_jp_key(longest))
        if longest_len >= 7:
            hit2 = self.lookup_text(longest, min_ratio=0.56 if longest_len >= 14 else 0.68)
            if hit2 and len(hit2[0].strip()) >= 5:
                return hit2[0]
        return None

    def strip_official_ja_dialogue(self, jp_utterance: str) -> Tuple[str, bool]:
        """
        Detects & strips in-game HSR Japanese voiced dialogue mixed into Whisper transcripts
        so the bottom white VTuber subtitle does not duplicate the warm-gold official game bar.
        Returns (cleaned_text, was_modified). If the entire cue is game dialogue, returns ("", True).
        """
        raw = (jp_utterance or "").strip()
        if not raw:
            return raw, False
        conn = self._ensure_open()
        if conn is None:
            return raw, False

        norm = normalize_jp_key(raw)
        if len(norm) < 10:
            return raw, False

        # Case 1: Whole utterance is an official game dialogue line
        whole_hit = self.lookup_text(raw, min_ratio=0.72)
        if whole_hit:
            return "", True

        # Case 2: Long utterance mixing VTuber speech + in-game voiced line
        if len(norm) < 22:
            return raw, False

        slices: List[str] = []
        for pos in range(0, len(norm) - 5, 8):
            slices.append(norm[pos : pos + 6])
        if len(norm) >= 6:
            slices.append(norm[-6:])

        candidates: dict = {}
        with self._lock:
            for seg in dict.fromkeys(slices):
                safe_q = '"' + seg.replace('"', "") + '"'
                try:
                    rows = conn.execute(
                        """
                        SELECT e.id, e.jp_norm
                        FROM entries_fts f
                        JOIN entries e ON e.id = f.rowid
                        WHERE entries_fts MATCH ?
                        LIMIT 15
                        """,
                        (safe_q,),
                    ).fetchall()
                    for eid, e_norm in rows:
                        if len(e_norm) >= 12 and eid not in candidates:
                            candidates[eid] = e_norm
                except Exception:
                    continue

        if not candidates:
            return raw, False

        # Find official dialogue spans embedded inside `norm`
        best_span = None
        best_len = 0
        for e_norm in candidates.values():
            m = SequenceMatcher(None, norm, e_norm).find_longest_match(0, len(norm), 0, len(e_norm))
            if m.size >= 11:
                # Expand slightly to cover the full official line boundaries inside `norm`
                est_start = max(0, m.a - m.b)
                est_end = min(len(norm), est_start + len(e_norm))
                sub_norm = norm[est_start:est_end]
                sim = SequenceMatcher(None, sub_norm, e_norm).ratio()
                if sim >= 0.72 and (est_end - est_start) > best_len:
                    best_len = est_end - est_start
                    best_span = (est_start, est_end)

        if not best_span:
            return raw, False

        # Map normalized character indices back to raw string indices
        norm_to_raw: List[int] = []
        for idx, ch in enumerate(raw):
            if normalize_jp_key(ch):
                norm_to_raw.append(idx)

        s_n, e_n = best_span
        if s_n >= len(norm_to_raw):
            return raw, False
        raw_s = norm_to_raw[s_n]
        raw_e = (norm_to_raw[min(e_n, len(norm_to_raw)) - 1] + 1) if e_n > 0 else raw_s
        cleaned = (raw[:raw_s] + " " + raw[raw_e:]).strip()
        cleaned = re.sub(r"\s{2,}", " ", cleaned)
        if len(normalize_jp_key(cleaned)) < 4:
            return "", True
        return cleaned, True


_GLOBAL_INDEX = HsrOfficialTextMapIndex()


def get_hsr_textmap_index() -> HsrOfficialTextMapIndex:
    return _GLOBAL_INDEX
