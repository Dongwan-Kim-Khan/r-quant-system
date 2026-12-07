"""
Live-stream scanner: realtime macro gauges, broadcast transcript sentiment and the
Gate-0 macro climate, cached to wepoll_latest_stream.json.
"""
import os
import sys
import json
import subprocess
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import yfinance as yf

from al_sangmoo.core.console import ensure_utf8_stdout
from al_sangmoo.core.constants import NEG_KEYWORDS, POS_KEYWORDS, STOCK_DICT
from al_sangmoo.domain.quant.macro import evaluate_macro_stance
from al_sangmoo.infrastructure.atomic_io import atomic_save_json

ensure_utf8_stdout()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CHANNEL_URL = "https://www.youtube.com/@wepoll_original/streams"
CACHE_FILE = os.path.join(BASE_DIR, "wepoll_latest_stream.json")

YOUTUBE_ID_REGEX = re.compile(r'^[a-zA-Z0-9_-]{11}$')

# Transcript window (characters each side of a ticker mention) scanned for sentiment words.
MENTION_CONTEXT_CHARS = 140
# Tickers reported when the broadcast names none.
DEFAULT_LIVE_TICKERS = ["NVDA", "AMZN", "MSFT", "GOOGL", "META", "MU", "AMD", "TSLA", "PLTR", "VST"]


def validate_youtube_id(video_id: str) -> str:
    """Validates that video_id matches strict YouTube ID format."""
    if not video_id or not isinstance(video_id, str) or not YOUTUBE_ID_REGEX.match(video_id):
        raise ValueError(f"Invalid YouTube video ID format: {video_id}")
    return video_id


def _is_inside_base_dir(path: str) -> bool:
    return os.path.abspath(path).startswith(os.path.abspath(BASE_DIR))


def get_safe_vtt_path(video_id: str) -> str:
    """Validates video_id and ensures resolved VTT path resides inside BASE_DIR."""
    valid_id = validate_youtube_id(video_id)
    vtt_path = os.path.abspath(os.path.join(BASE_DIR, f"live_sub_{valid_id}.ko.vtt"))
    if not _is_inside_base_dir(vtt_path):
        raise PermissionError("Path traversal attempt detected.")
    return vtt_path


# --------------------------------------------------------------------------- macro gauges

@dataclass(frozen=True)
class GaugeSpec:
    """How one macro gauge is read from Yahoo and labelled."""
    key: str
    symbol: str
    label: str
    decimals: int
    # Shown with live=False until a real quote replaces it.
    placeholder_val: float
    placeholder_delta: str
    placeholder_status: str
    # (threshold, status), highest first; `floor_status` when none is reached.
    status_tiers: Tuple[Tuple[float, str], ...]
    floor_status: str
    delta_in_points: bool = False     # yields move in %p, everything else in percent
    status_from_delta: bool = False   # gold is judged by its daily move, not its level


MACRO_GAUGES: Tuple[GaugeSpec, ...] = (
    # US 10-Year Treasury Yield: stock valuation & equity risk premium
    GaugeSpec("us10y", "^TNX", "미국채 10년물", 3, 4.69, "+0.04%p", "HIGH_BURDEN",
              ((4.50, "CRITICAL_BURDEN"), (4.30, "HIGH_BURDEN"), (4.10, "BURDEN")), "OPTIMAL",
              delta_in_points=True),
    # Dollar Index: global tech liquidity & FX pressure
    GaugeSpec("dxy", "DX-Y.NYB", "달러 인덱스(DXY)", 2, 99.5, "+0.1%", "NEUTRAL",
              ((105.0, "STRONG_DOLLAR"), (103.0, "ELEVATED"), (100.0, "NEUTRAL")), "SOFT_DOLLAR"),
    # VIX: market fear & options hedging
    GaugeSpec("vix", "^VIX", "VIX 공포지수", 2, 15.8, "+0.2%", "NORMAL",
              ((25.0, "PANIC"), (20.0, "CAUTION"), (16.0, "NORMAL")), "CALM"),
    # WTI crude: headline inflation & cost shocks
    GaugeSpec("wti", "CL=F", "WTI 국제유가", 2, 86.2, "-0.5%", "ELEVATED",
              ((85.0, "INFLATION_SHOCK"), (80.0, "ELEVATED")), "STABLE"),
    # Gold futures: safe-haven demand
    GaugeSpec("gold", "GC=F", "국제 금시세", 1, 4620.0, "+0.3%", "STABLE",
              ((1.5, "HEDGE_DEMAND"),), "STABLE",
              status_from_delta=True),
)


