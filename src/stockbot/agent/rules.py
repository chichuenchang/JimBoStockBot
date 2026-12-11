"""Improved-arm entry rules and risk-based sizing. The LLM proposes; these decide."""
from __future__ import annotations

from dataclasses import dataclass

from stockbot.broker.sim import buy_price, floor3
from stockbot.config import Settings
from stockbot.models import Position

DEFAULT_CONVICTION = 0.5


@dataclass(frozen=True)
class Proposal:
    symbol: str
    entry_price: float
    stop: float | None
    target: float | None
    invalidation: str
    conviction: float | None  # an add is detected from held positions, not a flag


@dataclass(frozen=True)
class RuleContext:
    nav: float
    cash: float
    positions: dict[str, Position]
    entries_today: int
    exited_today: set[str]
    day_pnl_frac: float
    atr_1h: dict[str, float | None]
    risk_off: bool = False  # benchmark below its 50-day average
    blackout: frozenset[str] = frozenset()  # symbols with earnings too close to enter
    pending_buys: frozenset[str] = frozenset()  # symbols with a buy order not filled yet


def _eff_entry(p: Proposal, s: Settings) -> float:
    return buy_price(p.entry_price, s.slippage_bps)


def _cap_room(p: Proposal, ctx: RuleContext, s: Settings) -> float:
    """Shares still allowed under the per-position notional cap."""
    e = _eff_entry(p, s)
    held = ctx.positions.get(p.symbol)
    existing = held.qty if held else 0.0
    return s.max_position_frac * ctx.nav / e - existing


def size_entry(p: Proposal, ctx: RuleContext, s: Settings) -> float:
    e = _eff_entry(p, s)
    conviction = DEFAULT_CONVICTION if p.conviction is None else p.conviction
    qty = s.risk_per_trade * ctx.nav / (e - p.stop) * conviction
    qty = min(qty, _cap_room(p, ctx, s), ctx.cash / e)
    return max(floor3(qty), 0.0)


def check_entry(p: Proposal, ctx: RuleContext, s: Settings) -> str | None:
    if p.stop is None or p.target is None or not p.invalidation.strip():
        return "missing_exit_plan"
    if p.stop >= p.entry_price:
        return "stop_not_below_entry"
    if p.target <= p.entry_price:
        return "target_not_above_entry"
    e = _eff_entry(p, s)
    if e <= p.stop or (p.target - e) / (e - p.stop) < s.min_rr:
        return "rr_below_min"
    atr = ctx.atr_1h.get(p.symbol)
    if atr is not None and (p.entry_price - p.stop) < s.min_stop_atr * atr:
        return "stop_too_tight"
    if p.symbol in ctx.pending_buys:
        return "order_pending"
    adding = p.symbol in ctx.positions
    if not adding and len(ctx.positions.keys() | ctx.pending_buys) >= s.max_positions:
        return "max_positions"
    if ctx.entries_today >= s.max_entries_per_day:
        return "max_entries_per_day"
    if p.symbol in ctx.exited_today:
        return "cooldown"
    if ctx.day_pnl_frac <= -s.daily_loss_freeze:
        return "daily_loss_freeze"
    if ctx.risk_off:
        return "regime_risk_off"
    if p.symbol in ctx.blackout:
        return "earnings_blackout"
    if _cap_room(p, ctx, s) < 0.001:
        return "position_cap_reached"
    if size_entry(p, ctx, s) <= 0:
        return "zero_size"
    return None


def trail_stop(pos: Position, atr: float | None, s: Settings) -> float | None:
    """Raised stop from the position's peak, or None when it would not rise. Nothing until the
    peak reaches trail_breakeven_r x R; then breakeven, and chandelier peak - trail_atr_mult x ATR
    once that is higher. With breakeven off, chandelier from entry."""
    if pos.peak is None:
        return None
    r = pos.risk_per_share
    if s.trail_breakeven_r and not (r and pos.peak >= pos.entry_price + s.trail_breakeven_r * r):
        return None
    candidates = [pos.entry_price] if s.trail_breakeven_r else []
    if s.trail_atr_mult and atr:
        candidates.append(pos.peak - s.trail_atr_mult * atr)
    new = max(candidates, default=None)
    cur = pos.exit_plan.stop_loss
    if new is None or (cur is not None and new <= cur):
        return None
    return round(new, 4)


def check_stop_update(old: float | None, new: float | None) -> str | None:
    if old is None:
        return None
    if new is None:
        return "stop_removed"
    if new < old:
        return "stop_lowered"
    return None
