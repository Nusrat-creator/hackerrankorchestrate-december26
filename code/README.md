# Campaign allocator

This directory contains a deterministic Python agent, its evaluator, tests, traces, and generated evaluation reports.

## Run

From the repository root with Python 3.11 or newer:

```bash
python -m compileall -q code
python -m unittest discover -s code/tests -p "test_*.py" -v
python code/main.py
```

The last command reads the 500 scored rows in `dataset/marketing_requests.csv`, reads the eight supplied SQLite tables, writes `output.csv` at the repository root, writes one JSONL trace per request to `code/traces/scored_agent_traces.jsonl`, and runs the deterministic evaluator. No third-party Python packages or model API calls are used.

To run another request file:

```bash
python code/main.py --requests dataset/sample_marketing_requests.csv --output /tmp/sample-output.csv --trace /tmp/sample-traces.jsonl --skip-eval
```

## Design

- Joins each case scope to delivery rows and each delivery to its own outcome and secondary reports.
- Applies the request `as_of` cutoff to publication, settlement, and effective dates.
- Keeps pending/unavailable values distinct from measured zeroes.
- Applies scope eligibility, scope and ad caps, the client's secondary-metric operator, and the primary objective.
- Uses signed contribution/booking terms present in a request or applicable ad-limit record for net-value/fixed-booking cases.
- Gates creative changes on explicit user intent, matches copy/image/video requests to eligible creatives, and uses timestamped video-segment evidence for opening edits.
- Reports completed A/B arm outcomes, cost per outcome, secondary-metric counts and threshold checks, while flagging non-randomized comparisons as descriptive.
- Estimates proposed-test feasibility from signed prices, one-time fees, per-arm inventory, throughput, review windows, deadlines, and the remaining budget.
- Emits evidence source IDs and a per-case trace for review.

## Evaluation

The evaluator checks the required CSV header and case coverage, JSON-array encoding, budget reconciliation, eligible scope and campaign/ad pairing, spend caps, metric support for each allocation, and evidence references. The report explicitly distinguishes structural checks from strategic or statistical validation.

`evaluation/evaluation.md`, `evaluation/evaluation_results.json`, and `evaluation/usage_report.md` are produced by a full run. `usage_report.md` records zero model calls/tokens/API cost because this implementation is local deterministic Python.

## Known review points

The rules in this agent are intentionally conservative when a result is unsettled or the secondary limit cannot be established. The evaluator does not certify statistical power, causal validity, visual content interpretation, or strategic optimality. Review case-specific briefs, peer benchmarks, proposed-test cost/deadline feasibility, and creative claims before final upload.
