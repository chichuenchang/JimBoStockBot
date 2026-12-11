"""Plain-English tooltips for every dashboard metric (user is new to trading)."""

TIPS = {
    "nav": "Account value now: cash plus what the shares are worth at the latest price.",
    "return_pct": "How much the account grew or shrank since it started, in percent.",
    "vs_benchmark_pct": "Return minus the return of simply buying QQQ and holding. Positive means the bot beat it.",
    "pnl": "Profit or loss in dollars since the start, including open positions.",
    "costs": "Estimated trading costs: price slippage on each order plus any commission.",
    "llm_spend": "Money spent on AI model calls for this bot.",
    "net_after_llm": "Profit or loss after paying for the AI calls. The number that matters.",
    "win_rate": "Share of closed trades that made money, in percent.",
    "avg_win": "Average dollar profit of winning trades.",
    "avg_loss": "Average dollar loss of losing trades.",
    "profit_factor": "Total won divided by total lost. Above 1 means winners outweigh losers.",
    "expectancy": "Average dollar result per closed trade. Win rate says how often a bot wins; this says whether it makes money doing so.",
    "pnl_ex_best": "Closed-trade profit minus the best winner; ignores open positions. Negative while closed trades net positive: one lucky trade carries the result.",
    "sharpe": "Return per unit of day-to-day bumpiness, yearly scale. Above 1 is good, below 0 is losing. Shown after 20 days.",
    "sharpe_ci": "Range the true Sharpe likely sits in (90% bootstrap). Wide range = too few days to judge. Shown after 20 days.",
    "alpha_pct": "Yearly return NOT explained by just riding QQQ. The bot's real skill. Positive is good. Shown after 20 days.",
    "beta": "How much the account moves when QQQ moves. 1 = same as QQQ, 0.5 = half as much, 0 = unrelated. Shown after 20 days.",
    "max_drawdown": "Biggest drop from a previous high, in percent. Shows the worst pain so far.",
    "trades": "Number of finished trades (bought and later sold).",
    "invested_pct": "Share of the account currently in stocks rather than cash.",
    "r_multiple": "Trade result divided by the amount risked. 2R means it made twice what it risked.",
    "unrealized": "Profit or loss on a position still open, at the latest price.",
    "pause": "A paused bot keeps its positions (stops and targets still work) but makes no new decisions.",
    "flat_plan": "Flat-fee plan: share of the allowance used in each rolling window. At 100% the model is refused "
                 "until the window rolls on.",
    "worth": "What these shares would sell for at the latest price.",
    "entry_price": "Average price paid per share.",
    "range": "Price between the stop (sells to cap the loss) and the target (sells to take profit). "
             "Grey tick: entry. Dot: now.",
    "hold_hours": "Time between buying and selling. m = minutes, h = hours, d = days.",
    "exit_reason": "Why it was sold. stop = fell to the stop-loss, target = reached the profit target, "
                   "close = the bot chose to sell.",
    "rule": "The risk rule that blocked the order. The harness enforces these whatever the model asks for.",
    "stop_loss": "Price at which the position is sold to cap the loss.",
    "profit_target": "Price at which the position is sold to take profit.",
    "invalidation": "The model's own condition that would prove its idea wrong.",
    "conviction": "How sure the model said it was at entry, 0 to 1. Bigger conviction = bigger position.",
    "avg_r": "Average R of these trades. If the model's confidence means anything, this rises from low to high.",
}

# Risk rules in plain words (agent/rules.py, agent/cycle.py): the bot page explains why an order was blocked.
RULES = {
    "missing_exit_plan": "The buy had no stop, no target, or no condition that proves it wrong. Every buy needs all three.",
    "stop_not_below_entry": "The stop was at or above the buy price. A stop has to sit below it.",
    "target_not_above_entry": "The target was at or below the buy price. A target has to sit above it.",
    "rr_below_min": "Too little to gain for the risk: distance to the target, divided by distance to the stop, "
                    "is under the minimum.",
    "stop_too_tight": "Stop too close to the price: the stock's normal hourly swing would hit it.",
    "max_positions": "Already holding, or waiting to buy, the most different stocks allowed at once.",
    "max_entries_per_day": "Already made the most buys allowed in one day.",
    "cooldown": "This stock was sold earlier today. No buying it back the same day.",
    "order_pending": "An earlier buy of this stock has not filled yet. No second order on top of it.",
    "daily_loss_freeze": "The account lost too much today. No new buys until tomorrow.",
    "regime_risk_off": "The whole market is weak: QQQ is under its 50-day average. No new buys while that lasts.",
    "earnings_blackout": "The company reports earnings very soon and the price can jump either way. No new buys "
                         "before it.",
    "position_cap_reached": "Already holds as much of this stock as one position may be.",
    "zero_size": "After the risk limit, the position cap and the cash left, there was nothing to buy.",
    "stop_removed": "The model tried to drop the stop on a stock it holds. A stop is never removed.",
    "stop_lowered": "The model tried to move a stop down. Stops only move up, so a loss cannot grow.",
    "missing_quantity": "The buy did not say how many shares.",
    "no_price": "No current price for the stock, so nothing could be ordered.",
}

# Stats table columns, grouped money / trading / risk. Model and setup sit on the leaderboard cards instead.
COLUMN_GROUPS = [
    ("", ["arm"]),
    ("Money", ["nav", "return_pct", "vs_benchmark_pct", "pnl", "costs", "llm_spend", "net_after_llm"]),
    ("Trading", ["trades", "win_rate", "avg_win", "avg_loss", "profit_factor", "expectancy", "pnl_ex_best",
                 "invested_pct"]),
    ("Risk", ["sharpe", "sharpe_ci", "alpha_pct", "beta", "max_drawdown"]),
]
# Full-leaderboard panels: (title, rank by, side column). Bots only, best first.
BOARDS = [
    ("Return", "return_pct", "vs_benchmark_pct"),
    ("Net after AI cost", "net_after_llm", "llm_spend"),
    ("Risk-adjusted", "sharpe", "max_drawdown"),
]
LABELS = {
    "arm": "bot", "nav": "value", "return_pct": "return", "vs_benchmark_pct": "vs QQQ",
    "pnl": "P&L", "costs": "costs", "llm_spend": "AI cost", "net_after_llm": "net after AI",
    "win_rate": "win rate", "avg_win": "avg win", "avg_loss": "avg loss", "profit_factor": "profit factor",
    "expectancy": "per trade", "pnl_ex_best": "P&L minus best",
    "invested_pct": "invested", "sharpe": "Sharpe", "sharpe_ci": "Sharpe range", "alpha_pct": "alpha",
    "max_drawdown": "worst drop",
}
