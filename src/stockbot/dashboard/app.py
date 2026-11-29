"""Localhost dashboard (FastAPI). Binds 127.0.0.1 only."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from stockbot import benchmark, charts, history, interval
from stockbot import pause as pause_flags
from stockbot.agent import chart_tool
from stockbot.agent.cycle import REPLY_MARK
from stockbot.clock import ET, RealClock, et_at, et_date
from stockbot.config import AppConfig
from stockbot.dashboard import queries as q
from stockbot.dashboard import tab_order
from stockbot.dashboard.glossary import BOARDS, COLUMN_GROUPS, LABELS, TIPS
from stockbot.data.base import TF_DURATION, DataError, MarketData
from stockbot.db import DB
from stockbot.llm.budget import Budget
from stockbot.models import BENCHMARK, Bar, Session, is_benchmark

HERE = Path(__file__).parent
HOST = "127.0.0.1"
LIVE_TTL = 15  # seconds a latest-price fetch serves /api/market
INTRADAY_SESSIONS = {"1Min": 2, "1Hour": 14}  # candles shown: last n trading sessions that have opened
LIVE_DAYS = timedelta(days=200)  # 1Day window when no history is stored
# static/*.js, load order. Classic scripts, not modules: one shared global scope, so helpers first, polling last
MIRROR_STATIC = "/jbsb-js"  # mirror's static path: Miaoda's own middleware answers /static/* before the app
SCRIPTS = ("core", "status", "charts", "candles", "index", "arm", "usage", "main")


def _regular_hours(minutes: list[Bar], sessions: dict[date, Session]) -> list[Bar]:
    """Drop pre/post-market bars (the feed returns them)."""
    return [b for b in minutes if (s := sessions.get(et_date(b.ts))) and s.open_utc <= b.ts < s.close_utc]


def _session_hours(minutes: list[Bar], sessions: dict[date, Session]) -> list[Bar]:
    """Regular-session minutes into hours from each open; a day's last is short. Alpaca's 1Hour bars start on the clock,
    so its 09:00 bar mixes in pre-market. ts = hour's start even if its first minute did not trade: fills find their bar by ts."""
    hour_len = TF_DURATION["1Hour"]

    def hour(b: Bar) -> datetime:
        start = sessions[et_date(b.ts)].open_utc
        return start + (b.ts - start) // hour_len * hour_len
    return history.rollup([replace(b, ts=hour(b)) for b in minutes], lambda b: b.ts)


def _js_version() -> int:
    """Cache-bust: new code, new URL. Per render: JS is edited on a running daemon."""
    return int(max((HERE / "static" / f"{s}.js").stat().st_mtime for s in SCRIPTS))


