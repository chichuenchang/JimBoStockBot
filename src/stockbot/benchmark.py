"""Buy-and-hold reference accounts: QQQ (the yardstick) and SPY (second line, only while SPY is in the universe)."""
from __future__ import annotations

from datetime import datetime

from stockbot.agent.cycle import AppContext
from stockbot.broker.sim import buy_price, floor3
from stockbot.clock import et_date, in_session
from stockbot.config import Settings
from stockbot.models import BENCH_PREFIX, BENCHMARK, BENCHMARK_SPY
from stockbot.monitor import MINUTE


def accounts(settings: Settings) -> dict[str, str]:
    """account -> symbol, QQQ first."""
    out = {BENCHMARK: settings.benchmark_symbol}
    if "SPY" in settings.universe:  # monitor only streams universe bars: no SPY there, no snapshots
        out[BENCHMARK_SPY] = "SPY"
    return out


def label(account: str) -> str:
    return f"{account.removeprefix(BENCH_PREFIX)} buy & hold"  # says what it is; the id says nothing to a newcomer


def bought_key(account: str) -> str:
    return "benchmark_bought" if account == BENCHMARK else f"benchmark_bought:{account}"  # QQQ key predates SPY


def _qty(ctx: AppContext, account: str, price: float) -> float:
    cash = ctx.db.load_account(account).cash
    return floor3(cash / buy_price(price, 2 * ctx.cfg.settings.slippage_bps))  # 2x: cash cushion vs open gap


async def _price(ctx: AppContext, symbol: str) -> float | None:
    return (await ctx.data.latest_prices([symbol])).get(symbol) or ctx.broker.last_close(symbol)


async def buy(ctx: AppContext, account: str, symbol: str, now: datetime) -> None:
    """Market buy with all cash; the broker fills it on the next bar."""
    price = await _price(ctx, symbol)
    if not price:
        return
    ctx.broker.submit_market(account, symbol, "buy", _qty(ctx, account, price), None, "entry", now)
    ctx.db.kv_set(bought_key(account), now.isoformat())


async def backfill(ctx: AppContext, account: str, symbol: str, start: datetime, end: datetime) -> None:
    """Buy as if ordered at start, then replay symbol's 1-min bars [start, end) for this account alone: fill and
    minute snapshots. Not broker.on_bar: it would fill other arms' orders, run their stops, rewind last_close.
    Fetches first, writes in one transaction: a feed error leaves nothing. No bars: order waits for the live bar."""
    bars: list = []
    if end > start:
        sessions = await ctx.data.calendar(et_date(start), et_date(end))
        bars = [b for b in await ctx.data.bars(symbol, "1Min", start, end)
                if b.ts > start and any(in_session(b.ts, s) for s in sessions)]
    price = bars[0].open if bars else await _price(ctx, symbol)
    if not price:
        return
    db = ctx.db
    with db.transaction():
        oid = ctx.broker.submit_market(account, symbol, "buy", _qty(ctx, account, price), None, "entry", start)
        if bars:
            [order] = [o for o in db.pending_orders(symbol) if o["id"] == oid]
            ctx.broker.fill_order(order, bars[0], replayed=True)
            for b in bars:  # price passed in: last_close:SPY is the live monitor's, never ours
                db.snapshot_equity(account, b.ts + MINUTE, ctx.broker.nav(account, {symbol: b.close}))
        db.kv_set(bought_key(account), start.isoformat())
