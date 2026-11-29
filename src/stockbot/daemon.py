"""Daemon loop: calendar, monitor, reports, decision cycles, wakes. One step = one pass."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from stockbot import benchmark, history, interval
from stockbot.agent.cycle import AppContext, run_cycle
from stockbot.clock import ET, et_at, et_date, in_session, report_slots
from stockbot.data.base import DataError
from stockbot.llm import quota
from stockbot.models import BENCHMARK, Session
from stockbot.monitor import MINUTE, monitor_tick, wake_due
from stockbot.report.analyst import build_report

if TYPE_CHECKING:
    from stockbot.mirror import Mirror

log = logging.getLogger("stockbot")
REPLAY_GAP = timedelta(minutes=2)
HISTORY_LAG = timedelta(minutes=16)  # free plan: SIP feed blocked for the last 15 min
HISTORY_RETRY = timedelta(minutes=30)
QUOTA_EVERY = timedelta(minutes=10)


def floor_minute(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


class Daemon:
    def __init__(self, ctx: AppContext, serve_dashboard: bool = True, poll_quota: bool = False, mirror: bool = False):
        self.ctx = ctx
        self.serve_dashboard = serve_dashboard
        self.poll_quota = poll_quota  # live runs only: replay must not hit provider endpoints
        self.mirror = mirror  # live runs only: push the dashboard to Miaoda (stockbot/mirror.py), if .env has its keys
        self._quota_next = datetime.min.replace(tzinfo=UTC)
        self._quota_warned: set[tuple] = set()  # (model, window, reset): warn once per window
        self.sessions: list[Session] = []
        self._calendar_day = None
        self._data_failed = False
        self._market_logged: str | None = None  # last market line logged
        self.cycles_run = 0  # scheduled slots completed by this daemon instance
        self._history_retry = datetime.min.replace(tzinfo=UTC)
        self._history_done: date | None = None  # per instance: a restart syncs, catching new universe symbols
        s = ctx.cfg.settings
        for arm in ctx.cfg.arms:
            if arm.enabled:
                ctx.db.ensure_account(arm.name, s.start_nav)
        for account in benchmark.accounts(s):
            ctx.db.ensure_account(account, s.start_nav)

    # helpers
    async def _guard(self, what: str, coro) -> bool:
        try:
            await coro
            return True
        except DataError as e:
            self._data_failed = True
            log.error("%s: data error: %s", what, e)
        except Exception:
            log.exception("%s failed", what)
        return False

    def _today(self, now: datetime) -> Session | None:
        d = et_date(now)
        return next((s for s in self.sessions if s.day == d), None)

    def _log_market(self, now: datetime, is_open: bool, session: Session | None) -> None:
        """One line per open/close or next-open change: last console line tells state. Liveness = heartbeat."""
        if is_open:
            msg = f"market open until {session.close_utc.astimezone(ET):%H:%M} ET"
        else:
            nxt = next((s.open_utc for s in self.sessions if s.open_utc > now), None)
            when = f"{nxt.astimezone(ET):%Y-%m-%d %H:%M} ET" if nxt else "unknown (no calendar)"
            msg = f"market closed; next open {when}"
        if msg != self._market_logged:
            self._market_logged = msg
            log.info(msg)

    def _done(self, kind: str, slot: datetime) -> bool:
        return self.ctx.db.kv_get(f"{kind}:{slot.isoformat()}") is not None

    def _mark(self, kind: str, slot: datetime) -> None:
        self.ctx.db.kv_set(f"{kind}:{slot.isoformat()}", "1")

    # jobs
    async def _refresh_calendar(self, now: datetime) -> None:
        d = et_date(now)
        if self._calendar_day == d:
            return
        self.sessions = await self.ctx.data.calendar(d - timedelta(days=7), d + timedelta(days=7))
        self._calendar_day = d

    async def _benchmark(self, now: datetime, session: Session | None) -> None:
        """Buy each reference account once. One added later (SPY) starts at QQQ's buy, replayed up to the monitor."""
        db = self.ctx.db
        for account, sym in benchmark.accounts(self.ctx.cfg.settings).items():
            if db.kv_get(benchmark.bought_key(account)):
                continue
            start = db.kv_get(benchmark.bought_key(BENCHMARK))
            if account != BENCHMARK and start:
                end = db.kv_get("last_bar_ts")
                await benchmark.backfill(self.ctx, account, sym, datetime.fromisoformat(start),
                                         datetime.fromisoformat(end) if end else now)
            elif account == BENCHMARK and session is not None and now >= session.open_utc:  # others wait for QQQ: one start for all
                await benchmark.buy(self.ctx, account, sym, now)

    async def _monitor(self, now: datetime, session: Session | None):
        db = self.ctx.db
        end = floor_minute(now) - MINUTE
        raw = db.kv_get("last_bar_ts")
        last = datetime.fromisoformat(raw) if raw else min(end, session.open_utc if session else end)
        if last >= end:
            return None, False
        replayed = end - last > REPLAY_GAP
        return await monitor_tick(self.ctx, last, end, self.sessions, replayed), replayed

    def _due(self, kind: str, slots: list[datetime], now: datetime, session: Session) -> list[datetime]:
        due = [t for t in slots if t <= now and not self._done(kind, t)]
        if now >= session.close_utc:  # after close every missed slot is stale; next open's replace them
            for t in due:
                self._mark(kind, t)
            return []
        return due

    async def _reports(self, now: datetime, session: Session) -> None:
        due = self._due("report", report_slots(session, self.ctx.cfg.settings), now, session)
        if not due:
            return
        model = self.ctx.cfg.settings.analyst_model
        await build_report(self.ctx.data, self.ctx.clients.get(model), self.ctx.budget, self.ctx.cfg,
                           self.ctx.db, now, self.ctx.fundamentals)
        for t in due:
            self._mark("report", t)

    async def _cycles(self, now: datetime, session: Session) -> None:
        due = self._due("cycle", interval.slots(self.ctx.db, session, self.ctx.cfg.settings), now, session)
        if not due:
            return
        for old in due[:-1]:
            self._mark("cycle", old)  # missed during downtime; only the latest slot runs
        slot = due[-1]
        prices: dict[str, float] = {}

        async def snapshot():  # one price snapshot for all arms: slow LLM calls must not skew it
            prices.update(await self.ctx.data.latest_prices(list(self.ctx.cfg.settings.universe)))
        if not await self._guard("cycle prices", snapshot()):
            return
        ok = True
        for arm in self.ctx.cfg.arms:
            if not arm.enabled:
                continue
            if not await self._guard(f"cycle {arm.name}", run_cycle(self.ctx, arm, slot, "scheduled", prices)):
                ok = False
        if ok:
            self._mark("cycle", slot)
            self.cycles_run += 1

    async def _wakes(self, tick) -> None:
        if tick is None or not tick.bars:
            return
        feats = self.ctx.db.latest_report_features()
        for arm in self.ctx.cfg.arms:
            if not arm.enabled or arm.variant != "improved":
                continue
            for bar in tick.bars:
                if wake_due(self.ctx, arm, bar, feats):
                    await self._guard(f"wake {arm.name}", run_cycle(self.ctx, arm, bar.ts, "wake"))
                    break

    async def _history(self, now: datetime, session: Session | None) -> None:
        """Daily bars through the last complete day: today once closed + SIP lag, else yesterday."""
        source, s = self.ctx.history, self.ctx.cfg.settings
        if source is None or now < self._history_retry:
            return
        today = et_date(now)
        done = today if session and now >= session.close_utc + HISTORY_LAG else today - timedelta(days=1)
        if self._history_done == done:
            return
        end = min(et_at(done + timedelta(days=1), "00:00"), now - HISTORY_LAG)
        try:
            n = await history.sync(self.ctx.db, source, list(s.universe), s.history_start, end)
        except Exception as e:  # a down feed must not retry every symbol's fetch every 20 s pass
            self._history_retry = now + HISTORY_RETRY
            log.error("history sync failed (retry in 30 min): %s", e)
            return
        self._history_done = done
        if n:
            log.info("price history: %d daily bars written through %s", n, done)

    async def _quota(self, now: datetime) -> None:
        """Flat-plan quota of models with quota_url, every QUOTA_EVERY: llm/quota.py."""
        if not self.poll_quota or now < self._quota_next:
            return
        self._quota_next = now + QUOTA_EVERY
        warn = self.ctx.cfg.settings.budget_warn_frac
        for m in self.ctx.cfg.models.values():
            if not (m.enabled and m.quota_url):
                continue
            try:
                windows = await quota.fetch(m)
            except quota.QuotaError as e:
                log.error("quota %s: %s", m.name, e)
                continue
            self.ctx.db.insert_quota(m.name, now, windows)
            for w in windows:
                if w.used >= warn and (key := (m.name, w.name, w.reset)) not in self._quota_warned:
                    self._quota_warned.add(key)
                    log.warning("%s quota %s window %.0f%% used, resets %s", m.name, w.name, w.used * 100,
                                w.reset.astimezone(ET).strftime("%m-%d %H:%M ET") if w.reset else "?")

    async def step(self, now: datetime) -> None:
        db = self.ctx.db
        self._data_failed = False
        db.kv_set("heartbeat", now.isoformat())
        await self._guard("calendar", self._refresh_calendar(now))
        session = self._today(now)
        is_open = bool(session and in_session(now, session))
        db.kv_set("market_open", "1" if is_open else "0")
        self._log_market(now, is_open, session)
        await self._guard("benchmark", self._benchmark(now, session))  # backfill runs any day; a buy waits for a session
        tick, replayed = None, False
        try:
            tick, replayed = await self._monitor(now, session)
        except DataError as e:
            self._data_failed = True
            log.error("monitor: data error: %s", e)
        except Exception:
            log.exception("monitor failed")
        if session is not None:
            await self._guard("report", self._reports(now, session))
            await self._cycles(now, session)
            if not replayed:  # never wake the LLM on stale catch-up bars
                await self._wakes(tick)
        await self._history(now, session)  # after cycles: first backfill must not delay a decision
        await self._quota(now)
        db.kv_set("data_ok", "0" if self._data_failed else "1")

    async def run_forever(self, poll_s: float = 20) -> None:
        server_task = None
        if self.serve_dashboard:
            from stockbot.dashboard.app import serve
            server_task = asyncio.create_task(serve(self.ctx))
        mirror_task = None
        if self.mirror:
            from stockbot.mirror import Mirror
            if m := Mirror.from_env(self.ctx):
                mirror_task = asyncio.create_task(self._mirror_loop(m))
        try:
            while True:
                try:
                    await self.step(self.ctx.clock.now())
                except Exception:  # e.g. DB locked: next pass retries; never die unattended
                    log.exception("daemon step failed")
                await asyncio.sleep(poll_s)
        finally:
            for task in (server_task, mirror_task):
                if task:
                    task.cancel()

    async def _mirror_loop(self, mirror: Mirror, poll_s: float = 30) -> None:
        """Own task: a first push over the slow link takes minutes; steps must not wait for it. tick never raises."""
        while True:
            await mirror.tick(self.ctx.clock.now())
            await asyncio.sleep(poll_s)
