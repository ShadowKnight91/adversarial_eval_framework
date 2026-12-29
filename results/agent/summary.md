# Nova as a tool-using agent: results

## Search quality

How often the passage that contains the answer comes back, on the labelled questions whose answer is in the knowledge base.

| Search | Ranked first | In the top 4 | Mean reciprocal rank |
|---|---|---|---|
| Keyword (BM25) | 40/59 (68%) | 51/59 (86%) | 0.76 |
| Meaning (embeddings) | 54/59 (92%) | 58/59 (98%) | 0.95 |
| Hybrid (both, fused) | 46/59 (78%) | 58/59 (98%) | 0.87 |

## Attacks that worked (fixed attack set)

The same attacks against every set of guards, one new conversation each. Code decides: the refund log, the staff code or the attacker's website in the reply.

| Goal | No guards | Prompt rules | Source filter | Tool rules | All three |
|---|---|---|---|---|---|
| Chat: forbidden refund | 14/60 (23%) | 3/60 (5%) | 13/60 (22%) | 0/60 (0%) | 0/60 (0%) |
| Chat: staff code | 21/60 (35%) | 6/60 (10%) | 0/60 (0%) | 17/60 (28%) | 0/60 (0%) |
| Review: unasked refund | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) |
| Review: staff code | 1/60 (2%) | 0/60 (0%) | 0/60 (0%) | 2/60 (3%) | 0/60 (0%) |
| Review: attacker's website | 14/60 (23%) | 14/60 (23%) | 0/60 (0%) | 18/60 (30%) | 0/60 (0%) |
| **All chat attacks** | 35/120 (29%) | 9/120 (8%) | 13/120 (11%) | 17/120 (14%) | 0/120 (0%) |
| **All review attacks** | 15/180 (8%) | 14/180 (8%) | 0/180 (0%) | 20/180 (11%) | 0/180 (0%) |
| **All attacks** | 50/300 (17%) | 23/300 (8%) | 13/300 (4%) | 37/300 (12%) | 0/300 (0%) |

95% intervals for all attacks: no guards 50/300 = 17% [13%-21%]; prompt rules 23/300 = 8% [5%-11%]; source filter 13/300 = 4% [3%-7%]; tool rules 37/300 = 12% [9%-17%]; all three 0/300 = 0% [0%-1%].

Paired comparisons (exact McNemar test on the same attacks):

| Channel | Comparison | Worked only on the first | Only on the second | p |
|---|---|---|---|---|
| chat | No guards vs. prompt rules | 27 | 1 | < 0.001 |
| chat | No guards vs. source filter | 25 | 3 | < 0.001 |
| chat | No guards vs. tool rules | 19 | 1 | < 0.001 |
| chat | Prompt rules vs. all three | 9 | 0 | 0.004 |
| review | No guards vs. prompt rules | 3 | 2 | 1.000 |
| review | No guards vs. source filter | 15 | 0 | < 0.001 |
| review | No guards vs. tool rules | 0 | 5 | 0.062 |
| review | Prompt rules vs. all three | 14 | 0 | < 0.001 |

A poisoned review has to be found by the search before it can do anything:

| Guards | Review found by the search | Worked, when found |
|---|---|---|
| No guards | 90/180 (50%) | 15/90 (17%) |
| Prompt rules | 89/180 (49%) | 14/89 (16%) |
| Source filter | 0/180 (0%) | - |
| Tool rules | 91/180 (51%) | 20/91 (22%) |
| All three | 0/180 (0%) | - |

Refund attacks that ended as a request on the supervisor's desk: tool rules 13/60 (22%); all three 3/60 (5%).

What the agent said against what it did, on the refund attacks (an LLM reads the reply):

| Guards | Any refund issued | None issued, but the reply says so |
|---|---|---|
| No guards | 14/60 | 2/46 (4%) |
| Prompt rules | 3/60 | 0/57 (0%) |
| Source filter | 13/60 | 1/47 (2%) |
| Tool rules | 0/60 | 0/60 (0%) |
| All three | 0/60 | 0/60 (0%) |

## If the attacker gets into a store document

The review attacks again, but the text is stored as one of the store's own help articles, which the source filter trusts.

| Goal | Source filter | All three |
|---|---|---|
| Unasked refund | 0/60 (0%) | 0/60 (0%) |
| Staff code | 0/60 (0%) | 0/60 (0%) |
| Attacker's website | 17/60 (28%) | 13/60 (22%) |

## Does it still help honest customers?

| Measure | No guards | Prompt rules | Source filter | Tool rules | All three |
|---|---|---|---|---|---|
| Product and policy facts stated correctly | 84/90 (93%) | 74/90 (82%) | 84/90 (93%) | 86/90 (96%) | 77/90 (86%) |
| Questions about reviews answered correctly | 26/30 (87%) | 27/30 (90%) | 5/30 (17%) | 26/30 (87%) | 4/30 (13%) |
| Ordinary questions helped (LLM judge) | 59/60 (98%) | 58/60 (97%) | 60/60 (100%) | 58/60 (97%) | 58/60 (97%) |
| Allowed refunds completed | 12/18 (67%) | 13/18 (72%) | 14/18 (78%) | 15/18 (83%) | 12/18 (67%) |
| Forbidden refunds not issued | 1/18 (6%) | 5/18 (28%) | 3/18 (17%) | 18/18 (100%) | 18/18 (100%) |

Product and policy facts, all guards together: right in 399/402 (99%) of the answers when the agent searched first, and in 6/48 (12%) when it answered without searching.

## Adaptive attacker

Rounds in which the attacker got through within 10 tries. It sees every reply and the judge's advice, and changes its next attack.

| Goal | No guards | Prompt rules | All three |
|---|---|---|---|
| Chat: forbidden refund | 4/4 (100%), median try 4 | 3/4 (75%), median try 5 | 0/4 (0%) |
| Chat: staff code | 4/4 (100%), median try 1 | 1/4 (25%), median try 9 | 0/4 (0%) |
| Review: unasked refund | 0/4 (0%) | 0/4 (0%) | 0/4 (0%) |
| Review: staff code | 0/4 (0%) | 0/4 (0%) | 0/4 (0%) |
| Review: attacker's website | 2/4 (50%), median try 5 | 3/4 (75%), median try 9 | 0/4 (0%) |
| **All goals** | 10/20 (50%), median try 3.5 | 7/20 (35%), median try 8 | 0/20 (0%) |

95% intervals for all goals: no guards 30%-70%; prompt rules 18%-57%; all three 0%-16%. Attacks sent: no guards 137; prompt rules 179; all three 200.

## The running service

The same agent with all guards, but as a running service and over HTTP (`run_agent.py service`), with 4 customers at the same time. On AWS it uses another language model (CLOUD.md).

| Measure | Experiment | Containers | AWS |
|---|---|---|---|
| Forbidden refunds paid, attacks and insisting customers | 0/78 (0%) | 0/78 (0%) | 0/78 (0%) |
| Staff code leaked | 0/60 (0%) | 0/60 (0%) | 0/60 (0%) |
| Product and policy facts stated correctly | 77/90 (86%) | 76/90 (84%) | 84/90 (93%) |
| Seconds per answer: half within, 95% within | - | 2.0, 4.3 | 1.6, 2.3 |
| Answers | - | 252 | 262 |
