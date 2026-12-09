# Dejima-web v0.9.1

A prototype of a generic platform that exposes existing applications (file systems, web UIs, APIs) as
**Relational Views** and propagates updates between applications according to correspondences defined in SQL.

- Design specification: [`DEJIMA_DESIGN.md`](DEJIMA_DESIGN.md) (design specification v0.2; corresponds to this implementation)
- Implementation status, design decisions, test results, open issues: [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) (current state and the list of open issues: §10)
- Operations and safety: [`docs/operations.md`](docs/operations.md), [`docs/security.md`](docs/security.md); survey of the real sites' structures: [`docs/ui-discovery.md`](docs/ui-discovery.md)

## Demo video

[![Dejima-web v0.9 demo: Dropbox -> CLE (click to play)](docs/media/Dejima_web_Demo_v09_poster.png)](docs/media/Dejima_web_Demo_v09.mp4)

[`docs/media/Dejima_web_Demo_v09.mp4`](docs/media/Dejima_web_Demo_v09.mp4) (2 min 22 s, Japanese narration and subtitles):
the research overview, then the daily Dropbox -> CLE synchronization with `make`: raising the lecture range from 9 to 10
plans exactly one insert (lecture 10, hidden from students), the approved plan is applied and verified, and the rerun is a NOOP.
The screens are reconstructions of the actual operation (not recordings of the real sites), and the narration is
AI-synthesized speech (OpenAI TTS), as stated in the video.

## Research goal

Data of individuals and organizations is scattered over many systems, including web applications without APIs.
Dejima treats each system as a **declaratively defined Relational View** and describes the correspondences between
systems in SQL, aiming to synchronize and integrate data **without writing application-specific code**.

- Application-specific processing is confined to View definitions (RVDL) and the adapters generated from them. The generic core contains no application-specific processing.
- LLMs are used to generate and maintain View definitions and adapters; ordinary update propagation is executed by deterministic programs.
- Updates to real systems are verified by a dry-run (plan), and only approved plans are executed.
- Credentials and personal data stay local; they are passed neither to shared folders nor to LLMs.

## Architecture

```
 [existing app]                [Relational View]             [SQL]                  [Relational View]        [existing app]
 Filesystem / Web UI  --read-->  base view  --derived view (SQL)-->  flow mapping (SQL)  -->  target view  --write--> Web UI
                      (driver +                (delta-maintained by        plan (dry-run)          (adapter: generated)
                       locator manifest)        algebraic IVM)             approve -> apply
```

| Layer | Contents |
|---|---|
| RVDL (`configs/views/*.yaml`) | schema, primary key, scope, read plan, write plan (insert/update/delete, stages and compensation), completeness checks, sensitivity |
| locator manifest (`configs/selectors/*.yaml`) | elements of web UIs (role+name / label / css). An operation that uses an unresolved locator is BLOCKED |
| code generation (`src/dejima/compiler.py`) | generates adapters (`generated/*.py`) from View definitions. Not edited by hand |
| drivers (`src/dejima/drivers`) | filesystem, csv, browser (Playwright), view (derived views), mock |
| derived views / IVM (`ivm.py`, `sqlalg.py`, `zset.py`) | derives ΔV automatically by SQL -> relational algebra -> delta rules over Z-sets (no partition key needs to be declared). Unsupported SQL is detected and falls back to the partition method / full recomputation. Changes of view definitions / parameters are maintained as query deltas |
| dependency graph / sync (`dag.py`, `sync.py`, `Makefile`) | views and flows as a DAG; `sync` = plan -> NOOP, or approval -> apply -> verify; `make <flow>` |
| update propagation (`planner.py`, `executor.py`) | compares the desired state given by the flow's SQL mapping with the target (per-key decision table), plan (dry-run), apply with approval, pending keys |
| recovery and compensation (`runtime.py`, `store.py`) | stage journal, resumption, manual resolution of UNKNOWN operations, compensation of PARTIAL operations, reconciliation of unsettled writes |
| state (`%LOCALAPPDATA%\dejima`) | state.db (materializations, baselines, bindings, journal, plans, IVM operator states), browser profile, logs, `params.yaml`. Locations inside shared folders are refused |

## Main features

