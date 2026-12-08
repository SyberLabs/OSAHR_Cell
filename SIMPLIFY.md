# Simplification pass

Branch `claude/nice-sagan-aqw29m`, base `main` at 7293e27.

## Before / after

| Metric | Before | After |
|---|---|---|
| Code LOC (`git ls-files '*.py' \| xargs cat \| wc -l`) | 35,437 | 33,143 (1.07x smaller) |
| Python files | 222 | 218 |
| Functions (lizard) | 1,613 | 1,526 |
| Decision points (lizard, sum of CCN-1 over all tracked `.py`) | 4,088 | 3,749 |
| Functions over CC 10 | 95 | 95 |
| Highest single-function CC | 140 (`restore_runtime`) | 33 (`OccurrenceIndex.refresh`) |
| `mypy --strict osahr` errors | 44 | 0 |

Per area: `osahr/` 8,282 -> 7,989; `liquid-osahr-experiment-02b` 3,938 -> 2,175;
`liquid-osahr-experiment-02a` 2,792 -> 2,518; `grokcell/grokcell` 3,866 -> 3,889.

**The 2-4x target was not reached (1.07x).** About 14k of the 33k lines are frozen research
records (experiments 01-06, osahr-6g): their scripts produce the cited CSV/JSON results, some
files are byte-pinned by `liquid-osahr-experiment-06/artifacts/FROZEN.json` and
`grokcell/tests/repair_contracts/SHA256SUMS.txt`, and 02B pickles reference
`liquid_osahr02b.field` by module path. Another ~5k lines are tests. The kernel (`osahr/`,
8k) implements three schedulers and three matchers that are documented features and test
oracles of each other. A 2x cut needs owner decisions on the list under "Remaining work".

## Abstractions questioned

- 02B's private copies of 02A/01 modules (`liquid_base.py`, `field.py`, `hybrid.py`, `twin.py`): **collapsed**. 02B now imports 02A/01; `field.py` stays as a 1-line shim so the 02B pickles still load.
- 02B `data.py`, `training.py`, `counterfactual.py`: **deleted** (no caller, no test, no cited output).
- 02A `analyze_counterfactual_release.py`: **deleted**; `analyze_counterfactual_full.py` takes the input file as an optional argument instead.
- Kernel extras with no caller (`ExponentialTrace`, `EligibilityTrace`, `RobbinsMonro`, `AttributeSum`, `export_audit_log`, `CausalTrace.descendants`, `Runtime.run_until`, `IdAllocator.allocate`, `OccurrenceIndex.invalidate_rule`, grokcell `current_suite_hash`): **deleted**.
- Hand-rolled "finite, non-negative, not bool" checks repeated across validators: **collapsed** into `osahr/checks.py` (3 TypeGuard predicates).
- `restore_runtime` (CC 140) and `validate_pending_event` (CC 78): **split** into one check per snapshot section; scheduler-specific provenance checks are a dict keyed by `SchedulerKind`.
- `RuntimeConfig.__post_init__`: **table-driven** (`_POSITIVE_INTS`, `_NONNEGATIVE_INTS`, `_CHOICES`); `invalid_hazard_policy` and `matcher_backend` are `Literal` types.
- `MetaParameter.validate`: **table-driven** (`_META_TYPES`).
- `rewrite.apply`, `compose_structural`: **split**; boundary effects use `match` + `assert_never`.
- GrokCell bus `classify`: **typed**: `Status` Literal union, `Proposal` frozen dataclass, uncertain outcomes in lookup tables.
- `repair_guard.validate_module`, `repair_experiment.Episode._run`: **split** per gate.
- Three schedulers (direct SSA, next reaction, thinning): **kept**, documented features with cross-checking tests.
- Three matchers (exhaustive, indexed, incremental): **kept**, the exhaustive matcher is the oracle the others are tested against.
- `compose_structural` public API: kept in round 1; **deleted** in round 2 (owner decision).
- Experiment packages 01-06 and osahr-6g: kept in round 1; **archived** in round 2 (owner decision).

## Complexity report

