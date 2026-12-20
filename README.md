# Dejima-web v0.9.1

A prototype of a generic platform that exposes existing applications (file systems, web UIs, APIs) as
**Relational Views** and propagates updates between applications according to correspondences defined in SQL.

## Research Goal

**Background.** The data of individuals and organizations is scattered over many systems: file storage, messaging,
learning-management and administrative systems, often web applications without APIs. Current tool integration, including
LLM-based assistants, is mostly **read-only**: it collects information from several tools and combines it, but carrying the
result back into other systems (registering a document, entering grades, fixing a record) is still done by hand.

**Problem.** Propagating updates between existing applications is hard because each application has its own UI or API,
changes arrive continuously in both data and in the conditions that select the data, and every write to a real system must
be safe: no duplicates, no unintended changes, and a way to recover when a multi-step operation fails.

**Approach.** Dejima-web extends read-only data integration to **update propagation through relational views**:

- each application is exposed as a declaratively defined relational view, with read and write procedures, through adapters
  generated from the definition;
- correspondences between applications are SQL views composed in several layers;
- changes of data *and* of view definitions are maintained incrementally as deltas and translated into updates of the
  target application, with planning, approval, verification and recovery.

## Demo Videos

[Open the video player](https://onizukalab.github.io/Dejima-web/) — watch in the browser, with captions, chapter navigation and MP4 download.

| Language | Video | Narration | Captions |
| --- | --- | --- | --- |
| English | [▶ Watch in English](https://onizukalab.github.io/Dejima-web/en.html) | [English transcript](docs/demo/narration_en.md) | [English SRT](docs/media/Dejima_web_Demo_v09_EN.srt) |
| Japanese | [▶ Watch in Japanese](https://onizukalab.github.io/Dejima-web/ja.html) | [Japanese transcript](docs/demo/narration_ja.md) | [Japanese SRT](docs/media/Dejima_web_Demo_v09.srt) |

The video presents the research overview and the daily Dropbox -> CLE synchronization with `make`: raising the lecture
range from 9 to 10 plans exactly one insert (lecture 10, hidden from students), the approved plan is applied and verified,
and the rerun is a NOOP. English edition: 2 min 49 s, 1920 × 1080, English slides, narration and captions (CLE and file
names shown in English translation). Japanese edition: 2 min 22 s, 1280 × 720. The narration is AI-synthesized speech and
the screens are reconstructions of the actual operation, as stated in the videos.

## Key Technical Contributions

1. **Declarative Read/Write Relational Views.** Expose heterogeneous applications, including file systems, web UIs, and APIs, as relational views. Define read interfaces using SQL and data extraction procedures, and write interfaces using declarative update procedures. Automatically generate adapters from the Relational View Definition Language (RVDL).

2. **Composable SQL-based View Definitions.** Construct application-independent data integration pipelines by composing multiple layers of SQL-defined relational views. Manage dependencies as a DAG, separating data transformation logic from application-specific operations.

3. **Algebraic Incremental View Maintenance.** Automatically derive delta rules from SQL definitions using relational algebra and signed multisets (Z-sets). Propagate insertions, deletions, and updates incrementally through multiple view layers, including joins and aggregations, and translate the resulting deltas into target update operations.

4. **Incremental Maintenance of View Definition Changes.** Incrementally maintain views under changes to selection predicates and parameters, as well as changes to source data. Derive query deltas from the old and new definitions and propagate their effects through dependent views without full query recomputation for supported changes.

5. **Dependency-driven and Recoverable Update Propagation.** Provide make-like synchronization driven by changes in source data, view definitions, and parameters. Persist pending updates and execution histories to support no-op detection, conflict detection, approval, verification, recovery, and compensation.

## Architecture

```
 [existing app]                [Relational View]             [SQL]                  [Relational View]        [existing app]
 Filesystem / Web UI  --read-->  base view  --derived view (SQL)-->  flow mapping (SQL)  -->  target view  --write--> Web UI
                      (driver +                (delta-maintained by        plan (dry-run)          (adapter: generated)
                       locator manifest)        algebraic IVM)             approve -> apply
```

Update propagation is executed deterministically without requiring LLM inference at runtime.
Application-specific processing is confined to View definitions (RVDL), locator manifests and flow mappings, and to the
adapters that the compiler generates from them; the generic core (`src/dejima`) contains none. View definitions are
written by developers (an LLM coding assistant can help draft them during development); Dejima-web itself has no built-in
LLM-based generation of definitions.

| Component | Role |
|---|---|
| RVDL (`configs/views/*.yaml`, JSON Schemas in `schemas/`) | schema, primary key, scope, read plan, write plan (stages and compensation), completeness checks, sensitivity. Checked statically by `validate` |
| locator manifest (`configs/selectors/*.yaml`) | elements of web UIs (role+name / label / css). An operation that uses an unresolved locator is BLOCKED; `forbidden` locators (e.g. grade finalization) make a definition a compile error |
| code generation (`src/dejima/compiler.py`) | generates adapters (`generated/*.py`) from View definitions (`compile`). Not edited by hand |
| drivers (`src/dejima/drivers`) | filesystem, csv, browser (Playwright), view (derived views), mock. Base-view deltas by snapshot comparison, `stat` (size and mtime) or `changes` (change logs) |
| derived views / IVM (`ivm.py`, `sqlalg.py`, `zset.py`) | SQL -> relational algebra -> delta rules over Z-sets. Unsupported SQL is detected and falls back to the partition method (`incremental.partition_by`) or full recomputation (`--ivm algebraic\|partition\|full`). Selection-condition changes are maintained as query deltas; other definition changes are rebuilt from the materialized inputs |
| dependency graph / sync (`dag.py`, `sync.py`, `Makefile`) | views and flows as a DAG; `sync` / `make <flow>` detects changes of data, definitions, parameters and upstream deltas -> NOOP (without reading the target), or plan -> approval -> apply -> verify. Pending keys and a per-version change log are persisted; a failed run is resumed by the next `sync` |
| update propagation (`planner.py`, `executor.py`) | compares the desired state given by the flow's SQL mapping with the target by a per-key decision table: inserts and updates, holds (with reasons), conflicts (concurrent, initial adoption, unmanaged duplicate, target missing). Plan hash approval, readback verification, production gate |
| recovery and compensation (`runtime.py`, `store.py`) | stage journal of multi-step writes, resumption, manual resolution of UNKNOWN operations, compensation of PARTIAL operations |
| state (`%LOCALAPPDATA%\dejima`) | state.db (materializations, baselines, bindings, journal, plans, IVM operator states), browser profile, logs, `params.yaml` |

## Applications

| Flow | Contents | Status (v0.9.1) |
|---|---|---|
| `fs_to_cle` | the lecture-materials folder in Dropbox (`fs_materials`) -> derived view `published_materials` (latest PDF of each lecture with `lecture_no <= LECTURE_UP_TO`) -> one lecture-materials Document per lecture in CLE (Blackboard Ultra) (`cle_lecture_docs`). New documents are created hidden or visible (`NEW_LECTURE_VISIBILITY`) | insertion and replacement executed on the real site; in daily operation with `make` |
| `cle_to_koan` | the CLE gradebook (`cle_grades`) and gradable-item list (`cle_gradable_items`) -> derived views `exercise_columns` and `final_grades` (conversion to a 100-point scale; ungraded etc. are held) -> grade entry in KOAN (`koan_grades`), temporary save only | temporary save executed on the real site. Finalization is forbidden (its locators are declared forbidden) |

A fictional application (CSV catalog -> library system, `tests/fixtures/fictional`) verifies that a new application can be
added without changing the core. To add one:

1. Write the schema / scope / read steps / write steps in `configs/views/<name>.yaml`.
2. For a web UI, write the locators in `configs/selectors/<app>.yaml` (unconfirmed ones as `status: unresolved`).
3. Write the SQL mapping and the policy in `configs/flows/<flow>.yaml`.
4. `validate` -> `compile` -> `plan`. No change to the core (`src/dejima`) is needed.

## Installation and Usage

Prerequisite: Windows, Python 3.12 (`py -3.12`). The repository may be placed in a shared folder; the venv and the runtime
state are created outside it.

```powershell
git clone https://github.com/OnizukaLab/Dejima-web.git
cd Dejima-web
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1   # creates %LOCALAPPDATA%\dejima\venv, installs the dependencies and Chromium
```

Dependencies are pinned in `requirements.lock`. Parameters: shareable defaults in `configs/params.defaults.yaml`,
machine-specific values (e.g. `MATERIALS_ROOT`) in `%LOCALAPPDATA%\dejima\params.yaml`, overridden by environment variables
`DEJIMA_PARAM_<NAME>`.

Daily operation with GNU make (every flow in `configs/flows` is a target; see [`docs/operations.md`](docs/operations.md)):

```powershell
make plan-fs_to_cle                  # dry-run: shows the plan and its hash, writes nothing
make fs_to_cle                       # NOOP, or plan -> approve (y/N) -> apply -> verify
make fs_to_cle APPROVE=<hash prefix> # non-interactive approval of the plan just reviewed
make status                          # dependency graph, definition / parameter changes, pending keys
make validate; make compile; make test
```

The CLI (`.\scripts\dejima.ps1 <subcommand>`; where script execution is disabled,
`powershell -ExecutionPolicy Bypass -File .\scripts\dejima.ps1 <subcommand>`):

```powershell
.\scripts\dejima.ps1 validate                       # check the definitions (lists BLOCKED reads / writes)
.\scripts\dejima.ps1 compile                        # regenerate generated/
.\scripts\dejima.ps1 pull --view fs_materials       # read only
.\scripts\dejima.ps1 refresh --view published_materials   # maintain incrementally and show the delta (--full: recompute everything)
.\scripts\dejima.ps1 ivm-check --view published_materials # incrementally maintained result = full recomputation?
.\scripts\dejima.ps1 sync --flow fs_to_cle [--dry-run]    # make-like sync
.\scripts\dejima.ps1 status --flow fs_to_cle
.\scripts\dejima.ps1 plan --flow fs_to_cle          # dry-run: reads and the delta only
.\scripts\dejima.ps1 apply --plan <PLAN_ID> --approve <first 8+ characters of the plan_hash>
.\scripts\dejima.ps1 init-delta --flow fs_to_cle    # verified initialization: records only keys that match the target
.\scripts\dejima.ps1 resolve --op <OP_ID> --native-id <ID>        # manual resolution of an UNKNOWN operation
.\scripts\dejima.ps1 compensate --op <OP_ID> --approve <first 8 characters of the OP_ID>
.\scripts\dejima.ps1 discover --view cle_lectures   # headed browser for signing in and surveying structures
.\scripts\dejima.ps1 credentials set --name <NAME>  # ID / password for automatic sign-in, in the OS credential store
.\scripts\dejima.ps1 --reveal plan --flow cle_to_koan     # show values of sensitive views (see below)
```

Credentials and sensitive data are managed locally and are never sent to LLMs or stored in shared folders:

- Sign-in IDs and passwords are kept only in the OS credential store (`credentials set`, interactive input only).
- The runtime state, browser profile and logs live in `%LOCALAPPDATA%\dejima`; state locations inside shared folders are refused.
- For `safety.sensitive: true` views (the grade-related ones), student IDs, grades and error details are not printed to the
  console but written to `%LOCALAPPDATA%\dejima\logs\`; use `--reveal` to show them only on your own machine.
- Run grade pulls and plans on your own machine, and do not pass their output into conversations with AI assistants.

## Implementation and Tests

Implemented in v0.9.1 (details, design decisions and the history of real-site runs: [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md)):

- RVDL with static checking and adapter generation; derived views chained over several levels.
- Algebraic IVM for Selection, Projection, Join, Left Join, Group-by / Aggregation, Distinct, UNION ALL and decorrelated scalar subqueries; insert / delete / update handled uniformly as Z-sets.
- Query deltas for changes of selection conditions (SQL literals or parameters, e.g. `lecture_no <= 9` -> `<= 10`), also together with data deltas; the cascade stops where a view's result did not change.
- Make-like synchronization, delta-based update propagation with approval and readback verification, recovery and compensation, local handling of credentials and sensitive data.

```powershell
.\scripts\test.ps1 -q     # or: make test
```

- Unit: DSL, code generation, SQL types, CLI, genericity (no application-specific names in the core), algebraic IVM (delta computation = full recomputation over random change sequences), query deltas (definition change + data change = evaluation of the new definition).
- Integration: end-to-end tests on mocks that reproduce the structures of the real sites (`tests/fixtures/mock_real.py`), IVM, recovery and compensation, automatic sign-in, the fictional application, make-like `sync` (file added / modified, published range raised, simultaneous data and definition changes, multi-level chains, no-effect definition changes, NOOP, resumption).
- **Results: v0.9.1: 284 passed, 2 skipped (2026-12-08, Windows 11, Python 3.12.10).** Earlier versions: v0.9 283 passed, v0.8 237 passed (2 skipped each).

## Current Limitations and Future Work

Current limitations:

- Propagation is one-way per flow (source -> target). Deletions in a source are reported, never written to the target.
- Write procedures are declared by hand in RVDL for each view.
- Drivers exist for file systems, CSV, web UIs (browser) and derived views; there is no driver for web APIs yet.
- No operation for resolving conflicts (concurrent / target_missing); they are aligned by hand.
- The algebraic IVM re-aggregates affected groups (no adding / subtracting of COUNT / SUM). RIGHT / FULL joins, EXISTS / IN subqueries, non-equality correlated subqueries, window functions, LIMIT and UNION with duplicate elimination are unsupported (detected, with fallback).
- CLE does not expose files' sha256 (treated as asserted in readback verification).
- Developed and verified on Windows only (PowerShell, `%LOCALAPPDATA%`, the OS credential store). No performance evaluation yet.

Future work (not implemented):

- **Bidirectional synchronization** between applications, with conflict detection and resolution.
- **Automatic derivation of inverse update procedures**, i.e. deriving write procedures (view-update translations) from read definitions instead of declaring them by hand.
- Propagation of deletions, API drivers, applying the platform to new applications, built-in LLM assistance for drafting View definitions (RVDL), and performance evaluation.

## Documentation

- Design specification: [`DEJIMA_DESIGN.md`](DEJIMA_DESIGN.md) (design specification v0.2; corresponds to this implementation)
- Implementation status, design decisions, test results, open issues: [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) (open issues: §10)
- Operations (daily commands, changing parameters and View definitions): [`docs/operations.md`](docs/operations.md)
- Safety: [`docs/security.md`](docs/security.md); survey of the real sites' structures: [`docs/ui-discovery.md`](docs/ui-discovery.md)
- Demo videos: [video site](https://onizukalab.github.io/Dejima-web/) (GitHub Pages, served from `docs/`); generators: [`scripts/demo/build_demo_en.py`](scripts/demo/build_demo_en.py) (English video), [`scripts/demo/tts_narration.py`](scripts/demo/tts_narration.py) and [`scripts/demo/captions_ja.py`](scripts/demo/captions_ja.py) (Japanese narration and captions), [`scripts/demo/build_pages.py`](scripts/demo/build_pages.py) (video site)
