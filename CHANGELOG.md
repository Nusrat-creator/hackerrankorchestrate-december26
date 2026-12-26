# Changes in the repaired archive

- Creative recommendations now require an explicit creative action and are matched to the requested medium (copy, image, or video). Descriptive mentions no longer create irrelevant edits.
- For cost-per-outcome campaigns, copy/creative recommendations target the weakest funded creative in the requested medium. Timestamped video edits cite the exact segment report.
- Completed A/B results now report confirmed outcome counts, cost per outcome, secondary metric counts/rates and threshold results, plus a non-causal caveat when random assignment is not confirmed.
- `max_confirmed_outcomes` now ranks confirmed outcomes per dollar instead of raw historical volume. Fixed signed bookings respect both scope and ad spend caps.
- Test-feasibility parsing now accounts for two-arm media cost, one-time setup fees, per-arm sample requirements, available roster, throughput, review days, start dates, deadline fit, and budget surplus/shortfall.
- Added regression tests for the above cases.

## Verification

- `python -m compileall -q code`: passed.
- `python -m unittest discover -s code/tests -p 'test_*.py' -v`: 16 tests passed.
- `python code/main.py`: generated 500 plans and 500 evidence traces.
- Deterministic evaluator: 497 structural passes, 3 passes with review notes, 0 failed cases.

The evaluator checks deterministic structural/data invariants; it does not prove strategic optimality, visual interpretation, statistical power, or causal validity. The three review-note cases have no rollout allocations and should receive human review.