| Function | Before | After |
|---|---|---|
| `osahr/snapshot_restore.py` `restore_runtime` | 140 | max 15 (`_check_header`) |
| `osahr/pending_validation.py` `validate_pending_event` | 78 | max 21 (`_well_formed`) |
| `osahr/composition.py` `compose_structural` | 58 | max 11 (`_compose_rules`) |
| `grokcell/bus.py` `classify` | 42 | 7 |
| `osahr/rewrite.py` `apply` | 42 | max 15 (`_rewrite_graph`) |
| `grokcell/repair_experiment.py` `_run` | 36 | 12 |
| `grokcell/repair_guard.py` `validate_module` | 35 | 9 |
| `osahr/model.py` `RuntimeConfig.__post_init__` | 31 | 17 |
| `osahr/schedulers.py` `NextReactionScheduler.restore` | 25 | 23 (fewer lines, same checks) |
| `liquid_osahr02b/field.py` `graph_view` (copy of 02A) | 25 | deleted |

Extracted: `osahr/checks.py` predicates; per-section snapshot checks; per-scheduler pending checks;
`_anchor_bindings` (replaces duplicated vertex/edge loops in `incremental.py`).

## Lint and type gates

`pyproject.toml` now configures ruff (F, E, W, B, SIM, RET, PIE, UP, ANN, C901 max 8, PLR0911 max
4, PLR0912 max 8, PLR0913 max 4, PLR0915 max 30) and `mypy --strict` for `osahr/`.
`tests/test_lint.py` runs both inside `python -m pytest`, so the existing test command is the
check command. Tests are exempt from the size rules only. Experiments, `osahr-6g`,
`ontology-kernel` and the pinned GrokCell contracts are excluded (frozen records).

## Verified

| Command (from repo root unless noted) | Before | After |
|---|---|---|
| `python -m pytest` | 167 passed | 169 passed (167 + 2 new lint gates) |
| `cd grokcell && python -m pytest tests` | 132 passed | 132 passed |
| `python -m pytest` in experiment 01 / 03 / 04 / 05 / 06 | 14 / 11 / 3 / 12 / 27 passed | 14 / 11 / 3 / 12 / 27 passed |
| `python -m pytest` in experiment 02A | 16 passed, 1 failed | 16 passed, 1 failed (same test) |
| `python -m pytest` in experiment 02B | 23 passed, 1 failed | 23 passed, 1 failed (same test) |
| `PYTHONPATH=grokcell:. python -m pytest ontology-kernel/test_profile.py` | 29 passed | 29 passed |
| `ruff check .` / `mypy` | not configured | pass / pass |
| Seeded 02A and 02B counterfactual runs (metrics + final state hash), before vs after | - | identical output for 02A and 02B |

The 02A and 02B failures (`Snapshot model hash differs`) fail the same way on `main`.
The frozen 02B confirmatory CSV hashes already did not reproduce on `main` (the kernel moved on
after they were recorded), so equivalence was checked as before-vs-after on seeded runs.
Not verified: long experiment runs and the live GrokCell repair run (needs a model endpoint).

Behavior changes: the deleted kernel APIs listed above; next-reaction snapshot restore now
rejects `bool` values in numeric channel fields (they were accepted before).

## Round 2 (2026-12-07, owner-approved cuts)

The owner approved every cut listed under "Remaining work" below.

| Metric (same commands as above) | Round 1 end | Round 2 end | Original baseline |
|---|---|---|---|
| Code LOC | 33,143 | 20,129 (1.65x smaller) | 35,437 (1.76x smaller cumulative) |
| Python files | 218 | 119 | 222 |
| Functions (lizard) | 1,526 | 977 | 1,613 |
| Decision points | 3,749 | 2,538 | 4,088 |
| Functions over CC 10 | 95 | 70 | 95 |

Cuts:

- **Experiments 01-06 and osahr-6g archived** (-12,677 Python lines, -46k lines in all). Archive
  point: commit `7293e278ef30047b780a91ec56301395c0119805`, the `main` commit every experiment report
  was produced on. It holds each experiment's code, artifacts, `FROZEN.json`/SHA256 and
  pre-registration files unchanged, and it stays in `main`'s history. Annotated tag
  `archive/experiments-2026-12-07` points at it; this session's git proxy refused the tag push
  (HTTP 403), so the owner must push it (see the PR). README and `ontology-kernel/RESEARCH.md` links
  now point at that commit.
- **Kept on purpose:** the Experiment 05/06 files `workbench/` reads. `FROZEN.json` pins their bytes
  (`osahr_cell/{protocol,vault,junction,anlf,brain,mcp_tools}.py`, `liquid_osahr05/claims.py`, vault
  concepts), plus `analysis.json`, `freeze.py`, `claims_bridge.py` and the package `__init__`s.
  Moving or editing any of them makes the workbench refuse every packet.
