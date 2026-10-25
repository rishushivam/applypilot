# Eval results (scoring, live runs)

| when (UTC) | backend | model(s) | scored/labeled | top-20 yes | agreement (decided) | coverage | cost/job | p50 latency | calibration rises |
|---|---|---|---|---|---|---|---|---|---|
| 2026-10-24 21:37 | fallback | openai/gpt-oss-120b | 28/50 | 25% | n/a | 0% | $0.00138 | 40467 ms | no |  <!-- PARTIAL: 28/50 scored, 22 hit Groq's 200K tokens/day cap. Model is gpt-oss-120b, NOT the configured score model (20b). All jobs were 'uncertain'. Not an acceptance result. -->
| 2026-10-25 03:39 | fallback | gemini-3.5-flash-lite | 34/50 | 15% | 89% | 27% | $0.00246 | 3687 ms | no |  <!-- PARTIAL: 34/50, 16 hit Gemini per-minute 429s. Superseded by the merged row below. -->
| 2026-10-25 03:41 (merged: 03:39 run + 16-job retry) | fallback | gemini-3.5-flash-lite | 50/50 | 20% (max 25%) | 87% | 31% | $0.00235 | 3526 ms | no |  <!-- R-precision(k=5) 40%, lift 4.0x, yes ranks 3,4,6,9,21; 1 shortlist (a new-grad job), 14 reject, 35 uncertain. Paid-price cost estimate. NOT an acceptance result: only 5 yes labels. -->

| when (UTC) | backend | model(s) | scored | top-20 yes | yes labels | base rate | R-precision | lift (max) | agreement (decided) | coverage | cost/job | p50 latency | calibration rises |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 2026-10-25 08:59 | fallback | gemini-3.5-flash-lite | 50/50 | 65% | 34 | 68% | 65% | 0.95x of 1.47x | 39% | 36% | $0.00318 | 17911 ms | n/a |
