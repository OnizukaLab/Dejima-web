# Operations

## Daily use: make-like synchronization (v0.9)

`make fs_to_cle` (or `.\scripts\dejima.ps1 sync --flow fs_to_cle` without GNU make) does everything below in one command:

1. Regenerates adapters whose View definition changed (deterministic code generation).
2. Plans (dry-run). The report "changes detected" lists, along the dependency graph, each view / flow with its
   maintenance mode, the number of changed rows and why: data changed (files added / modified / removed), definition
   changed, parameters changed (names only), upstream delta, query delta / rebuilt, resumed from the change log.
3. Nothing pending -> `NOOP: ... is up to date (target not read)`, nothing else happens.
4. Otherwise the plan is shown and you are asked `Apply N operation(s) ...? [y/N]`. Only `y` applies **this** plan.
   Without a terminal (scheduled runs, pipes) nothing is applied; the command prints
   `dejima sync --flow F --approve <plan-hash prefix>` for a reviewed plan (`make F APPROVE=<prefix>`).
5. Applies, then verifies by planning again: `verify: NOOP` is expected.
6. If a write failed or was interrupted, run the same command again: the plan blocked by the unfinished operation is
   offered for resumption (finished operations and stages are skipped), then synchronization continues.

Typical changes: add or replace a PDF in the folder (one update / insert); raise `LECTURE_UP_TO` in
`params.defaults.yaml` (e.g. 9 -> 10: a query delta, exactly the new lecture is inserted). `make plan-fs_to_cle` shows the plan
only; `make status` shows versions, definition / parameter changes and pending keys without reading any system.
The same commands work for every flow (`make cle_to_koan`: grade values are never printed; KOAN finalization stays forbidden).

### Setup on Windows

GNU make: `winget install --id ezwinports.make -e --scope user` (GNU Make 4.4.1; open a new terminal so that `make`
is on PATH). The Makefile finds the venv at `%LOCALAPPDATA%\dejima\venv` (override with `make PY=...`).

### Commands

| command | effect |
|---|---|
| `make plan-fs_to_cle` | dry-run: show what would be written (reads the systems, writes nothing) |
| `make fs_to_cle` | NOOP, or plan -> `[y/N]` -> apply -> verify |
| `make fs_to_cle APPROVE=<hash prefix>` | apply the plan with that hash (non-interactive) |
| `make status` | versions, definition / parameter changes, pending keys (reads no system) |
| `make validate` / `make compile` / `make test` | check definitions / regenerate adapters / run the test suite |

### Changing parameters and View definitions

- Parameters: `configs/params.defaults.yaml` (shared, non-secret) or the local
  `%LOCALAPPDATA%\dejima\params.yaml` (machine specific, takes precedence); one run only:
  environment `DEJIMA_PARAM_<NAME>=...`. For the lecture materials:
  - `LECTURE_UP_TO`: last lecture to publish. Raising it inserts exactly the new lectures (query delta).
    Lowering it deletes nothing (`delete: never`).
  - `NEW_LECTURE_VISIBILITY`: `HIDDEN` or `VISIBLE`, the visibility of a newly created lecture document. Existing
    documents are never changed: release a hidden lecture in CLE itself.
- View definitions: edit the YAML in `configs/views/` or `configs/flows/`, then `make plan-<flow>`. A change of
  selection conditions is propagated as a query delta; any other change is recomputed safely from the stored inputs
  (shown as `rebuilt: ...`). Only rows whose managed columns change are written. Run `make validate` first when in doubt.
- Always look at the plan (`make plan-<flow>`) before approving.

## Normal flow (individual commands)

1. `plan --flow F` - fully reads the source/target, computes the delta and displays it (dry-run, no writes).
   Displayed: scope, operations (old value -> new value), conflicts, holds (reason for holding), kept (manual changes preserved),
   rows not deleted, unmanaged items, warnings (asserted columns, etc.), plan hash, expiry.