def create_app(db: DB, cfg: AppConfig, budget: Budget, data: MarketData | None = None, *,
               root: str = "", mirror_clock: Callable[[], datetime] | None = None) -> FastAPI:
    """root: path prefix of every link (Miaoda mounts the mirror at /app/<id>). mirror_clock: current crawl's time =
    read-only copy (stockbot.mirror): no controls, stamped with its age. A getter: one app serves every crawl."""
    app = FastAPI(title="StockBot", docs_url=None, redoc_url=None, openapi_url=None)
    static = MIRROR_STATIC if mirror_clock is not None else "/static"
    app.mount(static, StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    arm_names = [a.name for a in cfg.arms if a.enabled]
    benches = list(benchmark.accounts(cfg.settings))
    series_order = arm_names + benches
    names = {a.name: a.label or a.name for a in cfg.arms}
    names |= {b: benchmark.label(b) for b in benches}
    # DB may hold arms no longer in config, and benchmark-SPY after SPY leaves the universe
    tpl.env.filters["arm_label"] = lambda arm: names.get(arm) or (benchmark.label(arm) if is_benchmark(arm) else arm)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # No auth on localhost: refuse writes the browser marks as sent from another site.
        if request.method != "GET" and request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        return await call_next(request)

    def known(arm: str) -> str:
        if arm not in db.accounts():
            raise HTTPException(404, f"unknown arm {arm}")
        return arm

    def page(request, name, **ctx):
        at = mirror_clock and mirror_clock()
        stamp = at and f"Mirror · as of {at.astimezone(ET):%H:%M ET, %b %d}"
        return tpl.TemplateResponse(request, name, {"tips": TIPS, "labels": LABELS, "series": series_order,
                                                 "bench_id": BENCHMARK,  # the yardstick (vs, alpha, beta); other benchmarks are lines only
                                                 "arms": tab_order.get(db, arm_names), "names": names,
                                                 "scripts": SCRIPTS, "js_version": _js_version(), "root": root, "static": root + static,
                                                 "mirror": at, "mirror_stamp": stamp, **ctx})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        rows = q.leaderboard(db, cfg)
        return page(request, "index.html", rows=rows, groups=COLUMN_GROUPS, boards=q.boards(rows, BOARDS),
                    universe=list(cfg.settings.universe))

    @app.get("/arm/{arm}", response_class=HTMLResponse)
    def arm_page(request: Request, arm: str):
        [row] = q.leaderboard(db, cfg, only=known(arm))
        return page(request, "arm.html", arm=arm, row=row, universe=list(cfg.settings.universe))

    @app.get("/usage", response_class=HTMLResponse)
    def usage_page(request: Request):
        return page(request, "usage.html", tab="usage")

    @app.get("/api/usage")
    def api_usage(span: str = "today"):
        return q.usage(db, cfg, budget.clock.now(), 7 if span == "7d" else None)

    @app.get("/api/leaderboard")
    def api_leaderboard():
        return q.leaderboard(db, cfg)

    @app.get("/api/equity")
    def api_equity(mode: str = "usd", arms: str = ""):
        """arms: comma list, a bot page asks for itself and the benchmark; empty = every account."""
        return q.equity(db, "pct" if mode == "pct" else "usd", set(arms.split(",")) if arms else None)

    @app.get("/api/drawdown")
    def api_drawdown():
        return q.drawdown(db)

    @app.get("/api/daily_pnl")
    def api_daily():
        return q.daily_pnl(db)

    @app.get("/api/heatmap")
    def api_heatmap():
        return q.heatmap(db)

    live = {"ts": 0.0, "prices": {}}  # one feed call per LIVE_TTL, however many tabs poll
    live_lock = asyncio.Lock()  # tabs polling at once wait for the one fetch in flight

    @app.get("/api/market")
    async def api_market(sessions: int = 1):
        is_open = db.kv_get("market_open") == "1"  # daemon keeps it current
        if is_open and data is not None:
            async with live_lock:
                if time.monotonic() - live["ts"] > LIVE_TTL:
                    try:
                        live["prices"] = await data.latest_prices(list(cfg.settings.universe))
                    except DataError:
                        pass  # keep the last prices; stocks without one drop out
                    live["ts"] = time.monotonic()
        return q.market(db, list(cfg.settings.universe), et_date(budget.clock.now()), live["prices"],
                        max(1, min(sessions, 250)), is_open)

    @app.get("/api/status")
    def api_status():
        return q.status(db, cfg, budget)

    @app.get("/api/arm/{arm}/positions")
    def api_positions(arm: str):
        return q.positions(db, cfg, known(arm))

    @app.get("/api/arm/{arm}/trades")
    def api_trades(arm: str):
        return q.trades(db, known(arm))

    @app.get("/api/arm/{arm}/conviction")
    def api_conviction(arm: str):
        return q.conviction(db, known(arm))

    @app.get("/api/arm/{arm}/decisions")
    def api_decisions(arm: str, acted: bool = False):
        return q.decisions(db, known(arm), acted=acted)

    @app.get("/api/arm/{arm}/rejections")
    def api_rejections(arm: str):
        return q.rejections(db, known(arm))

    @app.get("/api/arm/{arm}/fills")
    def api_fills(arm: str, symbol: str):
        return q.chart_fills(db, known(arm), symbol)

    @app.get("/api/decision/{decision_id}")
    def api_decision(decision_id: int):
        d = db.decision(decision_id)
        if d is None:
            raise HTTPException(404)
        return {**d, "replies": d["raw"].split(REPLY_MARK),
                "charts": [asdict(c) for c in chart_tool.seen(d["prompt"])]}

    @app.get("/api/candles")
    async def api_candles(symbol: str, tf: str = "1Min"):
        """Bars for the chart. A bot page adds /api/arm/<arm>/fills: one copy of the bars per stock on the mirror."""
        if symbol not in cfg.settings.universe:
            raise HTTPException(404)
        tf = tf if tf in INTRADAY_SESSIONS or tf in history.HISTORY_TFS else "1Min"
        end = datetime.now(UTC)
        long = tf in history.HISTORY_TFS
        bars = db.daily_bars(symbol, cfg.settings.history_start, et_date(end) + timedelta(days=1)) if long else []
        err, sessions = None, {}
        if data is not None:
            try:
                if long:
                    start = et_at(et_date(bars[-1].ts) + timedelta(days=1), "00:00") if bars else end - LIVE_DAYS
                    if start < end:  # history holds today once the close is synced
                        bars += await data.bars(symbol, "1Day", start, end)
                else:  # calendar knows weekends, holidays, half-days
                    n = INTRADAY_SESSIONS[tf]
                    cal = await data.calendar(et_date(end) - timedelta(days=2 * n + 7), et_date(end))
                    opened = [s for s in cal if s.open_utc <= end][-n:]
                    sessions = {s.day: s for s in opened}
                    if opened:
                        bars = _regular_hours(await data.bars(symbol, "1Min", opened[0].open_utc, end), sessions)
                        if tf == "1Hour":
                            bars = _session_hours(bars, sessions)
            except DataError as e:
                err = str(e)
        if long:
            bars = history.aggregate(bars, tf)
        return {"bars": [{"time": int(b.ts.timestamp()), "open": b.open, "high": b.high, "low": b.low,
                          "close": b.close} for b in bars], "error": err}

    @app.get("/api/chart")
    def api_chart(symbol: str, tf: str, start: date, end: date, log: bool = False):
        """The chart-tool picture a bot saw, re-drawn from stored history."""
        if symbol not in cfg.settings.universe or tf not in history.HISTORY_TFS:
            raise HTTPException(404)
        try:
            png = charts.history_chart(db, charts.ChartSpec(symbol, tf, start, end, log))
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return Response(png, media_type="image/png")

    def set_pause(arm: str, on: bool):
        if arm != pause_flags.ALL and arm not in arm_names:
            raise HTTPException(404, f"unknown arm {arm}")
        pause_flags.set_paused(db, arm, on)
        return {"ok": True}

    @app.post("/api/pause/{arm}")
    def pause(arm: str):
        return set_pause(arm, True)

    @app.post("/api/resume/{arm}")
    def resume(arm: str):
        return set_pause(arm, False)

    @app.post("/api/pause_all")
    def pause_all():
        return set_pause(pause_flags.ALL, True)

    @app.post("/api/resume_all")
    def resume_all():
        return set_pause(pause_flags.ALL, False)

    @app.post("/api/interval")
    def set_interval(body: dict):
        m = body.get("minutes")
        if m is not None and type(m) is not int:
            raise HTTPException(400, "minutes must be a whole number or null")
        try:
            interval.set(db, m)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @app.post("/api/tab_order")
    def set_tab_order(body: dict):
        try:
            tab_order.set(db, body.get("arms"), arm_names)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    return app


async def serve(ctx) -> None:
    """Run inside the daemon's event loop."""
    app = create_app(ctx.db, ctx.cfg, ctx.budget, ctx.data)
    config = uvicorn.Config(app, host=HOST, port=ctx.cfg.settings.dashboard_port, log_level="warning")
    await uvicorn.Server(config).serve()


def serve_forever(db: DB, cfg: AppConfig, data: MarketData | None = None) -> None:
    app = create_app(db, cfg, Budget(db, cfg, RealClock()), data)
    print(f"dashboard: http://{HOST}:{cfg.settings.dashboard_port}")
    uvicorn.run(app, host=HOST, port=cfg.settings.dashboard_port, log_level="warning")