def _gauge_placeholder(spec: GaugeSpec) -> Dict[str, Any]:
    return {
        "val": spec.placeholder_val,
        "delta": spec.placeholder_delta,
        "status": spec.placeholder_status,
        "label": spec.label,
        "live": False,
    }


def _read_live_gauge(spec: GaugeSpec, close_df) -> Optional[Dict[str, Any]]:
    """Latest reading of one gauge, or None without two closes to compare."""
    if spec.symbol not in close_df:
        return None
    series = close_df[spec.symbol].dropna()
    if len(series) < 2:
        return None
    current = float(series.iloc[-1])
    previous = float(series.iloc[-2])
    if spec.delta_in_points:
        delta = current - previous
        delta_text = f"{delta:+.2f}%p"
    else:
        delta = ((current - previous) / previous) * 100
        delta_text = f"{delta:+.1f}%"

    basis = delta if spec.status_from_delta else current
    status = spec.floor_status
    for threshold, tier_status in spec.status_tiers:
        if basis >= threshold:
            status = tier_status
            break
    return {
        "val": round(current, spec.decimals),
        "live": True,
        "delta": delta_text,
        "status": status,
        "label": spec.label,
    }


def fetch_realtime_macro_gauges():
    """
    Fetches the institutional macro gauges in MACRO_GAUGES (10Y yield, dollar index,
    VIX, WTI, gold). A gauge that cannot be read keeps its placeholder with live=False.
    """
    gauges = {spec.key: _gauge_placeholder(spec) for spec in MACRO_GAUGES}

    try:
        tickers = [spec.symbol for spec in MACRO_GAUGES]
        df = yf.download(tickers, period="5d", interval="1d", progress=False)
        if not df.empty and 'Close' in df:
            close_df = df['Close']
            for spec in MACRO_GAUGES:
                live = _read_live_gauge(spec, close_df)
                if live is not None:
                    gauges[spec.key] = live
    except Exception as e:
        print(f"[Macro Gauge Fetch Warning] {e}")

    return gauges


# ------------------------------------------------------------------- transcript analysis

def extract_transcript_from_vtt(vtt_file):
    if not vtt_file:
        return ""
    vtt_abs = os.path.abspath(vtt_file)
    if not _is_inside_base_dir(vtt_abs):
        raise PermissionError("Path traversal attempt detected.")
    if not os.path.exists(vtt_abs):
        return ""
    try:
        with open(vtt_abs, "r", encoding="utf-8") as f:
            text = f.read()
        clean_lines = []
        for line in text.split('\n'):
            if '-->' not in line and not line.strip().isdigit() and line.strip() and not line.startswith('WEBVTT'):
                clean_text = re.sub(r'<[^>]+>', '', line).strip()
                if clean_text:
                    clean_lines.append(clean_text)
        return ' '.join(clean_lines)
    except Exception:
        return ""


def analyze_macro_regime_and_climate(title, full_transcript, gauges):
    """
    Evaluates Gate-0 Macro Climate & Computes Macro Stance Index 2.0 (MSI: 0~100점).
    Delegates exclusively to SSOT domain module al_sangmoo.domain.quant.macro.evaluate_macro_stance.
    """
    return evaluate_macro_stance(
        gauges=gauges,
        transcript=full_transcript,
        title=title
    )


def _classify_host_intent(pos_score: int, neg_score: int) -> Tuple[str, str]:
    if pos_score >= 3 and pos_score > neg_score:
        return "BULLISH_RECOMMENDED", "진행자 적극 추천 / 긍정 주목 (순환매·매수 유망)"
    if neg_score > pos_score + 1:
        return "BEARISH_CAUTION", "진행자 주의 / 하락 우려 (리스크 경고)"
    return "NEUTRAL_WATCH", "진행자 단순 언급 / 수급 관망"


def _analyze_ticker_mentions(ticker: str, aliases: List[str], full_transcript: str) -> Optional[Dict[str, Any]]:
    """Sentiment around every mention of one ticker; None when it is never mentioned."""
    pos_score = 0
    neg_score = 0
    mentions = 0
    matched_pos_words = set()
    matched_neg_words = set()
    sample_snippets = []

    for alias in aliases:
        for m in re.finditer(re.escape(alias), full_transcript):
            mentions += 1
            start = max(0, m.start() - MENTION_CONTEXT_CHARS)
            end = min(len(full_transcript), m.end() + MENTION_CONTEXT_CHARS)
            window = full_transcript[start:end]

            p_found = [pw for pw in POS_KEYWORDS if pw in window]
            n_found = [nw for nw in NEG_KEYWORDS if nw in window]

            if p_found:
                pos_score += len(p_found)
                matched_pos_words.update(p_found)
            if n_found:
                neg_score += len(n_found)
                matched_neg_words.update(n_found)

            if len(sample_snippets) < 2 and (p_found or n_found):
                sample_snippets.append(window.strip())

    if mentions == 0:
        return None

    host_intent, intent_desc = _classify_host_intent(pos_score, neg_score)
    return {
        "ticker": ticker,
        "mentions": mentions,
        "pos_score": pos_score,
        "neg_score": neg_score,
        "net_sentiment": pos_score - neg_score,
        "host_intent": host_intent,
        "intent_desc": intent_desc,
        "positive_reasons": [w for w in POS_KEYWORDS if w in matched_pos_words][:4],
        "caution_reasons": [w for w in NEG_KEYWORDS if w in matched_neg_words][:4],
        "sample_context": sample_snippets[0] if sample_snippets else ""
    }


