"""
Keeps the confirmed previous-session feed (dashboard_data.eod.json) fresh while
the server runs.

The AutoPilot entry gate (09:30-10:00 ET) only accepts a feed built from the
immediately previous NYSE session. That file used to be rebuilt by a fixed
12:30 KST daily job, which never runs when the PC is off at that time. A build
only counts as *confirmed* outside US regular hours (an intraday build carries
today's partial bar), so this loop rebuilds the feed whenever the server is up
between the post-close settle and the next open -- including right after the
server starts in the evening.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, Optional

from al_sangmoo.core.market_time import (
    get_us_market_close_minute,
    is_us_regular_hours,
    is_us_trading_day,
    latest_completed_us_session,
    now_us_eastern,
)
from al_sangmoo.domain.risk import autopilot_trader

# Rebuild no earlier than this long after the close, so the daily bar is final.
POST_CLOSE_SETTLE_MINUTES = 60
CHECK_INTERVAL_SEC = 300
# A rebuild that still leaves the feed unconfirmed (e.g. a data-provider gap)
# is retried with this spacing, at most MAX_ATTEMPTS_PER_SESSION times.
RETRY_AFTER_SEC = 1800
MAX_ATTEMPTS_PER_SESSION = 6
# Let the server's own startup scan take the scan lock first.
START_DELAY_SEC = 20


def next_us_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_us_trading_day(d):
        d += timedelta(days=1)
    return d


def refresh_window_open(now: Optional[datetime] = None) -> bool:
    """True when a dashboard build would produce a confirmed previous-session feed."""
    now_et = now_us_eastern(now)
    if is_us_regular_hours(now_et):
        return False
    if is_us_trading_day(now_et.date()):
        minute = now_et.hour * 60 + now_et.minute
        close_minute = get_us_market_close_minute(now_et)
        if close_minute <= minute < close_minute + POST_CLOSE_SETTLE_MINUTES:
            return False
    return True


def _load_feed(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def confirmed_feed_status(
    now: Optional[datetime] = None,
    feed_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Whether the confirmed feed already serves the next AutoPilot entry session."""
    path = feed_path or autopilot_trader.CONFIRMED_EOD_JSON
    now_et = now_us_eastern(now)
    need = latest_completed_us_session(now_et, settle_minutes=POST_CLOSE_SETTLE_MINUTES)
    entry = next_us_trading_day(need)
    feed = _load_feed(path)
    if feed is None:
        gate = {"eligible": False, "reason": "CONFIRMED_EOD_FEED_MISSING"}
    else:
        gate = autopilot_trader.validate_confirmed_eod_feed(feed, entry.isoformat())
    return {
        "fresh": bool(gate.get("eligible")),
        "reason": gate.get("reason"),
        "have_signal_date": (feed or {}).get("signal_session_date"),
        "need_signal_date": need.isoformat(),
        "entry_session_date": entry.isoformat(),
    }


async def _default_run_scan() -> bool:
    from al_sangmoo.interfaces.api.routers.scanner import run_scan_if_idle

    return await run_scan_if_idle()


def _log(message: str) -> None:
    print(f"[EOD Feed Keeper] {message}", flush=True)


class ConfirmedEodFeedKeeper:
    def __init__(
        self,
        run_scan: Optional[Callable[[], Awaitable[bool]]] = None,
        feed_path: Optional[str] = None,
        interval_sec: float = CHECK_INTERVAL_SEC,
        retry_after_sec: float = RETRY_AFTER_SEC,
        max_attempts: int = MAX_ATTEMPTS_PER_SESSION,
        start_delay_sec: float = START_DELAY_SEC,
    ):
        self._run_scan = run_scan or _default_run_scan
        self.feed_path = feed_path
        self.interval_sec = interval_sec
        self.retry_after_sec = retry_after_sec
        self.max_attempts = max_attempts
        self.start_delay_sec = start_delay_sec
        self._attempts: Dict[str, Dict[str, float]] = {}
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self.last_result: Optional[Dict[str, Any]] = None

    async def tick(
        self,
        now: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        status = confirmed_feed_status(now, self.feed_path)
        result = self._tick_action(status, now, now_ts)
        if result is None:
            result = await self._refresh(status, now, now_ts)
        self.last_result = result
        return result

    def _tick_action(self, status, now, now_ts) -> Optional[Dict[str, Any]]:
        if status["fresh"]:
            return {**status, "action": "NONE"}
        if not refresh_window_open(now):
            return {**status, "action": "WAIT_FOR_CLOSED_MARKET"}
        rec = self._attempts.get(status["need_signal_date"]) or {"count": 0, "last_ts": 0.0}
        ts = time.time() if now_ts is None else now_ts
        if rec["count"] >= self.max_attempts:
            return {**status, "action": "GAVE_UP", "attempts": int(rec["count"])}
        if rec["count"] and ts - rec["last_ts"] < self.retry_after_sec:
            return {**status, "action": "RETRY_BACKOFF", "attempts": int(rec["count"])}
        return None

    async def _refresh(self, status, now, now_ts) -> Dict[str, Any]:
        _log(
            f"confirmed feed is for {status['have_signal_date'] or 'nothing'}, "
            f"the {status['entry_session_date']} entry needs {status['need_signal_date']} "
            f"({status['reason']}); rebuilding the dashboard feed."
        )
        if not await self._run_scan():
            return {**status, "action": "SCAN_ALREADY_RUNNING"}
        key = status["need_signal_date"]
        rec = self._attempts.setdefault(key, {"count": 0, "last_ts": 0.0})
        rec["count"] += 1
        rec["last_ts"] = time.time() if now_ts is None else now_ts
        after = confirmed_feed_status(now, self.feed_path)
        if after["fresh"]:
            _log(f"confirmed feed now covers {after['have_signal_date']}.")
            action = "REFRESHED"
        else:
            _log(
                f"rebuild did not confirm {after['need_signal_date']} ({after['reason']}); "
                f"attempt {int(rec['count'])}/{self.max_attempts}."
            )
            action = "REFRESH_NOT_CONFIRMED"
        return {**after, "action": action, "attempts": int(rec["count"])}

    async def _loop(self) -> None:
        await asyncio.sleep(self.start_delay_sec)
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the keeper take the server down
                print(f"[EOD Feed Keeper] check failed: {exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(self.interval_sec)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()


default_eod_feed_keeper = ConfirmedEodFeedKeeper()
