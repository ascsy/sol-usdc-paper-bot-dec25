"""Hourly Solana paper-trading bot: breakout momentum, concentrated top-3.

Deterministic, standard library only. Every four bars the seven assets are
scored by volatility-normalised 4h/12h/30h log returns; only assets above
their EMA with a positive 12h return can be held. Total exposure scales
with market breadth, each position is capped below the 25% guardrail, a
5.5% trailing stop runs between rebalances, and a small late rotation
guarantees the minimum trade count if the market stayed in cash. Paper
money only; no clock, environment or randomness is read.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HISTORY = {}
PEAK = {}
COOLDOWN = {}
STATE = {"trades": 0, "last_rebalance": -99, "last_guarantee": -99}


def ema(values, span):
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out += alpha * (value - out)
    return out


def score(symbol):
    closes = HISTORY.get(symbol, [])
    if len(closes) < 6:
        return None
    def ret(hours):
        back = min(hours, len(closes) - 1)
        return math.log(closes[-1] / closes[-1 - back])
    hourly = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, len(closes) - 24), len(closes))]
    mean = sum(hourly) / len(hourly)
    vol = math.sqrt(sum((x - mean) ** 2 for x in hourly) / len(hourly))
    blended = 0.50 * ret(4) + 0.30 * ret(12) + 0.20 * ret(30)
    strength = blended / (vol * math.sqrt(12.0) + 0.004)
    recent_high = max(closes[-24:])
    pullback = closes[-1] / recent_high - 1.0
    return {
        "symbol": symbol,
        "strength": strength + pullback * 1.5,
        "ret4": ret(4),
        "ret12": ret(12),
        "above_ema": closes[-1] > ema(closes[-30:], min(12, len(closes))),
    }


def sell_order(state, symbol, fraction=1.0):
    holding = state.positions.get(symbol)
    if holding is None or holding.qty <= 0:
        return None
    qty = int(holding.qty * fraction)
    if qty <= 0:
        return None
    STATE["trades"] += 1
    return {"side": "sell", "symbol": symbol, "qty": qty, "max_slippage_bps": 600}


def buy_order(state, symbol, notional):
    room = state.weight_room(symbol)
    spend = int(min(notional, room, state.cash * 0.98))
    if spend < 1_000_000:
        return None
    STATE["trades"] += 1
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": spend,
        "max_slippage_bps": 500,
    }


def on_batch(state, batch):
    seq = state.seq - state.warmup_bars
    for bar in batch["bars"]:
        HISTORY.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up or seq < 0:
        return []

    orders = []
    stopped = set()
    for symbol, holding in list(state.positions.items()):
        closes = HISTORY.get(symbol, [])
        if not closes:
            continue
        PEAK[symbol] = max(PEAK.get(symbol, closes[-1]), closes[-1])
        fell = closes[-1] < PEAK[symbol] * 0.945
        crashed = len(closes) > 4 and math.log(closes[-1] / closes[-5]) < -0.035
        if fell or crashed:
            order = sell_order(state, symbol)
            if order:
                orders.append(order)
                stopped.add(symbol)
                COOLDOWN[symbol] = seq + 8
                PEAK.pop(symbol, None)
    if orders:
        return orders

    if seq - STATE["last_rebalance"] >= 4 and seq >= 5:
        STATE["last_rebalance"] = seq
        scored = [s for s in (score(sym) for sym in sorted(state.symbols)) if s]
        breadth = (
            sum(1 for s in scored if s["ret12"] > 0) / len(scored) if scored else 0.0
        )
        ranked = [
            s for s in scored
            if s["above_ema"] and s["ret12"] > 0 and s["strength"] >= 0.35
            and COOLDOWN.get(s["symbol"], -1) <= seq
        ]
        ranked.sort(key=lambda s: (-s["strength"], s["symbol"]))
        picks = ranked[:3]
        exposure = min(0.72, 0.30 + 0.45 * breadth)
        weights = {}
        if picks:
            raw = [max(0.05, s["strength"]) for s in picks]
            for s, r in zip(picks, raw):
                weights[s["symbol"]] = min(0.24, exposure * r / sum(raw))
        equity = state.equity
        for symbol in sorted(state.positions):
            holding = state.positions[symbol]
            value = state.value(symbol, holding.qty)
            target = equity * weights.get(symbol, 0.0)
            if value - target > equity * 0.04:
                fraction = min(1.0, (value - target) / value) if value else 1.0
                order = sell_order(state, symbol, fraction)
                if order:
                    orders.append(order)
                    if weights.get(symbol, 0.0) == 0.0:
                        PEAK.pop(symbol, None)
        if not orders:
            for symbol, weight in sorted(weights.items()):
                holding = state.positions.get(symbol)
                value = state.value(symbol, holding.qty) if holding else 0
                deficit = equity * weight - value
                if deficit > equity * 0.04:
                    order = buy_order(state, symbol, deficit)
                    if order:
                        orders.append(order)
                        closes = HISTORY.get(symbol, [])
                        if closes:
                            PEAK[symbol] = max(PEAK.get(symbol, closes[-1]), closes[-1])
        if orders:
            return orders

    if 56 <= seq <= 68 and STATE["trades"] < 10 and seq - STATE["last_guarantee"] >= 4:
        STATE["last_guarantee"] = seq
        symbol = "SOL" if COOLDOWN.get("SOL", -1) <= seq else "WETH"
        if symbol in state.positions:
            order = sell_order(state, symbol, 0.5)
        else:
            order = buy_order(state, symbol, 250_000_000)
        if order:
            return [order]
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
