# Grand plan: halving capopt's solve times

Written 2026-12-20. Status: adopted by the user the same day (section 8); results are logged in [EXPERIMENTS.md](EXPERIMENTS.md) from E67 and charted in [PROGRESS.md](PROGRESS.md). It builds on [MASTER_PLAN.md](MASTER_PLAN.md) and [ITERATION_LOOP.md](ITERATION_LOOP.md) and does not replace them.

Inputs:

* two research reports commissioned on 2026-12-20 (kept under the gitignored `private/research/2026-12/`: `gpt/REPORT.md` on MILP and scheduling methods, `neon/REPORT.md` on AI-driven mathematics and agent methods), with their manifests and fetched PDFs;
* a review of both reports against the papers and against this repository;
* a read-only profile of runs already stored under `private/cpo/results/` (no new solver runs).

## 1. The short version

1. **"Solve time" is three different problems, and they need different fixes.** Cold certified solves are limited by finding a good schedule. Proofs to COPT's 1e-5 are limited by the bound. Section 2 has the numbers.
2. **No paper found supports a 2x gain from one method.** Both reports say so independently. Halving has to come from stacking two or three problem-specific changes, chosen by where the time actually goes.
3. **The transferable part of the 2026 AI-mathematics results is the method, not the mathematics**: untrusted proposals, an independent checker, cheap screens before expensive ones, and a written record of what failed. This repository already works that way by hand. The plan is to make it run continuously and cheaply.
4. **Step 0 is a protection, not a speed-up**: HiGHS 1.16.1 silently disables the cutoff option capopt depends on (section 4).

## 2. Where the time goes (from stored runs)

### 2.1 Cold certified solves: limited by the schedule, not the proof

Final presets table (E37-E42, 3 seeds, medians), re-read from the stored run records:

| Scenario | Cold 1%: total | of which ramp-up | first schedule at | Cold 0.5%: total | time after the last improvement |
|---|---|---|---|---|---|
| cfads_P50 | 7.3 s | 2.9 s | 3.7 s | 7.8 s | 4% |
| cfads_P95 | 11.5 | 4.0 | 5.0 | 12.0 | 5% |
| cfadsds_P50 | 18.8 | 8.3 | 9.4 | 26.7 | 0% |
| cfadsds_P95 | 16.1 | 6.8 | 8.3 | 34.2 | 17% |
| s2000_P50 | 15.2 | 4.6 | 5.4 | 22.4 | 3% |
| s1750_P50 | 27.8 | 6.1 | 7.2 | 77.7 | 0% |
| s1750_P95 | >300 | 7.8 | 9.4 | >300 | 0% |

Across all ten scenarios:

