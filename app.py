"""
Web Server for 北極星看盤 (Polaris Dual-Market Invest Radar).
Runs locally with Starlette + Uvicorn, serving both the REST API and the static frontend.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from catalog import DEFAULT_CATALOG
from engine import (
    analyze_symbol,
    get_daily_top5,
    get_market_regimes,
    get_sidebar_quotes,
    run_backtest,
    scan_watchlist,
    search_symbol,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


async def index(request: Request):
    return FileResponse(STATIC_DIR / "index.html")


async def api_health(request: Request):
    return JSONResponse({"status": "ok", "app": "北極星看盤 (Polaris Invest Radar)"})


async def api_catalog(request: Request):
    return JSONResponse({"items": DEFAULT_CATALOG})


async def api_quotes(request: Request):
    raw_symbols = request.query_params.get("symbols", "").strip()
    if raw_symbols:
        symbols: List[str] = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    else:
        symbols = [item["symbol"] for item in DEFAULT_CATALOG]
    try:
        quotes = get_sidebar_quotes(symbols[:90])
        return JSONResponse({"quotes": quotes})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_analyze(request: Request):
    symbol = request.query_params.get("symbol", "XEQT.TO").strip()
    interval = request.query_params.get("interval", "1d").strip()
    try:
        bars = int(request.query_params.get("bars", "180"))
    except ValueError:
        bars = 180
    try:
        data = analyze_symbol(symbol, interval=interval, bars=bars)
        return JSONResponse(data)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_watchlist(request: Request):
    raw_symbols = request.query_params.get("symbols", "").strip()
    if raw_symbols:
        symbols: List[str] = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    else:
        symbols = [item["symbol"] for item in DEFAULT_CATALOG]
    try:
        items = scan_watchlist(symbols[:80])
        return JSONResponse({"items": items})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_daily_top5(request: Request):
    market = request.query_params.get("market", "ALL").strip().upper()
    style = request.query_params.get("style", "balanced").strip().lower()
    asset_type = request.query_params.get("asset_type", "all").strip().lower()
    price_range = request.query_params.get("price_range", "all").strip().lower()
    force = request.query_params.get("force", "0").strip().lower() in ("1", "true", "yes")
    try:
        data = get_daily_top5(
            market=market,
            style=style,
            asset_type=asset_type,
            price_range=price_range,
            force_refresh=force,
        )
        return JSONResponse(data)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_backtest(request: Request):
    symbol = request.query_params.get("symbol", "XEQT.TO").strip()
    try:
        years = int(request.query_params.get("years", "3"))
    except ValueError:
        years = 3
    filter_sideways = request.query_params.get("filter_sideways", "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    try:
        data = run_backtest(symbol, years=years, filter_sideways=filter_sideways)
        return JSONResponse(data)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_market_regime(request: Request):
    force = request.query_params.get("force", "0").strip().lower() in ("1", "true", "yes")
    try:
        data = get_market_regimes(force_refresh=force)
        return JSONResponse(data)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def api_search(request: Request):
    q = request.query_params.get("q", "").strip()
    market = request.query_params.get("market", "AUTO").strip().upper()
    if not q:
        return JSONResponse({"query": "", "results": []})
    try:
        data = search_symbol(q, market_hint=market)
        return JSONResponse(data)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


routes = [
    Route("/", index),
    Route("/api/health", api_health),
    Route("/api/catalog", api_catalog),
    Route("/api/quotes", api_quotes),
    Route("/api/analyze", api_analyze),
    Route("/api/watchlist", api_watchlist),
    Route("/api/daily-top5", api_daily_top5),
    Route("/api/market-regime", api_market_regime),
    Route("/api/backtest", api_backtest),
    Route("/api/search", api_search),
    Mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

app = Starlette(debug=False, routes=routes)


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    uvicorn.run(app, host=host, port=port, log_level="info")