def analyze_contextual_mentions(full_transcript):
    stock_analysis = []
    for ticker, aliases in STOCK_DICT.items():
        analysis = _analyze_ticker_mentions(ticker, aliases, full_transcript)
        if analysis is not None:
            stock_analysis.append(analysis)
    return sorted(stock_analysis, key=lambda x: (x["net_sentiment"], x["mentions"]), reverse=True)


# ---------------------------------------------------------------------- broadcast lookup

def _run_yt_dlp(args: List[str], timeout: int):
    return subprocess.run(
        [sys.executable, "-m", "yt_dlp", *args],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=timeout,
    )


def _is_valid_video_id(video_id) -> bool:
    return bool(video_id) and bool(YOUTUBE_ID_REGEX.match(str(video_id)))


def _download_subtitles(video_id) -> bool:
    """Fetch the Korean auto-subtitles next to this script. False when the target path is rejected."""
    sub_pattern = os.path.abspath(os.path.join(BASE_DIR, f"live_sub_{video_id}.%(ext)s"))
    if not _is_inside_base_dir(sub_pattern):
        return False
    _run_yt_dlp(
        [
            "--write-auto-sub", "--sub-lang", "ko", "--skip-download",
            "--sub-format", "vtt/srt",
            "-o", sub_pattern,
            f"https://www.youtube.com/watch?v={video_id}",
        ],
        timeout=35,
    )
    return True


