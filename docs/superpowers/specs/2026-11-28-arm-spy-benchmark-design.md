# SPY benchmark on bot page

Bot page "Account value" chart: bot vs QQQ buy & hold only. Want SPY buy & hold too: judge bot vs whole S&P 500, not just Nasdaq.

## Approaches

1. **Picked.** Real account `benchmark-SPY`, same fill model as `benchmark-QQQ`. Minute snapshots from `monitor.py` free (SPY in universe). History backfilled from Alpaca 1-min bars, start = QQQ buy (2026-10-23 14:48 UTC).
2. Line from `daily_bars` closes, dashboard only. Rejected: one step per day beside per-minute QQQ line.

## Design

- `models.py`: `BENCHMARK_SPY = "benchmark-SPY"`. Symbol SPY fixed. SPY account only while SPY in universe (else no bars, no snapshots). Not ConfigError: test universe has no SPY.
- Daemon: `ensure_account(BENCHMARK_SPY)`. `_benchmark` buys SPY same step as QQQ (fresh DB); kv `benchmark_bought:benchmark-SPY`.
- Backfill, once, daemon (existing DB: QQQ bought, SPY not): order `created_ts` = QQQ `benchmark_bought`; fetch SPY 1Min `[that, last_bar_ts)`; fill on first bar after it via broker fill (this account only, `replayed=1`); snapshot SPY account each bar minute. Never `broker.on_bar`: would touch other arms' SPY orders/stops and rewind `last_close:SPY`.
- Bot page: chart + legend get SPY line. Two neutral lines must differ: SPY other dash pattern.
- Mirror: `mirror.py` equity crawl asks for SPY too.
- Main page (my call, account shows there anyway): SPY row in leaderboard + line in charts as second reference. Fix `index.html` headline/benchnote picking first `benchmark` row (wording says QQQ).
- Unchanged: `vs QQQ`, alpha/beta, regime gate, "Bots beating QQQ", reflect lessons. All stay QQQ.

## Builder calls

- No SPY line before fill (2026-10-23 13:31 to 14:48), not flat `start_nav`: flat line claims a holding never had.
- SPY leaves universe: account stays in DB, keeps label, value freezes at last close. Same as retired arm; not cleaned up.