* **At 1%, about 47% of the solve passes before any schedule exists.** The first schedule appears about one second after the ramp-up ends.
* **At 0.5%, about 64% is the improving phase** (neighbourhood search and leaves raising the schedule's quality).
* **Only 1-2% of the time comes after the last improvement.** The bound is already good enough when the schedule arrives.

Consequences:

* Bound-side ideas (cuts, conflicts, branching) cannot speed these solves up. There is nothing left for them to remove.
* A schedule that exists before the ramp-up ends could remove up to about 45% of the cold 1% time, and no more. Halving needs that plus a faster improving phase.
* s1750_P95 is a separate case: neighbourhood search wins 60-85% of its sub-MIPs and is still improving at 300 s. Steps that almost always win are too small.

### 2.2 Proofs to 1e-5 (the KPI against COPT): limited by the bound

Official KPI runs and E36 (warm start from the CPO's schedule, 3 seeds, medians):

| Scenario | COPT logged, to 1e-5 | capopt to 1e-4 | to 3e-5 | to 2e-5 | to 1e-5 | share of time after the last improvement |
|---|---|---|---|---|---|---|
| s2000_P50high | 56 s | 25 s | 37 s | 65 s | 152 s (2 of 3 seeds) | 53% |
| s2000_P50 | 108 s | 26 s | 61 s | 177 s | not reached (1.7e-5 at 300 s) | 42% |
| cfadsds_P50 | 272 s | 191 s | 193 s | 193 s | 215 s | 30% |
| cfadsds_P95 (E36) | 433 s | 183 s | 317 s | 347 s | 378 s | 68% |
| cfadsds_P95high (E36) | 1,770 s | 201 s | 260 s | 366 s | 504 s | 74% |

* On the flat-envelope family, where COPT is 2.7x faster, capopt reaches 1e-4 in about 25 s. **The whole deficit sits between 3e-5 and 1e-5**, the plateau of near-equal schedules that the gap-anatomy study found. COPT's time to 1e-4 is not logged, so no comparison is possible at that level.
* On the CFADS family the proof tail is 30-74% of the run, so bound-side work can pay there.

### 2.3 What this means for "half"

| Target | Baseline | Half | What limits it | Verdict |
|---|---|---|---|---|
| A. Cold certified 1% (shifted geometric mean, 10 scenarios) | 22.7 s | 11 s | time to the first schedule, then search | plausible, needs two changes to land |
| A. Cold certified 0.5% | 34.8 s | 17 s | search efficiency | plausible, uncertain |
| A. s1750_P95 cold | >300 s on 2 of 3 seeds | under 60 s | search step size; leaves stuck in HiGHS's root | open research |
| B. Flat-envelope proof ratio to COPT | 2.68 | 1.3 | the 3e-5 to 1e-5 plateau | unlikely without new bound machinery; diagnostics first |
| B. CFADS proof ratio | 0.55 | hold or improve | proof tail | plausible gains of 10-20% |
| C. Layered 0.5% on the four bound-limited cases | over 2 minutes | certified within 2 minutes | bound | rides on lane D |

Recommended priority: **A, then B as a diagnostics track, C riding along.** A is what a user waits for, and it matches the 2026-10-17 decision that certified 1% and 0.5% matter more than 1e-5 proofs.

## 3. What the research found, after review

### 3.1 The leads that prompted this

| Lead | What the paper really says | Use for capopt |
|---|---|---|
| ZIB probing preprint, arXiv 2612.26756 (16 Dec 2026) | Real. "Light probing" is a presolver run before SCIP's standard probing. The 3.1% saving is on 844 runs solved by all settings; outside five instances of one family (drayage) it is 0.4%. The gain came from standard probing stopping earlier, not from the new reductions. | Plain "these two starts cannot both fit" conflicts are very likely already found by HiGHS on our leaf models: with the step encoding and non-negative spend, a single cumulative row's activity bound is exact. The October gap-anatomy study also measured pair disjunctions at 0.7% closure. Keep it as a no-timing census (D2), expecting nothing. |
| RIFT, arXiv 2612.10892 (7 Dec 2026) | Real. 225 of 240 MIPLIB cases accepted against Gurobi 14's 222 at a 0.01% gap; Gurobi 2.7x faster on shifted mean time; median 153 s before the agent's first accepted schedule. Two results were rejected after the run: one treated a bound from a restricted subproblem as global. The controller's only check on a bound was that supporting material was attached. | An agent at solve time is far too slow for 1-60 s solves. Take the architecture (independent checker, bounds aggregated by a controller) and the lesson: automated ideas may submit schedules, never bounds. |
| "The rank conjecture of Birch and Swinnerton-Dyer for elliptic curves over Q" | The preprint exists (OpenAI, 19 Dec 2026, 896 pages) and claims the rank equality only, not the leading-coefficient formula. The Neon report says the Lean proof was independently re-checked on 20 Dec across five kernels; no human peer review yet. | No mathematical content transfers. The verification method does (3.2). |

### 3.2 How the successful systems work, and what we copy

1. **The generator is never trusted.** Proofs are exported as inert files and checked on separate machines by several independent checkers against a small human-audited statement. For us: every schedule is re-scored by the evaluator (already true), and every new cut or implication must pass brute-force enumeration on tiny instances and a zero-violation check against every stored feasible schedule before it may touch a bound.
2. **Discovery offline, deterministic code at run time.** Agents at solve time lose 2.7x to 8x on tractable instances (RIFT, and two blog reports the Neon agent read). The systems that win in practice search offline and ship plain code with no model call.
3. **Structured telemetry before interpretation.** One paper (APEC) documents agents misreading raw solver logs, and fixes it with a deterministic profiler that extracts numeric fields first. Section 2 of this plan is that idea done by hand once.
4. **A written pool of ideas with dead ends recorded**, so nothing is re-proposed. The tracker in ITERATION_LOOP.md already does this; it needs a machine-readable form.
5. **Two fidelities.** Screen cheaply, promote only the best to an expensive test, and never trust the cheap score alone (one paper measured large losses when it was).

### 3.3 Where the review disagrees with the reports

* **Best-bound node selection in a HiGHS fork** (Neon's second-ranked idea, 15-40% expected). Not supported. The hard leaves were tested with the best-known schedule as cutoff (E31, E33, E35); with a fixed cutoff the set of nodes to explore barely depends on their order. BRANCHING_AND_TREE.md already says so. A fork also runs against the 2026-10-17 decision.
* **"Prototype time-window neighbourhood search"** (Neon's third). Already built: capopt's search has time-window, random, cash-hot-spot, big-project and LP-disagreement neighbourhoods with adaptive selection (E13, E20, E39). What is new is the offline evolution of the selection rule, and the stability idea in P2.
* The Neon report cites some experiments that do not exist or say something else (an "E53", a scenario "s2000_P95high"). Its literature summaries matched the two papers I read in full; its claims about this repository need checking before use.
* **Conditional reduced-cost exclusions** (GPT's first-ranked test) is that agent's own derivation, not a published result. It is the most interesting bound-side idea, and also the one that most needs proof-safe arithmetic.
* All expected gains in both reports are judgements. None is a measurement on capopt.

### 3.4 Reading status

* GPT-6.3 agent: 6 PDFs read in full, 9 papers screened by abstract only (listed in `private/research/2026-12/gpt/COULD_NOT_FETCH.md`), no failed downloads.
* Neon agent: 17 PDFs reported read in full, the 896-page BSD preprint partly read, 10 items not fetched (`private/research/2026-12/neon/COULD_NOT_FETCH.md`).
* Reviewed directly for this plan: the ZIB paper in full; RIFT's design, results and correctness sections; the HiGHS 1.16.1 source and pull request behind step 0; the first page of the BSD preprint. The other papers rest on the agents' summaries.
* Worth fetching by hand: the Anthropic MIPLIB announcement (behind a login) and OpenAI's posts on its agent set-up (blocked to automated fetchers).
* Read since (2026-12-21, notes in [research/MILP_FRONTIER.md](research/MILP_FRONTIER.md), addendum): arXiv 2611.37386 on automated Lagrangian relaxation (it chooses what to dualise and does not split variables, so it does not reach the parked year-block bound, H16; its bound-curve score is worth copying for lane D), and arXiv 2612.25959 on decision-diagram parallel branch-and-cut (low relevance).

## 4. Step 0: protect the baseline

| # | Item | Why | Test |
|---|---|---|---|
| 0a | Pin `highspy` below 1.16.1, or replace the `objective_bound` cutoff with an explicit objective row | HiGHS 1.16.1 resets `objective_bound` to infinity for MIP solves, with only a log warning. capopt sets it in the proof leaves and in every neighbourhood sub-MIP (`parallel.py`). This machine has 1.15.1; `pyproject.toml` allows any version from 1.11, so CI and any fresh install get 1.16.1 and lose the cutoff silently. | A unit test on a tiny enumerated instance: a leaf that cannot beat the cutoff must come back pruned under the pinned version and under the objective-row variant. |
| 0b | Restart the load sampler | It last wrote on 2026-10-21. Every timed run's load tag depends on it. | The last sample is under a minute old before any timed run. |
| 0c | Bring the status table in MASTER_PLAN.md up to date (no row for E58-E66) | Agents read it first | none |
| 0d | Then, separately, try HiGHS 1.16.x with the objective row in place | Its notes claim faster root separation; s1750's leaves never leave HiGHS's root (E39, E43) | Tier 1 on fixed leaves: nodes and simplex iterations at a fixed node cap |

## 5. The experiment queue

Each item has a first test that needs no timing, and a rule for dropping it. Expected gains are judgements.

### Lane P: the primal side (target A)

| # | Idea | Why it might work | First test (tier) | Drop if |
|---|---|---|---|---|
| P1 | **A schedule before the ramp-up ends.** Build any feasible schedule in under a second (the existing constructions) and run neighbourhood search on it while the ramp-up runs. | One stored cfads_P50 run goes from a first schedule 6% off to within 1% in 2 s; across scenarios the certified 1% lands 4-10 s after the first schedule. The constructions were parked because local search stalled on them (H10/H11), not because sub-MIP search was tried from them. Ceiling: about 45% of cold 1%. | Tier 0: from stored traces, the time from first schedule to 1% and 0.5% per scenario. Tier 1: construction time and quality, then search from it for a fixed number of sub-MIPs. | search from a 10-20% seed needs more sub-MIPs to reach 1% than the leaves need seconds |
| P2 | **Search where the schedule is still changing.** Rank projects by how much their start moved across the first few improving schedules; free those, hold the stable ones with a small exception budget. | From a paper on early-to-final solution consistency (arXiv 2608.19953); evidence there is against a different baseline, so treat as a signal to test. | Tier 0, no solver: the stored traces hold the full start vector at every improvement. Freeze at the third improvement and score how well the ranking predicts later moves, against random and against LP disagreement. | no lift over random on a held-out funding family |
| P3 | **Bigger steps when search always wins.** Grow the neighbourhood while the win rate is above about 50%. | s1750_P95: 60-85% of sub-MIPs improve, 300 s is not enough. E39 raised the size cap once (within noise on 2 seeds); the rule was never tied to the win rate. | Tier 1 on s1750_P95: objective reached per 100 sub-MIPs and per simplex iteration, at three size rules. | no improvement per unit of work |
| P4 | **Combine two schedules.** From two early schedules, enumerate balanced multi-project swaps on the projects where they differ (at most 16, two groups of 8). | Good moves need several projects to move together (the reason H10 was parked). Bounded enumeration, no new solver. | Tier 0 on stored trace pairs: count strictly better feasible combinations that no single or pair move finds. | none found on three pairs |
| P5 | **Evolve the neighbourhood selector offline** (MASTER_PLAN phase 6), on synthetic instances fitted to aggregate statistics of the real data, real scenarios held out. | One packing paper found evolution on a fitted synthetic distribution within one point of evolution on the real data, which would keep private data off external services. Evolved rules were small tie-breaking gains (1-3 points), not step changes. | Build the generator; check that capopt's time-to-1% ranking of today's options on synthetic instances matches the real ranking. | the rankings disagree |

Not re-proposed: a donor plan from a sibling envelope (E63 measured cross-envelope warm starts at 10-26 s to 1%, no better than cold), one-project local search, softer-penalty seeds, more search workers.

### Lane D: the bound side (targets B and C)

| # | Idea | Why it might work | First test (tier) | Drop if |
|---|---|---|---|---|
| D0 | **Report the KPI as a ladder** (1e-4, 3e-5, 1e-5), and decide whether 1e-5 is the bar | Table 2.2. Question Q3 in ITERATION_LOOP.md is still open. 1e-5 of the objective is about $1M of PV. | none | — |
| D1 | **Pairs that fit the funding but cannot beat the incumbent.** Reuse the dual prices from strong-branching children that the ramp-up already computes and discards, to exclude a second project's starts given the first. | Single-start reduced-cost fixing found nothing (E40); re-pricing after an anchor changes is new. The hard leaves sit only 1.2-1.5e-5 below the cutoff, so small exclusions count. | Tier 0/1, shadow only: on two hard E31 leaves and one easy one, count new implications beyond chain and single-start ones. | fewer than 5% of the remaining distance to the cutoff recovered on both hard leaves |
| D2 | **Conflict census**: pairwise funding conflicts, then triangles witnessed in three different years | The user's original idea. Expected near zero (3.1), but it costs seconds and closes the question. | Tier 0: count conflicts not implied by a single row. | zero, which is the expected result |
| D3 | **Gomory splits in the tail** | In the gap-anatomy study, the only tree that crossed the plateau to 1e-5 used strong branching plus Gomory splits (295 nodes, one scenario). It was ranked low then, behind work that is now done. | Tier 1: that study's LP tree on s2000_P50 with and without splits, at the current best cutoff; nodes to 1e-5. | no node saving on s2000_P50 |
| D4 | **The outer LP tree as proof engine, on the flat family only** | Deprioritised on CFADS evidence (E29). On s2000 the study's LP tree reached 1e-4 in about 220 nodes; the stored KPI runs already reach 1e-4 in 25 s, so the open question is only the plateau. Run after D3, since D3 decides it. | as D3 | D3 fails |
| D5 | **End-of-horizon covering cuts** | Tracker item CFADS #3(b), never tried; the final years of cfadsds_P95 have 0.12% slack. | Tier 0: count bound tightenings on the stored ramp-up leaves. | under 2% of free starts tightened |

Parked by decision (2026-10-17), evidence unchanged: a HiGHS C++ fork for an in-solve cutoff or node selection.

### Lane M: measurement and the loop itself

| # | Item | Purpose |
|---|---|---|
| M1 | A deterministic profile per run: time per phase, time to first schedule, ramp-up LP count, nodes and simplex iterations per leaf, sub-MIPs tried and won per kind, load tag | Makes section 2 a command instead of a one-off, and gives screens a measure that survives a busy machine |
| M2 | Frozen fixtures: the seven hard s2000_P50 leaves (already exported for E33), a set of ramp-up node states with their child LPs, early-schedule triples from stored traces | Tier 0 and 1 tests replay these and need no campaign |
| M3 | A machine-readable idea registry beside the tracker: hypothesis, parent, the single change, assumptions, drop rule, result, first counter-example | Stops re-proposals; lets a fresh agent pick the next item without reading 1,500 lines |

M1 and M3 exist since 2026-12-21 (E74): `progress.py runs` and `progress.py race` profile stored runs, and the registry is [`benchmarks/progress/ideas.json`](../benchmarks/progress/ideas.json), printed by `progress.py ideas --status open,testing`. A new session should start from that table.
| M4 | A validity corpus: every feasible schedule in every stored trace | Any new cut or implication must hold on all of them |

## 6. The loop

### 6.1 Four tiers of test

| Tier | What | Cost | Needs a quiet machine? |
|---|---|---|---|
| 0 | No solver: replay stored traces, count conflicts or implications, brute-force parity on tiny instances, validity corpus | seconds, 1-2 cores | no |
| 1 | Deterministic work on frozen fixtures: fixed node or sub-MIP caps, one thread per test, paired A/B then B/A; the measure is nodes, LPs and simplex iterations | 1-5 minutes, up to 4 cores at below-normal priority | no |
| 2 | Timed screen: the 3 hardest scenarios, 300 s cap, 1 seed (2 if borderline), against the calibrated noise band | 5-15 minutes, all cores | yes |
| 3 | Full scoreboard, 3 seeds; keep only if the KPI improves at least 5%, nothing is more than 20% slower, and the pack holds | about an hour, all cores | yes |

Most ideas should die at tier 0 or 1. Tiers 2 and 3 are the existing ITERATION_LOOP rules, unchanged.

Caution from the research: node counts alone can mislead (one paper's best policy used more nodes and less time), so tier 1 reports LP work as well, and timing always has the last word.

### 6.2 Roles

* **Proposer**: reads the registry and research notes, writes one hypothesis with its drop rule.
* **Implementer**: one branch or worktree per idea, change behind an option that is off by default.
* **Checker**: a fresh agent that did not write the change. It runs tiers 0 and 1 and the correctness gate, and tries to break the claim.
* **Gate**: mechanical. The tier rules above, CI green before any merge, and the two-failures rule that parks a theme.

### 6.3 Correctness rules for automated work

* A schedule from anywhere is accepted once the evaluator re-scores it.
* A bound comes only from audited code paths. Nothing parsed from a solver log, and nothing from a restricted sub-problem, ever enters the global bound.
* A new cut, implication or exclusion needs a written validity argument, brute-force parity on tiny instances (including a funding equality, an early finish, a cutoff tighter and looser than the optimum), and zero violations on the validity corpus. Until then it runs in shadow mode and only counts.

### 6.4 Running alongside the other training job

The machine has 20 logical cores and 31 GB of memory, and is shared with the user's work and another long-running training job.

* Tiers 0 and 1 run at any time, capped at 4-6 cores, below normal priority. Their measures do not depend on wall-clock time.
* Tiers 2 and 3 run only when the load gate is open (outside load at most 2 cores, sampler alive), and contended runs are discarded and rerun, as now.
* The loop never stops or kills another job. If the gate stays closed, timed tests queue.
* Open choice for the user: a fixed nightly window in which the other job is paused, or timed tests only when the gate happens to open.

### 6.5 What "24/7" should mean here

A queue, not a swarm. One idea moves through tiers 0 and 1 at a time on a few cores; survivors wait for a quiet window. The research is clear that large agent counts bought coverage of hard open instances, not speed on tractable ones, and the cost is paid in tokens.

## 7. Order of work

1. Step 0 (0a-0c).
2. M1, M2 and M4, so every later test is a command.
3. Tier 0 on P1, P2, P4 and D2: all four use stored data only.
4. Whichever of P1 and P2 survives goes to tier 1, then tier 2. P3 on s1750_P95 in parallel at tier 1.
5. D0 decision, then D1 and D3 at tier 1.
6. P5 (the offline evolution loop) once M1-M3 exist, since it needs the cheap scorer.

## 8. Decisions (user, 2026-12-20)

1. **Scope: the entire stack.** Every funding family counts: the flat envelopes including the s1500 pair (set aside in October, back in scope now), CFADS, and CFADS after debt service. The scoreboard is 12 scenarios.
2. **No single gap is "the" bar.** Track the whole ladder (1%, 0.5%, 1e-3, 1e-4, 1e-5) so the trade-off between speed and certified quality stays visible. Beating COPT's logged time at 1e-5 and being fast at the looser gaps are both wins.
3. **COPT cannot be re-run**: its evaluation licence has expired. COPT's logged times stay the fixed reference for the scenarios that have one.
4. **Core sharing**: the machine is shared with another agent's training job. This loop messages that agent only when it needs the cores for timed runs (tiers 2 and 3), and waits to be told the CPU is free. Tiers 0 and 1 need no coordination.
5. **External models may be used for the offline evolution step (P5)** on synthetic instances fitted to aggregate statistics. Nothing from `private/` leaves the machine.
6. **Run autonomously**: chain the steps, re-rank after each result, and track progress over time in [PROGRESS.md](PROGRESS.md).

## 9. Honest odds

* Cold 1%: a third off looks likely if P1 holds up; half needs P1 and one of P2-P4.
* Cold 0.5%: uncertain; depends on P2-P4.
* s1750_P95: P3 is a real lead, no more.
* Flat-family proofs at 1e-5: no method in hand. D1 and D3 are diagnostics that could each come back empty.
* Nothing here has been measured. Section 2 is measurement of what exists; sections 5-7 are hypotheses.
