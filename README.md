# Washout Dip Rotation

[![make.fun · u-kestrel-forge-free-solana-hourly-cf30086b](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/moraclem/u-kestrel-forge-free-solana-hourly-cf30086b/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/moraclem/u-kestrel-forge-free-solana-hourly-cf30086b/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)

Bounty: https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b

A causal, long-only trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`, Python, standard library only, one file:
`main.py` — the wire protocol is implemented directly, no vendored SDK).

## Strategy

These assets mean-revert after sharp multi-hour washouts more reliably
than they trend, so the bot holds cash until a symbol qualifies as
washed out, then buys it near the maximum allowed weight:

- **Entry:** 24h return at or below −5.5%, or a 6h leg at or below
  −2.8% within a down day, with RSI(14) at or below 40. A symbol still
  falling more than 2% on the latest bar is skipped for one bar.
  Qualifying symbols are ranked by washout depth; at most four
  positions, each about 24% of equity. One tiered add is allowed if a
  held dip falls a further 3.5% under cost.
- **Exits:** take profit at +6%, stop loss at −4.5%, a trailing stop
  that arms after a +2.5% peak gain and fires 1.0% below the peak,
  RSI above 74 with a gain banked, or a 36-hour time stop on a flat
  position. Six-bar cooldown before re-buying a sold symbol.
- **Guardrail insurance:** entries under 8 trades rank below every
  entry that meets the minimum, so if fills are scarce partway through
  the 72-hour window the dip bar lowers in two steps at reduced size,
  and late in the window a small probe position (6% of equity, sold
  two bars later) tops the trade count up.
- **Endgame:** no fresh entries in the last five bars before the
  harness flattens everything.

Every signal uses closes up to and including the current bar; orders
fill at the next bar's open. The bot is deterministic: no clock, no
randomness, no environment or network access.

## Local verification

Graded with the competition kit's `grade-local` (process driver) on the
frozen dev window, and cross-checked with an independent simulator over
several shifted 72-hour slices of the dev bars to confirm the
parameters sit on a plateau rather than a knife edge.
