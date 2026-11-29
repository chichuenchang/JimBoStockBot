import json
import os
import random
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from stockbot import interval
from stockbot.clock import ReplayClock, et_date
from stockbot.dashboard.app import HERE, SCRIPTS, create_app
from stockbot.dashboard.glossary import BOARDS, COLUMN_GROUPS, RULES, TIPS
from stockbot.dashboard.queries import LEADERBOARD_KEYS, boards, daily_pnl, drawdown, leaderboard, market
from stockbot.db import DB
from stockbot.llm.budget import Budget
from stockbot.llm.quota import Window
from stockbot.metrics import sharpe
from stockbot.models import BENCHMARK, BENCHMARK_SPY, Fill
from stockbot.pause import is_paused
from tests.snapshot import CFG, SPY_CFG

T0 = datetime(2026, 10, 20, 14, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    db = DB.open(tmp_path / "t.db")
    for a in ("kimi-improved", "deepseek-baseline", BENCHMARK):
        db.ensure_account(a, 10000)
    # kimi-improved: +5% ; benchmark +2%
    db.snapshot_equity("kimi-improved", T0, 10000)
    db.snapshot_equity("kimi-improved", T0 + timedelta(days=1), 10500)
    db.snapshot_equity(BENCHMARK, T0, 10000)
    db.snapshot_equity(BENCHMARK, T0 + timedelta(days=1), 10200)
    acct = db.load_account("kimi-improved")
    acct.cash = 10500
    db.save_account(acct)
    acct = db.load_account(BENCHMARK)
    acct.cash = 10200
    db.save_account(acct)
    db.insert_fill(Fill("kimi-improved", "MSFT", "buy", 10, 100.05, T0, "entry", False), "why", 2.0)
    db.insert_fill(Fill("kimi-improved", "MSFT", "sell", 10, 105.0, T0 + timedelta(hours=2), "target", False))
    db.insert_usage("kimi-k3", "kimi-improved", "decision", T0, 1, 0, 1, 20.0)
    db.insert_decision("kimi-improved", T0, "scheduled", None, "FULL PROMPT", "RAW REPLY",
                       '{"per_symbol": {"MSFT": {"signal": "hold", "justification": "wait"}}}', "ok", 1, 0, 1, 20.0)
    return db


def client(db):
    clock = ReplayClock(T0 + timedelta(days=1))
    return TestClient(create_app(db, CFG, Budget(db, CFG, clock)))


def row(rows, arm):
    return next(r for r in rows if r["arm"] == arm)


def test_every_script_loaded(db):
    """A static/*.js left out of SCRIPTS is never loaded; one listed but missing 404s."""
    assert sorted(SCRIPTS) == sorted(p.stem for p in (HERE / "static").glob("*.js"))
    html = client(db).get("/").text
    assert re.findall(r'src="/static/(\w+)\.js\?v=\d+"', html) == list(SCRIPTS)


def test_js_edit_busts_cache_without_restart(db):
    """JS is edited on a running daemon; the mirror's one app lives as long: an old ?v= keeps phones on cached code."""
    c, core = client(db), HERE / "static" / "core.js"

    def version():
        return re.search(r'core\.js\?v=(\d+)', c.get("/").text)[1]
    before, st = version(), core.stat()
    newest = max((HERE / "static" / f"{s}.js").stat().st_mtime_ns for s in SCRIPTS)  # version = newest file
    try:
        os.utime(core, ns=(st.st_atime_ns, newest + 10**10))
        assert version() != before
    finally:
        os.utime(core, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_leaderboard_rows(db):
    rows = leaderboard(db, CFG)
    assert {r["arm"] for r in rows} == {"kimi-improved", "deepseek-baseline", BENCHMARK}
    for r in rows:
        assert list(r) == LEADERBOARD_KEYS
    assert row(rows, BENCHMARK)["variant"] == "benchmark"


def test_vs_benchmark(db):
    r = row(leaderboard(db, CFG), "kimi-improved")
    assert r["return_pct"] == pytest.approx(5.0)
    assert r["vs_benchmark_pct"] == pytest.approx(3.0)


def test_net_after_llm(db):
    r = row(leaderboard(db, CFG), "kimi-improved")
    assert r["pnl"] == pytest.approx(500)
    assert r["llm_spend"] == pytest.approx(20)
    assert r["net_after_llm"] == pytest.approx(480)
    assert r["trades"] == 1 and r["win_rate"] == pytest.approx(100.0)
    assert r["costs"] > 0  # slippage estimate on both fills


def test_alpha_beta_and_sharpe_ci_vs_benchmark(tmp_path):
    db = DB.open(tmp_path / "ab.db")
    rng = random.Random(3)
    arm, bench = 10000.0, 10000.0
    for a in ("kimi-improved", BENCHMARK):
        db.ensure_account(a, 10000)
    for i in range(30):
        r = rng.gauss(0, 0.01)
        bench *= 1 + r
        arm *= 1 + 0.5 * r
        db.snapshot_equity("kimi-improved", T0 + timedelta(days=i), arm)
        db.snapshot_equity(BENCHMARK, T0 + timedelta(days=i), bench)
    r = row(leaderboard(db, CFG), "kimi-improved")
    assert r["beta"] == pytest.approx(0.5)
    assert r["alpha_pct"] == pytest.approx(0.0, abs=1e-9)
    lo, hi = r["sharpe_ci"]
    assert lo < hi
    assert row(leaderboard(db, CFG), BENCHMARK)["beta"] is None
    html = client(db).get("/").text
    assert f"{lo:.2f} to {hi:.2f}" in html


def test_sharpe_alpha_beta_hidden_until_enough_days(tmp_path):
    db = DB.open(tmp_path / "few.db")
    for a in ("kimi-improved", BENCHMARK):
        db.ensure_account(a, 10000)
    for i, (arm, bench) in enumerate([(10000, 10000), (10100, 10050), (10050, 10120), (10200, 10180)]):
        db.snapshot_equity("kimi-improved", T0 + timedelta(days=i), arm)
        db.snapshot_equity(BENCHMARK, T0 + timedelta(days=i), bench)
    for arm in ("kimi-improved", BENCHMARK):
        r = row(leaderboard(db, CFG), arm)
        assert r["sharpe"] is None and r["alpha_pct"] is None and r["beta"] is None


def test_sharpe_counts_first_day_vs_start_cash(tmp_path):
    db = DB.open(tmp_path / "first.db")
    db.ensure_account("kimi-improved", 10000)
    rng = random.Random(5)
    navs = [9500.0]  # day one: -5% from start cash
    for _ in range(24):
        navs.append(navs[-1] * (1 + rng.gauss(0.002, 0.01)))
    for i, nav in enumerate(navs):
        db.snapshot_equity("kimi-improved", T0 + timedelta(days=i), nav)
    rets = [-0.05] + [b / a - 1 for a, b in zip(navs, navs[1:])]
    assert row(leaderboard(db, CFG), "kimi-improved")["sharpe"] == pytest.approx(sharpe(rets))


def test_drawdown_chart_counts_from_start_cash(tmp_path):
    db = DB.open(tmp_path / "dd.db")
    db.ensure_account("kimi-improved", 10000)
    for i, nav in enumerate([9500, 9800]):
        db.snapshot_equity("kimi-improved", T0 + timedelta(days=i), nav)
    assert [p[1] for p in drawdown(db)["kimi-improved"]] == pytest.approx([-5.0, -2.0])
    assert row(leaderboard(db, CFG), "kimi-improved")["max_drawdown"] == pytest.approx(5.0)


def test_daily_pnl_day_one_vs_start_cash(tmp_path):
    db = DB.open(tmp_path / "pnl.db")
    db.ensure_account("kimi-improved", 10000)
    for i, nav in enumerate([9500, 9600, 9800]):
        db.snapshot_equity("kimi-improved", T0 + timedelta(hours=i), nav)  # last snapshot of a day wins
    db.snapshot_equity("kimi-improved", T0 + timedelta(days=1), 9700)
    assert [p[1] for p in daily_pnl(db)["kimi-improved"]] == pytest.approx([-200, -100])


def test_alpha_none_with_one_day(db):
    r = row(leaderboard(db, CFG), "kimi-improved")
    assert r["alpha_pct"] is None and r["beta"] is None and r["sharpe_ci"] is None


def test_pause_endpoint_sets_kv(db):
    c = client(db)
    assert c.post("/api/pause/kimi-improved").status_code == 200
    assert is_paused(db, "kimi-improved")
    c.post("/api/resume/kimi-improved")
    assert not is_paused(db, "kimi-improved")
    assert c.post("/api/pause/nope").status_code == 404


def test_interval_endpoint(db):
    c = client(db)
    assert c.post("/api/interval", json={"minutes": 5}).status_code == 200
    assert interval.get(db, CFG.settings) == 5
    assert c.get("/api/status").json()["interval"] == {"minutes": 5, "source": "override"}
    for bad in (0, 61, "abc", 2.5):
        assert c.post("/api/interval", json={"minutes": bad}).status_code == 400
    assert c.post("/api/interval", json={"minutes": 7},
                  headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/interval", json={"minutes": None}).status_code == 200
    assert c.get("/api/status").json()["interval"] == {"minutes": CFG.settings.cycle_every_min,
                                                        "source": "default"}


def tab_arms(html):
    nav = html.split('<nav class="tabs">')[1].split("</nav>")[0]
    return re.findall(r'data-arm="([^"]+)"', nav)


def test_tab_order_endpoint(db):
    c = client(db)
    arms = tab_arms(c.get("/").text)
    assert arms == [a.name for a in CFG.arms if a.enabled]
    moved = arms[2:] + arms[:2]
    assert c.post("/api/tab_order", json={"arms": moved}).status_code == 200
    assert tab_arms(client(db).get("/").text) == moved  # fresh app = daemon restart; order kept
    for bad in (arms[1:], arms + [arms[0]], arms[1:] + ["nope"], "abc"):
        assert c.post("/api/tab_order", json={"arms": bad}).status_code == 400
    # SERIES (colors) stays in config order
    assert f"window.SERIES = {json.dumps(arms + [BENCHMARK])}" in c.get("/").text


def test_tab_order_survives_config_change(db):
    db.kv_set("tab_order", '["rules-momentum", "gone-arm", "kimi-improved"]')
    arms = tab_arms(client(db).get("/").text)
    assert arms[:2] == ["rules-momentum", "kimi-improved"]
    assert sorted(arms) == sorted(a.name for a in CFG.arms if a.enabled)


@pytest.mark.parametrize("raw", ["not json", "42", '{"a": 1}'])
def test_tab_order_bad_value_falls_back(db, raw):
    db.kv_set("tab_order", raw)
    assert tab_arms(client(db).get("/").text) == [a.name for a in CFG.arms if a.enabled]


@pytest.mark.parametrize("used,state", [(0.2, "ok"), (0.9, "warn"), (1.0, "exhausted")])
def test_status_quota(db, used, state):
    db.insert_quota("kimi-k3", T0, [Window("5h", used, T0), Window("7d", 0.1, None)])
    q = client(db).get("/api/status").json()["quota"]
    assert list(q) == ["kimi-k3"] and q["kimi-k3"]["state"] == state
    assert [w["window"] for w in q["kimi-k3"]["windows"]] == ["5h", "7d"]


def test_cross_site_post_refused(db):
    """Any web page the user visits could POST to 127.0.0.1; the browser labels it."""
    c = client(db)
    for site in ("cross-site", "same-site"):
        assert c.post("/api/pause_all", headers={"Sec-Fetch-Site": site}).status_code == 403
    assert not is_paused(db, "kimi-improved")
    assert c.post("/api/pause_all", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_glossary_covers_all_columns():
    assert set(LEADERBOARD_KEYS) - {"arm", "model", "variant"} <= set(TIPS)
    assert all(len(v.split()) <= 25 for v in TIPS.values())
    assert sorted(k for _, keys in COLUMN_GROUPS for k in keys) == sorted(set(LEADERBOARD_KEYS) - {"model", "variant"})


def test_api_shapes(db):
    c = client(db)
    eq = c.get("/api/equity?mode=pct").json()
    assert eq["kimi-improved"][-1][1] == pytest.approx(5.0)
    assert c.get("/api/drawdown").status_code == 200
    assert c.get("/api/daily_pnl").json()["kimi-improved"]
    assert c.get("/api/heatmap").json()["kimi-improved"]["MSFT"] == pytest.approx(49.5)
    st = c.get("/api/status").json()
    assert "budget" in st and "arms" in st and st["quota"] == {}
    trades = c.get("/api/arm/kimi-improved/trades").json()
    assert trades[0]["symbol"] == "MSFT"
    [d] = c.get("/api/arm/kimi-improved/decisions").json()
    full = c.get(f"/api/decision/{d['id']}").json()
    assert full["prompt"] == "FULL PROMPT" and full["raw"] == "RAW REPLY" and full["charts"] == []
    assert full["replies"] == ["RAW REPLY"]
    assert c.get("/api/candles?symbol=MSFT").json() == {"bars": [], "error": None}
    assert len(c.get("/api/arm/kimi-improved/fills?symbol=MSFT").json()) == 2  # bot page: overview's bars + these
    assert c.get("/api/arm/nobody/fills?symbol=MSFT").status_code == 404


def test_intraday_candles_regular_session_only(db):
    from stockbot.clock import et_at
    from stockbot.models import Bar, Session
    day, half = et_date(T0), et_date(T0) + timedelta(days=1)  # half: early 13:00 close
    times = [(day, hm) for hm in ("08:00", "09:29", "09:30", "15:59", "16:00", "17:00")] + [(half, "12:59"), (half, "13:00")]

    class Live:
        async def bars(self, symbol, tf, start, end):
            return [Bar(symbol, et_at(d, hm), 1, 1, 1, 1, 1) for d, hm in times]

        async def calendar(self, start, end):
            return [Session(day, et_at(day, "09:30"), et_at(day, "16:00")),
                    Session(half, et_at(half, "09:30"), et_at(half, "13:00"))]

    def ts(d, hm):
        return int(et_at(d, hm).timestamp())

    c = TestClient(create_app(db, CFG, Budget(db, CFG, ReplayClock(T0)), Live()))
    kept = [b["time"] for b in c.get("/api/candles?symbol=MSFT&tf=1Min").json()["bars"]]
    assert kept == [ts(day, "09:30"), ts(day, "15:59"), ts(half, "12:59")]


def test_hour_candles_count_from_the_open_without_pre_market(db):
    from stockbot.clock import et_at
    from stockbot.models import Bar, Session
    day, half = et_date(T0), et_date(T0) + timedelta(days=1)  # half: early 13:00 close
    minutes = [(day, "09:29", 500, 500, 500, 500), (day, "09:31", 10, 11, 9, 10), (day, "10:29", 10, 12, 10, 11),
               (day, "10:31", 11, 13, 11, 12), (day, "15:59", 12, 12, 12, 12), (day, "16:00", 600, 600, 600, 600),
               (half, "12:59", 20, 20, 20, 20), (half, "13:00", 700, 700, 700, 700)]

    class Live:
        async def bars(self, symbol, tf, start, end):
            if tf == "1Hour":  # Alpaca's: on the clock, 09:00 holding pre-market
                return [Bar(symbol, et_at(day, "09:00"), 500, 500, 9, 10, 1)]
            return [Bar(symbol, et_at(d, hm), o, h, l, c, 1) for d, hm, o, h, l, c in minutes]

        async def calendar(self, start, end):
            return [Session(day, et_at(day, "09:30"), et_at(day, "16:00")),
                    Session(half, et_at(half, "09:30"), et_at(half, "13:00"))]

    bars = TestClient(create_app(db, CFG, Budget(db, CFG, ReplayClock(T0)), Live())).get(
        "/api/candles?symbol=MSFT&tf=1Hour").json()["bars"]
    assert [(b["time"], b["open"], b["high"], b["low"], b["close"]) for b in bars] == [
        (int(et_at(day, "09:30").timestamp()), 10, 12, 9, 11),
        (int(et_at(day, "10:30").timestamp()), 11, 13, 11, 12),
        (int(et_at(day, "15:30").timestamp()), 12, 12, 12, 12),
        (int(et_at(half, "12:30").timestamp()), 20, 20, 20, 20)]


def test_minute_candles_reach_back_two_sessions_across_a_closure(db):
    from stockbot.clock import et_at
    from stockbot.models import Bar, Session
    now = datetime.now(UTC)
    today = et_date(now)
    past = [today - timedelta(days=d) for d in (6, 5, 4)]  # none since: flat now-2d would find nothing
    sessions = [Session(d, et_at(d, "09:30"), et_at(d, "16:00")) for d in past]
    not_open_yet = Session(today, now + timedelta(hours=1), now + timedelta(hours=2))

    class Live:
        async def bars(self, symbol, tf, start, end):
            return [Bar(symbol, et_at(d, "10:00"), 1, 1, 1, 1, 1) for d in past if start <= et_at(d, "10:00") < end]

        async def calendar(self, start, end):
            return [s for s in sessions + [not_open_yet] if start <= s.day <= end]

    bars = TestClient(create_app(db, CFG, Budget(db, CFG, ReplayClock(T0)), Live())).get(
        "/api/candles?symbol=MSFT&tf=1Min").json()["bars"]
    assert [b["time"] for b in bars] == [int(et_at(d, "10:00").timestamp()) for d in past[1:]]


def test_no_secrets_in_responses(db, monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-secret-value")
    c = client(db)
    for path in ["/", "/arm/kimi-improved", "/api/leaderboard", "/api/status", "/api/equity",
                 "/api/arm/kimi-improved/decisions", "/api/arm/kimi-improved/positions"]:
        assert "sk-secret-value" not in c.get(path).text, path


def test_index_renders(db):
    r = client(db).get("/")
    assert r.status_code == 200 and "Leaderboard" in r.text
    assert '<span class="rank">#1</span>' in r.text
    assert client(db).get("/arm/kimi-improved").status_code == 200
    assert client(db).get("/arm/nope").status_code == 404


def test_boards_rank_bots_only_nulls_last(db):
    rows = leaderboard(db, CFG)
    bs = boards(rows, BOARDS)
    assert [b["key"] for b in bs] == [k for _, k, _ in BOARDS]
    for b in bs:
        assert BENCHMARK not in [r["arm"] for r in b["rows"]]
        vals = [r[b["key"]] for r in b["rows"]]
        known = [v for v in vals if v is not None]
        assert vals[:len(known)] == sorted(known, reverse=True)  # None (too few days) sinks


def test_index_layout(db):
    html = client(db).get("/").text
    assert '<aside class="side">' in html and 'id="treemap"' in html and 'id="gainers"' in html
    assert "Full leaderboard" in html and html.count('class="board"') == len(BOARDS)


def test_arm_label_shown_id_kept(db):
    r = client(db).get("/")
    assert '<a href="/arm/deepseek-improved"' in r.text and "Jimbo StockBot</a>" in r.text
    assert "deepseek-improved</a>" not in r.text
    db.ensure_account("deepseek-improved", 10000)
    r = client(db).get("/arm/deepseek-improved")
    assert "<title>Jimbo StockBot · JBSB</title>" in r.text and "Jimbo StockBot</h1>" in r.text
    assert 'window.ARM = "deepseek-improved"' in r.text


def test_replayed_fills_marked(tmp_path):
    db = DB.open(tmp_path / "r.db")
    db.ensure_account("kimi-improved", 10000)
    db.insert_fill(Fill("kimi-improved", "MSFT", "buy", 1, 100, T0, "entry", False))
    db.insert_fill(Fill("kimi-improved", "MSFT", "sell", 1, 97, T0 + timedelta(hours=1), "stop", True))
    c = client(db)
    [t] = c.get("/api/arm/kimi-improved/trades").json()
    assert t["replayed"] is True
    fills = c.get("/api/arm/kimi-improved/fills?symbol=MSFT").json()
    assert [f["replayed"] for f in fills] == [False, True]


def test_conviction_api(tmp_path):
    db = DB.open(tmp_path / "c.db")
    db.ensure_account("kimi-improved", 10000)
    db.insert_fill(Fill("kimi-improved", "MSFT", "buy", 1, 100, T0, "entry", False), risk_per_share=2.0,
                   conviction=0.9)
    db.insert_fill(Fill("kimi-improved", "MSFT", "sell", 1, 104, T0 + timedelta(hours=1), "target", False))
    c = client(db)
    [t] = c.get("/api/arm/kimi-improved/trades").json()
    assert t["conviction"] == 0.9
    [row] = c.get("/api/arm/kimi-improved/conviction").json()
    assert row == {"conviction": "high >=0.67", "trades": 1, "win_rate": 100.0, "avg_r": 2.0}


def seed_daily(db):
    from datetime import date

    from tests.test_history import days
    db.upsert_daily(days("MSFT", date(2026, 1, 26), [10, 12, 9, 11, 13, 20]))  # Mon..Fri + next Mon


def test_market_closed_uses_last_session(db):
    from datetime import date
    seed_daily(db)  # MSFT closes 10,12,9,11,13 (Mon-Fri 01-26..30), 20 (Mon 02-02); volume 100 each
    [m] = market(db, ["MSFT", "NOPE"], date(2026, 2, 3), {}, 1, is_open=False)
    assert m["symbol"] == "MSFT" and m["price"] == 20
    assert m["change_pct"] == pytest.approx((20 / 13 - 1) * 100)
    assert m["dollar_volume"] == 2000 and m["share_pct"] == 100
    assert m["spark"] == [10, 12, 9, 11, 13, 20]
    [w] = market(db, ["MSFT"], date(2026, 2, 3), {}, 5, is_open=False)
    assert w["change_pct"] == pytest.approx((20 / 10 - 1) * 100) and w["dollar_volume"] == 100 * (12 + 9 + 11 + 13 + 20)


def test_market_open_uses_live_price(db):
    from datetime import date
    seed_daily(db)
    [m] = market(db, ["MSFT"], date(2026, 2, 2), {"MSFT": 26.0}, 1, is_open=True)  # 02-02 bar not final yet
    assert m["price"] == 26 and m["change_pct"] == pytest.approx(100.0)  # vs Fri close 13
    assert m["spark"] == [10, 12, 9, 11, 13, 26]


def test_api_market(db):
    seed_daily(db)
    r = client(db).get("/api/market?sessions=5").json()
    assert [m["symbol"] for m in r] == ["MSFT"]


def test_api_market_one_feed_call_for_concurrent_polls(db):
    import asyncio

    import httpx

    class Feed:
        calls = 0

        async def latest_prices(self, symbols):
            Feed.calls += 1
            await asyncio.sleep(0.01)  # still in flight when the other polls arrive
            return {"MSFT": 26.0}

    seed_daily(db)
    db.kv_set("market_open", "1")
    app = create_app(db, CFG, Budget(db, CFG, ReplayClock(T0)), Feed())

    async def poll_all():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await asyncio.gather(*(c.get("/api/market") for _ in range(3)))

    assert all(r.status_code == 200 for r in asyncio.run(poll_all()))
    assert Feed.calls == 1


def test_candles_week_from_history(db):
    seed_daily(db)
    bars = client(db).get("/api/candles?symbol=MSFT&tf=1Week").json()["bars"]
    assert [(b["open"], b["high"], b["low"], b["close"]) for b in bars] == [(10, 14, 8, 13), (20, 21, 19, 20)]
    month = client(db).get("/api/candles?symbol=MSFT&tf=1Month").json()["bars"]
    assert len(month) == 2
    day = client(db).get("/api/candles?symbol=MSFT&tf=1Day").json()["bars"]
    assert len(day) == 6


def test_candles_week_empty_history(db):
    r = client(db).get("/api/candles?symbol=MSFT&tf=1Week")
    assert r.status_code == 200 and r.json()["bars"] == []


def test_chart_png(db):
    seed_daily(db)
    r = client(db).get("/api/chart?symbol=MSFT&tf=1Day&start=2026-01-01&end=2026-03-01&log=true")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"


def test_decision_charts_redraw(db):
    seed_daily(db)
    prompt = "x\n# CHART image 1: MSFT 1Week 2026-01-01..2026-01-30 log\n# CHART 2 skipped: ZZZZ not in universe"
    i = db.insert_decision("kimi-improved", T0 + timedelta(days=1), "scheduled", None, prompt, "{}", "{}", "ok", 0, 0, 0, 0.0)
    c = client(db)
    [chart] = c.get(f"/api/decision/{i}").json()["charts"]
    assert chart == {"symbol": "MSFT", "tf": "1Week", "start": "2026-01-01", "end": "2026-01-30", "log": True}
    r = c.get("/api/chart", params=chart)  # arm.js passes the object as-is
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"


def test_chart_bad_symbol_or_empty_404(db):
    seed_daily(db)
    assert client(db).get("/api/chart?symbol=ZZZZ&tf=1Day&start=2026-01-01&end=2026-03-01").status_code == 404
    assert client(db).get("/api/chart?symbol=MSFT&tf=1Day&start=2020-01-01&end=2020-03-01").status_code == 404


async def test_candles_day_appends_live_after_history(db):
    from datetime import date

    from stockbot.data.base import DataError
    from tests.test_history import day_bar
    seed_daily(db)

    class Live:
        calls = []

        async def bars(self, symbol, tf, start, end):
            self.calls.append((tf, start))
            if symbol == "NVDA":
                raise DataError("HTTP 500")
            return [day_bar(symbol, date(2026, 2, 3), 21, 22, 20, 21.5)]

    clock = ReplayClock(T0)
    c = TestClient(create_app(db, CFG, Budget(db, CFG, clock), Live()))
    bars = c.get("/api/candles?symbol=MSFT&tf=1Day").json()["bars"]
    assert [b["close"] for b in bars][-2:] == [20, 21.5]
    assert Live.calls[0] == ("1Day", day_bar("X", date(2026, 2, 3), 0, 0, 0, 0).ts)  # day after last stored
    db.upsert_daily([day_bar("NVDA", date(2026, 1, 26), 1, 2, 0.5, 1.5)])
    r = c.get("/api/candles?symbol=NVDA&tf=1Week").json()
    assert [b["close"] for b in r["bars"]] == [1.5] and "HTTP 500" in r["error"]  # stored history survives feed error


def test_candles_history_through_today_skips_live(db):
    from tests.test_history import day_bar

    class Live:
        async def bars(self, symbol, tf, start, end):
            raise AssertionError("start after end: Alpaca answers HTTP 400")

    db.upsert_daily([day_bar("MSFT", et_date(datetime.now(UTC)), 1, 2, 0.5, 1.5)])  # evening: close synced
    r = TestClient(create_app(db, CFG, Budget(db, CFG, ReplayClock(T0)), Live())).get(
        "/api/candles?symbol=MSFT&tf=1Day").json()
    assert r["error"] is None and [b["close"] for b in r["bars"]] == [1.5]


NOW = T0 + timedelta(days=1)  # client() clock: 10:00 ET


def test_usage_page_in_nav(db):
    c = client(db)
    assert '<a href="/usage" class="">Usage</a>' in c.get("/").text
    page = c.get("/usage").text
    assert '<a href="/usage" class="on">Usage</a>' in page and 'data-page="usage"' in page
    assert tab_arms(page) == [a.name for a in CFG.arms if a.enabled]  # Usage tab is not draggable


def test_usage_per_bot(db):
    db.insert_usage("kimi-k3", "kimi-improved", "decision", NOW - timedelta(hours=1), 100, 40, 10, 0.5)
    db.insert_usage("kimi-k3", "kimi-improved", "decision", NOW - timedelta(minutes=5), 200, 0, 20, 0.5)
    db.insert_usage("deepseek-v4.1-flash", None, "analyst", NOW - timedelta(hours=2), 50, 0, 5, 0.1)
    u = client(db).get("/api/usage").json()
    bots = {b["bot"]: b for b in u["bots"]}
    assert list(bots)[:4] == ["kimi-baseline", "kimi-improved", "deepseek-baseline", "deepseek-improved"]
    assert "rules-trend" not in bots  # no model, no tokens
    k = bots["kimi-improved"]
    assert k["today"] == {"calls": 2, "input": 300, "cached": 40, "output": 30, "cost": 1.0}
    assert k["month"]["calls"] == 3 and k["month"]["cost"] == pytest.approx(21.0)  # fixture call: yesterday
    assert bots["analyst"]["model"] == "deepseek-v4.1-flash" and bots["analyst"]["today"]["calls"] == 1
    assert bots["kimi-baseline"]["today"]["calls"] == 0
    assert [p[1] for p in u["series"]["kimi-improved"]] == [110, 330]  # running total, today only
    week = client(db).get("/api/usage?span=7d").json()
    assert week["start"] == datetime(2026, 10, 15, 4, tzinfo=UTC).isoformat()  # ET midnight 6 days back: 7 days
    assert week["series"] == u["series"]  # running total is today's whatever the span
    daily = week["daily"]  # every ET day of the span, empty ones too
    assert [d["day"] for d in daily] == [f"2026-10-{d}" for d in range(15, 22)]
    assert daily[0]["bots"] == {} and daily[-2]["bots"]["kimi-improved"]["calls"] == 1  # fixture call yesterday
    assert daily[-1]["bots"]["kimi-improved"] == k["today"] and daily[-1]["bots"]["analyst"]["calls"] == 1
    assert [d["day"] for d in u["daily"]] == ["2026-10-21"]


def test_usage_polled_model_is_flat(db):
    """A model with quota polls counts as a flat plan even without quota_url in config."""
    db.insert_quota("kimi-k3", NOW, [Window("5h", 0.2, None)])
    assert {b["bot"]: b["flat"] for b in client(db).get("/api/usage").json()["bots"]}["kimi-baseline"] is True


def test_usage_follows_config(db):
    """A bot added to arms.yaml (here on a flat plan not polled yet) or dropped from it needs no code change."""
    import dataclasses

    from stockbot.config import ArmCfg
    from stockbot.dashboard.queries import usage

    plan = dataclasses.replace(CFG.models["gpt"], enabled=True, quota_url="https://q")
    cfg = dataclasses.replace(CFG, models={**CFG.models, "gpt": plan},
                              arms=(*CFG.arms, ArmCfg("new-bot", "gpt", "baseline", True)))
    db.insert_usage("deepseek-v4.1-flash", "old-bot", "decision", NOW - timedelta(hours=1), 10, 0, 5, 0.2)
    u = usage(db, cfg, NOW)
    bots = {b["bot"]: b for b in u["bots"]}
    assert bots["new-bot"]["flat"] and bots["new-bot"]["today"]["calls"] == 0
    assert bots["old-bot"]["model"] == "deepseek-v4.1-flash" and bots["old-bot"]["today"]["cost"] == 0.2


def test_usage_removed_bot_latest_model(db):
    """Model of a bot gone from config = its latest row, not alphabetical max ("kimi-k3" > "deepseek...")."""
    db.insert_usage("kimi-k3", "old-bot", "decision", NOW - timedelta(days=15), 10, 0, 5, 0)
    db.insert_usage("deepseek-v4.1-flash", "old-bot", "decision", NOW - timedelta(days=10), 10, 0, 5, 0.2)
    old = {b["bot"]: b for b in client(db).get("/api/usage").json()["bots"]}["old-bot"]
    assert old["model"] == "deepseek-v4.1-flash" and not old["flat"]
    assert old["today"]["calls"] == 0 and old["month"]["calls"] == 2 and old["month"]["cost"] == 0.2


def test_equity_for_named_accounts_only(db):
    c = client(db)
    assert set(c.get(f"/api/equity?arms=kimi-improved,{BENCHMARK}").json()) == {"kimi-improved", BENCHMARK}
    assert len(c.get("/api/equity").json()) == 3


def decide(db, at, per_symbol):
    return db.insert_decision("kimi-improved", at, "scheduled", None, "P", "R",
                              json.dumps({"per_symbol": per_symbol}), "ok", 1, 0, 1, 0.0)


def test_decision_actions_trades_first(db):
    decide(db, T0 + timedelta(minutes=5), {"MSFT": {"signal": "hold", "justification": "wait"},
                                           "NVDA": {"signal": "hold"},
                                           "AMZN": {"signal": "buy_to_enter", "justification": "breakout"}})
    d = client(db).get("/api/arm/kimi-improved/decisions").json()[0]
    assert d["actions"] == [{"symbol": "AMZN", "signal": "buy_to_enter", "why": "breakout"},
                            {"symbol": "MSFT", "signal": "hold", "why": "wait"}]  # a hold with no comment: left out


def test_acted_decisions_are_the_ones_before_a_chosen_fill(db):
    """Fixture: MSFT bought at T0 on the T0 decision, sold at its target (the harness sells there, no decision)."""
    later = decide(db, T0 + timedelta(hours=3), {"MSFT": {"signal": "hold"}})
    buy = decide(db, T0 + timedelta(hours=4), {"NVDA": {"signal": "buy_to_enter"}})
    db.insert_fill(Fill("kimi-improved", "NVDA", "buy", 1, 10, T0 + timedelta(hours=4, minutes=1), "entry", False))
    c = client(db)
    assert [d["id"] for d in c.get("/api/arm/kimi-improved/decisions").json()][:2] == [buy, later]
    acted = c.get("/api/arm/kimi-improved/decisions?acted=1").json()
    assert [d["slot_ts"] for d in acted] == [(T0 + timedelta(hours=4)).isoformat(), T0.isoformat()]


def test_benchmark_named_for_what_it_is(db):
    html = client(db).get("/").text
    assert "QQQ buy &amp; hold" in html and f">{BENCHMARK}<" not in html


def test_headline_leader_and_bots_beating_benchmark(db):
    """Fixture: kimi-improved +5% (480 after AI cost), deepseek-baseline flat, QQQ +2%."""
    head = client(db).get("/").text.split('id="headline"')[1].split('id="sec-arena"')[0]
    assert 'href="/arm/kimi-improved"' in head and "Leading bot" in head
    assert "1 <small>of 2</small>" in head and "+$480" in head


def test_rejections_explain_their_rule(db):
    db.insert_rejection("kimi-improved", None, "MSFT", "cooldown", "entry 1 stop 0.9 target 1.2", T0)
    db.insert_rejection("kimi-improved", None, "MSFT", "rule_newer_than_the_glossary", "", T0)
    new, old = client(db).get("/api/arm/kimi-improved/rejections").json()
    assert old["meaning"] == RULES["cooldown"] and new["meaning"] == ""


def test_glossary_explains_every_rule_the_harness_can_break():
    import inspect

    from stockbot.agent import cycle, rules
    emitted = set(re.findall(r'return "(\w+)"', inspect.getsource(rules)))
    emitted |= set(re.findall(r'rejections\.append\(\([\w.]+, "(\w+)"', inspect.getsource(cycle)))
    assert len(emitted) > 10 and emitted <= set(RULES)
    assert all(len(v.split()) <= 25 for v in RULES.values())


# ---------- Miaoda mirror: root prefix + read-only flag (spec 2026-11-24-jbsb-miaoda-mirror-design.md) ----------
MIRROR_PAGES = ("/", "/usage", "/arm/kimi-improved")


def mirror_client(db, root="/app/x"):
    clock = ReplayClock(T0 + timedelta(days=1))
    return TestClient(create_app(db, CFG, Budget(db, CFG, clock), root=root, mirror_clock=lambda: T0))


def test_root_prefixes_every_link(db):
    c = mirror_client(db)
    for path in MIRROR_PAGES:
        html = c.get(path).text
        bare = [u for u in re.findall(r'(?:href|src)="(/[^"]*)"', html) if not u.startswith("/app/x/")]
        assert bare == [], (path, bare)
        assert 'data-root="/app/x"' in html


def test_localhost_links_unchanged(db):
    html = client(db).get("/").text
    assert 'href="/arm/kimi-improved"' in html and 'src="/static/core.js?v=' in html
    assert 'data-root=""' in html and "data-mirror" not in html and 'id="mirrorstamp"' not in html


def test_js_has_no_bare_paths():
    """Every dashboard path in JS goes through get() or url(), which prefix ROOT; a `...Path = () =>` helper feeds get()."""
    for p in (HERE / "static").glob("*.js"):
        src = p.read_text(encoding="utf-8")
        for m in re.finditer(r'["\'`]/(api|arm|static|usage)\b', src):
            before = src[max(0, m.start() - 20):m.start()]
            assert before.endswith(("get(", "url(")) or re.search(r"Path = \(\) => $", before), \
                f"{p.name}: {src[m.start():m.start() + 40]!r}"


def test_mirror_hides_controls(db):
    c = mirror_client(db)
    arm = c.get("/arm/kimi-improved").text
    assert 'id="pausebtn"' not in arm and 'draggable="true"' not in arm and "data-mirror" in arm
    assert re.search(r'id="mirrorstamp"[^>]*>[^<]*as of 10:00 ET', arm)  # T0 14:00 UTC = 10:00 EDT


# ---------- benchmark-SPY: second reference, QQQ stays the yardstick ----------
def spy_db(db, ret=0.05):
    db.ensure_account(BENCHMARK_SPY, 10000)
    db.snapshot_equity(BENCHMARK_SPY, T0, 10000)
    db.snapshot_equity(BENCHMARK_SPY, T0 + timedelta(days=1), 10000 * (1 + ret))
    acct = db.load_account(BENCHMARK_SPY)
    acct.cash = 10000 * (1 + ret)
    db.save_account(acct)
    return db


def test_spy_reference_row(db):
    rows = leaderboard(spy_db(db), SPY_CFG)
    spy = row(rows, BENCHMARK_SPY)
    assert spy["variant"] == "benchmark" and spy["return_pct"] == pytest.approx(5.0)
    assert spy["vs_benchmark_pct"] is None and spy["alpha_pct"] is None and spy["beta"] is None
    assert row(rows, "kimi-improved")["vs_benchmark_pct"] == pytest.approx(3.0)  # still vs QQQ


def test_spy_series_and_label(db):
    c = TestClient(create_app(spy_db(db), SPY_CFG, Budget(db, SPY_CFG, ReplayClock(T0 + timedelta(days=1)))))
    html = c.get("/").text
    assert json.dumps([BENCHMARK, BENCHMARK_SPY]).strip("[]") in html.split("window.SERIES = ")[1].split(";")[0]
    assert "SPY buy &amp; hold" in html
    head = html.split('id="headline"')[1].split('id="sec-arena"')[0]
    qqq = head.split("Just holding QQQ")[1].split("Bots beating")[0]
    assert "+2.00%" in qqq and "+5.00%" not in qqq  # yardstick is QQQ's row, not the first benchmark row
    note = html.split('id="benchnote"')[1].split("</div>")[0]
    assert "QQQ buy &amp; hold" in note and "SPY buy &amp; hold" in note
    arm_series = c.get("/arm/kimi-improved").text.split("window.SERIES = ")[1].split(";")[0]
    assert json.loads(arm_series)[-2:] == [BENCHMARK, BENCHMARK_SPY]  # arm.js draws every benchmark


def test_spy_label_after_leaving_universe(db):
    html = client(spy_db(db)).get("/").text  # CFG: no SPY in universe, account still in the DB
    assert "SPY buy &amp; hold" in html.split('id="benchnote"')[1].split("</div>")[0]
