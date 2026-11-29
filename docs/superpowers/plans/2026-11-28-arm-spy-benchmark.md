# SPY Benchmark Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `benchmark-SPY` buy-and-hold account, backfilled from QQQ buy, drawn on bot page + main page.

**Architecture:** New `src/stockbot/benchmark.py` owns benchmark list, buy, backfill. Daemon `_benchmark` delegates to it. Dashboard treats every `benchmark-*` account as reference; QQQ stays the yardstick.

**Tech Stack:** Python 3.12, FastAPI/Jinja, Chart.js, pytest (+ playwright browser tests).

**Spec:** `docs/superpowers/specs/2026-11-28-arm-spy-benchmark-design.md`

## Global Constraints

- Account id `benchmark-SPY`, label `SPY buy & hold`. Exists only while `SPY` in `settings.universe`.
- QQQ kv key stays `benchmark_bought`; SPY key `benchmark_bought:benchmark-SPY`.
- Backfill never calls `broker.on_bar`; never writes `last_close:SPY`.
- `vs_benchmark_pct`, alpha, beta, regime gate, "Bots beating QQQ": QQQ only. Benchmark rows get `None` for vs/alpha/beta.
- No commits (user rule). Leave uncommitted.

## Review Focus

- Fresh DB, SPY in universe: QQQ + SPY buy same minute, SPY fills live on next bar (Task 2 test `test_both_benchmarks_buy_at_open`).
- Backfill feed error: nothing written, retried next step (Task 1 test `test_backfill_data_error_writes_nothing`).
- Extended-hours bars from Alpaca: dropped, like `monitor.py` `in_session` (Task 1 test `test_backfill_skips_out_of_session`).
- Other arm holds SPY with stop / pending SPY order during backfill: untouched (Task 1 test `test_backfill_leaves_other_accounts`).
- Restart after backfill: no second order/fill (Task 2 test `test_spy_backfill_once`).

---

### Task 1: `benchmark.py` module

**Files:**
- Create: `src/stockbot/benchmark.py`
- Modify: `src/stockbot/models.py` (constant), `src/stockbot/broker/sim.py` (`_fill_order` to public `fill_order`, callers updated)
- Test: `tests/test_benchmark.py`; `tests/synth.py` BASE gets `"SPY": 680`

**Interfaces:**
- Produces:
  - `models.BENCHMARK_SPY = "benchmark-SPY"`; `models.is_benchmark(account: str) -> bool` (`startswith("benchmark-")`)
  - `benchmark.accounts(settings) -> dict[str, str]`: `{BENCHMARK: settings.benchmark_symbol}` plus `{BENCHMARK_SPY: "SPY"}` when SPY in universe. Insertion order QQQ first.
  - `benchmark.bought_key(account) -> str`
  - `async benchmark.buy(ctx, account, symbol, now) -> None`: existing `Daemon._benchmark` body (2x slippage sizing), sets `bought_key`.
  - `async benchmark.backfill(ctx, account, symbol, start: datetime, end: datetime) -> None`: fetch calendar `start.date()..end.date()` and 1Min bars `[start, end)` first (DataError propagates, nothing written). Keep in-session bars. Then in one `db.transaction()`: size qty from first bar open (none: `buy` sizing via latest price), `insert_order(created_ts=start)`, for each bar: `broker.fill_order(order, bar, replayed=True)` on first bar with `ts > start` (sim rule), `snapshot_equity(account, bar.ts + MINUTE, cash + qty * bar.close)`; set `bought_key`. No bars: order stays pending, live `on_bar` fills it.

- [ ] **Step 1: Write failing tests** in `tests/test_benchmark.py`, `DB.open(tmp_path)`, fake data object with `bars`/`calendar`:
  - `test_accounts_needs_spy_in_universe`: CFG.settings gives `{BENCHMARK: "QQQ"}`; `replace(universe=+SPY)` gives both, QQQ first.
  - `test_backfill_fills_first_bar_after_start`: start 14:47:58, bars 14:47..14:52 → one fill ts 14:48, price `buy_price(open_14:48, 5)`, `replayed == 1`, cash < 1, snapshots at 14:49..14:53 equal `cash + qty*close`; kv `benchmark_bought:benchmark-SPY` == start iso.
  - `test_backfill_skips_out_of_session`: bar 21:30 UTC (after close) gives no snapshot.
  - `test_backfill_leaves_other_accounts`: `kimi-improved` holds SPY stop above every bar low + pending SPY buy; after backfill position, stop, order status unchanged; `kv last_close:SPY` unchanged.
  - `test_backfill_data_error_writes_nothing`: `bars` raises `DataError` → raises, no account cash change, no orders, no kv.
