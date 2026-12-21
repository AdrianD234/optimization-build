# Solver and method review, December 2026

**Date:** 2026-12-22. **Question:** which solvers or mathematical techniques that this repository has not tried are worth pursuing? It adds to [MILP_FRONTIER.md](MILP_FRONTIER.md), [HYBRID_AND_CROSSFIELD.md](HYBRID_AND_CROSSFIELD.md) and [GAP_ANATOMY_AND_DISJUNCTIONS.md](GAP_ANATOMY_AND_DISJUNCTIONS.md); anything settled there is not repeated.

| # | Lead | New here? | Evidence | Verdict |
|---|---|---|---|---|
| 1 | **LP diving on the pulse twin** | yes | Measured here, all 12 scenarios (E79): within 1% of the root bound on 8 of 12 in 0.4-6 CPU s per dive | Built as `lp_dives`, awaiting the timed screen |
| 2 | **Dantzig-Wolfe block cuts**, one per block of years, strengthened | the per-block form is new; one combined cut was tried (GAP_ANATOMY 3.3) | Chen, Günlük, Lodi 2025: on hard temporal knapsacks 23 of 30 solved against 19 for Gurobi | Probe for the 1e-5 proof only |
| 3 | **A pool of different good schedules** rather than one incumbent | partly (crossover, E71) | ReXi, Sept 2026: removing solution exchange costs 37% in primal integral, removing bound exchange 10% | Covered by `lns_cross`; dives would feed it |
| 4 | **cuOpt on the GPU** | yes | Mittelmann's MIPfeas, 23 Nov 2026: best early solutions among open solvers, weak proofs | Hold: needs WSL2, beta, no solution import found |
| 5 | **HiGHS 1.16** (parallel tree on by default) | no (S0d) | Release notes; it ignores `objective_bound` | Unchanged: needs the cutoff as a row |
| 6 | **Dominance / pruning moves** | yes | Measured here (E80): no dominated pair in 80 leaves | Dropped |

## Notes

**2. Dantzig-Wolfe cuts.** [Recovering Dantzig-Wolfe Bounds by Cutting Planes](https://arxiv.org/abs/2301.13149), Operations Research 73(2). Tables 4, 5 and 12 read directly.

* October's test added the block bound as **one** dense objective cut: 54.5% of the root gap closed, no smaller tree. The paper explains why. One objective cut makes the LP massively dual degenerate, and Gurobi with that cut solved 0 of 30 temporal knapsacks.
* One cut per block, with strengthened coefficients, solved 23 of 30 (blocks of 64 constraints) against 19 for plain Gurobi, with average times of 264, 160 and 212 s against 360, 232 and 296 s. Unstrengthened block cuts were worse than plain Gurobi (8 of 30).
* **The catch**: making those cuts took 643-793 s per instance, and the solve times exclude it. Our whole proof runs take 135-500 s. It pays here only with far fewer, larger blocks (two blocks gave the 54.5%), solved in parallel.
* First test: per-block cuts for years 4-16 and 20-30, one core, then nodes and iterations of fixed leaves with and without. Drop it if the leaves do under 20% less work.

**3. Exchange.** [Race, Exchange, Improve](https://arxiv.org/abs/2609.05954) (Mexi and Rehfeldt, ZIB): 10 threads, 233 MIPLIB instances. Its design (racing, a shared pool, one local search and one LNS worker) is close to capopt's. No code link found.

**4. cuOpt.** Apache 2.0; [Linux, or Windows through WSL2](https://github.com/NVIDIA/cuopt); MIP still beta. On [MIPfeas](https://plato.asu.edu/ftp/mipfeas.html) (600 s) its shifted mean primal integral is 0.0088 against 0.0336 for HiGHS 1.16 and 0.0168 for concurrent SCIP 11; it proves 82 of 233 optimal against HiGHS's 140. The test machine was an NVIDIA DGX Spark, not a desktop card. If the dives time well, the gap cuOpt would fill is mostly gone.

**6. Pruning moves.** Salvagnin's thesis, chapter 2, read directly: hard single knapsacks 23 times faster (geometric means 98.8 s to 6.0 s give 16 times), network loading 4 times, MIPLIB 2003 "seldom generated".

**Searched without a useful find:** a 2025-26 exact method for cumulative-budget NPV scheduling; new cuts for open-pit scheduling proven to optimality; multi-row Fenchel cuts with computational results. One search each, so absence is weak evidence. The diving paper by Sadykov et al. (INFORMS JoC 2019) could only be read as an abstract.
