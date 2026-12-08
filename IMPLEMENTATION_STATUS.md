# IMPLEMENTATION_STATUS — Dejima-web v0.9.1

Shared information log for ChatGPT / the responsible instructor / Claude Code. Design decisions, design changes, progress, test results and open issues are recorded here.
**The current state and the list of open issues are in §10 (as of the end of Phase 2).** §1–§9 are a chronological record, and the "open" items in them reflect the situation at that time (§10 sorts out which were resolved and which remain).
(Last updated: 2026-12-07, Claude Code. The design specification is `DEJIMA_DESIGN.md` v0.2; the old version is `docs/archive/DEJIMA_DESIGN_v0.1.md`. This file records implementation status only.)

---

## 0. Environment

| Item | Details |
|---|---|
| Python | 3.12.10 (installed with `winget install Python.Python.3.12 --scope user`; Python was not installed before) |
| venv | `%LOCALAPPDATA%\dejima\venv` (outside Dropbox; no venv in the shared folder) |
| Dependencies | pydantic 2.14.4, PyYAML 6.0.4, Jinja2 3.1.6, playwright 1.65.3 (Chromium), pytest 9.2.0 → `requirements.lock` |
| Runtime state | `%LOCALAPPDATA%\dejima\` (state.db, plans, snapshots, browser profile, params.yaml). Can be overridden with the environment variable `DEJIMA_HOME` (tests use a temporary dir) |
| `__pycache__` / pytest cache | Not created: `PYTHONDONTWRITEBYTECODE=1` (`scripts/*.ps1`), `sys.dont_write_bytecode` (tests/conftest.py), pytest `-p no:cacheprovider` (pyproject) |

---

## 1. Review of design document v0.1

The direction of the design document (view = typed rows + key + capability, SQL mapping, four-way comparison of S/D/T/B, journal, approval and readback) is sound. The following are implementation decisions and improvements.

### 1.1 Adopted as is
- RVDL is written in YAML, normalized into a Pydantic IR, and unknown fields are rejected.
- Adapter protocol (describe / read / read_key / apply) and the five states of ApplyResult.
- External delta propagation (recomputation from a complete snapshot + writing only the delta). Not called IVM.
- The delta decision table (§8), the distinction between managed and payload columns, delete never, conflict stop.
- Approval is bound to the plan hash, and any change requires a re-plan. KOAN requires a production gate + explicit approval.

### 1.2 Improvements and concretizations (with reasons)

| # | Change | Reason |
|---|---|---|
| D1 | **Page URLs are also placed in the locator manifest** (views refer to them via `page_ref`) | The same view definition can be tested by swapping between a "mock-site manifest" and a "real-site manifest". Tests thus validate the actual configs/views. |
| D2 | **Locators not yet investigated are `status: unresolved`**, and compile does not fail but reports the view as `blocked` | Guessed selectors are never applied to the real site. validate/compile pass, and what is still undetermined can be listed. |
| D3 | **Raw extraction + SQL normalization (`read.normalize.sql`)** introduced at the view layer | Gradebook wide→long unpivot, conversion from display values to types, etc. are done in declarative SQL rather than Python. No application-specific processing needs to go into core. |
| D4 | **Identity binding made a generic feature** (`identity: {external_key, native_key, claim}`) | The CLE remote ID ↔ source_key correspondence is not CLE-specific but a general problem of "targets that cannot hold an external key". Core only knows the binding table and claim (identifying the unique unmanaged row right after creation). |
| D5 | **Asserted columns (`recorded_columns`)** | sha256 cannot be observed from CLE. The value at upload confirmation is recorded in the binding, and in the snapshot its provenance is `asserted`. For asserted columns, the planner states explicitly in the plan that "T = B" cannot be confirmed by observation (see 1.3 below). |
| D6 | **Hold (reason for holding) SQL `mapping.holds`** | Reasons for students excluded by HAVING are reported via deterministic SQL. Core only knows it as "a SELECT returning key + reason". |
| D7 | **op_id = H(flow, scope, key, desired hash, baseline revision, plan_id)** | The design document includes the run id while also saying "kept when resuming the same plan", which is contradictory. Using plan_id keeps the same op_id even when apply is resumed (in a different run). |
| D8 | **Decimals are held in SQLite as normalized strings (TEXT)**, with a `dsum()` aggregate and `dadd/dmul/dround()` functions provided | SQLite's SUM returns a float, and `CAST(SUM(score) AS TEXT)` becomes `17.0` or `0.30000000000000004`. Test SQL uses `dsum(score)` (changed from the design document's `CAST(SUM(...))`). |
| D9 | **Detection of Dropbox online-only files** | Confirmed that every file in the real folder has attribute `0x500020` (RECALL_ON_DATA_ACCESS, UNPINNED) = online-only. Hash computation triggers a download, so the default `online_only: fail` fails explicitly. Files are read only when `hydrate` is specified explicitly. |
| D10 | **Approval is `--approve <at least the first 8 characters of the plan hash>`** | Not a mere `--approve` flag; the user must enter the hash of the displayed plan, making the approval target explicit. Flows with a production gate additionally require the flow setting `production_enabled: true`. |
| D11 | **Claim checks uniqueness over multiple columns, not just title; stops with UNKNOWN if not unique** | The real folder has many files with the same stem or similar names, such as `第10回：6章.pdf` / `.pptx` / `(音声付き).pptx` ("with audio"). Identification by title=stem alone is ambiguous. |
| D12 | **Code generation expands the step sequence into straight-line Python methods** (listing `rt.click(...)` etc. inside `def write_insert(self, rt, b)`). The driver runtime (implementation of the instructions) is generic | Concretization of design document §9 "reuse a generic runtime, but not as empty stubs". The definition hash and compiler version are embedded in the generated code, which is regenerated deterministically. |
| D13 | **`${PARAM}` is resolved from `%LOCALAPPDATA%\dejima\params.yaml` or environment variables**; blocked if unresolved | Unconfirmed or non-public values such as the KOAN course scope are not placed in the shared folder. |
| D14 | Added a CSV driver (read-only) | A generic means of treating local, non-shared files such as a student ID mapping table as a view. |

### 1.3 Undetermined items (not to be filled in arbitrarily)
- The structure of the CLE Ultra materials list and the file blocks inside a Document was investigated on 2026-12-06 (§6). **The Document editing UI (adding/replacing files) and visibility settings have not been investigated.** The write steps in the real definitions are guessed procedures with unresolved locators (BLOCKED). The early conceptual write steps and mock are kept in `tests/fixtures/concept/` and used to test the write path.
- CLE gradebook display format (wide/long), whether grade values are displayed, whether CSV export exists, how statuses are represented.
- KOAN course scope, grade format, input fields, whether draft saving exists, whether saving is done in bulk.
- Grading formula (target exercises, weights, missing values, rounding, letter grades). Tests use only a `TEST_ONLY` formula.
- Whether CLE student IDs and KOAN student IDs use the same scheme.
- Handling of asserted sha256: the current implementation shows a warning in the plan that "external changes on the CLE side cannot be detected", and an update (replacement) requires approval (policy=approve) even when it depends on `asserted` columns. No automatic replacement.

---

### 1.4 Design decisions added during implementation
| # | Decision | Reason |
|---|---|---|
| D15 | **If all managed columns of the target are NULL and there is no baseline → `fill_empty` (normal update)**. Only when values exist is it an `initial_adoption` conflict | Literal interpretation of "existing value present and mismatching" in design document §8. Avoids the first registration into empty KOAN rows becoming a conflict every time |
| D16 | **Guards (e.g. `registration_status in [unregistered, draft]`) are evaluated first in the planner**, and unwritable rows are held. The executor also re-evaluates them just before writing | Finalized rows are not misclassified as adoption conflicts / finalization between plan and apply is also rejected |
| D17 | **After apply, the entire target is re-read and changes to rows not in the plan (collateral changes) are checked** | Verifies that "values of unrelated rows are not changed" even if KOAN uses whole-screen bulk saving (design document §7.2) |
| D18 | `forbidden: true` on manifest locators (grade finalization, deletion). Definitions that use them are compile errors | Makes the finalize operation unreachable at the definition level |
| D19 | **Re-applying (resuming) a `stopped` plan is allowed**. Completed ops are skipped by op_id; UNKNOWN ones are not retried | Design document §8.1 "op_id is kept when resuming the same plan" |
| D20 | For identity targets, if before insert there is "an unmanaged item with the same claim value", an `unmanaged_duplicate` conflict is raised at plan time, and it is re-checked right before apply | Prevents creating duplicates of manually registered materials, and double creation after a lost response |
| D21 | Refuses to start if the runtime state directory is under Dropbox (can only be explicitly overridden with `DEJIMA_ALLOW_SHARED_STATE=1`) | Mechanically prevents grades and authentication state from getting into the shared folder |
| D22 | CLE course ID and materials root parameterized as `${CLE_COURSE_ID}` / `${MATERIALS_ROOT}` (`configs/params.defaults.yaml`) | The same view definitions can be E2E-tested on the mock site and reused for next year's course |
| D24 | **The baseline is established/updated when D = T is observed (at plan time)** (local state only) | Prevents the next source change from wrongly becoming an adoption/concurrent conflict for rows that matched without going through apply (existing value happened to match, or the response was lost but the write actually took effect) (review comment) |
| D25 | Apply results carry **verification = observed / partial / asserted**. If all changed columns are unobservable (only the CLE sha256 changed), the journal states "NOT verified by readback" | A content-only replacement cannot be verified on CLE. Do not claim it is verified |
| D26 | Added `expect_sha256` to `upload`: the file is re-hashed right before upload, and the upload is aborted if it does not match the value at plan time | Guarantees at least that "the approved content" is what gets sent |
| D27 | `resolve`: identity inserts use `--native-id`/`--not-created`; everything else is **decided by observation** (new value = APPLIED, old value = NOT_APPLIED, neither = rejected) | Resolution path for lost responses in updates such as KOAN (review comment) |
| D28 | Browser navigation failures, HTTP 4xx/5xx, redirects to non-allowed origins, and any driver exception during read are converted to `ReadFailure` | Treated as stop conditions; not mistaken for "0 rows" / no crash with a traceback |
| D23 | The raw table types of generated code are derived from the manifest (extract_rows columns) / driver (scan_files). When using a transform with mock/csv, `raw_types` is required | The transform SQL can run with types even with 0 rows |

---

## 2. Implementation plan and progress

| Phase | Content | Status |
|---|---|---|
| 1 | DSL (RVDL) / Pydantic IR / semantic validation / compiler (Jinja2) / adapter protocol / mock driver / fictional app with no core changes | **Done** |
| 2 | filesystem driver, SQLite store, SQL mapping (authorizer), planner, executor, CLI | **Done** |
| 3 | mock CLE/KOAN (local HTTP) + Playwright browser driver, materials E2E | **Done** (mock) |
| 4 | grade fixtures, negative tests for the gate | **Done** (mock) |
| 5 | Read-only discovery of the real CLE/KOAN | **Structure investigation carried out (2026-12-06)** → `docs/ui-discovery.md`. View/adapter revision (§6) |
| 5b | View/adapter implementation based on the investigation (read path) | **Done (verified on mock)**. Read-only pull on the real site awaits user action (§6.4) |
| 6 | plan→approval→apply to the real CLE for one material chosen by the instructor | **Done** (2026-12-07, inserted the lecture-materials Document for lecture 9. §6.4) |
| 7 | Design v0.2 (response to ChatGPT review): verified init, IVM, FS→CLE update, stage / recovery / compensation, final_grades and batch update | **Implemented and verified on mock** (§7. Update, recovery and KOAN writes on the real site are BLOCKED because the UI has not been investigated) |

### Deliverables
- `src/dejima/` (core, about 3,400 lines): `dsl.py` (RVDL→IR, validation), `compiler.py` + `templates/adapter.py.j2` (adapter generation), `runtime.py` (base of generated adapters: projection / transform SQL / identity binding / claim), `adapter.py` (protocol), `mapping.py` (safe SQL evaluation, decimal functions), `planner.py`, `executor.py`, `store.py`, `cli.py`, `discover.py`, `drivers/{filesystem,browser,mock,csvfile}.py`
- `configs/` (real definitions after investigation): 5 views (fs_materials, cle_lectures, cle_materials, cle_grades, koan_grades), 2 flows (fs_to_cle, cle_to_koan), 2 manifests (read path resolved, write path unresolved)
- `generated/`: 5 adapters. All reads are executable; cle_materials / koan_grades are write BLOCKED
- `tests/fixtures/concept/`: conceptual view/flow from the initial design and the mock manifest (for write-path E2E, D34)
- `tests/fixtures/mock_real.py`: mock of the investigated real structures (load more, lazily rendered Document, virtually scrolled grade grid, KOAN iframe flow)
- `schemas/{view,flow,manifest}.schema.json`
- `tests/`: unit / integration, mock sites (`tests/fixtures/mock_sites.py`), mock manifest, fictional app (CSV catalog → library system)

### Example of generated code (`generated/koan_grades.py`, generated from the real definitions of 2026-12-07)
```python
def read_raw(self, rt):
    """Scraping: 10 instruction(s)."""
    raw = {}
    rt.navigate(page=PAGES['koan.portal'])
    rt.follow(locator=LOCATORS['koan.menu.grade_entry'], args={})
    rt.follow(locator=LOCATORS['koan.course_link'], args={})
    rt.assert_scope(locator=LOCATORS['koan.scope.year'])
    rt.assert_scope(locator=LOCATORS['koan.scope.code'])
    raw['inputs'] = rt.extract_rows(table=TABLES['koan.grades.inputs'])
    raw['ids'] = rt.extract_rows(table=TABLES['koan.grades.ids'])
    raw['saved'] = rt.extract_rows(table=TABLES['koan.grades.saved'])
    raw['flags'] = rt.extract_rows(table=TABLES['koan.grades.finalize_flags'])
    raw['display'] = rt.extract_rows(table=TABLES['koan.grades.display'])
    return raw

def write_update(self, rt, b):
    """Reverse scraping (update): 9 instruction(s)."""
    rt.navigate(page=PAGES['koan.portal'])
    rt.follow(locator=LOCATORS['koan.menu.grade_entry'], args={})
    rt.follow(locator=LOCATORS['koan.course_link'], args={})
    rt.assert_scope(locator=LOCATORS['koan.scope.year'])
    rt.assert_scope(locator=LOCATORS['koan.scope.code'])
    rt.fill(locator=LOCATORS['koan.grades.input_by_student'], value=b('new.grade'), args={'student_id': b('key.student_id')})
    rt.click(locator=LOCATORS['koan.grades.to_check_screen'], args={})
    rt.click(locator=LOCATORS['koan.grades.check_screen_save'], args={})
    rt.wait_visible(locator=LOCATORS['koan.grades.saved_notice'], args={})
```
(The write locators have not been investigated and are unresolved → `BLOCKED_WRITE`. At run time this is rejected before apply.)

---

## 3. Progress log
- 2026-12-06: Design document review, environment setup (installed Python 3.12 with winget, created the venv under LOCALAPPDATA), created this file.
- 2026-12-06: Implemented Phases 1–4. Ran `pull --view fs_materials` against the real folder → confirmed that, since 42/42 files are online-only, it **stops without downloading** (D9).
- 2026-12-06: `validate` of the real configs → fs_materials is executable; the 3 CLE/KOAN views are BLOCKED (uninvestigated locators listed).
- 2026-12-06: Phase 5 structure investigation (the user's logged-in Chrome, read-only). CLE materials, gradebook, then KOAN. **2 personal-data incidents** (§6.0).
- 2026-12-07: Implemented D29–D34. Separation of read/write blocked, CLI output boundary (sensitive), generic extensions of the browser driver, full revision of the real definitions, real-structure mock and 14 integration tests (including lazy rendering and going through SSO).

## 4. Test results

To reproduce: `.\scripts\test.ps1 -q` (or `%LOCALAPPDATA%\dejima\venv\Scripts\python.exe -m pytest -q` in the working folder)

```
178 passed, 2 skipped in 2004.36s (0:33:24) (2026-12-07 evening, at completion of Phase 1: 1 full run, no failures)
166 passed, 2 skipped in ~23min (2026-12-07, D38–D43, Windows 11, Python 3.12.10, Playwright Chromium headless)
(Full run 165 passed, 1 failed → after the fix below, re-ran the affected file (14 passed) and the fast suite (101 passed))
(As of D37: 126 passed, 2 skipped)
(As of 2026-12-06: 85 passed, 1 skipped)
`.\scripts\dejima.ps1 validate` / `.\scripts\test.ps1` also confirmed to run from PowerShell
skipped: symlink test (no permission to create symlinks on Windows)
```

| Category | Main tests |
|---|---|
| DSL | Validation of the real configs and the BLOCKED list, all views resolved with the mock manifest, rejection of unknown fields / unknown instructions / undefined columns / nullable PK / unknown types / capability inconsistency / forbidden locator / locator argument mismatch / non-path upload / read instruction used in write / production gate unspecified / insufficient SQL output / side-effecting SQL (DELETE, ATTACH, PRAGMA, multiple statements, randomblob, load_extension) / key mismatch |
| SQL and types | 0.1+0.2=0.3 with dsum, rejection of a SUM float into a decimal column, round-half-up, distinguishing NULL/unknown/0, preserving leading zeros |
| compiler | Deterministic generation (no change on regeneration), straight-line code, rejection as stale after a definition change, BLOCKED annotation, `generated/` is up to date |
| Genericity | No application-specific names in `src/dejima` (cle/koan/course id/osaka/`講義` (lecture)/`成績` (grades)…). A fictional app added with YAML only runs through the full cycle |
| Fictional app | insert → re-run is a no-op, update of only 1 row, manual change kept, concurrent conflict, initial adoption, source deletion only reported, approval hash required, expired plan rejected, rejected after a config change, stop when the target changes between plan and apply, lost response is UNKNOWN with no automatic retry |
| filesystem | Japanese names and identical stems, filters, content change, missing root is ReadFailure, stop on NFC/NFD collision, online-only files are not hashed, detection of changes during reading |
| E2E materials (A) | Create 2 items (distinguishing pdf/pptx with the same stem) → re-run is a no-op (creation count unchanged) → 1 content change is an update (replacement, not re-creation), conflict with an unmanaged item of the same name, **lost response → UNKNOWN, no double creation → resolve → only the remaining 1 item inserted**, deletion on the CLE side is not re-created but is a conflict, upload outside root rejected, non-allowed origin rejected, stop on a different course scope |
| E2E grades (B) | Classification (update 17.5 / 0.3 / 2; hold for needs-grading, not submitted, finalized, and not registered in KOAN; students not in CLE are NO-SOURCE), the shipped config is rejected by the production gate, apply writes only approved rows, the finalize button is not pressed, no collateral changes, late grading updates only 1 student, re-grading update and preservation of manual corrections in KOAN, stop on a missing page, existing values are an adoption conflict, stop on a KOAN scope mismatch, nothing written if finalized between plan and apply |
| CLI | validate/compile, pull of a BLOCKED view rejected, plan → apply without approval rejected → apply with approval → verify, JSON schema is up to date |
| Phase 5b (real-structure mock) | Outline load more → only the 4 lecture Documents extracted (assignments, folders and announcements excluded), extraction of file blocks inside a lazily rendered Document (unbound ones are unmanaged), fs→CLE plan (insert only for lecture 3; a manual upload with the same name is unmanaged_duplicate; multiple PDFs, no Document, or no lecture number is hold), CLE write rejected as "not writable", **complete retrieval of a virtually scrolled grid of 30 students × 3 columns**, status classification, no student names in the snapshot, incomplete on a missing cell (diagnostics do not include student IDs), KOAN iframe flow read (locked/draft/unregistered), stop on an academic-year scope mismatch, incomplete when displayed count ≠ all students, cle→KOAN plan (hold for ungraded, out-of-range 117, locked, not registered in KOAN; values not included in the reasons), CLI plan output shows no student IDs or names |
| Output boundary, blocked separation | Sensitive plans show counts only (even with --json), details go to a local log, duplicate-key errors do not print values, shown with --reveal, if only write is unresolved then plan is allowed and apply is rejected |
| Added after review | A no-op plan establishes the baseline → the next change is an update, an update whose response was lost but which took effect → re-plan is a no-op → no conflict on the next change, resolve of an UNKNOWN update by observation (APPLIED / NOT_APPLIED), stop on duplicate keys in source, mapping or target, content-only replacement reported as asserted, files changed after plan are not uploaded, `discover` run headless on the mock site (page contents not printed to stdout), discover URL uses params.defaults |

## 5. Open issues and next work
1. **Phase 5**: The structure investigation has been done (§6). The write UIs (CLE Document editing, KOAN confirmation screen) have not been investigated. Next is a read-only pull on the real site (§6.4).
2. **Online-only problem of the materials folder**: All files are Dropbox online-only. To sync, either (a) make the folder "Available offline", or (b) explicitly set `online_only: hydrate` (this triggers downloads of hundreds of MB to GB, e.g. pptx with audio). A decision is needed on which.
3. **Scope of synchronization**: include is pdf/pptx/docx/txt/zip as in the design document. The real folder has `(音声付き).pptx` ("with audio", ~100MB) and both pdf and pptx for the same lecture. Which to put on CLE and whether the title should be the stem is up to the instructor.
4. **CLE sha256 is unobservable (asserted)**: Inside a Document, files are displayed inline with no download link (investigation result). Manual replacement on the CLE side cannot be detected.
5. **Grading formula, letter grades, ID mapping**: TEST_ONLY formula only. The real formula (target exercises, weights, missing values, rounding, letter-grade conversion) and the CLE/KOAN student ID correspondence await confirmation by the instructor (if the IDs differ, a mapping-table view can be added with the csv driver).
6. **KOAN**: The input screen and row structure have been investigated. From save → the "登録内容チェック画面" (registration check screen) onward has not been investigated (write BLOCKED). The input value range is inferred. Still `production_enabled: false`.
7. **Performance**: `read_key` reads everything (in the browser, the list is reloaded for each operation). If the number of items is large, add a per-view single-key read plan.
8. **No means of resolving `concurrent` / `target_missing` conflicts**: Currently the plan becomes blocked, and the only option is to align source or target manually. Explicit operations such as "adopt the target value and update the baseline" or "overwrite in favor of the source (with approval)" need to be added.
9. If a file changes after plan, an insert detects the hash mismatch only after the "add" button has been pressed, so the result becomes UNKNOWN (nothing is actually created, but `resolve --not-created` is required). Moving the hash check before the write steps would improve this.
10. Bidirectional sync and deletion are out of scope (design document §13). One-way incremental propagation was implemented in D37 (`policy.propagation: delta`).
11. ~~Next design on the grades side~~ → Implemented in D43 (`cle_grades` → `exercise_columns` / `final_grades` (derived) → `cle_to_koan` (delta) → `koan_grades` (update_batch)). The conversion formula is still TEST_ONLY, awaiting the instructor's confirmation. Open items are in §7.5.
12. The hidden empty Document created during the CLE investigation (`_3107957_1` "新しいドキュメント2026/12/07" ("New document 2026/12/07")) will be deleted by the user.

---

## 6. Phase 5: UI investigation results and response (2026-12-06)

### 6.0 Incidents (reported first)
Against the user's instruction "do not put student IDs or grades into the LLM", due to a masking flaw (blacklist approach) in the structure investigation script,
**student names from the CLE gradebook entered Claude's context**: (1) the name of 1 student (the aria-label of a cell button),
(2) the beginning of the romanized names of about 23 students (the name cells also had `data-cell-id`, so they got mixed into the "shape" aggregation).
No student ID or score values were exposed (they had been replaced by shapes such as `99a99999`). Nothing was recorded in shared files or logs.
Countermeasure: from then on, a whitelist approach that returns only classifications into a fixed vocabulary and counts (the KOAN investigation was done this way). No further investigation of the gradebook or KOAN
with browser tools. CLI output for sensitive views is suppressed (D30).
(The original policy "Claude Code does not open real pages" was changed by user instruction to "retrieve structure only, in the logged-in Chrome".)

### 6.1 Main findings
- **CLE materials are file blocks inside "1 lecture = 1 Ultra Document (`第N回 講義資料`, 'Lecture N lecture materials')"**. This differs from the design document's "1 file = 1 content item" → View model change (D29).
- The CLE outline lazy-loads with "あとN個をロード" ("Load N more"). The CLE grade grid uses vertical virtual scrolling (of 93 students, only ~20 rows exist in the DOM).
- CLE grade status indicators (icon aria-labels) contain student names → local classification only.
- KOAN grade registration: inside a same-origin iframe. Student ID is hidden `gakuNo<N>`, input `inputHyoka<N>` (maxlength=3, presumed 0–100/N/X),
  per-student finalize checkbox `kobetsuKakuteiFlg<N>` (forbidden), saving is "保存・登録内容チェック画面へ" ("Save / go to registration check screen") → confirmation screen (not investigated).
- Target course: 2026 / autumn–winter semester / timetable code 082232.

### 6.2 Design changes (reasons)
| # | Change | Reason |
|---|---|---|
| D29 | `cle_materials` changed to the unit of "file block inside a Document". Added an auxiliary view `cle_lectures` (list of lecture Documents), and the flow SQL maps fs files → Documents by lecture number | Structure of the real UI. Needed to decide which Document to insert a new file into |
| D30 | `safety.sensitive: true` on views. For operations involving a sensitive view, the CLI shows no values, keys or error details, only counts and error types; details go to a local log (`%LOCALAPPDATA%\dejima\logs`) | Also closes leakage via error messages (review comment) |
| D31 | Split blocked into read / write. If read is resolved, pull/plan (dry-run) is possible; if write is unresolved, apply is rejected | Makes dry-runs on real data possible first |
| D32 | Browser driver extensions (generic): locators inside an iframe (`frame`), read-time navigation click `follow` (only for locators with `kind: navigation`), pagination `load_more` / `scroll` (virtual scrolling, key de-duplication), `extract_each` (opens the URL of each row in a list and extracts a child table), concatenation of multiple elements in a column, attribute matching for scope | To express the real structures of CLE/KOAN without application-specific code |
| D33 | `completeness.checks` (verify completeness with SQL over raw tables), column value range `pattern` (values the target does not accept are held) | Detects rows missed by virtual scrolling; KOAN input value range |
| D34 | The previous conceptual views (CLE with 1 file = 1 item, simplified KOAN) and mock moved to `tests/fixtures/concept/` and kept as write-path tests | Preserves existing test assets |
| D35 | Automatic sign-in (user request 2026-12-07). ID/password are stored only in the OS credential store (Windows Credential Manager, DPAPI, `CRED_PERSIST_LOCAL_MACHINE`; called directly via ctypes, so no additional package) (target `dejima:<name>`). Input is accepted only via the interactive prompt of `dejima credentials set` (getpass, TTY required), never from argv, environment variables or files. The procedure is declared in the manifest's `login:` (credential, form_origin, detect/start, username/password/submit locators), and no IdP-specific processing is put in core. The driver fills in credentials only when: the page origin matches `form_origin` (it is included in `transit_origins`, and https is required), each locator matches exactly 1 element, and the password field is `type=password`. The secret is fetched right before input. One attempt per run. If rejected, a marker (`%LOCALAPPDATA%\dejima\login-rejected\<name>`, containing no secrets) stops further automatic attempts, and it is cleared by `credentials set` (prevents account lockout). Exceptions from fill/submit are not chained but turned into a generic message. Additional steps such as MFA are not automated: it stops in headless mode, and with `--login` it waits for the user to complete them manually. Revises the previous "SSO; never acted on" | Closing the browser loses the CLE session, and logging in manually every time is an operational obstacle (user request) |
| D36 | All the user's decisions on lecture-material sync (2026-12-07) are expressed in view/flow definitions, and only generic features were added to core. (a) Scope on the folder side: only files whose lecture number is at or below the CLE progress (the highest lecture in `cle_lectures`, `FS_TO_CLE_UP_TO: auto`, can be overridden with a number) are targeted; later lectures are out of scope (not held). (b) If the same lecture has multiple PDFs, the one with the latest modification time is used (added a `modified` column to `fs_materials`; hold if the times are equal). (c) The folder is the master: added generic policies `on_target_change: overwrite` (overwrite changes on the CLE side) and `unmanaged_duplicate: adopt`, and identity `claim.adopt_match` (default `match`). Only with `plan --adopt` is an unmanaged item with exactly 1 candidate bound, and an update that replaces it with the local file is created (`adopt_unmanaged`). Right before apply, it re-checks that the candidate is still unbound and still corresponds the same way; otherwise it stops with CONFLICT. cle_materials uses `adopt_match: [document_id]` (old files with a different name are also replacement targets, e.g. 第6回 5章 → 5章v2 (lecture 6, chapter 5 → chapter 5 v2)). The `match` (document_id, filename) for preventing duplicate uploads is unchanged | User: the folder side needs a filter condition / for multiple PDFs use the latest / the folder is the master. The flows are lecture materials: Dropbox→CLE, grading: CLE→KOAN. The two integrations are not hard-coded and always go through relation views |
| D37 | **Derived views and incremental propagation** (user design 2026-12-07). (a) Derived view: `read.driver: view` in the view definition and the `read_view` instruction (reads the rows of another view as a raw table) + `transform.sql`. Computed deterministically; has no write path. If a view it reads is incomplete, the derived view is also incomplete. Validation: unknown views and cycles are rejected, a derived view reading a sensitive view must itself be `safety.sensitive`, if the read of a view it reads is BLOCKED the derived view is also BLOCKED, and view_hash includes the hashes of the views it reads (stale on definition change). The CLI output boundary is also determined by tracing back to the views read. (b) Flow `policy.propagation: delta`: the mapping result D is compared with the previously propagated D (store `flow_inputs`, managed columns), and only the keys in Δ (added, changed, deleted) go through the existing decision table. Keys with no change are not touched even if the target differs (like make). The propagated record is committed per key when the write is verified (apply / resolve) or when D=T already holds (at plan time). Deletions are not written and are reported only once. (c) `dejima init-delta --flow F`: records the current D as "propagated" for the view as a whole (reads only the sources; changes only local state). The binding is per view, not per lecture (user instruction). (d) Lecture materials: base view `fs_materials` (PDFs of all lectures; added a `lecture_no` column) → derived view `published_materials` (the latest PDF per lecture with `lecture_no <= LECTURE_UP_TO`; multiple PDFs with the same time make it incomplete via a completeness check) → flow `fs_to_cle` (delta, insert only) → target `cle_lecture_docs` (lecture = 1 Document; identity: external `lecture_no`, native `document_id`, claim `title`). An insert creates an "N 講義資料" ("N lecture materials") Document at the top of the content, uploads the PDF, sets it to "学生に表示" ("Visible to students") and saves. (e) Generic driver features: locator `click: dispatch`, `file_chooser: true` (answers the file chooser opened by a button), manifest `file_picker: input` (hides `showOpenFilePicker` before the page loads so that it falls back to `<input type=file>`). (f) Duplicate keys in definition YAML are rejected (because an accident was detected in which a locator with the same name was silently overwritten by the later one). (g) In a snapshot whose completeness check failed, duplicate keys do not raise an exception; the check's diagnostics take precedence | User: define one view on the Dropbox side containing all lectures, and from it a view filtered up to lecture 9, and sync that view with CLE. Detect incremental updates of the view and upload only the lecture 9 PDF. The binding may be at the level of the whole view; once bound, only deltas are propagated, like make |

### 6.3 Undetermined (user confirmation needed)
- The KOAN input value range (integer 0–100 / N / X) is inferred. Needs confirmation together with the actual grading formula and rounding.
- Stability of CLE `data-block-id`, number of files per Document (only 2 of 8 confirmed), meaning of the grade status icons.
- All existing manually uploaded files are detected as "unmanaged". When binding (adopt), the local hash is not recorded as "verified".
- Some lectures have multiple local PDFs / some lectures do not yet have a Document on CLE. Which should be published.

### 6.4 Implementation (2026-12-07) and next steps
- Implemented: D29–D34 (§6.2). No application-specific code added (genericity test passes). Generic features added: `follow`, `extract_each` (+`match`/`carry`), `frame`, pagination `load_more`/`scroll` (automatic container detection), `cells` (wide → long), column `classify`/`all`/`input_value`, scope `attr`, `completeness.checks`, column `pattern`, SQL functions `regex_extract`/`regex_match`, CLI sensitive output boundary and `--reveal`.
- Key points of the real definitions:
  - `cle_lectures`: extracts "`第N回 講義資料`" Documents from the outline (`LECTURE_TITLE_REGEX`).
  - `cle_materials`: opens each lecture Document and extracts the file blocks. native key = `data-block-id` (stability unconfirmed).
  - `fs_to_cle`: PDFs only, mapped to the lecture Document by "第N回" ("lecture N") in the file name. Multiple PDFs, no Document, or no lecture number is hold.
  - `cle_grades` (sensitive): retrieves all rows of the grid by vertical scrolling, de-duplicates column headers by column ID, status is graded only when it is "`採点済`" ("graded") and numeric. 4 completeness checks.
  - `koan_grades` (sensitive, production gate): portal → grade registration → timetable code → form inside the iframe. `inputHyoka<N>` and `gakuNo<N>` are joined by row number N. Incomplete unless displayed count = all students. locked = disabled/readonly/per-student finalize checked.
  - `cle_to_koan`: TEST_ONLY (sum of all "`第N回 演習課題`" ("Lecture N exercise") columns, only when all are graded). Out-of-range values are held.
- **Next steps (user actions; output is not streamed into Claude's conversation)**:
  1. Log in with the Playwright profile (`%LOCALAPPDATA%\dejima\browser-profile`; the login of the everyday Chrome is not carried over): `.\scripts\dejima.ps1 discover --view cle_lectures` and `... discover --view koan_grades` (it opens headed, so log in manually and press Enter). A pull with an expired session stops safely on the redirect to the SSO host.
  2. Materials side (no personal data; results may be shared): `pull --view cle_lectures` → `pull --view cle_materials` → (after making the materials folder available offline) `plan --flow fs_to_cle`.
  3. Grades side (own machine only): `pull --view cle_grades`, `pull --view koan_grades`, `plan --flow cle_to_koan`. Only counts are displayed. Check the `diagnostics` count and `complete`, and if there is a problem share only the error type.
- Added (after advisor review): as a countermeasure for lazy rendering, implemented table `stable_ms` (wait until the row count stays unchanged for a certain time) and re-checking for load_more (reproduced the delay on the mock and confirmed that without the countermeasure it yields "0 files, complete=True"). For SSO, it passively waits for navigation through the manifest's `transit_origins` (IdP), and stops if it stays on the IdP.
- **Awaiting user decision (additional)**: the include of `fs_materials` remains pdf/pptx/docx/txt/zip, but `fs_to_cle` only uses PDFs. If online-only files are downloaded (hydrate), pptx with audio (~100MB) would also be included, so a decision is needed on whether to narrow include to `*.pdf`.
- 2026-12-07 first real pull: even though logged in via `discover`, the next headless pull was redirected to the CLE top page (`/?new_loc=...`) and stopped on a scope mismatch (fail-safe). Concluded that the CLE login is lost when the browser closes (session cookie) and added a generic `--login` (opens headed and waits up to 5 minutes for a manual login until the requested page is reached).
- 2026-12-07 second real pull (`--login`): after login, the click on the outline's "コンテンツ項目をロード" ("Load content items") button hit a 15 s timeout. The Playwright log showed that the "上記の新しいコンテンツを追加" ("Add new content above") button (`aria-haspopup=menu`), which appears on hover, overlapped the load button and was taking the pointer events (the click did not reach it, and nothing was created). Added generic `pagination.click: pointer|dispatch`. `dispatch` sends the click event only to the target element, so the overlapping element is not pressed. cle.yaml uses `dispatch`. The failure reason (`intercepts pointer events`, etc.) is now summarized in the ReadFailure. Reproduced on the mock (`overlay`) and tested that with dispatch it succeeds with 0 clicks on the overlay, and with pointer it fails with a reason.
- 2026-12-07 D35 automatic sign-in: investigated the structure using only public pages in a logged-out state (new temporary profile, no input). CLE `/?new_loc=...` has `#loginsaml` (SSO button); the IdP `ou-idp.auth.osaka-u.ac.jp/idp/sso_redirect` has `#USER_ID` / `#USER_PASSWORD` / `input[name="cmdForm.Submit"]`. The IdP page has a guidance link about MFA methods; whether MFA appears after the password is submitted is unconfirmed. Going through the IdP for KOAN is also unconfirmed. 9 mock tests: success, no credentials (stops as before), IdP session present (no form), wrong password (1 POST, stops afterwards, recovers after re-setting), fake form on an undeclared origin (0 inputs), additional step (stops in headless, waits with `--login`), secrets do not appear in the console, logs or state via the CLI, definition validation, Windows Credential Manager round trip (dummy values, opt-in). Tests do not read the real store, via an autouse fixture. **Claude does not perform runs on the real site that include automatic sign-in** (runs that use credentials are done on the user's machine).
- 2026-12-07 real pull (materials side; at the user's request, from now on run on the Claude Code side. The grades side remains on the user's machine only):
  - Automatic sign-in: succeeded in headless mode. No MFA appeared after the password was submitted.
  - `LocatorError: column kind: 2 elements in row 7`: items with release conditions get an additional `components.directives.content-item-base.conditionalRelease.link`. Restricted the outline link locator to `a[data-analytics-id^="content.item."][data-analytics-id$=".link"]` and added a reproduction test to the mock (`conditional`).
  - 0 rows, complete=True: the real titles were "`8 講義資料`" ("8 lecture materials") and "`8 演習課題`" ("8 exercise"), different from the "`第N回 …`" in the investigation record (the ui-discovery description was wrong). Changed `LECTURE_TITLE_REGEX` to `^(?:第)?(\d+)(?:回)? 講義資料$` and `exercise_regex` likewise to support both forms. In addition, when "no Document matches the pattern", the completeness check makes it incomplete (a pattern mismatch is not read as "no lectures"). Tests added.
  - Result: `cle_lectures` 8 rows (lectures 1–8, complete), `cle_materials` 8 unmanaged blocks (1 PDF per lecture, e.g. "`第8回：復習.pdf`" ("Lecture 8: review.pdf")). `pull --show` now also displays unmanaged rows.
  - `fs_materials`: since the 41 files in the materials folder are Dropbox online-only, it stopped safely with `online_only: fail` (no implicit download). **Awaiting user decision**: make the folder available offline, or narrow include to `*.pdf` and use `online_only: hydrate`.
  - User decision: skip videos (pptx with audio) (each video always has a corresponding PDF). Changed `fs_materials` to `include: ['*.pdf']`, `online_only: hydrate` → 15 PDFs, complete.
  - `plan --flow fs_to_cle` (dry-run, no writes): status=BLOCKED. 7 conflicts (lectures 1–5, 7, 8: a file with the same name had already been uploaded manually to CLE = unmanaged_duplicate), 8 holds (lecture 6: 2 local PDFs "`5章`" ("chapter 5") and "`5章v2`"; lectures 9–14: no lecture Document on CLE). sha256 cannot be observed from CLE (asserted).
  - **Awaiting user decision**: (1) Whether to take the 7 existing manual uploads under management (`plan --adopt`). If taken over, it cannot be verified that the content of the files on the CLE side is the same as the local files. (2) Which PDF to use for lecture 6 (CLE has "`第6回：5章.pdf`"). (3) Whether lectures 9–14, which have no Document, may stay on hold until a Document is created.
  - User decisions → implemented D36. Real `plan --flow fs_to_cle` (dry-run): lectures 9–14 out of scope, the latest "`5章v2`" selected for lecture 6, 0 holds, 8 conflicts (all manual uploads on CLE = unmanaged_duplicate). `plan --adopt`: status=ready, all 8 are `update adopt_unmanaged` (binds the existing CLE block and replaces it with the local PDF; for lecture 6, CLE "`5章.pdf`" → "`5章v2.pdf`"). Apply is rejected as `not writable` because the CLE editing UI has not been investigated (not executed).
- 2026-12-07 D37 and the real registration of lecture 9 (the user permitted click operations for adding and browsing; deletion is done by the user):
  - Structure investigation of the CLE creation UI: "+" at the top of the outline (`add-content-menu-button-start-…`, shown only on hover) → "`作成`" ("Create") → "`ドキュメント`" ("Document") (`…/outline/create/document?…&positionBefore=start`). **At the moment "`ドキュメント`" was pressed, a hidden, empty Document "`新しいドキュメント2026/12/07`" (`_3107957_1`) was created** (it is created before saving). The rest of the investigation was done on this hidden Document without saving. **This Document will be deleted by the user.**
  - Title: `document.panel.enter-edit-mode-button` → `input[data-analytics-id="document.panel.header-text-input"]`. Visibility: `div[role=combobox][aria-label="コンテンツの表示設定"]` ("Content visibility settings"), options `li[role=option][data-value=VISIBLE|HIDDEN|PARTIALLY_VISIBLE]`. Files: "`ファイルのアップロード`" ("Upload file") in an empty Document uses the File System Access API (`showOpenFilePicker`), which Playwright cannot answer → hiding the API before the page loads turns it into a file chooser via `<input type=file multiple>`. After upload, the "`ファイルオプションの編集`" ("Edit file options") dialog (display name, display mode, save) opens.
  - Midway, the investigation script's click operations were denied by Claude Code's permission check (unrelated to CLE authentication). Resumed after the user's explicit permission.
  - Run: `init-delta --flow fs_to_cle` (`LECTURE_UP_TO=8`: lectures 1–8 recorded as propagated) → plan NOOP (Δ 0, 8 unchanged) → changed `LECTURE_UP_TO` in `params.defaults.yaml` to 9 → plan READY: Δ +1, only `INSERT {lecture_no: 9}` ("`9 講義資料`", "`第9回：6章.pdf`", VISIBLE) → apply with approval: **APPLIED, title/filename/visibility confirmed by readback** (sha256 unobservable, asserted) → re-plan NOOP (9 unchanged). Confirmed "`9 講義資料`/`学生に表示`" ("9 lecture materials / Visible to students") (`_3108005_1`) at the top of the outline.
- Things to confirm in real pulls (in priority order): whether going through SSO (`transit_origins`) for KOAN/CLE actually works, whether the outline's `a[data-analytics-id$=".link"]` is 1 per item, whether the locator for the student count in the grade grid ("`学生 (N)`" ("Students (N)") inside `thead`) is unique, whether there is horizontal virtualization (detected by the completeness checks), whether there is exactly 1 KOAN `iframe`, whether `data-block-id` is unchanged across reloads.

---

## 7. Response to design v0.2 (ChatGPT design review, 2026-12-07)

Proceeded in the order instructed by the review (design document update → implementation plan → implementation and evaluation). The design specification was moved to `DEJIMA_DESIGN.md` v0.2 (Appendix A maps D1–D43 to sections), and this file records only implementation status.

### 7.1 Design changes (D38–D43)
| ID | Content | Reason |
|---|---|---|
| D38 | Fully revised the design document to v0.2, separating the specification (DEJIMA_DESIGN.md) from implementation status (this file). The old version is in `docs/archive/` | Review item 1 |
| D39 | **Verified Initialization**: `init-delta` reads D and the target and classifies each key as match / mismatch / missing / ambiguous / unobservable. **Only match keys** are recorded in P (flow_inputs) and the baseline; the rest stay pending and go through the decision table at the next plan. Unobservable columns (e.g. CLE sha256) are recorded as asserted only with `--accept-unobservable`. For identity targets, an unmanaged item with a unique claim is bound (local state only) | Unverified data is not treated as propagated (review item 2) |
| D40 | **IVM** (`src/dejima/ivm.py`, generic): all views and flow mappings are materialized in local state (`view_state` / `view_meta`; state hash = definition hash + referenced param values). Delta retrieval for base views is declared with `read.delta.method` (`snapshot` default / `stat`: for filesystem, reuse the hash if size and mtime are unchanged = no re-hashing and no hydrate / `changes`: read the driver's change log with a cursor; fall back to snapshot if the log has a gap / `notify`: design only, defining it is a validation error). Derived views and mappings declare partition locality with `incremental.partition_by` (partition column per input; `'*'` is broadcast), and only the affected partitions A are recomputed. Without a declaration, on changes to a broadcast input, or on definition/param changes, a full recomputation is done and the difference from the materialization is Δ. Runtime check: stop if an output partition is outside A. The set of pending keys is persisted (`flow_pending`), and if pending is empty **the target is not read**. CLI `refresh --view V [--full]`, `ivm-check [--view V]` (compares the materialization with a full recomputation) | Review item 3 (stop full recomputation; compute deltas from deltas) |
| D41 | **FS→CLE update**: update on `cle_lecture_docs` (stage `replace`: open the Document by id → edit → menu of the existing file → replace → save file options → save). Verified on mock: a new version added (filename and sha256 change), content change with the same name (only sha256 changes; unobservable by readback → asserted), re-run is a no-op. The replace UI on the real site has not been investigated, so the locators are unresolved (update is BLOCKED) | Review item 4 |
| D42 | **Stage / recovery / compensation** (generic): write ops are declared as `stages` (name, creates, pre, steps, capture, post, enter, compensate, retry: safe\|never). Per-stage journal (`op_stages`), op state PARTIAL. Resumed by re-applying the same plan (completed stages are skipped, an interrupted stage is decided by observing post, and if it cannot be decided it is re-run only with `retry: safe`). Right after a creates stage, the new item is identified and the binding is recorded (prevents double creation). `compensate --op --approve <op8>` compensates the completed stages in reverse order. The plan makes keys with an unsettled op an `unfinished_operation` conflict, and settles them (SETTLED) when D=T is observed. BLOCKED is split into `write: [kind]` and `recovery: [kind.stage.part]`; if only the recovery path is unresolved, normal writes are possible but resume/compensation are rejected | Review item 5 |
| D43 | **Grades**: `cle_grades` → derived `exercise_columns` (list of exercise columns) / derived `final_grades` (sensitive; the grading formula lives here. Outputs student_id, grade, hold_reason. `partition_by: {cle_grades: student_id, exercise_columns: '*'}`) → flow `cle_to_koan` (mapping only, delta, incremental) → `koan_grades`. **KOAN is a bulk-save screen** (input fields for all students on 1 screen, "保存・登録内容チェック画面へ" → save on the confirmation screen), so a generic `write.update_batch` was added (`for_each_op` fills in only the changed rows, saves once, reads back once. If even 1 row fails its precondition, nothing is written. A lost response makes the whole batch UNKNOWN). Only up to temporary save (`一時保存`); the finalize button is forbidden; `production_enabled: false` | Review item 6 |

### 7.2 Implementation status (distinctions made explicit)
| Item | Status |
|---|---|
| verified init (D39) | **Implemented**. Not yet run on the real CLE (see 7.5-1 below) |
| IVM: snapshot / stat / changes, partial recomputation by **declared** partition locality, broadcast, full-recomputation fallback, delta ownership via input versions, pending persistence, NOOP without reading the target, refresh / ivm-check | **Implemented** (generic; tested with both fictional and real definitions) |
| IVM: automatic derivation of algebraic delta rules from SQL | **Design only** (§15. Currently locality must be declared, and violations are detected at run time) |
| IVM: real driver with `changes` | **Mock only** (`mock_changes`. Not connected to a real system API) |
| IVM: `notify` (OS change notification) | **Design only** (defining it is a validation error) |
| FS→CLE insert (2 stages) | **Procedure already executed on the real site** (lecture 9). The procedure is identical after splitting into stages |
| FS→CLE update (replace) | **Mock only** (provisional selectors). BLOCKED on the real site |
| Resume and compensation of an interrupted insert (re-opening the Document, deletion) | **Mock only**. On the real site `recovery` is BLOCKED (resume is rejected with "not possible yet", no double creation) |
| Generic stage / journal / PARTIAL / compensate / unfinished_operation | **Implemented** (failure injection at every stage tested with the fictional app) |
| final_grades / exercise_columns / cle_to_koan delta | **Implemented** (verified on the real-structure mock). Grading formula is TEST_ONLY |
| KOAN update_batch | **Definition and generic executor implemented, verified with the fictional app**. The KOAN confirmation screen has not been investigated, so BLOCKED |
| Personal data | Claude does not run anything on the grades side. The CLI's `refresh` / `ivm-check` also show only counts for sensitive views (keys go to detail = local log) |

### 7.3 Implementation notes
- New: `src/dejima/ivm.py` (Maintainer: refresh / refresh_flow / check), store tables `view_state` / `view_meta` / `file_cache` / `flow_pending` / `op_stages`, DSL `DeltaDef` / `IncrementalDef` / `StageDef` / `CaptureDef` / `BatchDef`, driver instructions `mock_changes` / `mock_assert`, generated adapter `read_changes_raw` / stage methods / `write_update_batch` (COMPILER_VERSION 0.3.0).
- planner: for delta flows, D is maintained by the Maintainer and only pending keys are decided (`plan["ivm"]` holds each view's maintenance method, number of changed rows and statistics; `plan["target_read"]`). Full flows work as before.
- Real definitions: `delta: {method: stat}` on `fs_materials`, `incremental` (partition = lecture_no) on `published_materials` and `fs_to_cle`. Added the page `cle.document_view` that opens a CLE Document by id (the link form has been investigated but it has never been opened directly, so it is unresolved).
- Delta ownership (pointed out in the advisor review): initially the rule was only "do not recompute if the inputs have no delta in this run", so there was a hole where deltas were lost and never propagated: after running `refresh --view <base>` on its own, after another consumer with the same input had maintained first, or after a consumer's computation failed after the input was saved. Fixed by giving materializations a version; a consumer records the input version it used and does a full recomputation on mismatch (4 tests).
- Personal data: key values removed from IVM / mapping error messages (partition violation, duplicate key). Running `ivm-check` without `--view` targets all views (including grades), so it is treated as sensitive (counts only).
- **Behavior change**: the key of an insert whose response was lost (UNKNOWN) now becomes an `unfinished_operation` conflict instead of the previous `unmanaged_duplicate` (settle the unsettled operation first, D42). If the target has no row, unmanaged items that the lost write may have created are attached to the conflict as `candidates`, and it can be resolved with `resolve --native-id` as before (`test_e2e_fs_to_cle` updated).
- **Behavior change**: since delta flows decide only pending keys, rows that exist only in the target and not in the source (e.g. students only in KOAN) are no longer reported as `unmanaged_target` (full flows report them as before).
- Bugs found and fixed during implementation: a broadcast input (`'*'`) was partition-filtered during incremental recomputation, making the rows of the affected students disappear (detected by the grades real-structure test; a broadcast view was added to the oracle to prevent recurrence). Collision between D24 (response lost but applied) and unfinished_operation (conflict only when D≠T; settled when D=T).

### 7.4 Tests (added)
- `test_ivm.py` (9): incremental = full recomputation over 25 random change sequences (aggregation, co-partitioned join, selection, non-local views, broadcast, param changes), only affected partitions recomputed, detection of declaration violations, definition validation, pending agrees with full comparison, hold/conflict keys remain pending, NOOP does not read the target, stat cache (only the 2 changed files out of 30 hashed; all with `--full`), change-log cursor and fallback on a gap.
- `test_recovery.py` (15): failure injection at every stage and every position (1 item after resume), `retry: never` without post, approval of compensation, rejection of definitions without compensation, resume after a crash, batch (success / 1 row conflict leaves all rows unwritten / lost response makes all UNKNOWN), definition validation.
- `test_e2e_lecture_docs.py` (6, real definitions + mock of the CLE editing UI): insert → no-op, new version and content change are updates (same Document, no upload on re-run), update rejected with the real manifest, resume of an interrupted insert (1 Document), compensation (with approval), recovery also rejected with the real manifest.
- `test_derived_delta.py` (10): verified init (only matches recorded, missing, changed rows are source_changed updates).
- `test_ivm.py` additions (5): refreshing only the input on its own → the consumer does a full recomputation, 2 consumers of the same input, recovery from a failure after the input was saved, a plan after a standalone `refresh` propagates the update, no key values in error messages.
- `test_real_structures.py`: no student IDs or names in the CLI's `refresh --view final_grades` and `ivm-check` (with and without --view).
- `test_real_structures.py`: verified init (file name mismatch for lecture 3 is mismatch, sha256 unobservable), per-student increments of final_grades (re-grading 1 student → only 1 row of final_grades changes; adding an exercise column → full recomputation, everyone held; ivm-check agrees), KOAN batch is BLOCKED and does not include finalization.

### 7.5 Open issues (items 1–5 resolved by the completion of Phase 1 on the evening of 2026-12-07; see §8)
1. ~~**Verified init not yet run on the real CLE**~~: the real state still contains records from the (non-verifying) init-delta before D39, and lecture 6 is recorded as "propagated" while CLE still has the old file. D39 has not yet taken effect on real data. On real data, lecture 6 (CLE "`第6回：5章.pdf`", latest local "`5章v2`") is expected to be a mismatch. The run is only a CLE read and a local state change (can be run at the user's discretion). A decision is needed on whether to add `--accept-unobservable` (sha256 is unobservable).
2. **The CLE replace UI (update) has not been investigated**: Document editing → file menu → replace. Investigating it requires opening the editing screen of an existing Document, which counts as a "modify" operation even without saving, so permission is needed (e.g. investigate on the hidden Document `_3107957_1` that the user plans to delete).
3. **The recovery path has not been investigated**: obtaining the id of a Document mid-creation (editor URL), re-opening by id, deletion (deletion is a user operation).
4. **KOAN from the confirmation screen onward has not been investigated**: both update and update_batch are BLOCKED. When sending the input fields of all students in a bulk save, it needs to be confirmed that the existing values of unchanged students are preserved.
5. Grading formula (TEST_ONLY), letter-grade conversion, Excel final-exam view (design only; assumed to be JOINed co-partitioned to `final_grades` on student_id).
6. Soundness limit of `stat`: a content change that keeps size and mtime is not detected (recovered with `refresh --full`).
7. `notify` (resident watcher) and `changes` for real APIs are not implemented.

---

## 8. Phase 1 completion (2026-12-07)

### 8.1 Filesystem → CLE
- **verified init (real CLE)**: recorded 8 keys (lecture 9 verified; lectures 1–5, 7, 8 asserted = `--accept-unobservable`, with title and file name matches confirmed). Lecture 6 is a mismatch (filename). In the second and later inits, keys containing an unobservable column (sha256) are classified as asserted even if they match the recorded value (fix).
- **visibility**: not a sync target (payload). Specified only on creation, not changed on update (user decision).
- **Replace UI (real investigation)**: delete block → upload → save (nothing is committed until save). The edit button covers only file options (display name, display mode); no replace.
- **Compensation (real investigation)**: deleted the investigation Document `_3108394_1` with the user's permission (before deletion, confirmed the id, title, HIDDEN and exactly 1 menu; confirmed from the before/after outline delta that only `_3108394_1` disappeared). The confirmation dialog does not show the Document name, so the compensation definition has the precondition "exactly 1 item with that id, and it is HIDDEN" (published ones are not deleted). Compensation is executable with the real definitions (BLOCKED lifted).
- **Tests** (mock reworked to match the real UI): new insert / NOOP, update for a new version and for same-name content change, preservation of release conditions and title, update of an init mismatch, interruption before save (no side effects, resumed with the same plan), lost response after save (settled by observation, no re-upload), double apply of the same plan (1 write), resume after interrupted creation (no double creation), compensation with approval, rejection of compensation for a published Document.
- **Settling lost responses (planner)**: if the row that the unsettled op was trying to write is exactly D and all observable columns match, it is settled as applied, and unobservable columns are recorded as asserted.
- **Replacement for lecture 6 (executed)**: plan `P20261207T072941-f80c1d` (1 UPDATE) applied after user approval → APPLIED (filename matched by readback, sha256 asserted). Re-reading shows "`第6回：5章v2.pdf`" and PARTIALLY_VISIBLE (release conditions preserved); re-plan is NOOP.

### 8.2 CLE → KOAN
- **Conversion formula** (specified by the user): base → derived converts to a 100-point scale. The maximum points are read from CLE's list of gradable items (new base view `cle_gradable_items`) (actual values: 10/18/10/10/10/12/17/18, total 105). `ROUND_HALF_UP(100×Σscore/Σmax)`. Students with ungraded or unsubmitted assignments are not registered (hold). Added the generic function `ddiv(a,b,n)`.
- **KOAN check screen (real investigation, structure only, form unchanged)**: there is 1 save button, "`上記内容で一時保存または確定`" ("Temporarily save or finalize the above"), whose behavior changes with `registrationMethod` (1 `一時保存` (temporary save) = default / 7 `確定` (finalize)). Definition: right before saving, confirm that temporary save is selected; the finalize radio button is forbidden; only dialogs that contain "`一時保存`" and do not contain "`確定`" are accepted.
- **Bugs found with real data and fixes**:
  1. CLE grade cell ids are "column-student" (the definition assumed the reverse) → fixed, and the mock uses the same form.
  2. The gradebook headers render after the body (read with 0 headers) → header ready and stable_ms.
  3. The KOAN input screen has 2 sets of hidden academic-year / timetable-code fields (an empty ObservationForm and a downloadForm with values) → scope restricted to downloadForm.
  4. The KOAN student table is inside layout rows (`tr:has(...)` matched 93) → restricted to the innermost rows `tr:not(:has(tr))` (confirmed on the real screen that all 93 students are unique with the same row numbers). The first apply stopped here before input (FAILED, no side effects).
  5. Generic driver: re-open once if the URL query is dropped on return from SSO / wait for network idle after follow / assert_scope waits until it matches (up to the timeout) / dialog declaration on click.
- **Run**: plan `P20261207T104033-e58956` (65 updates, 28 holds, 0 conflicts) → apply APPLIED=65. Re-read: 65 draft (temporarily saved), 28 empty, 0 finalized. Re-plan is NOOP (28 holds). The difference of 4 students from the plan at approval time (61/32) is due to the misreading of bug 2 (all 8 assignments were read as ungraded).
- **Operation**: the user delegated runs on the grades side to Claude Code (viewing counts only). `cle_to_koan.policy.production_enabled: true`.

### 8.3 Open issues and next work
1. The confirmation dialog and completion screen after the save button are presumed to "complete without a dialog" (success confirmed by readback). Whether a dialog appears was not recorded.
2. Handling of unsubmitted work (currently hold). The final-exam view (Excel) is not implemented.
3. ~~Phase 2~~ → implemented in §9.


## 9. Phase 2: Generic Relational View operation system and algebraic IVM (2026-12-07)
The design is in DEJIMA_DESIGN.md §7.3a.

### 9.1 Implementation
| Requirement | Implementation |
|---|---|
| 1. SQL → relational algebra | `sqlalg.py`: a custom parser for a subset of SQLite SELECT → operator tree (Scan, Select, Project, Distinct, Join(inner/left), Aggregate, Union). CTEs and derived tables are expanded, and columns are resolved to unique flat names. Correlated scalar aggregate subqueries are decorrelated into a grouped LeftJoin (with a countermeasure for the COUNT bug); uncorrelated scalar subqueries become a LeftJoin `ON 1` |
| 2. Delta rules for σ π ⋈ γ | `zset.py` `Engine.delta`. σ/π/⊎ are applied to Δ, ⋈ is bilinear, ⟕ recomputes the affected left rows, γ re-aggregates the affected groups (the old side uses the retained output), δ handles crossings of 0 |
| 3. Unified representation of insert/delete/update | Z-set (row → multiplicity). insert +1, delete −1, update is −old +new. Duplicate rows have m≥2 |
| 4. Automatic derivation, no partition key needed | Operator trees are built automatically from the SQL of view transforms / completeness checks / flow mappings and holds. No declaration needed |
| 5. Chaining | ΔV of a derived view (the difference of its materialization) becomes the input delta of downstream views |
| 6. Keeping the partition method | `--ivm partition` uses the previous method. For SQL that algebraic cannot handle, the reason is recorded in stats `algebraic_fallback` and it falls back to partition (if declared) or full |
| 7. Agreement with full recomputation | Tests (below). `ivm-check` compares with full recomputation as before |
| 8. Compatibility with existing view definitions | All SQL of the real definitions (7 statements) can be maintained algebraically. The mock-site e2e tests all pass with the default (algebraic). final_grades is parameterized over both methods; switching methods from partition → algebraic was verified for fs_to_cle and cle_to_koan. `ivm-check` on the real local state (published_materials, filesystem only) |

- The execution method is separated from view definitions: CLI `--ivm algebraic|partition|full` (default algebraic), `Context.ivm`.
- Operator state is stored in the store's `ivm_state` table, in the same transaction as the rows, version and input versions. When there is no state or it is stale (state hash / input version / `ALG_VERSION`), all operators are evaluated bottom-up to build it. On `StateError` it is rebuilt; on `NeedFull` (a scalar subquery returning 2 or more rows) it falls back for that run only.
- The plan's `ivm.flow_stats` shows the flow's stats (method, fallback reason).

### 9.2 Design decisions
- Aggregation re-aggregates the affected groups rather than adding/subtracting COUNT/SUM. The same rule works for MIN/MAX/COUNT DISTINCT/registered aggregates (dsum, etc.), and correctness is easier to guarantee (performance is deferred).
- Expression evaluation is left to SQLite (each operator is executed as SQL over temporary tables). This gives the same semantics of functions, NULL and type affinity as full recomputation. Affinity is carried over only by "expressions that reference a column directly" and CAST.
- Non-deterministic constructs (bare columns not in GROUP BY, output expressions without an alias) are detected as unsupported.
- The first run after switching methods is a build (full evaluation). Tests confirm that the difference from the materialization is 0.
- The first plan after a flow's build reads the target once (the same conservative behavior as the previous full method). Subsequent plans do not read it.

### 9.3 Tests
- `tests/unit/test_algebraic_ivm.py` (49): random insert/delete/update (including duplicate rows, partial deletion, NULL keys) over 25 handwritten SQL statements × 6 seeds (every seed passes to the end with deltas); every time, the delta result == SQLite full recomputation (values and types, as a bag). State is dumped/loaded midway. Detection of 12 kinds of unsupported SQL. Duplicates and partial deletion, moving between groups and group disappearance, loss of the last match of a left row, whole-table aggregation over empty input. The 7 SQL statements of the real definitions (exercise_columns, final_grades, published_materials and its check, cle_to_koan mapping/holds, fs_to_cle mapping) are tested the same way.
- `tests/unit/test_algebraic_ivm.py` also includes non-aggregate scalar subqueries (0 rows → NULL, 1 row, 2 rows → NeedFull).
- `tests/integration/test_algebraic.py` (7): falls back only on the run where a scalar subquery returns 2 rows, builds on the next run, and returns to deltas on the one after. A chain of fictional views without partition declarations (aggregation, selection, broadcast join, param change) agrees with full recomputation at every one of 30 steps, fallback reason for non-equality correlation, only the upstream delta is passed along the chain (delta_in=2), delta 0 on method switch, recovery from corrupted state, algebraic maintenance of flow mappings.
- Existing: `test_ivm.py` is fixed to `ivm=partition` (verifying the previous method), with `ivm=full` as the oracle. `test_real_structures.py::test_final_grades_are_maintained_per_student` is parameterized over both methods.
- Mock-site compatibility: `test_e2e_lecture_docs.py` / `test_e2e_grades.py` include "apply with partition → switch to algebraic → no write proposals → the next change is 1 item via algebraic delta".
- Real local state (no access to the real site, no apply): `--ivm algebraic ivm-check --view published_materials` → 1st run build (changed=0), 2nd run none, check OK.
- Overall: 235 passed, 2 skipped in 2307.20s (+57 from 178 passed at Phase 1). After subsequent fixes (adding completeness.min_rows and the primary-key NULL check, stricter tests +2): fast suite 157 passed, mock-site e2e 42 passed (1999s).

### 9.4 Open issues
1. Aggregate deltas re-aggregate the affected groups (retaining the input state). Constant-time updates by adding/subtracting COUNT/SUM are not implemented (deferred to the performance-evaluation stage).
2. Unsupported: RIGHT/FULL outer joins, EXISTS/IN subqueries, non-equality correlated subqueries (e.g. ranking), window, LIMIT, UNION (with duplicate elimination). These fall back to partition / full.
3. The state retains the output of every operator (reduction of intermediate state is not implemented).
4. Since the default is now algebraic, the next plan in the real environment will build the operator state and read the target once (no write proposals are expected; confirmed on the mock site).
5. `final_grades`, which uses the real site's CLE grades view, has not been ivm-checked on the real local state (re-reading the base view would mean accessing the site). Verified on the mock site.

### 9.5 Final check (2026-12-07 night)
- **Compatibility on the real CLE and KOAN** (`--ivm algebraic` default, plan only, no apply. Only counts and methods were checked in the output; the full text is in the local `%LOCALAPPDATA%\dejima\logs\phase2_plan*.txt`):

| plan | Status | IVM |
|---|---|---|
| fs_to_cle 1st run | NOOP (unchanged 9), CLE not read | published_materials unchanged, flow mapping built (algebraic, delta_out 0, 9 rows) |
| cle_to_koan 1st run | NOOP (unchanged 65, hold 28), KOAN not read | Read CLE grades and the assignment list, changed 0. Built exercise_columns, final_grades and mapping (algebraic, delta_out 0, 65 rows) |
| 2nd run (both flows) | NOOP | Derived views and flows both `none` (no recomputation), target not read |

  Confirmed on real data that migrating the existing sync state created with the partition method to algebraic produces no delta (= no write proposals).
- **Genericity check**: no application names, Japanese literals or URLs in core (`src/dejima`). Two comments (examples mentioning lecture materials and grades) were changed to generic wording. Extended the check words of `test_genericity.py` (lecture, grade(s), student, KOAN column names, Japanese characters). The Phase 1–2 additions to core (`ddiv`, dialog declaration on click, re-navigation when the query is lost, waiting in assert_scope, deciding unsettled writes, algebraic IVM) are all generic features without application names, applied on the View definition / locator declaration side.
- **Provisional items on the definition side** (listed in §10): partition declarations (`incremental:`) remain in 3 definitions (optional declarations for `--ivm partition`; unnecessary with algebraic). `cle_materials` / `cle_lectures` are old definitions not referenced by the current flows (write BLOCKED, 3 unresolved locators). Tests use them to verify the read path.
- **Full test run**: see §10.1 below.

## 10. Current state and open issues (as of the end of Phase 2, 2026-12-07)

### 10.1 State
- Phase 1 (real Filesystem → CLE, real CLE → KOAN temporary save) and Phase 2 (algebraic IVM) are complete.
- KOAN only up to temporary save (finalization is prohibited; `koan.check.finalize_method` is forbidden).
- Full test run (after all Phase 2 fixes and the extension of the genericity check): **237 passed, 2 skipped in 2224.41s**.

### 10.2 Open issues (continuing)
| # | Category | Details | Source |
|---|---|---|---|
| 1 | IVM | Aggregation re-aggregates the affected groups. Updates by adding/subtracting COUNT/SUM and reduction of intermediate state are not implemented (performance evaluation not done; not needed at this stage) | §9.4 |
| 2 | IVM | Unsupported SQL (RIGHT/FULL joins, EXISTS/IN subqueries, non-equality correlation, window, LIMIT, UNION) falls back to partition/full (extension not needed at this stage) | §9.4 |
| 3 | Definitions | `cle_materials` / `cle_lectures` are old definitions (unused, write BLOCKED). Delete them or move them to fixtures together with cleaning up the tests | §9.5 |
| 4 | Definitions | Whether to keep the partition declarations (`incremental:`) (unnecessary with the algebraic default; for comparison and fallback) | §9.5 |
| 5 | CLE | sha256 is unobservable (asserted). Manual replacement on the CLE side cannot be detected | §5-4 |
| 6 | KOAN | Whether a confirmation dialog / completion screen appears after saving was not recorded (success confirmed by readback) | §8.3-1 |
| 7 | Grades | Handling of unsubmitted work (currently hold), letter-grade conversion, and the final-exam view (Excel) are not implemented | §8.3-2, §7.5-5 |
| 8 | Execution | No operation to resolve `concurrent` / `target_missing` conflicts (aligned manually) | §5-8 |
| 9 | Execution | If a file changes after plan, the insert becomes UNKNOWN (moving the hash check before the write would improve this) | §5-9 |
| 10 | Delta retrieval | `stat` does not detect content changes that keep size and mtime (recovered with `refresh --full`). `notify` and `changes` for real APIs are not implemented | §7.5-6, 7 |
| 11 | Performance | `read_key` reads everything | §5-7 |
| 12 | Operations | Deletion of the hidden empty CLE Document created during the investigation (user operation; status unconfirmed) | §5-12 |
| 13 | Out of scope | Bidirectional sync and propagation of deletions | §5-10 |

### 10.3 Resolved (main items)
From §1.3: the CLE gradebook, KOAN screens, grading formula and student ID correspondence; §5-1, 6, 11; from §6.3: KOAN input (confirmed via temporary save); §7.5-1 to 4 (run and confirmed in Phase 1); §8.3-3 (Phase 2). §5-2 (online-only) and §5-3 (sync scope) are in operation with the current definitions (any open questions are up to the instructor).

### 10.4 Next phase
Through application to new applications, advance the automatic generation of Relational View definitions and read/update adapters, and development support for them (design document §15).

## 11. Registration of v0.8 (2026-12-07)
The implementation as of the completion of Phase 2 was registered on GitHub (Private) as Dejima-web **v0.8**.
- Version: `pyproject.toml` / `dejima.__version__` = 0.8.0 (`dejima --version`).
- Checks before registration: no credentials, personal data, grade data, run logs, state DB, browser profile or lecture materials are included in the repository (all of them are on the `%LOCALAPPDATA%\dejima` side; student IDs and names in tests are dummies). The person-specific local path (lecture materials folder) was removed from `configs/params.defaults.yaml` and moved to the local `params.yaml` (confirmed that the run-time params are identical to before the move).
- Added: `scripts/install.ps1` (installs venv, dependencies and Chromium), a full rewrite of the README, `--version`.
- Test results (v0.8): 237 passed, 2 skipped.


## 12. v0.8.1: English documentation (2026-12-07)
All documentation registered on GitHub was unified in English; v0.8.1 = v0.8 + this change (no functional change). The `v0.8` tag was left unchanged.
- Translated in full (no content omitted; line, heading and table-row counts are identical to the Japanese originals, and every number, design decision D1-D44 and section reference was checked to be preserved): `README.md`, `DEJIMA_DESIGN.md`, `IMPLEMENTATION_STATUS.md`, `docs/operations.md`, `docs/security.md`, `docs/ui-discovery.md`, `docs/archive/DEJIMA_DESIGN_v0.1.md`.
- Comments in configuration files and tests: the only Japanese prose was translated; Japanese UI labels quoted in comments were kept and given English glosses. Source code (`src/dejima`) contained no Japanese.
- Kept unchanged (Japanese by necessity): strings, selectors and regular expressions needed to operate the CLE and KOAN UIs, Japanese literals in the generated adapters, and Japanese test data (file names, titles, labels of the mock sites). In the documents, such UI literals are kept verbatim with an English gloss.
- Definition hashes of all views and flows were confirmed to be unchanged by the comment edits (the real synchronization state is not affected).
- One cross-reference in `DEJIMA_DESIGN.md` §1 was corrected (future extensions are §15, not §13).
- Version: `pyproject.toml` / `dejima.__version__` = 0.8.1.
- From now on, documentation, code comments and commit messages on GitHub are written in English.
- Test results (v0.8.1): unit tests 93 passed (including the genericity check and loading/compiling of the real definitions; `validate` OK). No functional change from v0.8, so the browser-based mock end-to-end tests were not rerun; v0.8: 237 passed, 2 skipped.

## 13. v0.9: Make-like incremental synchronization (2026-12-08)
Goal: daily use of Dropbox folder -> CLE with one command, with deltas of data **and of view definitions**. Design: DEJIMA_DESIGN.md §7.3b, §7.4, §7.7, §7.8, §13 (D45-D47).

### 13.1 Implementation
| Requirement | Implementation |
|---|---|
| 1. Sync interface | `dejima sync --flow F [--approve P] [--dry-run]` (`sync.py`, generic): regenerate stale adapters -> plan -> NOOP, or show plan -> explicit approval (interactive `y` for the plan shown, or a plan-hash prefix) -> apply -> verify (a new plan must be NOOP). A plan blocked only by the unfinished operations of one stopped plan offers to resume that plan first. `Makefile`: every flow in `configs/flows` is a target (`make fs_to_cle`, `make plan-<flow>`, `make status`, `APPROVE=`). `dejima status [--flow F]` |
| 2. Change detection | Base-view data (files added / modified / removed: snapshot / `stat` deltas), view-definition files and parameter values (each materialization records the definition it was computed with, `view_meta.def_json`), upstream deltas. Reported per node in dependency order ("changes detected": mode, changed rows, reasons; parameter names only) |
| 3. Incremental view definition maintenance | `zset.definition_changes` matches the old and new operator trees; a changed σ (text or parameter values) emits σ_new(ΔC) ⊎ σ_{new∧¬old}(C_old) ⊖ σ_{old∧¬new}(C_old) (old parameters bound under renamed names, NULL-safe), the operators above apply their delta rules, so data and query deltas are handled together. Other changes (projection, join, aggregate, added/removed σ, schema, parts) are detected: rebuilt from the materialized inputs (stats `definition_delta: rebuilt: <reason>`) |
| 4. Multi-level DAG | `dag.py` (inputs, writes, topological order, downstream; cycles are definition errors). Each node compares its own recorded definition (not the transitive definition hash): an upstream definition change reaches downstream as a data delta; a definition change without effect does not bump the version and downstream nodes are `none` (target not read). Propagation history (P, baselines, bindings, pending) is keyed by flow and key and is untouched by definition changes. Unpropagated deltas: pending keys now saved atomically with D; per-version change log `view_log` (last 200 versions) from which a consumer that missed versions resumes (stats `resumed_inputs`) |

- `sqlalg`: σ operators keep their predicate expression (`pexpr`) for rendering with renamed parameters; operator naming is now deterministic per statement (it was a process-wide counter, so equal SQL compiled twice gave different column names).
- Fixed (found by `sync --approve`): a flow's D loaded from the store was padded with all target columns while a freshly computed D had the mapping's columns only, so the same plan had different hashes in consecutive runs. D is now loaded as stored.
- State migration: a materialization saved before v0.9 (no recorded definition) gets its definition recorded at the next run whose state hash is unchanged (no recomputation).

### 13.2 Design decisions
- Only selection-predicate changes are maintained as query deltas (the requested scope); every other definition change is detected and handled by rebuilding the operator states from the **materialized inputs** (correct, no external re-read).
- Old definitions are kept as SQL + types + parameter values and recompiled when needed (no pickled trees); values stay in the local store, stats carry parameter names only.
- `sync` never approves implicitly: no terminal and no `--approve` -> nothing is written. An approval given for a resumed plan does not extend to a new plan in the same run.
- A base view whose definition or parameters changed is still read in full (its file-hash cache is reused only when the definition is unchanged).

### 13.3 Verification
- Unit (`tests/unit/test_query_delta.py`, 30): 11 definition changes (parameter up/down, literal edit, predicate replaced, NULL parameter, CTE filter used twice, parameter -> literal, filter above a join, HAVING, filter below an aggregate, unused parameter) × with/without a simultaneous random data delta × 8 seeds: maintained result = SQLite evaluation of the new definition, emitted delta = new - old; raising a bound emits exactly the entering rows; 7 kinds of unsupported definition change are detected.
- Integration (`tests/integration/test_sync.py`, 16), fs_to_cle on the mock CLE editor with the real definitions: NOOP without reading the target; file added (new version -> one update), file modified (one update, asserted); range 4 -> 5 by parameter (one insert, query delta over 4 changed σ: CTE used twice in the transform and in the completeness check; flow `algebraic`; P and baselines of the other keys unchanged); range by editing the SQL literal; lowering the range (nothing deleted); files added together with a range change (update + insert); failed insert resumed by the next sync (no second document); no write without approval, then approval by hash; failure between view saves resumed from the change log. Fictional two-level chain: upstream definition change cascades as a data delta; downstream definition change leaves upstream `none`; definition change without effect stops the cascade (target not read); data + definitions at once (ivm-check oracle OK); unsupported change (projection) rebuilt safely. CLI: NOOP output, non-interactive refusal, `status`.
- Real systems (plan / dry-run only; no apply; output reduced to counts and modes):
  - fs_to_cle with the current parameters: NOOP, CLE not read (definitions recorded on the existing state).
  - fs_to_cle with `DEJIMA_PARAM_LECTURE_UP_TO=10` (environment only, no file changed): published_materials `algebraic` with `query delta: 4 changed selection(s)`, fs_materials changed 0, flow +1: **exactly one insert, lecture 10**; not applied. Run again with the configured value: NOOP, 0 pending keys.
  - cle_to_koan (counts only): NOOP (CLE grades had changed since the last run; 39 keys held), no write proposals.
- `make` is not installed on the development machine: the Makefile was not executed (the same commands via `scripts/dejima.ps1` were).
- Test results (v0.9): see §13.4.

### 13.4 Test results
- Full suite: **283 passed, 2 skipped** in 3470 s (2026-12-08, Windows 11, Python 3.12.10). Skips are environment-dependent (Windows credential store test, symlink permission).
- New in v0.9: unit `test_query_delta.py` 30 passed; integration `test_sync.py` 16 passed (1166 s on its own).

### 13.5 v0.9.1: daily operation on the real system (2026-12-08)
- GNU make 4.4.1 installed (`winget install --id ezwinports.make`); `make validate`, `compile`, `status`, `plan-fs_to_cle`,
  `fs_to_cle` run through the Makefile.
- New parameter `NEW_LECTURE_VISIBILITY` (user decision 2026-12-08: lecture 10 is created hidden from students). The flow
  mapping outputs it as the payload column `visibility`; the insert steps choose that option
  (`cle.document.visibility_option`, the surveyed MUI options VISIBLE / HIDDEN). Visibility stays unsynchronized: existing
  documents are never changed. Mock test `test_insert_new_lecture_hidden`.
- `LECTURE_UP_TO` 9 -> 10 in `params.defaults.yaml`. `make plan-fs_to_cle`: published_materials query delta
  (4 changed selections), flow mapping rebuilt (projection changed) with 9 keys unchanged: **one insert, lecture 10**.
  `make fs_to_cle APPROVE=<hash>`: APPLIED, verified by readback (sha256 asserted), verify NOOP. Read back from CLE:
  "10 講義資料" (lecture materials 10) `HIDDEN` with `第10回：6章.pdf`; lectures 1-9 unchanged (lecture 6 keeps its release
  condition). `make fs_to_cle` again: NOOP (target not read), 0 pending keys.

- Tests: `make test` 283 passed, 2 skipped, 1 failed (the algebraic-IVM unit test lacked the new mapping parameter); after adding it, unit tests 123 passed. Total: 284 passed, 2 skipped.
