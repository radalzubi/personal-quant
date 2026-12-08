# Personal Quant progress

The public checkout reproduces the core research and paper workflows without an LLM or API key. Live orders and paid calls are disabled.

| Verified behavior | Reproduce |
| --- | --- |
| Mixed-run weather cohorts are excluded. Thirty-five coherent days with stale quotes produce no timely paired interval. The paired point estimate and intervals use the same 35 fresh control days. These are synthetic trials. | `python3 -m unittest discover -s tests -p test_repairs.py -v` |
| A synthetic 0.01-contract fill retains its $0.0002 fee after the schedule changes. The remaining 0.99 is cancelled, collateral is released and an unsupported override makes liquidation NAV unavailable. | `python3 -m unittest discover -s tests -p test_system.py -k partial_order_cancels -v` |
| The real collection planner and parser processed a simulated UTC day with two pending settlements, three due governing PDFs, an injected source outage and an exhausted quota. Peak use was 30 requests per run and 162 Kalshi requests in the day. | `python3 tools/budget_proof.py` |
| Four historical FOMC statements were matched to the next business day's effective federal funds rate. Corridor-midpoint mean absolute error was 4.5 basis points versus 25 for persistence. Persistence won on the January hold. | `python3 -m quant.policy_notice --db /tmp/pq-notices.sqlite` |
| Saved operator settings resolve to one absolute ledger after restarting with a clean environment. Active research, dashboard refresh and launchd use the same database selection. | `python3 -m unittest discover -s tests -p test_repairs.py -k operator -v` |

The original operator ledger contained nine distinct rejected candidates, zero fills and zero settled prospective weather cohorts at verification. Real scheduled HTTP capture, physical sleep/wake recovery, an interactive browser walkthrough and a qualifying paper order remain open. Native DNS returned errno 8, binding a loopback socket returned EPERM and launchd bootstrap exited 5. On-device model inference returned ModelManagerServices error 1008. The measured machine has 24 GB of unified memory.

Next, run the two-refresh, timer and browser proofs from a regular Mac login and record matched pre-close books and subsequent settlements. The four-notice panel is retrospective. Its one-day rate forecast alone cannot value the monthly futures payout.
