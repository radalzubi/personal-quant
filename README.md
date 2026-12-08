# Personal Quant

A local quantitative research workstation for Apple Silicon. It records when evidence became available, replays forecasts at a fixed cutoff, and tests whether an observed price and available quantity support a simulated trade. The execution path uses paper money. Paid calls and live orders are disabled.

## Run the public example

Use Python 3.14.3 on macOS. The core uses the standard library and runs without a language model or API key.

```sh
export PQ_HOME="$PWD/.local-run"
python3 -m quant.bootstrap "$PQ_HOME/research.sqlite"
python3 -m quant replay
python3 -m quant verify
python3 -m quant dashboard --out "$PQ_HOME/Dashboard.html"
open "$PQ_HOME/Dashboard.html"
```

The public example includes dated inflation, weather and residential gas observations, plus four Federal Reserve policy statements. The inflation model is evaluated on 27 chronological predictions. It reports mean absolute error of 0.166 percentage points against 0.215 for a trailing-median forecast. The energy study reports 30 evaluated months from 44 matched months using realized weather and revised gas demand. These retrospective comparisons measure forecast error.

## Paper execution and collection

Run `python3 -m quant collect` for a bounded public-data refresh, or `python3 -m quant desk --open` for the interactive local dashboard. The Mac launchers provide the same entry points. The collector records failed requests, checks freshness and retains immutable source receipts. Paper admission checks contract terms, forecast uncertainty, quantity at the available prices, fees and account limits. A rejected intent produces no fill.

The original private study evaluated nine weather and CPI contracts. All nine were rejected. The public checkout initializes its own ledger. Market snapshots, governing PDFs, account databases and private release bundles are stored by each operator. Captured government inputs in this repository identify the source, observation time and representation.

## Verification

```sh
python3 -m unittest discover -s tests -v
python3 -m quant.jobs schedule-proof
```

The tests exercise frozen-cutoff replay, exclusion of future observations, immutable evidence, paper cash and inventory invariants, and deterministic public research scores. Archive-specific integration cases identify their additional evidence dependency when skipped. The frozen public example runs offline. The online collector requires network access, and physical sleep/wake recovery requires an active Mac login session. Additional analysis and encrypted-backup dependencies are pinned in `requirements-optional.txt`.

[Prospective evaluation design](docs/Validation-Design.md) · [Research hypotheses](docs/Hypothesis-Registry.json)

## Reproduce the repairs

Run `python3 tools/budget_proof.py` for the synthetic 24-hour collection trial. Weather and CPI books have separate allowances, settlement follow-ups rotate, and slow-changing documents use a separate cadence. The run cap is 32 requests and the per-host UTC-day cap is 240, including failed attempts. A manual `python3 -m quant collect --refresh-books` prioritizes fresh books within those limits. An installed service saves the absolute operator directory and approved non-secret SEC contact. Finder launchers, workers and recovery commands read the same settings.

Run `python3 -m quant.policy_notice` to reproduce the four-decision FOMC study from archived sources. Add `--refresh` to request those four official statements and the EFFR observations. Run `python3 -m quant.rule_annotation --enable-apple-model --out /tmp/pq-clause.json` to extract the settlement source from an archived NYC rule using the on-device model. Verified fields and runtime failures appear under Research. Default replay requires no model.

## Registered CPI study

The registered target is the first one-month, seasonally adjusted change in all-items CPI-U. In the final 72 hours before a scheduled release, a collection can seal one forecast per reference month. The design fixes the AR(1) model and both baselines before the outcome. The BLS calendar must have been observed within 48 hours. Observation and embargo times are checked separately. A correction notice on the first available copy excludes the outcome from scoring until its original can be established.

```sh
python3 -m quant freeze-cpi
python3 -m quant cpi-status
python3 -m quant cpi-proof --period 2026-11 --out /tmp/CPI-2026-11-forecast.json
shasum -a 256 /tmp/CPI-2026-11-forecast.json
```

Use the same operator database for these commands, or pass `--db` explicitly. The export requires a registration in that ledger. The published November digest is in `evidence/commitments/2026-11-cpi.sha256`. During a private-package upgrade, the launcher can restore a matching committed forecast, its original timestamps and its exact input receipts into an existing ledger. An existing registration for that month takes precedence.

A bounded refresh prioritizes the BLS bulletin every five minutes within an hour of its scheduled release. Run `python3 -m quant collect` and then `python3 -m quant cpi-status` after publication. The Research screen shows actuals, missing outcomes and losses when available. `python3 tools/forward_report.py --db PATH_TO_LEDGER` recomputes the point forecasts and both distributions and reports paired-market coverage.

The separate exchange comparison selects the three active greater-than strikes closest to +0.2 percentage points. Ties use ticker order. All three forecasts, market details and books must agree with the same event snapshot, rules and model. Two-sided depth must be at most 30 seconds old when sealed, before both the earliest market close and BLS release. Replays cannot enroll a market cohort. The outcome for this comparison is the ordinary BLS announcement. Venue settlement and executable paper returns have separate evidence requirements.

Each collection also records cash, reserves, turnover, fill fees and liquidation equity using the remaining displayed bid depth. `python3 -m quant mark-paper` records a current mark on demand. Incomplete liquidation coverage appears explicitly. The Portfolio screen reports the largest drawdown across observed, fully priced marks.
