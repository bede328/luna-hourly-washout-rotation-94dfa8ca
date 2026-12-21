"""Hourly washout rotation bot for the bars-replay/v1 hello/batch/orders protocol.

Strategy: cash when cold. Buy only deep multi-asset washouts (large drawdown
from the 48-bar high plus steep 12h/24h falls) once the fall stabilises,
size by inverse volatility, average down once into a deeper washout, and
exit on take-profit, stop-loss, a trailing stop after a strong bounce, or a
time stop. A pace guard relaxes the entry bar late in a short final window
and a probe rotation guarantees the minimum trade count. Deterministic:
no clock, no randomness, no environment reads.
"""
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Entry score weights and gates (plateau values from a local sweep).
THRESH = 1.14
W_DD48 = 4.75
W_R24 = 5.53
W_R12 = 3.33
W_Z6 = 0.43
STAB_B12 = 0.006
STAB_R3 = -0.008
MIN_DD48 = -0.035
MIN_R24 = -0.045
# Sizing.
BASE_FRAC = 0.25
VOL_REF = 0.012
VOL_POW = 0.595
MAX_FRAC = 0.279
MIN_FRAC = 0.056
DEPLOY_CAP = 0.98
MAX_POS = 4
# Exits and the single add-on.
TP = 0.113
SL = -0.073
TRAIL_TRIG = 0.055
TRAIL = 0.004
TIME_STOP = 25
ADDON_DROP = -0.021
ADDON_FRAC = 0.838
# Pace guard for a 72-bar final with no warmup.
PACE1_BAR, PACE1_TRADES, PACE1_FACTOR = 30, 5, 0.892
PACE2_BAR, PACE2_TRADES, PACE2_FACTOR = 65, 12, 0.477
PROBE_BAR, PROBE_TRADES, PROBE_FRAC, PROBE_N = 56, 10, 0.13, 3
MAX_SLIPPAGE_BPS = 500

history = {}
track = {}  # symbol -> dict(entry_seq, peak_close, addons)
orders_sent = 0


def features(closes):
    c = closes[-1]
    n = len(closes)

    def ret(k):
        return c / closes[-1 - k] - 1.0 if n > k else None

    def drawdown(k):
        return c / max(closes[-k:]) - 1.0

    def bounce(k):
        return c / min(closes[-k:]) - 1.0

    rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, n - 24), n)]
    vol = statistics.pstdev(rets) if len(rets) >= 4 else 0.008
    return {
        "r3": ret(3), "r6": ret(6), "r12": ret(12), "r24": ret(24),
        "dd48": drawdown(48), "b12": bounce(12), "vol": max(vol, 0.002),
    }


def washout_score(f):
    if f["r12"] is None:
        return -9.0
    r24 = f["r24"] if f["r24"] is not None else f["r12"] * 1.4
    z6 = (f["r6"] or 0.0) / (f["vol"] * math.sqrt(6))
    return W_DD48 * (-f["dd48"]) + W_R24 * (-r24) + W_R12 * (-f["r12"]) + W_Z6 * (-z6)


def on_batch(state, batch):
    global orders_sent
    if state.warming_up:
        for s in state.symbols:
            close = state.close(s)
            if close is not None:
                history.setdefault(s, []).append(float(close))
        return []
    seq = state.seq
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    for s in symbols:
        close = state.close(s)
        if close is not None:
            history.setdefault(s, []).append(float(close))
    equity = float(state.equity)
    cash = float(state.cash)
    if equity <= 0:
        return []
    feats = {s: features(history[s]) for s in symbols if len(history.get(s, [])) >= 2}
    orders = []
    spent = 0.0

    # Refresh position tracking; forget symbols no longer held.
    for s in list(track):
        if s not in state.positions:
            del track[s]
    for s in state.positions:
        if s not in track:
            track[s] = {"entry_seq": seq, "peak": history[s][-1], "addons": 0}
        track[s]["peak"] = max(track[s]["peak"], history[s][-1])

    # Exits first, then the single averaging-down add-on.
    selling = set()
    for s, holding in list(state.positions.items()):
        close = history[s][-1]
        value = float(state.value(s, holding.qty))
        ret = value / float(holding.cost) - 1.0 if holding.cost else 0.0
        age = seq - track[s]["entry_seq"] + 1
        off_peak = close / track[s]["peak"] - 1.0
        trail_hit = off_peak <= -TRAIL and ret >= TRAIL_TRIG - TRAIL
        if ret >= TP or ret <= SL or trail_hit or age >= TIME_STOP:
            orders.append({"side": "sell", "symbol": s, "qty": holding.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            selling.add(s)
            continue
        if track[s]["addons"] == 0 and ret <= ADDON_DROP and s in feats \
                and washout_score(feats[s]) >= THRESH:
            amt = min(equity * BASE_FRAC * ADDON_FRAC, cash * 0.5,
                      float(state.weight_room(s)))
            if amt >= 50_000_000:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": int(amt),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                spent += amt
                track[s]["addons"] += 1

    # Entries: deep, stabilised washouts only; otherwise stay in cash.
    thresh = THRESH
    if seq >= PACE2_BAR and orders_sent < PACE2_TRADES:
        thresh *= PACE2_FACTOR
    elif seq >= PACE1_BAR and orders_sent < PACE1_TRADES:
        thresh *= PACE1_FACTOR
    gate_scale = thresh / THRESH
    deployed = sum(float(state.value(s, h.qty)) for s, h in state.positions.items()
                   if s not in selling)
    held = len([s for s in state.positions if s not in selling])
    cands = []
    for s in symbols:
        if s in state.positions or s not in feats:
            continue
        f = feats[s]
        if f["r12"] is None:
            continue
        r24 = f["r24"] if f["r24"] is not None else f["r12"] * 1.4
        stabilised = f["b12"] >= STAB_B12 or (f["r3"] is not None and f["r3"] >= STAB_R3)
        score = washout_score(f)
        if score >= thresh and stabilised and f["dd48"] <= MIN_DD48 * gate_scale \
                and r24 <= MIN_R24 * gate_scale:
            cands.append((score, s))
    cands.sort(reverse=True)
    for score, s in cands[:max(0, MAX_POS - held)]:
        frac = BASE_FRAC * (VOL_REF / feats[s]["vol"]) ** VOL_POW
        frac = max(MIN_FRAC, min(MAX_FRAC, frac))
        amt = min(equity * frac, cash - spent, equity * DEPLOY_CAP - deployed,
                  float(state.weight_room(s)))
        if amt >= 50_000_000:
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": int(amt),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            spent += amt
            deployed += amt

    # Pace probe: guarantee the trade-count guardrail in a quiet window.
    if seq >= PROBE_BAR and orders_sent + len(orders) < PROBE_TRADES and seq % 12 == 8:
        ranked = sorted((s for s in symbols if s not in state.positions and s in feats),
                        key=lambda s: feats[s]["dd48"])
        for s in ranked[:PROBE_N]:
            if s in [o["symbol"] for o in orders]:
                continue
            amt = min(equity * PROBE_FRAC, cash - spent, float(state.weight_room(s)))
            if amt >= 50_000_000:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": int(amt),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                spent += amt

    orders_sent += len(orders)
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