- [ ] **Step 2:** `uv run pytest tests/test_benchmark.py -q` FAIL (`ModuleNotFoundError: stockbot.benchmark`).
- [ ] **Step 3:** Implement module, constants, `fill_order` rename.
- [ ] **Step 4:** `uv run pytest tests/test_benchmark.py tests/test_broker*.py -q` PASS.

### Task 2: Daemon wires both benchmarks

**Files:**
- Modify: `src/stockbot/daemon.py:48-52,97-107`
- Test: `tests/test_daemon.py`

**Interfaces:**
- Consumes: `benchmark.accounts/bought_key/buy/backfill`.
- `Daemon.__init__`: `ensure_account` for each `accounts(settings)`.
- `_benchmark(now, session)`: for each account not bought: non-QQQ with QQQ bought: `backfill(start=QQQ bought ts, end=kv last_bar_ts or now)`; else if `now >= session.open_utc`: `buy`.

- [ ] **Step 1: Failing tests** (`build` takes optional cfg; SPY cfg = `replace(CFG, settings=replace(..., universe=(*u, "SPY")))`):
  - `test_both_benchmarks_buy_at_open`: run to open+5 → both accounts hold their symbol, cash < 1.
  - `test_spy_backfill_from_qqq_buy`: run 60 min with CFG (no SPY), then new Daemon on SPY cfg, step on → SPY fill ts == first SPY bar after QQQ `benchmark_bought`, `replayed == 1`; SPY snapshots exist for minutes before restart.
  - `test_spy_backfill_once`: second Daemon on same DB → SPY orders count 1.
  - existing `test_benchmark_buys_at_open` still passes.
- [ ] **Step 2:** `uv run pytest tests/test_daemon.py -q` FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest tests/test_daemon.py -q` PASS.

### Task 3: Dashboard + mirror

**Files:**
- Modify: `src/stockbot/dashboard/app.py:71-73` (series + names for every `accounts(settings)` key, label `f"{symbol} buy & hold"`), `queries.py:64-71` (`is_benchmark` for vs/alpha/beta None), `templates/index.html:11,56` (`bench` = QQQ row by `arm == BENCHMARK`, passed as template var `bench_id`; benchnote one line per benchmark row: `buy {{ r.arm|arm_label }}`-style wording naming its symbol), `static/charts.js` `lineStyle` dash: QQQ `[6, 4]`, other benchmarks `[2, 3]`; legend `.key.dot` (dotted) for non-QQQ benchmarks in `legendItem`/`drawLegend` + CSS `base.html:232`; `static/arm.js:155` pair = `[...SERIES.filter(isBench), ARM]`; `mirror.py:145` arms query = `",".join([*accounts(cfg.settings), arm])`.
- Test: `tests/test_dashboard.py`, `tests/test_mirror.py`, `tests/test_dashboard_browser.py`

- [ ] **Step 1: Failing tests:**
  - `test_dashboard.py::test_spy_reference_row`: fixture + `benchmark-SPY` account +1%, SPY cfg → row variant `benchmark`, `vs_benchmark_pct`/`alpha_pct`/`beta` None; kimi `vs_benchmark_pct` still vs QQQ (3.0).
  - `test_dashboard.py::test_spy_series_and_label`: SPY cfg → `window.SERIES` ends `[BENCHMARK, BENCHMARK_SPY]`; page has `SPY buy &amp; hold`; headline "Just holding QQQ" shows QQQ return `+2.00%`, not SPY's.
  - `test_mirror.py::test_crawl_keys_spy`: SPY cfg → key `mode=usd&arms=benchmark-QQQ,benchmark-SPY,kimi-improved` crawled.
  - `test_dashboard_browser.py`: bot page with SPY account → `#armlegend` 3 items, one names `SPY buy & hold`.
- [ ] **Step 2:** `uv run pytest tests/test_dashboard.py tests/test_mirror.py tests/test_dashboard_browser.py -q` FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command PASS; then full `uv run pytest -q` PASS.
- [ ] **Step 5:** Preview on DB copy (memory `dashboard-dev-loop`): backfill via daemon step on copy, open bot page, check SPY line starts 2026-10-23 ~14:49 ET-adjusted and tracks QQQ shape.