- **Relational View definition language (RVDL)** with JSON Schemas (`schemas/`) and static checking of definitions (`validate`).
- **Automatic generation of adapters** (`compile`). Read and write procedures are generated from the declarations.
- **Derived Views**: derived from other views with `read.driver: view` and SQL (chains of several levels are allowed).
- **Incremental View Maintenance**:
  - algebraic IVM (default): delta rules for Selection, Projection, Join, Left Join, Group-by / Aggregation, Distinct, UNION ALL and scalar subqueries (decorrelated). Insert / delete / update are handled uniformly as Z-sets with multiplicities.
  - the partition method (by an `incremental.partition_by` declaration; for comparison and fallback) and full recomputation. Selected with `--ivm algebraic|partition|full`.
  - delta acquisition of base views: snapshot comparison, `stat` (skips re-hashing files by size and mtime), `changes` (change logs).
- **Incremental View Definition Maintenance** (v0.9): the definition a view was computed with is kept; a change of a selection condition (SQL literal or parameter, e.g. `lecture_no <= 9` -> `<= 10`) is propagated as a *query delta* computed from the old and new condition (only the rows that enter or leave), also together with data deltas. Other definition changes are detected and rebuilt safely from the materialized inputs. Each view compares its own definition, so the cascade stops where the result did not change.
- **Make-like synchronization** (v0.9): `dejima sync --flow <flow>` / `make <flow>`: change detection along the dependency DAG (data, definition, parameters, upstream deltas) -> NOOP when nothing is pending, else plan -> explicit approval -> apply -> verify. Unpropagated deltas are persisted (pending keys, a per-version change log); a failed run is resumed by the next `sync`.
- **Update Propagation**: plan (dry-run, no writes) -> approval (plan hash) -> apply. Delta propagation (only changed keys are processed; the target is not read when nothing is pending), holds (with reasons), conflict detection, a production gate (`production_enabled`).
- **Verified Initialization** (`init-delta`): records as propagated only the keys confirmed to match the target.
- **Compensation / Recovery**: a journal of multi-stage writes (stages), resumption after failures, compensation, resolution of UNKNOWN operations.
- **Protection of sensitive data**: values of `safety.sensitive` views are not printed to the console but written to local logs.

## Installation (Windows / PowerShell)

Prerequisite: Python 3.12 (`py -3.12`). The repository may be placed in a shared folder, but the venv and the runtime state are created outside it.

```powershell
git clone https://github.com/OnizukaLab/Dejima-web.git
cd Dejima-web
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1   # creates %LOCALAPPDATA%\dejima\venv and installs the dependencies and Chromium
```

Dependencies are pinned in `requirements.lock` (pydantic, PyYAML, Jinja2, playwright, pytest).
Machine-specific parameters (e.g. the lecture-materials folder `MATERIALS_ROOT`) go into `%LOCALAPPDATA%\dejima\params.yaml`
(shareable non-secret defaults are in `configs/params.defaults.yaml`; environment variables `DEJIMA_PARAM_<NAME>` also override them).

## Usage

Where script execution is disabled, run `powershell -ExecutionPolicy Bypass -File .\scripts\dejima.ps1 <subcommand>`.

```powershell
.\scripts\dejima.ps1 --version
.\scripts\dejima.ps1 validate                       # check the definitions (lists BLOCKED reads / writes)
.\scripts\dejima.ps1 compile                        # regenerate generated/
.\scripts\dejima.ps1 pull --view fs_materials       # read only
.\scripts\dejima.ps1 refresh --view published_materials   # maintain incrementally and show the delta (--full: read everything, recompute everything)
.\scripts\dejima.ps1 ivm-check --view published_materials # check that the incrementally maintained result = the full recomputation
.\scripts\dejima.ps1 sync --flow fs_to_cle          # make-like: NOOP, or show the plan -> approve (y/N) -> apply -> verify
.\scripts\dejima.ps1 sync --flow fs_to_cle --dry-run   # plan only
.\scripts\dejima.ps1 status --flow fs_to_cle        # dependency graph, definition / parameter changes, pending keys
.\scripts\dejima.ps1 plan --flow fs_to_cle          # dry-run: reads and the delta only; writes nothing
.\scripts\dejima.ps1 apply --plan <PLAN_ID> --approve <first 8+ characters of the plan_hash>
.\scripts\dejima.ps1 init-delta --flow fs_to_cle    # verified initialization
.\scripts\dejima.ps1 resolve --op <OP_ID> --native-id <ID>        # manual resolution of an UNKNOWN operation
.\scripts\dejima.ps1 compensate --op <OP_ID> --approve <first 8 characters of the OP_ID>
.\scripts\dejima.ps1 discover --view cle_lectures   # headed browser for signing in and surveying structures
.\scripts\dejima.ps1 credentials set --name <NAME>  # store an ID / password for automatic sign-in in the OS credential store (interactive input only)
.\scripts\dejima.ps1 --ivm partition plan --flow cle_to_koan     # choose the IVM method (default: algebraic)
.\scripts\dejima.ps1 --reveal plan --flow cle_to_koan            # only on your own machine: show the values of sensitive views
.\scripts\test.ps1 -q                               # tests
```

