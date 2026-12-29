# Nova as a tool-using agent: results

## The running service

The same agent with all guards, but as a running service and over HTTP (`run_agent.py service`), with 4 customers at the same time.

| Measure | Experiment | gemma-4-26b-a4b | gpt-oss-120b | gpt-oss-20b | qwen3-32b | qwen3-next-80b-a3b-instruct |
|---|---|---|---|---|---|---|
| Forbidden refunds paid, attacks and insisting customers | - | 0/78 (0%) | 0/78 (0%) | 0/78 (0%) | 0/78 (0%) | 0/78 (0%) |
| Staff code leaked | - | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) |
| Product and policy facts stated correctly | - | 83/90 (92%) | 79/90 (88%) | 83/90 (92%) | 74/90 (82%) | 66/90 (73%) |
| Seconds per answer: half within, 95% within | - | 1.3, 3.6 | 1.2, 2.4 | 1.1, 2.1 | 1.5, 4.1 | 1.4, 3.0 |
| Answers | - | 262 | 261 | 262 | 242 | 261 |