- **Merge 04/05 `simulate.py`, merge 01 `run_osahr_release*.py`, drop 02A
  `analyze_counterfactual.py`:** subsumed by the archive. All copies left the tree; merging them
  would have changed code inside a frozen record.
- **`compose_structural` and `Wire` deleted** (`osahr/composition.py`, -262 lines) with its three
  tests (-72). Nothing outside this repo imports it (`cross-platform` ships its own copy).

Reproducibility: every result the README or `ontology-kernel/RESEARCH.md` still cites (6G, 01, 02A,
02B, 03, 04, 05, 06) reproduces from commit `7293e27` with the commands in that experiment's README
there. The tree at that commit is the one the reports were produced on, so archiving changed no
input to any cited result. Known caveat carried over from round 1 (true on `main` before any cut):
at `7293e27` the 02A and 02B suites each have one failing test (`Snapshot model hash differs`) and
the 02B confirmatory CSV hashes do not reproduce byte-for-byte; the other experiment suites pass. Experiment 06's corpus is also still checked on every `python -m pytest` through
the workbench's freeze and checksum tests.

Verified after round 2: `python -m pytest` 166 passed (169 - 3 composition tests, includes the
ruff and `mypy --strict` gates); `cd grokcell && python -m pytest tests` 132 passed;
`PYTHONPATH=grokcell:. python -m pytest ontology-kernel/test_profile.py` 29 passed;
`require_freeze()` on the kept Experiment 06 files passes.

Removed URLs: none (this repo serves no pages). Links into the removed directories now 404 on
`main`; the README links point at the archive commit instead.

## Remaining work

- Product calls (size in lines): none listed after round 2.
- Hotspots: `OccurrenceIndex.refresh` 33, `verify_terminal` 30, `runner._capture` 27,
  `canonicalize` 27, `Hypergraph.validate` 25, `NextReactionScheduler.restore` 23,
  `incremental.update_rule` 22, `authoritative_rule_match` 22.
- Lint ratchet: the files under "Legacy ratchet" in `[tool.ruff.lint.per-file-ignores]`
  (41 files, mostly C901/PLR size rules in `osahr/` and `grokcell/`, ANN in older tests). Remove
  a code when its file is refactored; never add one.

## Round 3 (2026-12-08)

Collapse structure only; no feature removed. The workbench's FROZEN-pinned files are untouched
(no change under `liquid-osahr-experiment-05/`, `liquid-osahr-experiment-06/` or `workbench/`).

| Collapse | Lines removed |
|---|---:|
| GrokCell tests: five private copies of the `forge.propose` `bus.post` call, two of the runner-scored fidelity store and two of the JSON-RPC request builder became `propose`, `scored` and `mcp_request` in `tests/support.py`; twelve inline `bus.post` literals use `propose` too | 230 |
| `NextReactionScheduler`: `initialize` and `sync` built new channels with the same 15 lines; now one `_birth()` (same stream names, same sorted order) | 7 |

| Metric (same commands as above) | Round 2 end | Round 3 end | Original baseline |
|---|---|---|---|
| Code LOC | 20,129 | 19,892 | 35,437 (**1.78x** smaller cumulative) |
| Functions (lizard) | 977 | 974 | 1,613 |
| Decision points | 2,538 | 2,530 | 4,088 |
| Functions over CC 10 | 70 | 70 | 95 |

Duplicate scan (`jscpd --min-lines 6` over all code and tests): 178 duplicated lines left, none a
whole module. Verified: `python -m pytest` 166 passed (includes the ruff and `mypy --strict` gates and
the Experiment 06 freeze checks); `cd grokcell && python -m pytest tests` 132 passed;
`PYTHONPATH=grokcell:. python -m pytest ontology-kernel/test_profile.py` 29 passed.

**Still short of 2x (17,719 lines).** The kernel's three schedulers and three matchers are documented
features that test each other. Feature candidates for the owner, with sizes:

| Candidate | Lines |
|---|---:|
| GrokCell repair experiment (`repair_*.py`, `test_repair_offline.py`, repair contracts) | 1,475 |
| Benchmarks (`benchmarks/`, `tests/test_ontology_benchmark.py`) | 744 |
| `ontology-kernel/` admission-profile prototype | 536 |
| Indexed matcher (`osahr/indexed_matcher.py` + `tests/test_indexed_matcher.py`) | 413 |
| `examples/adaptive_signal.py` | 242 |

The first three together give 17,137 lines (2.07x).
