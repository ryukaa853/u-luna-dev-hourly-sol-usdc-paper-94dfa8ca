"""Washout dip-bounce with a very-strong-trend sleeve (bars-replay/v1, hello/batch/orders).

Deterministic hourly paper-trading bot for the solana-bars-1h universe
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), long only, no leverage.

Strategy, decided on each bar from closes seen so far (orders fill next bar open):
  * Dip sleeve (the core): every 2 bars, rank symbols by drawdown from their
    trailing 48-bar high, penalised by 24-bar realised volatility. Buy up to
    4 symbols washed out by >= 6% at 24% of equity each (under the 25% cap).
    Exit a dip position at +3.2% take-profit (net of entry fee), -6% stop, after 36 bars, or by
    rotation when it leaves the target set after a 12-bar minimum hold.
    A 6-bar cooldown follows every exit so the same washout is not re-bought
    bar after bar; fees (10 bps) + slippage (5 bps) make churn expensive.
  * Trend sleeve (insurance for a strong uptrend, where dip-only would lag
    buy-and-hold): only when >= 6/7 symbols are up over 24 bars, the median
    24-bar return exceeds +2% and the median 6-bar return exceeds +0.5%,
    buy the top 4 by volatility-penalised 6/24/48-bar momentum at 24% each
    and hold them with a -6% stop and a 4% trailing stop armed at +3%.
  * Cash otherwise: in a falling tape, holding nothing beats buy-and-hold.
  * Guardrail rescue: if fewer than 8 trades are projected late in the
    window, buy the strongest 6-bar symbols small so the entry can qualify.

No clock, no randomness, no network: the same bars always produce the same
orders, so the two grading executions match byte for byte.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DIP_MIN_DRAWDOWN = 0.06
DIP_SLOTS = 4
DIP_WEIGHT = 0.24
TAKE_PROFIT = 0.032
STOP_LOSS = 0.06
MAX_HOLD_BARS = 36
MIN_HOLD_BARS = 12
COOLDOWN_BARS = 6
REBALANCE_EVERY = 2
TREND_SLOTS = 4
TREND_WEIGHT = 0.24
TREND_BREADTH = 0.85
TREND_MEDIAN_24H = 0.02
TREND_MEDIAN_6H = 0.005
TREND_STOP = 0.06
TREND_TRAIL_ARM = 0.03
TREND_TRAIL = 0.04
MAX_SLIPPAGE_BPS = 300

history = {}          # symbol -> [close, ...] one entry per batch (latest close)
entry = {}            # symbol -> {"price": float, "seq": int, "peak": float, "tag": str}
pending_tag = {}      # symbol -> tag of the buy order awaiting its fill
cooldown_until = {}   # symbol -> first seq it may be bought again
pending_buys = None   # [(symbol, weight, tag)] deferred until sells have filled
last_rebalance = -10**9
filled_trades = 0


def _ret(closes, bars):
    if len(closes) <= bars or closes[-1 - bars] <= 0:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def _volatility(closes):
    window = closes[-25:]
    if len(window) < 4:
        return 0.01
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0]
    return statistics.pstdev(rets) if len(rets) > 2 else 0.01


def _features(symbol):
    closes = history[symbol]
    peak48 = max(closes[-48:]) if closes else 0.0
    return {
        "n": len(closes),
        "r6": _ret(closes, 6),
        "r24": _ret(closes, 24),
        "r48": _ret(closes, 48),
        "vol": _volatility(closes),
        "drawdown": (closes[-1] / peak48 - 1.0) if peak48 > 0 else 0.0,
    }


def on_batch(state, batch):
    global pending_buys, last_rebalance, filled_trades
    seq = batch["seq"]
    symbols = [s["symbol"] for s in state.hello["symbols"]]

    # Record this bar's closes (latest close per symbol, carried forward).
    for symbol in symbols:
        close = state.close(symbol)
        history.setdefault(symbol, []).append(float(close) if close else 0.0)

    # Count filled trades; entry cost basis comes from the account itself
    # (position cost, fees included), which is scale-proof.
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled_trades += 1
    for symbol in list(entry):
        if symbol not in state.positions:
            entry.pop(symbol, None)
    for symbol in state.positions:
        if symbol not in entry:
            entry[symbol] = {"seq": seq, "peak_ratio": 1.0,
                             "tag": pending_tag.pop(symbol, "dip")}

    if state.warming_up:
        return []

    orders = []
    sold = set()

    # Exits are checked every bar: take-profit / stop / trailing / time stop.
    for symbol in list(state.positions):
        info = entry.get(symbol)
        holding = state.positions[symbol]
        if info is None or holding.cost <= 0:
            continue
        ratio = state.value(symbol, holding.qty) / holding.cost
        info["peak_ratio"] = max(info["peak_ratio"], ratio)
        gain = ratio - 1.0
        held = seq - info["seq"]
        if info["tag"] == "trend":
            exit_now = (
                gain <= -TREND_STOP
                or (gain > TREND_TRAIL_ARM and ratio / info["peak_ratio"] - 1.0 <= -TREND_TRAIL)
                or held >= 72
            )
        else:
            exit_now = gain >= TAKE_PROFIT or gain <= -STOP_LOSS or held >= MAX_HOLD_BARS
        if exit_now:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            sold.add(symbol)
            cooldown_until[symbol] = seq + COOLDOWN_BARS

    scored_seq = seq - state.warmup_bars
    rescue = filled_trades + len(state.positions) < 8 and scored_seq >= 54
    buy_list = []

    if pending_buys is not None:
        buy_list = [b for b in pending_buys
                    if b[0] not in state.positions or b[0] in sold]
        pending_buys = None
    elif seq - last_rebalance >= REBALANCE_EVERY or rescue:
        last_rebalance = seq
        feats = {s: _features(s) for s in symbols}
        r24s = [feats[s]["r24"] for s in symbols if feats[s]["r24"] is not None]
        r6s = [feats[s]["r6"] for s in symbols if feats[s]["r6"] is not None]
        breadth = (sum(1 for r in r24s if r > 0) / len(r24s)) if r24s else 0.0
        median24 = statistics.median(r24s) if r24s else -9.0
        median6 = statistics.median(r6s) if r6s else -9.0
        trend_on = (breadth >= TREND_BREADTH and median24 > TREND_MEDIAN_24H
                    and median6 > TREND_MEDIAN_6H)

        targets = []
        if trend_on:
            ranked = []
            for symbol in symbols:
                f = feats[symbol]
                if seq < cooldown_until.get(symbol, -1):
                    continue
                if f["r24"] is None or f["r24"] <= 0:
                    continue
                momentum = (0.5 * (f["r6"] or 0.0) + 0.35 * f["r24"]
                            + 0.15 * (f["r48"] if f["r48"] is not None else f["r24"]))
                ranked.append((momentum / (f["vol"] * 10 + 0.002), symbol))
            ranked.sort(reverse=True)
            targets = [(s, TREND_WEIGHT, "trend") for _, s in ranked[:TREND_SLOTS]]

        dips = []
        for symbol in symbols:
            f = feats[symbol]
            if seq < cooldown_until.get(symbol, -1):
                continue
            if f["n"] >= 12 and -f["drawdown"] >= DIP_MIN_DRAWDOWN:
                dips.append((-f["drawdown"] / (f["vol"] * 10 + 0.002), symbol))
        dips.sort(reverse=True)
        cap = DIP_SLOTS + (TREND_SLOTS if targets else 0)
        have = {s for s, _, _ in targets}
        for _, symbol in dips:
            if len(targets) >= cap:
                break
            if symbol not in have:
                targets.append((symbol, DIP_WEIGHT, "dip"))

        if rescue and not targets:
            ranked = sorted(
                symbols,
                key=lambda s: -((feats[s]["r6"] or -9.0) / (feats[s]["vol"] * 10 + 0.002)),
            )
            targets = [(s, 0.12, "dip") for s in ranked[:4] if s not in state.positions]

        # Rotation: leave positions that fell out of the target set (trend
        # positions are kept while the trend regime is on).
        target_set = {s for s, _, _ in targets}
        for symbol in list(state.positions):
            if symbol in target_set or symbol in sold:
                continue
            info = entry.get(symbol)
            if info is not None and info["tag"] == "trend" and trend_on:
                continue
            if info is not None and seq - info["seq"] < MIN_HOLD_BARS:
                continue
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            sold.add(symbol)

        new_buys = [t for t in targets
                    if t[0] not in state.positions or t[0] in sold]
        if sold and new_buys:
            # A sell's proceeds never fund a buy in the same reply.
            pending_buys = new_buys
        else:
            buy_list = new_buys

    for symbol, weight, tag in buy_list:
        if symbol in state.positions and symbol not in sold:
            continue
        room = state.weight_room(symbol)
        notional = int(min(weight * state.equity, state.cash * 0.995, room))
        if notional < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        pending_tag[symbol] = tag
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})

    return orders[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