2. After reviewing the content, run `apply --plan ID --approve <first 8+ characters of the plan hash>`.
   - Rejected when: hash mismatch / plan expired / configuration changed after plan / status is blocked or applied /
     production gate (a target with `safety.production_gate: true` whose flow is not `production_enabled: true`) /
     an operation not permitted by the policy.
3. For each operation: journal intent -> precondition read (does it match the old value at plan time?) -> execute -> readback -> baseline.
   Stops at the first failure. Finally, re-reads the whole target and checks that no rows outside the plan have changed (collateral change).

## What to do when it stops

| Result | Meaning | Action |
|---|---|---|
| CONFLICT | The target changed after plan / a guard (already finalized, etc.) was hit | Re-plan |
| FAILED | Failed before the write, or readback mismatch | Check the screen and re-plan |
| UNKNOWN | Unknown whether the write happened (lost response, etc.) | **Do not retry automatically**. For an identity insert, check the candidates with `verify`, then `resolve --op X --native-id Y` / `--not-created`. Otherwise `resolve --op X` reads the target and decides (new value -> APPLIED, old value -> NOT_APPLIED, neither -> manual investigation) |

Re-running `apply` on the same plan skips completed operations by op_id and continues (UNKNOWN is not retried).

## Delta classification (per key, managed columns only)

See the table at the top of `src/dejima/planner.py`. The baseline is the last value confirmed by readback.
A first write to a row that has no value in the target (all managed columns NULL) is a normal update as `fill_empty`;
a first write to a row that already has a value is an `initial_adoption` conflict (turned into an update explicitly with `plan --adopt`).

## Read-only runs against the real sites (Phase 5b onward)

1. Login: `discover --view cle_lectures` (CLE) / `discover --view koan_grades` (KOAN). A dedicated Playwright profile
   (`%LOCALAPPDATA%\dejima\browser-profile`) opens headed; log in manually and press Enter. Your everyday Chrome login is not used.
   The CLE login is not kept after the browser is closed (session cookie). In that case run with `--login`:
   `dejima --login pull --view cle_lectures`. The browser is shown; if you are sent to the login screen, log in manually
   (it waits up to 5 minutes) and reading continues in the same browser. If the login screen is reached without `--login`, it stops with a scope mismatch.
   **Automatic sign-in (D35)**: once, on your own machine, run `dejima credentials set --name ou-idp` and register your Osaka University personal ID and
   password (stored in Windows Credential Manager). From then on, when sent to the login screen, it signs in to SSO automatically.
   Try it first with `--login` (browser shown). If MFA or another additional screen appears, complete it manually (headless mode stops).
   If it stops with "rejected", automatic attempts are disabled. Check the password and re-run `credentials set`.
   `credentials status` shows whether credentials are registered; `credentials delete` removes them.
2. Materials (no personal data): `pull --view cle_lectures` -> `pull --view cle_materials` -> `plan --flow fs_to_cle`.
3. Grades (sensitive): `pull --view cle_grades` -> `pull --view koan_grades` -> `plan --flow cle_to_koan`.
   Only counts and states are displayed. Check values with `--reveal` (only on your own machine) or in the local log.
4. If `complete=False` or `diagnostics` appear, share only the counts and error kinds and fix the manifest (do not share values).
5. SSO: if navigation goes through `transit_origins` (IdP) and comes back, wait. If it stays on the IdP (login screen),
   it stops with "sign-in page" -> re-run step 1.
6. Writes are BLOCKED until the CLE Document editing UI and the KOAN `登録内容チェック画面` (registration content check screen) have been investigated (`apply` refuses with "not writable").

## Parameters

`configs/params.defaults.yaml` (shareable, non-secret) < `%LOCALAPPDATA%\dejima\params.yaml` (local) < environment variable `DEJIMA_PARAM_<NAME>`.
A view that uses an unset parameter is Blocked at run time.