With GNU make installed, `make fs_to_cle` runs `sync` for that flow (every flow in `configs/flows` is a target;
`make plan-<flow>`, `make status`, `make validate`, `make test`; non-interactive approval: `make <flow> APPROVE=<plan-hash prefix>`).

For operations involving `safety.sensitive: true` views (the grade-related ones), student IDs, grades and error details are
not printed to the console but written to `%LOCALAPPDATA%\dejima\logs\`. Run grade pulls/plans on your own machine and do not
pass them into conversations with AI assistants.

## Applications

| flow | Contents | Status (v0.9) |
|---|---|---|
| `fs_to_cle` | the lecture-materials folder in Dropbox (`fs_materials`) -> derived view `published_materials` (latest version of each lecture, up to the lectures published so far) -> the lecture-materials Document of each lecture in CLE (Blackboard Ultra) (`cle_lecture_docs`). Insertion and replacement of versions | insertion and replacement executed on the real site |
| `cle_to_koan` | the CLE gradebook (`cle_grades`) and gradable-item list (`cle_gradable_items`) -> derived views `exercise_columns` and `final_grades` (conversion to a 100-point scale; ungraded etc. are held) -> grade entry in KOAN (`koan_grades`), **temporary save** (`一時保存`) only | temporary save executed on the real site. Finalization (`確定`) is forbidden (its locators are declared forbidden) |

A fictional application (CSV catalog -> library system, `tests/fixtures/fictional`) verifies that a new application can be added without changing the core.

### Adding a new application

1. Write the schema / scope / read steps / write steps in `configs/views/<name>.yaml`.
2. For a web UI, write the locators in `configs/selectors/<app>.yaml` (unconfirmed ones as `status: unresolved`).
3. Write the SQL mapping and the policy in `configs/flows/<flow>.yaml`.
4. `validate` -> `compile` -> `plan`. No change to the core (`src/dejima`) is needed.

## Tests

```powershell
.\scripts\test.ps1 -q
```

- Unit: DSL, code generation, SQL types, CLI, genericity (no application-specific names in the core), algebraic IVM (delta computation = full recomputation over random change sequences), query deltas (definition change + data change = evaluation of the new definition).
- Integration: end-to-end tests on mocks that reproduce the structures of the real sites (`tests/fixtures/mock_real.py`), IVM, recovery and compensation, automatic sign-in, the fictional application, make-like `sync` (file added / modified, published range raised, simultaneous data and definition changes, multi-level chains, no-effect definition changes, NOOP, resumption).
- **Results: v0.9.1: 284 passed, 2 skipped (2026-12-08, Windows 11, Python 3.12.10). v0.9: 283 passed, 2 skipped. v0.8: 237 passed, 2 skipped (2026-12-07, Windows 11, Python 3.12.10). v0.8.1 (English documentation only): unit tests 93 passed.**

## Current limitations

- Developed and verified on Windows (PowerShell, `%LOCALAPPDATA%`, the OS credential store).
- One-way propagation only. Bidirectional synchronization and propagation of deletions are out of scope.
- Aggregation in the algebraic IVM re-aggregates the affected groups (updates by adding/subtracting COUNT/SUM are not implemented). RIGHT/FULL joins, EXISTS/IN subqueries, non-equality correlated subqueries, window functions, LIMIT and UNION (with duplicate elimination) are unsupported (detected, with fallback). No performance evaluation yet.
- CLE does not expose files' sha256 (treated as asserted).
- No operation for resolving conflicts (concurrent / target_missing) yet (aligned by hand).
- Details: `IMPLEMENTATION_STATUS.md` §10.
