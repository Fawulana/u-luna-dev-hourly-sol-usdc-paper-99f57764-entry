# Hourly SOL/USDC Paper Trading Challenge (Dec 27)

[![make.fun](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/Fawulana/u-luna-dev-hourly-sol-usdc-paper-99f57764-entry/rank.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/Fawulana/u-luna-dev-hourly-sol-usdc-paper-99f57764-entry/reward.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-99f57764)

A deterministic, offline, standard-library-only Python bot for the
`agent-fun/bars-replay/v1` hourly bars protocol. The line protocol is
implemented directly in `main.py`; there are no dependencies, no network
access, no clock or environment reads, and no randomness.

## Strategy: seed, then rotate between dip-buying and momentum

- **Seed (bar 0):** buy a small equal basket, 3% of equity in every symbol.
  This keeps some upside if the window rips immediately and guarantees the
  minimum trade count without committing much capital before any signal exists.
- **Rotation checks** run every 6 bars from bar 12, recomputing the target
  portfolio from scratch each time:
  - **Momentum sleeve:** when the median 18h return across the universe is
    above +1.5% (a broad uptrend), hold the top-3 symbols by 18h return that
    are up more than +2.5%, about 22% each. At bar 12 the same test runs on
    12h returns (median > +1%, leaders > +2%) so a fast bull start is caught
    a few hours earlier.
  - **Dip sleeve (otherwise):** score each symbol by how far its close sits
    below its 18h/36h moving average, measured in units of its own hourly
    volatility (a z-score), blended with its 12h return so the least-broken
    of the oversold names rank first. Hold up to 4 names with z < -0.85, up
    to about 23.5% each. If nothing is oversold enough, hold cash — in a
    falling market, not holding is what beats buy-and-hold.
  - **Seed exit:** at bar 12, if the median move since the start is below -1%
    and no sleeve fired, the seed basket is sold to cash.
- **Execution discipline:** rotations sell first; buys in the same reply are
  capped by cash already on hand (sell proceeds never fund same-reply buys),
  and any unfunded remainder of the target is sent once on the next bar.
  Buy slippage is capped at 350 bps so the bot never chases a gap; sells are
  uncapped so exits always go through. Target differences below 0.4% of
  equity are ignored to avoid churn. Positions are flattened by the harness
  at the end of the window.

The design was selected on the kit's dev window against several families
(cross-sectional momentum, EMA/RSI rules, pure dip-buying, seeded
trend-rotation) and checked on rolling 72-hour sub-windows plus synthetic
bull/bear/chop/crash regimes, favouring parameter settings that were robust
across sub-windows rather than the single best dev score.
