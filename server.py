"""
AL-SANGMOO QUANT TERMINAL: MODULAR FASTAPI BACKEND SERVER
High-performance, CQRS-compliant trading server mounting modular APIRouters and static frontend.
"""

import os
import sys
import json
import time
import asyncio
import logging
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

logger = logging.getLogger(__name__)

from contextlib import asynccontextmanager
import pandas as pd
from al_sangmoo.core.feature_flags import use_webhook_router
from al_sangmoo.infrastructure.persistence import get_live_portfolio, init_database
from al_sangmoo.api.hub import hub
from al_sangmoo.interfaces.api.routers import (
    dashboard,
    charts,
    portfolio,
    scanner,
    broker,
    guardian,
    autopilot,
    webhook,
)
from al_sangmoo.domain.risk.portfolio_guardian import default_guardian
from al_sangmoo.domain.risk.autopilot_trader import default_autopilot
from al_sangmoo.interfaces.api.eod_feed_keeper import default_eod_feed_keeper

from al_sangmoo.interfaces.api.routers.portfolio import (
    BuyOrder,
    SellOrder,
    buy_stock,
    sell_stock,
    reset_portfolio,
    get_portfolio
)
from al_sangmoo.interfaces.api.routers.scanner import (
    trigger_scan_now,
    search_stock_suggestions,
    get_recommendation_matrix,
    _run_background_scan_pipeline,
    _is_scanning,
    _scan_lock
)
from generate_dashboard_feed import build_dashboard_data
from al_sangmoo.interfaces.api.routers.dashboard import (
    get_dashboard_data,
    load_feed_cache,
    FEED_CACHE,
    LAST_FEED_MTIME
)
from al_sangmoo.interfaces.api.routers.charts import (
    get_chart_data,
    CHART_CACHE
)

# Legacy aliases for backwards compatibility
def get_ticker_chart(ticker: str):
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: asyncio.run(get_chart_data(ticker)))
            return future.result()
    else:
        return asyncio.run(get_chart_data(ticker))

try:
    from al_sangmoo.backtest.engine import run_backtest_simulation
    get_backtest_report = run_backtest_simulation
except ImportError:
    pass

try:
    from al_sangmoo.domain.quant.ichimoku import calculate_ichimoku_indicators
    get_ichimoku_indicators = calculate_ichimoku_indicators
except ImportError:
    pass

try:
    from al_sangmoo.domain.quant.macro import calculate_msi_regime
    get_macro_climate = calculate_msi_regime
except ImportError:
    pass

try:
    from al_sangmoo.domain.quant.scoring import evaluate_quant_score
    get_quant_score = evaluate_quant_score
except ImportError:
    pass

try:
    from al_sangmoo.domain.quant.multi_timeframe import calculate_mtf_consensus
    get_mtf_consensus = calculate_mtf_consensus
except ImportError:
    pass