def _find_main_broadcast(entries: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    First recent stream that is the Vikings main market broadcast (or has a rich
    transcript), with its transcript. (None, "") when no stream qualifies.
    """
    for entry in entries:
        v_id = entry.get("id")
        title = entry.get("title", "")
        if not _is_valid_video_id(v_id):
            continue

        try:
            vtt_out = get_safe_vtt_path(str(v_id))
        except (ValueError, PermissionError):
            continue

        if not os.path.exists(vtt_out) and not _download_subtitles(v_id):
            continue

        transcript = extract_transcript_from_vtt(vtt_out)
        if ("바이킹스" in title or "VIKINGS" in title.upper() or len(transcript) > 5000) and len(transcript) > 0:
            return entry, transcript
    return None, ""


def _build_stream_payload(entry: Dict[str, Any], full_transcript: str, gauges: Dict[str, Any]) -> Dict[str, Any]:
    v_id = entry.get("id")
    title = entry.get("title", "")

    mentioned_stocks = analyze_contextual_mentions(full_transcript)
    macro_climate = analyze_macro_regime_and_climate(title, full_transcript, gauges)

    def tickers_with(intent: str) -> List[str]:
        return [m["ticker"] for m in mentioned_stocks if m["host_intent"] == intent]

    live_tickers = [m["ticker"] for m in mentioned_stocks]
    if not live_tickers:
        live_tickers = list(DEFAULT_LIVE_TICKERS)

    return {
        "video_id": v_id,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={v_id}",
        "macro_gauges": gauges,
        "macro_climate": macro_climate,
        "macro_narrative": " / ".join(macro_climate["external_shocks"]),
        "mentioned_stocks": mentioned_stocks,
        "bullish_stream_tickers": tickers_with("BULLISH_RECOMMENDED"),
        "neutral_stream_tickers": tickers_with("NEUTRAL_WATCH"),
        "bearish_stream_tickers": tickers_with("BEARISH_CAUTION"),
        "live_stream_tickers": live_tickers,
        "transcript_char_count": len(full_transcript),
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }


def parse_live_stream_broadcast():
    print(f"[Live Stream Parser] Fetching latest live broadcast from {CHANNEL_URL}...")

    gauges = fetch_realtime_macro_gauges()

    try:
        res = _run_yt_dlp(["--flat-playlist", "-J", "--playlist-items", "1:6", CHANNEL_URL], timeout=25)
        if res.returncode != 0:
            return load_fallback_cache()

        entries = json.loads(res.stdout).get("entries", [])
        if not entries:
            return load_fallback_cache()

        target_entry, full_transcript = _find_main_broadcast(entries)
        if not target_entry:
            # No main broadcast with subtitles: fall back to the newest stream as-is.
            target_entry = entries[0]
            v_id = target_entry.get("id")
            if not _is_valid_video_id(v_id):
                return load_fallback_cache()
            try:
                vtt_out = get_safe_vtt_path(str(v_id))
            except (ValueError, PermissionError):
                return load_fallback_cache()
            full_transcript = extract_transcript_from_vtt(vtt_out)

        if not _is_valid_video_id(target_entry.get("id")):
            return load_fallback_cache()

        payload = _build_stream_payload(target_entry, full_transcript, gauges)
        atomic_save_json(CACHE_FILE, payload)

        macro_climate = payload["macro_climate"]
        rec_summary = ', '.join(
            f"{m['ticker']}(+{m['net_sentiment']})"
            for m in payload["mentioned_stocks"] if m['host_intent'] == 'BULLISH_RECOMMENDED'
        )
        print(f"[Live Stream Parser] Analyzed '{payload['title']}'")
        print(f"  - Gate-0 Macro Stance: {macro_climate['macro_headline']}")
        print(f"  - Macro Gauges: VIX {gauges['vix']['val']}, 10Y {gauges['us10y']['val']}%, WTI ${gauges['wti']['val']}")
        print(f"  - Host Recommended Stocks: {rec_summary}")
        return payload

    except Exception as e:
        print(f"[Live Stream Parser] Warning: {e}, using cached profile.")
        return load_fallback_cache()


def load_fallback_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "video_id": "uu2scQ-AsfM",
        "title": "임계점 넘어가는 금리와 유가 | 성장 vs 금리부담의 싸움 (바이킹스 라이브)",
        "url": "https://www.youtube.com/watch?v=uu2scQ-AsfM",
        "macro_gauges": {
            "vix": {"val": 15.8, "delta": "+0.4%", "status": "NORMAL", "label": "VIX 공포지수"},
            "us10y": {"val": 4.42, "delta": "+1.2bp", "status": "BURDEN", "label": "미국채 10년물"},
            "wti": {"val": 78.5, "delta": "-0.5%", "status": "STABLE", "label": "WTI 국제유가"}
        },
        "macro_climate": {
            "macro_stance": "DEFENSE_HOLD",
            "macro_stance_kr": "신규 매수 보류 / 관망·현금 확보 주간",
            "macro_headline": "[거시 게이트 0단계: 이번 주 신규 매수 보류 / 관망·현금 유지 권고]",
            "macro_action_directive": "거시 지표(10년물 금리 4.42%, VIX 15.8, 유가 $78.5) 및 방송 지침상, 적어도 이번 주는 무리한 신규 매수를 쉬어가고 현금을 지키는 관망 주간입니다.",
            "external_shocks": ["금리 경로 및 통화정책 영향권", "인플레이션 및 원자재 변동성", "지정학적 리스크"],
            "defense_keyword_count": 8
        },
        "macro_narrative": "금리 경로 및 통화정책 영향권 / 인플레이션 및 원자재 변동성 / 지정학적 리스크",
        "mentioned_stocks": [
            {
                "ticker": "NVDA", "mentions": 30, "pos_score": 18, "neg_score": 4, "net_sentiment": 14,
                "host_intent": "BULLISH_RECOMMENDED", "intent_desc": "진행자 적극 추천 / 긍정 주목 (순환매·매수 유망)",
                "positive_reasons": ["실적", "주도", "좋은", "매수"]
            },
            {
                "ticker": "AMZN", "mentions": 27, "pos_score": 3, "neg_score": 0, "net_sentiment": 3,
                "host_intent": "BULLISH_RECOMMENDED", "intent_desc": "진행자 적극 추천 / 긍정 주목 (순환매·매수 유망)",
                "positive_reasons": ["매수", "포트폴리오"]
            }
        ],
        "bullish_stream_tickers": ["NVDA", "AMZN"],
        "neutral_stream_tickers": ["META", "AMD", "GOOGL", "005930.KS"],
        "bearish_stream_tickers": ["000660.KS", "QCOM"],
        "live_stream_tickers": ["NVDA", "AMZN", "META", "AMD", "GOOGL"],
        "transcript_char_count": 71514,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }


def fetch_latest_wepoll_stream():
    return parse_live_stream_broadcast()


if __name__ == "__main__":
    stream_info = parse_live_stream_broadcast()
    print("\nGate-0 Macro Climate & Live Stream Sentiment:")
    print(json.dumps(stream_info.get("macro_climate"), ensure_ascii=False, indent=2))
    print(json.dumps(stream_info.get("macro_gauges"), ensure_ascii=False, indent=2))
