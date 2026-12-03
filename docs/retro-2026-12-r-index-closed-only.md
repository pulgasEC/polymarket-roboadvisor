# Retrospective: R index counted only CLOSED positions (2026-12-02)

Times are CET (Europe/Stockholm). Every number is labelled **live**, **shadow** or **backtest**.

## What was wrong
`copytrade/r_index.py` (`r_scores`, `load_positions_window`) scored wallets using only rows with
`status = 'CLOSED'`. On Polymarket a losing position that is held to resolution is usually never sold
or redeemed (redeeming a 0 pays nothing), so in `wallet_history.sqlite` it stays `OPEN` at price ~0
forever. R therefore saw every winner a wallet sold and almost none of its losers.

Example (live data, 90 days to 2026-12-02): kkookkoo looked like **+$5.22M** to R; with its unredeemed
losers it is **−$1.05M**, and Polymarket's own P&L series says **−$0.98M**. 12 of the 15 live wallets
dropped out once losers were counted, and 7 of those 12 are negative over 90 days on Polymarket's own numbers.

The other selection code already had the right rule (`tracker.stats_from_positions`, `history.monthly_stats`:
an OPEN row priced <= `settled_low` / >= `settled_high` is a resolved loser/winner). R was the only one that didn't.

## Timeline
- 2026-11-14 `cf6f6ff`: research KPI study (`research/wallet_indices`) filters `status == 'CLOSED'`.
  The filter starts here, in exploratory code.
- 2026-11-28 15:13 `964f027`: R moves into `copytrade/r_index.py` for **shadow**, carrying the same filter.
- 2026-11-29 10:59 `5d8471c`: **live** switches to `selection_mode: r_index` (top 15, 12 h refresh).
- 2026-12-01 08:59: deposit; live copying with real money on the R list.
- 2026-12-02: bug found while checking why some copied wallets were losing; fixed on branch
  `fix-r-index-all-positions` (commit `4934f23`). Not deployed yet (see "Deploying").

## Why it wasn't caught
1. **Two definitions of "settled".** The 30-day rules and the monthly gate had the OPEN-at-0/1 rule. R was
   written from the research KPIs, which had their own `CLOSED` filter, and nothing compared the two.
2. **Tests encoded the bug.** `test_r_scores_use_only_what_was_known_at_t` expected OPEN rows to be ignored.
   Every fixture was CLOSED rows only, so "a wallet that never sells losers" was never tested.
3. **The backtest shared the blind spot.** It also scored on CLOSED rows (and treated resolved OPEN rows as
   unsettled with P&L 0), so its results looked consistent with live and couldn't reveal the bug.
4. **Nobody checked the output against Polymarket's own numbers.** The selection report showed 90-day P&L of
   +$1M to +$8M for wallets whose Polymarket P&L was negative. Comparing one or two wallets with the
   leaderboard or user-pnl would have shown it immediately.
5. **Moved fast:** shadow to live in under 20 hours, with no review of the top-15 wallets themselves.

## Cost
- **Live:** none measurable so far. From the deposit to about 12:30 on 2 Dec, the 12 wallets that the fixed R
  drops made **+$28.98** together on our copies (copied buys, lot P&L); the 3 that stay made **+$1.66**. That
  is about 1.5 days and around 200 buys, too small to read anything into. The bug was a real risk (we were
  copying wallets that are net losers), but it hasn't cost money yet.
- **Backtest (walk-forward, out of sample, Mar–Nov 2026, same simulator and settings as before):** old R
  +1.52% per $ (20,042 copies) vs fixed R **+1.62%** (19,689 copies). Difference **+0.11 pts**, 90% range
  **−0.59 to +0.80 pts**, so it is not distinguishable from zero. The backtest universe is a frozen list of
  about 400 wallets, so the old and fixed picks overlap 10–15 of 15 at most cutoffs. Live ranks about 1,000
  wallets and the change there is much bigger (12 of 15).

## The fix
- One definition of a settled bet, `r_index.known_at`: CLOSED before t, or OPEN priced ~0/~1 whose
  resolution time max(last event, end date + 1 day) is before t. It counts at its payout (P&L at price 0 or 1).
  The resolution time is capped at when prices were read, so a live run counts every resolved row.
- **Unresolved OPEN positions are not counted.** Their outcome isn't known yet, and the stored price is
  today's price, which a past cutoff must not see (look-ahead).
- The research backtest (`backtest.eligibility`, `selections`, `delay_backtest.need`) uses the same helper,
  so live and backtest share one definition.
- Cross-check: the fixed store-based 90-day P&L matches Polymarket's own user-pnl closely for all 27
  wallets compared (e.g. 0xe5f0…dc1d −$304k vs −$292k).

## Process changes
1. **Guard test (added):** `test_r_scores_settle_the_same_positions_as_the_30_day_rules` checks that R and
   `stats_from_positions` settle the same rows, including resolved OPEN losers and winners. If either one
   drifts again, the suite fails.
2. **Regression test (added):** a wallet with big closed wins and big unredeemed losers must rank last.
3. **Before any selection change goes live:** compare the new top 15 against Polymarket's own 90-day P&L
   (user-pnl). Any wallet with negative Polymarket P&L in the top 15 needs an explanation. This is cheap: 15
   API calls.
4. **Proposed log-only runtime check (not built yet):** at each refresh, fetch user-pnl for the picked
   wallets and log a warning when a pick's Polymarket 30- or 90-day P&L is negative. It changes no
   trading, so it's safe.
5. **Fixtures must include the awkward cases:** never-redeemed losers, unredeemed winners, hedgers.
6. **Research code that moves into the bot gets reviewed line by line against the bot's existing rules,**
   not copied as is.

## Deploying (not done; needs Andres's decision)
`copy_trading.close_when_whale_untracked` is `true` on main. At the next reconcile after the fixed list
loads, the bot would **sell every open copy of the 12 dropped wallets** (about 30 tokens, worth about $116
at 12:30 on 2 Dec, live). The branch has a second, optional commit (`a756bb2`) that sets it to `false`.
Copies of dropped wallets then stay held, and close only at resolution or when that wallet sells (the
normal mirror check, which keeps running for them).
