from datetime import UTC, date, datetime, timedelta

import pytest

from stockbot.agent.cycle import AppContext
from stockbot.benchmark import accounts, backfill, bought_key
from stockbot.broker.sim import SimBroker, buy_price
from stockbot.data.base import DataError
from stockbot.db import DB
from stockbot.models import BENCHMARK, BENCHMARK_SPY, Bar, ExitPlan, Session
from tests.snapshot import CFG, SPY_CFG

DAY = date(2026, 10, 23)
OPEN = datetime(2026, 10, 23, 13, 30, tzinfo=UTC)
SESSION = Session(DAY, OPEN, OPEN + timedelta(hours=6, minutes=30))
START = datetime(2026, 10, 23, 14, 47, 58, tzinfo=UTC)
MIN = timedelta(minutes=1)


def spy_bar(ts, o, c=None):
    c = o if c is None else c
    return Bar("SPY", ts, o, max(o, c), min(o, c), c, 1000)


class Feed:
    def __init__(self, bars, fail=False):
        self._bars, self.fail = bars, fail

    async def bars(self, symbol, timeframe, start, end):
        if self.fail:
            raise DataError("feed down")
        return [b for b in self._bars if b.symbol == symbol and start <= b.ts < end]

    async def calendar(self, start, end):
        return [SESSION]

    async def latest_prices(self, symbols):
        return {}


def ctx_for(tmp_path, bars, fail=False):
    db = DB.open(tmp_path / "t.db")
    db.ensure_account(BENCHMARK_SPY, 10000)
    return AppContext(SPY_CFG, db, Feed(bars, fail), SimBroker(db, 5, 0), None, {}, None)


BARS = [spy_bar(datetime(2026, 10, 23, 14, 47, tzinfo=UTC) + MIN * i, 680 + i, 680.5 + i) for i in range(6)]


def test_accounts_needs_spy_in_universe():
    assert accounts(CFG.settings) == {BENCHMARK: "QQQ"}
    assert list(accounts(SPY_CFG.settings).items()) == [(BENCHMARK, "QQQ"), (BENCHMARK_SPY, "SPY")]


async def test_backfill_fills_first_bar_after_start(tmp_path):
    ctx = ctx_for(tmp_path, BARS)
    await backfill(ctx, BENCHMARK_SPY, "SPY", START, BARS[-1].ts + MIN)
    db = ctx.db
    [f] = db._q("SELECT * FROM fills WHERE account=?", BENCHMARK_SPY)
    assert f["ts"] == "2026-10-23T14:48:00+00:00" and f["replayed"] == 1
    assert f["price"] == pytest.approx(buy_price(681, 5))
    st = db.load_account(BENCHMARK_SPY)
    assert 0 <= st.cash < 10  # 2x slippage cushion leaves ~5bps of cash, as benchmark-QQQ
    qty = st.positions["SPY"].qty
    snaps = dict(db.equity_series(BENCHMARK_SPY))
    assert min(snaps) == datetime(2026, 10, 23, 14, 49, tzinfo=UTC)  # first bar after the order: no snapshot of 14:47
    for b in BARS[1:]:
        assert snaps[b.ts + MIN] == pytest.approx(st.cash + qty * b.close)
    assert db.kv_get(bought_key(BENCHMARK_SPY)) == START.isoformat()


async def test_backfill_skips_out_of_session(tmp_path):
    late = spy_bar(SESSION.close_utc + timedelta(minutes=5), 700)
    ctx = ctx_for(tmp_path, [*BARS, late])
    await backfill(ctx, BENCHMARK_SPY, "SPY", START, late.ts + MIN)
    assert late.ts + MIN not in dict(ctx.db.equity_series(BENCHMARK_SPY))


async def test_backfill_leaves_other_accounts(tmp_path):
    ctx = ctx_for(tmp_path, BARS)
    db = ctx.db
    db.ensure_account("kimi-improved", 10000)
    ctx.broker.submit_market("kimi-improved", "SPY", "buy", 2, ExitPlan(600, None, "x"), "entry", START - MIN * 30)
    ctx.broker.on_bar(spy_bar(START - MIN * 20, 670), lambda a: True)  # fills, sets last_close:SPY 670
    pending = ctx.broker.submit_market("kimi-improved", "SPY", "buy", 1, None, "add", START)
    before = db.load_account("kimi-improved")
    await backfill(ctx, BENCHMARK_SPY, "SPY", START, BARS[-1].ts + MIN)
    assert db.load_account("kimi-improved") == before
    assert db._q("SELECT status FROM orders WHERE id=?", pending)[0]["status"] == "pending"
    assert db.kv_get("last_close:SPY") == repr(670)


async def test_backfill_data_error_writes_nothing(tmp_path):
    ctx = ctx_for(tmp_path, BARS, fail=True)
    with pytest.raises(DataError):
        await backfill(ctx, BENCHMARK_SPY, "SPY", START, BARS[-1].ts + MIN)
    db = ctx.db
    assert db.load_account(BENCHMARK_SPY).cash == 10000
    assert not db._q("SELECT id FROM orders") and db.kv_get(bought_key(BENCHMARK_SPY)) is None


async def test_backfill_without_bars_leaves_order_for_live_fill(tmp_path):
    ctx = ctx_for(tmp_path, [])
    ctx.broker._last["SPY"] = 680.0
    await backfill(ctx, BENCHMARK_SPY, "SPY", START, START)
    [o] = ctx.db.pending_orders("SPY")
    assert o["account"] == BENCHMARK_SPY and o["qty"] > 0
    [f] = ctx.broker.on_bar(spy_bar(START + MIN * 2, 680), lambda a: True)
    assert f.account == BENCHMARK_SPY