def get_recommended_position_size(ticker: str = "SPY", equity: float = 100000.0, msi: float = 50.0, **kwargs):
    from al_sangmoo.domain.risk.position_sizer import calculate_dynamic_position_size, calculate_atr
    import yfinance as yf
    try:
        df = yf.download(ticker, period="1mo", interval="1d", progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            if 'Close' in df.columns.get_level_values(0):
                df.columns = df.columns.get_level_values(0)
            elif 'Close' in df.columns.get_level_values(1):
                df.columns = df.columns.get_level_values(1)
        cur_price = float(df['Close'].iloc[-1]) if not df.empty else 100.0
        atr = calculate_atr(df) if not df.empty else (cur_price * 0.02)
    except Exception:
        cur_price = 100.0
        atr = 2.0
    res = calculate_dynamic_position_size(
        portfolio_equity=equity,
        current_price=cur_price,
        atr_14=atr,
        msi_score=msi
    )
    res["ticker"] = ticker
    return res

# Windows UTF-8 encoding fix & Proactor Socket Reset suppression
if sys.platform.startswith('win'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport
        _orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

        def _safe_call_connection_lost(self, exc=None):
            try:
                _orig_call_connection_lost(self, exc)
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass

        _ProactorBasePipeTransport._call_connection_lost = _safe_call_connection_lost
    except Exception:
        pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Set custom loop exception handler to silence harmless client disconnections
    try:
        loop = asyncio.get_running_loop()
        orig_handler = loop.get_exception_handler()

        def custom_loop_exception_handler(l, context):
            exc = context.get("exception")
            if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
                return
            msg = str(context.get("message", ""))
            if "WinError 10054" in msg or (exc and "WinError 10054" in str(exc)):
                return
            if orig_handler:
                orig_handler(l, context)
            else:
                l.default_exception_handler(context)

        loop.set_exception_handler(custom_loop_exception_handler)
    except Exception:
        pass

    init_database()
    default_guardian.start()
    # Re-apply the last dashboard AutoPilot choice (same broker mode only) before the loop starts.
    try:
        restored = default_autopilot.restore_enabled_setting()
        state = "ON" if restored.get("is_enabled") else "STANDBY"
        print(f"[AutoPilot] start state: {state} ({restored.get('reason')}, broker mode {restored.get('broker_mode')})", flush=True)
    except Exception as exc:
        logger.exception("AutoPilot setting restore failed; staying in STANDBY: %s", exc)
    default_autopilot.start()

    # Auto-refresh stale dashboard feed in background if older than 6 hours
    try:
        dash_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_data.json")
        if not os.path.exists(dash_path) or (time.time() - os.path.getmtime(dash_path) > 21600):
            from al_sangmoo.interfaces.api.routers.scanner import run_scan_if_idle
            asyncio.create_task(run_scan_if_idle())
    except Exception as exc:
        logger.exception("Lifespan startup scan pipeline failed: %s", exc)

    # Keep the confirmed previous-session feed (AutoPilot entry input) fresh whenever
    # the server is up outside US regular hours; no fixed-time daily job required.
    default_eod_feed_keeper.start()

    yield
    default_eod_feed_keeper.stop()
    default_guardian.stop()
    default_autopilot.stop()

app = FastAPI(
    title="Al-Sangmoo Institutional Quant Platform",
    description="Algorithmic trading workstation, Ichimoku 3-Tier quant matrix, and KIS REST broker gateway.",
    version="3.5",
    lifespan=lifespan
)

ALLOWED_ORIGINS = [
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:3000",
    "http://127.0.0.1:3000"
]

# Host names the server answers to. Extra names (e.g. a LAN alias) can be added via
# AL_SANGMOO_ALLOWED_HOSTS="myquant.internal,other". "testserver" is Starlette's TestClient host.
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "testserver")
STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def allowed_hosts() -> set:
    extra = os.environ.get("AL_SANGMOO_ALLOWED_HOSTS", "")
    return set(DEFAULT_ALLOWED_HOSTS) | {h.strip().lower() for h in extra.split(",") if h.strip()}


def _host_name(host_header: str) -> str:
    host = str(host_header or "").strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    return host.split(":")[0]


def origin_is_trusted(origin: str, host: str = None) -> bool:
    """Whitelisted origin, or same-origin on a trusted host (a DNS-rebound evil.com is not trusted)."""
    if origin in ALLOWED_ORIGINS:
        return True
    parsed = urlparse(origin)
    return bool(
        parsed.scheme in ("http", "https")
        and parsed.netloc
        and host
        and parsed.netloc.lower() == host.lower()
        and _host_name(host) in allowed_hosts()
    )


class HostOriginGuardMiddleware:
    """
    Rejects HTTP requests whose Host is not ours (DNS rebinding) and state-changing
    requests sent from another site's page (CSRF). Requests without Origin/Host headers
    (curl, scripts) are not browser cross-site requests and pass through.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        host = headers.get("host")
        if host is not None and _host_name(host) not in allowed_hosts():
            await JSONResponse({"detail": "Invalid host header"}, status_code=400)(scope, receive, send)
            return
        origin = headers.get("origin")
        if scope.get("method") in STATE_CHANGING_METHODS and origin is not None and not origin_is_trusted(origin, host):
            await JSONResponse(
                {"detail": "다른 사이트에서 보낸 상태 변경 요청은 차단됩니다 (Untrusted Origin)."},
                status_code=403,
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.add_middleware(HostOriginGuardMiddleware)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        detail_val = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail_val},
            headers=getattr(exc, "headers", None)
        )
    if isinstance(exc, RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"detail": exc.errors()}
        )
    print(f"[ERROR 500] Unhandled {type(exc).__name__} on {request.method} {request.url.path}: {exc}", file=sys.stderr)
    logger.exception(
        "[ERROR 500] Unhandled %s exception on %s %s",
        type(exc).__name__,
        request.method,
        request.url.path
    )
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "detail": "내부 오류가 발생했습니다.",
            "message": "내부 오류가 발생했습니다."
        }
    )

@app.middleware("http")
async def add_security_headers_middleware(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception as exc:
        response = await global_exception_handler(request, exc)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    path = request.url.path
    if path == "/" or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    elif path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
FRONTEND_INDEX = os.path.join(FRONTEND_DIR, "index.html")

# Mount Modular Static Assets (/static/css/terminal.css, /static/js/*.js)
if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

# Mount Modular APIRouters
app.include_router(dashboard.router)
app.include_router(charts.router)
app.include_router(portfolio.router)
app.include_router(scanner.router)
app.include_router(broker.router)
app.include_router(guardian.router)
app.include_router(autopilot.router)
if use_webhook_router():
    app.include_router(webhook.router)



@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    """Serves the modular Bloomberg dark terminal frontend index.html."""
    html_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    if os.path.exists(FRONTEND_INDEX):
        return FileResponse(FRONTEND_INDEX, media_type="text/html", headers=html_headers)
    return HTMLResponse("<h1>R Quant Terminal: Frontend Not Found</h1>", status_code=404)


@app.get("/docs/prospectus", response_class=HTMLResponse)
@app.get("/docs/prospectus-ko", response_class=HTMLResponse)
async def serve_prospectus_ko():
    """C-2 Production Korean investment prospectus (PPM/KIID HTML)."""
    path = os.path.join(FRONTEND_DIR, "INVESTMENT_PROSPECTUS_C2_KO.html")
    if os.path.exists(path):
        return FileResponse(path, media_type="text/html")
    legacy_path = os.path.join(FRONTEND_DIR, "INVESTMENT_PROSPECTUS_C1_M2_KO.html")
    if os.path.exists(legacy_path):
        return FileResponse(legacy_path, media_type="text/html")
    return RedirectResponse(url="/static/INVESTMENT_PROSPECTUS_C2_KO.html", status_code=307)


@app.get("/docs/prospectus-en", response_class=HTMLResponse)
async def serve_prospectus_en():
    """C-2 Production English investment prospectus (PPM/KIID HTML)."""
    path = os.path.join(FRONTEND_DIR, "INVESTMENT_PROSPECTUS_C2.html")
    if os.path.exists(path):
        return FileResponse(path, media_type="text/html")
    legacy_path = os.path.join(FRONTEND_DIR, "INVESTMENT_PROSPECTUS_C1_M2.html")
    if os.path.exists(legacy_path):
        return FileResponse(legacy_path, media_type="text/html")
    return RedirectResponse(url="/static/INVESTMENT_PROSPECTUS_C2.html", status_code=307)


@app.get("/docs/prospectus.md")
async def serve_prospectus_markdown(lang: str = "ko"):
    """Raw C-2 markdown prospectus for archival download / review."""
    name = "INVESTMENT_PROSPECTUS_C2_KO.md" if str(lang).lower().startswith("ko") else "INVESTMENT_PROSPECTUS_C2.md"
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        legacy_name = "INVESTMENT_PROSPECTUS_C1_M2_KO.md" if str(lang).lower().startswith("ko") else "INVESTMENT_PROSPECTUS_C1_M2.md"
        legacy_path = os.path.join(BASE_DIR, legacy_name)
        if os.path.exists(legacy_path):
            return FileResponse(legacy_path, media_type="text/markdown; charset=utf-8", filename=legacy_name)
        raise HTTPException(status_code=404, detail="Prospectus markdown not found")
    return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=name)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Handles browser favicon requests without 404 log clutter."""
    from fastapi.responses import Response
    return Response(status_code=204)

@app.get("/legacy")
async def serve_legacy_dashboard():
    """Redirects legacy dashboard permanently to modern modular terminal."""
    return RedirectResponse(url="/", status_code=307)

@app.websocket("/ws")
@app.websocket("/ws/live_feed")
async def websocket_live_hub(websocket: WebSocket):
    """Real-time WebSocket connection to broadcast hub with CSWSH protection."""
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    is_allowed = bool(origin) and origin_is_trusted(origin, host)
    if not is_allowed:
        await websocket.close(code=1008, reason="Forbidden Origin")
        return
        
    connected = await hub.connect(websocket)
    if not connected:
        return
    try:
        p_data = await asyncio.to_thread(get_live_portfolio)
        await websocket.send_json({"type": "connected", "event": "connected", "data": {"portfolio": p_data}})
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
            else:
                try:
                    data = json.loads(msg)
                    if data.get("type") == "ping" or data.get("event") == "ping":
                        await websocket.send_text("pong")
                except Exception:
                    pass
    except WebSocketDisconnect:
        await hub.disconnect(websocket)
    except Exception:
        await hub.disconnect(websocket)

if __name__ == "__main__":
    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False, log_level="info", ws_ping_interval=20.0, ws_ping_timeout=30.0)
