# Overnight validation of the prop / every-entry / round-up copy backtest (analysis only)

Scripts (run on the Mac, venv `.venv.nosync`; outputs go to `research_wi/validation/`, never to the repo):

| script | what it does |
|---|---|
| `stress_cache.py` | builds `research_wi/stress_cache.pkl` once (delay_backtest.load_chain + build_nav_table, plus point-in-time first-second wallet USD, Nov-2026 fee rate, two-sided flags). `extra` arg only refreshes the extras. |
| `stress_sim.py` | the prop/every/round-up book with stress knobs (fees, slippage, fill at limit, liquidity share, latency and latency mix, redeem delay, no compounding, NAV scale, skip_two_sided, GTD cash hold, placebos, drop filters, fixed-$ edge mode). Reuses delay_backtest's fill model; with no knob set it reproduces the backtest exactly (+1,502.44 on 100, +3,581.01 on 500). |
| `stress_run.py` | scenario groups: `base fills delay cash placebo combo central waterfall conc noise navlive navlive_noise edge`; appends one row per scenario to `stress_results.csv` / `edge_results.csv`. |
| `selection_bias.py` | R top-15 vs all universe wallets vs 300 random 15-wallet draws, on one simple fill model; universe wallets' own returns by period (survivorship check). |
| `spot_check.py` | 20 random copies checked by hand against trades.sqlite, market payloads and prints; accounting invariants. |
| `nav_compare.py` | backtest implied whale NAV vs the live bot's NAV source (Data API value + on-chain USDC). |

Main findings (2026-12-01): the backtest NAV is ~100x the live NAV (resolved inventory never leaves it), so nearly every
backtest copy was the 5-share / $1 minimum; the 24h-chained entry USD used for sizing includes later buys (look-ahead);
the wallet universe was taken from Nov-2026 leaderboards (survivorship); no taker fees were charged. With fees, 2 s
latency, point-in-time sizing, skip_two_sided and half the trade-through liquidity the per-dollar edge falls from 3.9% to
~1.5% (95% CI about -0.8% to +4.2%), and it is carried by ~50 trades out of ~20,000.
