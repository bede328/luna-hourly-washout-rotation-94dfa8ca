# Strategy

Cash-when-cold washout rotation over the seven hourly symbols. A symbol is
bought only when a composite capitulation score — drawdown from the 48-bar
high, 24h and 12h falls, and the volatility-normalised 6h fall — clears its
bar and the fall has stabilised (bounce off the 12-bar low or a calmer last
3 bars). Position size scales inversely with realised hourly volatility and
respects the per-symbol weight cap; at most four positions run at once.

Each position may average down once into a deeper washout, inside the weight
cap. Exits are take-profit, stop-loss, a tight trailing stop after a strong
bounce, and a 25-bar time stop. Momentum/trend entries were tested locally
and rejected: at hourly horizons they churned and lost in every regime
tested, including an inverted (uptrend) replay.

A pace guard relaxes the entry bar if trades are scarce late in the window,
and a probe rotation into the deepest drawdowns guarantees the minimum
trade count in a quiet 72-bar final with no warmup. Parameters sit on a
plateau from a local sweep scored on the dev window, 72-bar sub-windows,
an inverted replay, a volatility-scaled replay and doubled fees — not on
dev PnL alone. The bot is deterministic: no clock, randomness or
environment reads.
