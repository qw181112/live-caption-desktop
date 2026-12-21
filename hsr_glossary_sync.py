"""
Official Honkai: Star Rail (JP -> Traditional Chinese) Glossary Syncer.
Fetches structured multi-language indexes directly from Mar-7th/StarRailRes on GitHub
(100% free, 0 API calls) and builds:
  1. 崩壞星穹鐵道.json (Core pack: preserves all manual lore/slang + appends official characters/paths/elements/properties)
  2. 崩壞星穹鐵道_官方全量擴充.json (Extended VOD pack: official light cones, relic sets, relics, character skills)
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


RAW_BASE_URLS = [
    "https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/index_new",
    "https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/index_min",
]

CORE_FILES = ["characters.json", "paths.json", "elements.json", "relic_sets.json"]
CORE_FILENAME = "崩壞星穹鐵道.json"
LEGACY_EXTENDED_FILENAME = "崩壞星穹鐵道_官方全量擴充.json"

# Ordinary everyday Japanese words that must never be hijacked by game item names
_NOISY_COMMON_WORDS = {
    "アーカイブ", "防衛", "見識", "同調", "新天地", "琥珀", "方向", "高校",
}


def _fetch_json(lang: str, filename: str, timeout: int = 20) -> dict:
    last_err = None
    for base in RAW_BASE_URLS:
        url = f"{base}/{lang}/{filename}"
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "LiveCaptionDesktop/2.2.5"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
    raise RuntimeError(f"無法下載 {lang}/{filename}：{last_err}")


def _clean_name(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    txt = re.sub(r"<[^>]+>", "", raw)
    txt = txt.replace("\n", " ").strip()
    txt = re.sub(r"\s+", " ", txt)
    if not txt or "{" in txt or "}" in txt:
        return ""
    return txt


def _extract_pairs(jp_data: dict, cht_data: dict) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    if not isinstance(jp_data, dict) or not isinstance(cht_data, dict):
        return pairs
    for item_id, jp_obj in jp_data.items():
        cht_obj = cht_data.get(item_id)
        if not isinstance(jp_obj, dict) or not isinstance(cht_obj, dict):
            continue
        jp_name = _clean_name(jp_obj.get("name", ""))
        cht_name = _clean_name(cht_obj.get("name", ""))
        if not jp_name or not cht_name:
            continue
        # Skip single ASCII characters or pure symbols
        if not any(ch.isalnum() for ch in jp_name):
            continue
        if jp_name.isascii() and len(jp_name) < 2:
            continue
        # Skip overly long flavor/sentence names (>16 chars rarely match spoken subtitles cleanly)
        if len(jp_name) > 16:
            continue
        if jp_name in _NOISY_COMMON_WORDS:
            continue
        pairs.append((jp_name, cht_name))
    return pairs


def _extract_src_key(entry: str) -> str:
    return re.split(r"\s*(?:->|=>|→|➔|⇒|=|＝|:|：)\s*", entry, maxsplit=1)[0].strip().lower()


def sync_hsr_official_glossaries(
    glossary_dir: Path,
    log_cb: Optional[Callable[[str], None]] = None,
    fetcher: Optional[Callable[[str, str], dict]] = None,
) -> dict:
    """
    Downloads JP & CHT official StarRailRes indexes and updates local glossary packs safely.
    Returns summary dict with counts.
    """
    glossary_dir.mkdir(parents=True, exist_ok=True)
    fetch = fetcher or _fetch_json
    log = log_cb or (lambda _m: None)

    # ---- 1. Sync Core Pack (safe merge with existing 崩壞星穹鐵道.json) ----
    log("🌐 正在連線 GitHub (Mar-7th/StarRailRes) 抓取官方崩鐵核心詞庫...")
    core_pairs: List[Tuple[str, str]] = []
    for fname in CORE_FILES:
        jp_d = fetch("jp", fname)
        cht_d = fetch("cht", fname)
        core_pairs.extend(_extract_pairs(jp_d, cht_d))

    core_path = glossary_dir / CORE_FILENAME
    existing_terms: List[str] = []
    existing_data: dict = {}
    if core_path.is_file():
        try:
            existing_data = json.loads(core_path.read_text(encoding="utf-8"))
            if isinstance(existing_data.get("flat_terms"), list):
                existing_terms.extend(existing_data["flat_terms"])
            elif isinstance(existing_data.get("categories"), dict):
                for arr in existing_data["categories"].values():
                    if isinstance(arr, list):
                        existing_terms.extend(arr)
        except Exception:
            existing_data = {}

    seen_core = set()
    for t in existing_terms:
        k = _extract_src_key(t)
        if k:
            seen_core.add(k)

    added_core: List[str] = []
    for jp_name, cht_name in core_pairs:
        k = jp_name.lower()
        if k not in seen_core:
            seen_core.add(k)
            added_core.append(f"{jp_name}→{cht_name}")

    today_str = time.strftime("%Y-%m-%d")
    if isinstance(existing_data.get("categories"), dict):
        cats = existing_data["categories"]
        prev_auto = cats.get("官方同步補充（角色／命途／遺器套裝）") or cats.pop("官方同步補充（角色／命途／詞條）", None) or []
        prev_auto_seen = {_extract_src_key(x) for x in prev_auto}
        for entry in added_core:
            if _extract_src_key(entry) not in prev_auto_seen:
                prev_auto.append(entry)
        cats["官方同步補充（角色／命途／遺器套裝）"] = prev_auto
        existing_data["version"] = f"精煉整合版 ({today_str} · StarRailRes)"
        # Rebuild flat_terms from categories + any existing manual flat_terms (deduped)
        rebuilt_flat: List[str] = []
        flat_seen = set()
        for arr in cats.values():
            if isinstance(arr, list):
                for t in arr:
                    if t not in flat_seen:
                        flat_seen.add(t)
                        rebuilt_flat.append(t)
        for t in existing_terms:
            if t not in flat_seen:
                flat_seen.add(t)
                rebuilt_flat.append(t)
        existing_data["flat_terms"] = rebuilt_flat
        total_core = len(rebuilt_flat)
        existing_data["count"] = total_core
        core_path.write_text(json.dumps(existing_data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        merged_core = list(existing_terms) + added_core
        total_core = len(merged_core)
        payload = {
            "version": f"精煉整合版 ({today_str} · StarRailRes)",
            "count": total_core,
            "flat_terms": merged_core,
        }
        core_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Clean up legacy noisy extended pack if present
    legacy_ext = glossary_dir / LEGACY_EXTENDED_FILENAME
    if legacy_ext.is_file():
        try:
            legacy_ext.unlink()
        except Exception:
            pass

    return {
        "core_file": CORE_FILENAME,
        "core_added": len(added_core),
        "core_total": total_core,
        "extended_file": "",
        "extended_total": 0,
    }
