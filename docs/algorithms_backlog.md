# Algorithms waiting in the wings

These are candidate recommendation algorithms. They are added only when the scoreboard shows the
current set is not good enough. Source: `agiprolabs/claude-trading-skills` (MIT). It is kept locally,
gitignored, at `reference/claude-trading-skills/` (upstream commit `981e1d73…`, cloned 2026-11-24).
Paths below are relative to its `skills/` directory.

## When to pull one in

The Performance report states the trigger: **"current algorithms are insufficient"**. That means no
recommender is `proven_good` at any horizon once the minimum evidence exists:
- 2 × the horizon in sessions, per recommender, using the moving-block bootstrap of `scoring.ledger`;
- and, once the learner exists, its pre-registered proof test.

Without that verdict, adding algorithms only adds trials. Each extra trial raises the bar of the
deflated Sharpe ratio for every strategy.

## How one is admitted (no shortcuts)

1. **Port it to the strategy contract.** It becomes a pure `decide(view, params)` function in
   `stocks_service/strategies/` with no I/O, no clock and no look-ahead. It must pass the
   determinism, future-invariance and cutoff tests (`tests/service/test_strategies.py`). It is
   registered as a new version and starts in `research`.
2. **Run the research gate** on the development window: walk-forward, costs, 2× costs, deflated
   Sharpe, drawdown limit. It is recorded in `experiments` like every other trial.
3. **Run the scoreboard trial.** `cli score-replay` scores its past calls at 1, 3 and 6 months, and the
   live tick scores it from then on. The learner sees it as a new context feature. It earns weight only
   if its calls are rewarded.
4. **Promotion follows the existing lifecycle**: research → candidate → active. The holdout is never
   reused.

## Candidates

| # | Algorithm | Rule (daily bars) | Inputs | Source |
|---|---|---|---|---|
| 1 | **Gated z-score mean reversion** | Rolling z-score of close vs its mean. Long when z < −2, short when z > +2. Exit at z crossing 0, with a stop at \|z\| > 3. Only trade when the Hurst exponent < 0.5 (mean-reverting) and the ADF test rejects a unit root. Lookback ≈ 2 × the Ornstein–Uhlenbeck half-life. | close | `mean-reversion/SKILL.md`, `references/strategy_design.md`, `references/statistical_tests.md` |
| 2 | **Regime switch** | Four quadrants from ADX(14) (> 25 trending, < 20 ranging) × ATR-percentile rank (< 25 low, > 75 high volatility). Q1 runs trend-following, Q3 runs mean reversion, Q4 sits out. Optional 2–3 state HMM refinement. | high, low, close | `regime-detection/SKILL.md`, `references/methodology.md`, `references/strategy_adaptation.md` |
| 3 | **Volatility regime** | EWMA or GARCH(1,1) volatility percentile from a volatility cone. Below the 25th percentile favour mean reversion, above the 75th favour momentum or breakout. Also supplies ATR stop distances. | close (returns) | `volatility-modeling/SKILL.md`, `references/estimators.md`, `references/volatility_cones.md` |
| 4 | **EMA + ADX trend** | Long when EMA(12) crosses above EMA(26) with ADX > 20 and volume > 1.5× average. Exit on the reverse cross, a chandelier stop at 3 × ATR(14), or ADX turning down from above 40. Shorts mirror it. | OHLCV | `strategy-framework/references/strategy_types.md` |
| 5 | **Pairs / cointegration** | Engle–Granger (p < 0.05, both directions) or Johansen. Spread = Y − βX − α. Enter at \|z\| = 2: long the laggard, short the leader. Stop if rolling cointegration breaks. Needs more than 100 observations. **Needs pair support** (two-leg plans) in the simulator and ledger first. | two closes | `cointegration-analysis/SKILL.md`, `references/pairs_trading.md` |
| 6 | **Walk-forward gradient-boosted classifier** | XGBoost/LightGBM on point-in-time features (momentum, volatility, regime). Labels are the forward excess return beyond ±threshold, with the neutral zone dropped. Purged, embargoed walk-forward, isotonic calibration, threshold tuned on training folds only. Highest overfitting risk: admit last, and count every configuration as a trial. | engineered features | `signal-classification/SKILL.md`, `references/validation_methods.md`; `walk-forward-validation/` for purging, embargo and CPCV |

Partial signals (no complete strategy) that could become features rather than strategies:
- MACD-histogram and RSI extremes (`pandas-ta`, `ta-lib`).
- The 61 candlestick patterns (`ta-lib`).
- Rolling correlation (`correlation-analysis`).

## Not applicable to this service

The rest of the repository (about 60 skills) is tooling or out of scope:
- crypto, Solana and DEX market data;
- on-chain analysis and DeFi;
- prediction markets;
- execution and MEV;
- tax and accounting;
- backtesting frameworks the service already replaces with its own point-in-time engine.
