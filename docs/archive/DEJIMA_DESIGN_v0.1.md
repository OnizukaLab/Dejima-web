# Bidirectional Integration of Personal Data and Applications
## A General-Purpose Relational View / Update Propagation Platform - Implementation Design Document v0.1 (archived)

Audience: Claude Code. Windows / Python 3.12 is the initial implementation environment. This text is implementation instructions, not the results of investigating the post-authentication UIs of CLE and KOAN.

## 1. Goals and non-goals

Without replacing existing applications, expose the filesystem, Web UIs and APIs through the same relational view interface. Generate executable adapters from view definitions and read/write mappings, and propagate deltas according to inter-application correspondences defined in SQL. We borrow the ideas of Dejima's shared views and bidirectional transformations, but state explicitly that we cannot control the transactions of external applications.

The initial cases are (A) filesystem -> CLE lecture materials and (B) CLE gradebook -> KOAN grades. The materials of A and the grades of B are independent flows; uploading materials does not directly cause grade updates. Unidirectional propagation is implemented first; bidirectional propagation is a future extension of the same interface. CRDTs, continuous sync, fully automatic understanding of arbitrary Web pages, automatic deletion of existing materials, and automatic finalization of grades are out of the initial scope.

### Work locations

- Repository: `<repository>`
- Materials source: `<MATERIALS_ROOT>`
- CLE outline: `https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/outline`
- CLE grades: `https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/grades?gradebookView=list`
- KOAN: `https://koan.osaka-u.ac.jp/campusweb/campusportal.do?page=main&tabId=si`

Only source code, definitions, anonymized fixtures and design/progress documents go in the shared folder. Real data, grade snapshots, authentication state, the browser profile and run logs go under `%LOCALAPPDATA%\dejima` (access-restricted). Do not create the SQLite runtime DB inside the Dropbox-synced folder.

## 2. Architecture

```text
 App A / Filesystem       App B / Web UI           App C / API
       | read/write           | read/write             |
       +------ Generated adapters (common protocol) ---+
                              |
                      Relational View Layer
                   typed rows + keys + capabilities
                              |
              SQL mapping / diff / propagation planner
                              |
           approval → execution → readback verification
                              |
                local SQLite state / operation journal
```

The core knows nothing about CLE, KOAN, course IDs, grading formulas or UI selectors. Application-specific information is confined to YAML, adapter plugins and investigated selector manifests. Widen the range of new sources/targets that can be supported just by adding configuration. Read-only sources are also allowed. The SQL result is transformed to fit the target's view, and the delta against the target is generated. Each adapter's read/write definitions are independent; do not assume that an inverse of read always exists.

## 3. Technology stack (initial choices)

- Python 3.12, Pydantic v2 (DSL IR validation), PyYAML safe_load, SQLite (snapshot/journal/SQL), Playwright Python (headed Chromium, browser automation), Jinja2 (code generation), pytest.
- CLI with argparse or Typer. Pin dependency versions with a lockfile. Do not require an LLM at run time. Claude Code is used for writing definitions, investigating selectors, extending adapters and generating tests.
- Allow only a single SELECT / WITH SELECT in SQL, and forbid side effects with a read-only temporary DB, an authorizer, etc. Do not allow external file reads, arbitrary Python expressions or shell execution from the DSL.
- If the UI has an official API/CSV export/import, investigate it; it may be preferred within the range of permitted operations. Browser automation reproduces the legitimate operations of a normal user. Circumventing MFA/CAPTCHA/access restrictions is prohibited.

## 4. Directory layout

```text
dejima/
  DEJIMA_DESIGN.md
  README.md
  IMPLEMENTATION_STATUS.md
  pyproject.toml
  .gitignore
  configs/
    views/{fs_materials,cle_materials,cle_grades,koan_grades}.yaml
    flows/{fs_to_cle,cle_to_koan}.yaml
    selectors/{cle,koan}.yaml
  schemas/{view,flow}.schema.json
  src/dejima/
    dsl.py              # parse / validate / normalize IR
    compiler.py         # IR → generated adapter + manifest
    adapter.py          # protocol / common types
    drivers/{filesystem,browser,mock}.py
    store.py            # SQLite snapshot + journal
    mapping.py          # SQL evaluation
    planner.py          # desired/current/baseline diff
    executor.py         # approved operations / verification
    cli.py
  generated/            # deterministic generated code; no credentials
  tests/{unit,integration,fixtures}/
  docs/{ui-discovery,security,operations}.md
```

## 5. Relational View Definition Language (RVDL v0.1)

YAML is the notation of the DSL. A view defines a logical schema, primary key, read plan, write plan, target scope and snapshot completeness conditions. Column types are string, integer, decimal, boolean, datetime, path, sha256. Nullability is explicit. Null is forbidden in keys. Decimals are not implicitly converted to floating point. Unknown, NULL and 0 are distinguished.

### 5.1 Syntax and semantics

```yaml
version: 1
view: example
schema:
  columns:
    id: {type: string, nullable: false}
    value: {type: string, nullable: true}
  primary_key: [id]
capabilities: [read, insert, update]  # delete optional
scope: {kind: fixed, id: example_scope}
read:
  driver: browser
  page: https://example.invalid/
  steps: []
  emit: {}  # column → typed extraction expression
  completeness: {required: true}
write:
  insert: {steps: [], verify: readback}
  update: {steps: [], verify: readback}
```

`steps` is a typed instruction sequence. Instructions allowed in v0.1: navigate, assert_visible, click, fill, select, upload, wait_visible, wait_hidden, extract_rows, paginate, assert_scope, assert_unique, scan_files, stat, hash_file. Browser locators prefer role + accessible name, testid and label; CSS is used sparingly. `locator_ref` refers to a symbol in a separate manifest. Unresolved locators, ambiguous matches, undefined columns and type mismatches are errors at compile time or before execution. `bind` is only a typed reference from old/new/key/context/row. `upload` accepts only real files inside a permitted root. `extract_rows` has extraction rules for all columns, a termination condition for pagination, and row-count verification. Embedding arbitrary code is prohibited; if needed, extend with an explicitly registered driver plugin.

The example YAML below are concrete instances of the IR above; the symbolic locators are filled in after investigation. Driver-specific short forms of scan/extract/mutation plans are normalized and converted into steps. Unknown fields are rejected.

### 5.2 Adapter protocol

```python
@dataclass(frozen=True)
class Snapshot:
    view_id: str
    scope_id: str
    rows: tuple[dict, ...]
    complete: bool
    captured_at: datetime
    diagnostics: tuple[str, ...]

@dataclass(frozen=True)
class Mutation:
    op_id: str
    view_id: str
    kind: Literal['insert', 'update', 'delete']
    key: dict
    before: dict | None
    after: dict | None

class Adapter(Protocol):
    def describe(self) -> ViewSchema: ...
    def read(self, ctx: Context) -> Snapshot: ...
    def read_key(self, key: dict, ctx: Context) -> dict | None: ...
    def apply(self, mutation: Mutation, ctx: Context) -> ApplyResult: ...
```

`read_key` distinguishes absence from read failure. `apply` returns APPLIED / ALREADY_APPLIED / CONFLICT / FAILED / UNKNOWN. apply on a read-only adapter raises UnsupportedOperation. Checking the old value before execution and readback after writing are the responsibility of the common executor; UI-specific operations are the responsibility of the adapter. Comparison and update are prohibited when the views' scopes differ.

## 6. Example A: Filesystem -> CLE lecture materials

### 6.1 Filesystem view (implementable definition)

```yaml
version: 1
view: fs_materials
schema:
  columns:
    relative_path: {type: string, nullable: false}
    title: {type: string, nullable: false}
    file_path: {type: path, nullable: false}
    size: {type: integer, nullable: false}
    sha256: {type: sha256, nullable: false}
  primary_key: [relative_path]
capabilities: [read]
scope: {kind: fixed, id: math2_materials}
read:
  driver: filesystem
  root: '<MATERIALS_ROOT>'
  recursive: false
  include: ['*.pdf', '*.pptx', '*.docx', '*.txt', '*.zip']
  exclude: ['~$*', '*.tmp', '.*']
  emit:
    relative_path: {from: relative_path}
    title: {from: stem}
    file_path: {from: absolute_path}
    size: {from: size_bytes}
    sha256: {from: sha256}
  completeness: {required: true}
```

One material item per file. The extension list and non-recursion are initial assumptions and must be configurable. Handle Japanese Unicode/Windows paths, and stop on normalization collisions to the same key. Access outside the root via symlinks/reparse points is prohibited. If a Dropbox online-only file has not been fetched, fail explicitly. Detect changes during reading with stat/hash before and after the scan. Do not sync if the full scan does not complete.

### 6.2 CLE materials view (post-authentication investigation required)

```yaml
version: 1
view: cle_materials
schema:
  columns:
    source_key: {type: string, nullable: false}
    remote_id: {type: string, nullable: true}
    title: {type: string, nullable: false}
    sha256: {type: sha256, nullable: true}
    file_path: {type: path, nullable: true}
  primary_key: [source_key]
capabilities: [read, insert, update]
scope: {kind: fixed, id: '_238207_1:materials'}
read:
  driver: browser
  page: 'https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/outline'
  extract: {locator_ref: cle.materials.rows, manifest: cle_materials}
  completeness: {required: true}
write:
  insert:
    steps:
      - {op: assert_scope, ref: cle.course_identity}
      - {op: click, locator_ref: cle.materials.add}
      - {op: upload, locator_ref: cle.materials.file_input, bind: new.file_path}
      - {op: fill, locator_ref: cle.materials.title, bind: new.title}
      - {op: click, locator_ref: cle.materials.save}
    verify: readback
  update:
    steps:
      - {op: assert_scope, ref: cle.course_identity}
      - {op: click, locator_ref: cle.materials.edit_by_remote_id, bind: old.remote_id}
      - {op: upload, locator_ref: cle.materials.replace_file, bind: new.file_path}
      - {op: fill, locator_ref: cle.materials.title, bind: new.title}
      - {op: click, locator_ref: cle.materials.save}
    verify: readback
```

These steps are a conceptual example. Replace them after investigation to match Ultra's actual create menu, attachment and editing UI. For the visibility of materials, initially prefer hidden/draft if possible; publishing is a separate approval operation. Do not automatically match existing materials by title alone.

`source_key` is an external key (relative_path), not a CLE native ID. The target read adapter joins the remote ID with a local binding table to construct the managed view. Unmanaged items are kept in a separate raw view and used to detect manual registrations and same-name collisions. On first creation, record in the binding the remote ID that readback could confirm uniquely. On failure or lost response, do not re-create automatically; check the candidates. If sha256 cannot be obtained directly from CLE, either verify with a permitted download or record the hash at the time of a confirmed upload in the journal, distinguishing observed values from inferred values. If external changes cannot be verified, automatic replacement is prohibited.

A file rename is treated as a new item plus an unmatched old material; initially, nothing is deleted and it is presented to a human. A replacement candidate is generated only when the byte content changes. If an existing update function for materials cannot be confirmed, disable the update capability and fall back to manual handling.

### 6.3 Flow definition

```yaml
version: 1
flow: fs_to_cle
sources: [fs_materials]
target: cle_materials
mapping:
  sql: |
    SELECT relative_path AS source_key, title, sha256, file_path
    FROM fs_materials
  key: [source_key]
  managed_columns: [title, sha256]
  payload_columns: [file_path]
policy:
  direction: forward
  insert: approve
  update: approve
  delete: never
  conflict: stop
```

remote_id is a target-managed column; file_path is a write payload, not something compared with the target. Rows that disappear from the managed set are only reported.

## 7. Example B: CLE -> KOAN grades

### 7.1 CLE gradebook read view

```yaml
version: 1
view: cle_grades
schema:
  columns:
    student_id: {type: string, nullable: false}
    assessment_id: {type: string, nullable: false}
    score: {type: decimal, nullable: true}
    max_score: {type: decimal, nullable: true}
    status: {type: string, nullable: false}
  primary_key: [student_id, assessment_id]
capabilities: [read]
scope: {kind: fixed, id: '_238207_1:gradebook'}
read:
  driver: browser
  page: 'https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/grades?gradebookView=list'
  extract: {manifest: cle_grades, locator_ref: cle.grades.rows}
  completeness: {required: true}
```

If the real gradebook is in wide format, unpivot the assessment columns into long format. If grade values do not appear in the gradebook list, investigate a permitted CSV export or the individual grade UI. Verify that all students, the target exercises and all pages are retrieved. Confirm the distinction among not submitted, not graded, exempt, graded and finalized; do not turn unknown into 0. Student IDs are strings, preserving leading zeros. Do not join on display names. Use stable assessment IDs. If CLE and KOAN use different ID schemes, prepare an explicit mapping table and confirm it is one-to-one.

### 7.2 KOAN target view

```yaml
version: 1
view: koan_grades
schema:
  columns:
    student_id: {type: string, nullable: false}
    course_id: {type: string, nullable: false}
    grade: {type: string, nullable: true}
    registration_status: {type: string, nullable: false}
  primary_key: [course_id, student_id]
capabilities: [read, update]
scope: {kind: fixed, id: '${KOAN_COURSE_SCOPE}'}
read:
  driver: browser
  page: 'https://koan.osaka-u.ac.jp/campusweb/campusportal.do?page=main&tabId=si'
  extract: {manifest: koan_grades, locator_ref: koan.grades.rows}
  completeness: {required: true}
write:
  update:
    steps:
      - {op: assert_scope, ref: koan.course_identity}
      - {op: assert_visible, locator_ref: koan.grades.editable}
      - {op: fill, locator_ref: koan.grades.cell_by_student_id, bind: new.grade, key_bind: key.student_id}
      - {op: click, locator_ref: koan.grades.save_draft}
    verify: readback
```

The KOAN course scope (academic year, term, course code, instructor in charge), the actual grade format, the input fields and whether draft saving is possible are unconfirmed. Initially read-only; enable update after observing the legitimate editing screen. If no draft function exists, do not automatically substitute the finalize button. Adding or removing students, finalizing grades and cancelling finalization are prohibited. If the screen uses a batch-save form, implement a separate batch adapter and, before saving, confirm that the delta of the whole screen consists only of approved changes. Do not change the values of unrelated rows.

### 7.3 Mapping / grading rules

The actual grading formula has not been provided, so do not decide on totals or letter grades arbitrarily. First, the instructor in charge approves a configuration and fixtures that make explicit the target exercises, point allocation, handling of missing values, rounding, pass determination, letter-grade conversion and manual adjustments. Example: for testing only, stringify the sum of A1/A2. The SQL below is not used in production.

```yaml
version: 1
flow: cle_to_koan
sources: [cle_grades]
target: koan_grades
mapping:
  sql: |
    SELECT student_id, :course_id AS course_id,
           CAST(SUM(score) AS TEXT) AS grade
    FROM cle_grades
    WHERE assessment_id IN ('A1', 'A2')
    GROUP BY student_id
    HAVING COUNT(DISTINCT assessment_id) = 2
       AND COUNT(score) = 2
       AND SUM(CASE WHEN status = 'graded' THEN 1 ELSE 0 END) = 2
  params: {course_id: 'TEST_ONLY'}
  key: [course_id, student_id]
  managed_columns: [grade]
policy:
  direction: forward
  insert: never
  update: approve
  delete: never
  conflict: stop
  production_enabled: false
```

Students excluded by the HAVING above are not deleted or updated to 0 points. The reasons for holding are presented in a separate report. A difference between the set of target students and the set of students registered in KOAN is a validation error or a hold. When a late submission turns a missing value into a graded one, only that student's desired row changes, and an update candidate is generated for that student. Submitted but not yet graded is not updated.

## 8. Delta update and consistency

Each run obtains the source snapshot S, the mapping result D, the target snapshot T and the baseline B of the last successful sync. Initially, SQL is recomputed from complete snapshots and only the delta is applied externally (external delta propagation). Do not confuse this with true incremental view maintenance. In the future, add IVM that derives the affected set from changed rows and dependent keys.

| Condition (per key) | action |
|---|---|
| D = T | no-op; establish baseline if verifiable |
| D != T, T = B, D != B | source-side change -> update candidate |
| D = B, T != B | manual change on the target side -> conflict/keep |
| D != B, T != B, D != T | concurrent conflict -> stop |
| no baseline, existing value, mismatch | initial adoption conflict -> explicit approval |
| no target, desired exists | candidate only if insert is permitted |
| no desired, target exists | not deleted initially; reported as held |

Compare only managed_columns. Normalization rules for comparison (numbers, line breaks, strings) are made explicit in the view definition. Unknown values are not considered equal. The baseline is the last confirmed sync result and does not advance on read failure. If the completeness of the source/target snapshots is insufficient, stop plan generation. Duplicate keys, course mismatch, expired authentication and UI structure changes are also stop conditions.

### 8.1 Operation journal

SQLite: `snapshots(run_id, view_id, scope_id, captured_at, complete, schema_hash)`, `snapshot_rows(snapshot_id, key_json, row_json, row_hash)`, `bindings(view_id, scope_id, source_key, remote_id, verified_at)`, `baselines(flow_id, key_json, row_json, verified_at)`, `runs(run_id, flow_id, config_hash, status)`, `operations(op_id, run_id, key_json, before_json, after_json, status, attempts, error_class)`.

op_id is a stable ID based on flow/scope/key/desired hash/baseline revision/run id (preserved when resuming the same plan). Commit the intent to the journal before apply. The processing order is precondition read -> apply -> readback -> baseline commit. On failure, stop subsequent operations. If success is unknown after a timeout, mark it UNKNOWN, do a readback and confirm before retrying. If the external UI has no atomic compare-and-swap, a race remains between precondition and apply. Do not claim strong atomicity/exactly-once.

Concurrent apply on the same PC is prohibited with a file lock. Not running simultaneously from different PCs is an initial operational constraint. Erroneous updates are not rolled back automatically; a compensation plan showing reversibility and old values is approved separately.

## 9. Code generation

`compile` is YAML -> Pydantic IR -> semantic validation -> deterministic Jinja2 Python generation -> import/type check -> manifest hash generation. For each view, output `generated/<view>.py`, converting the read/write plans into typed driver instructions. The generic runtime is reused; it is not necessary to generate all browser processing every time. However, the generated artifact is not a mere empty stub but an adapter class that executes the defined processing. Unresolved selectors are explicitly treated as blocked. It can be regenerated when definitions change; hand-editing generated files is prohibited in principle.

Compiler checks: column/PK/capability consistency, mapping output vs. target types, managed/payload columns, scope, locator resolution, write verify, permitted domains, path root, production gate, unknown fields, SQL constraints. Include the definition hash and compiler version in the generated artifacts. On regeneration, same input -> same content. Write validation tests for the DSL schema and samples.

## 10. CLI / operator workflow

```powershell
cd '<repository>'
# CLI names are implementation contracts, not existing commands
python -m dejima validate --config configs
python -m dejima compile --config configs
python -m dejima discover --view cle_materials
python -m dejima discover --view cle_grades
python -m dejima discover --view koan_grades
python -m dejima pull --view fs_materials
python -m dejima plan --flow fs_to_cle
python -m dejima apply --plan PLAN_ID --approve
python -m dejima verify --run RUN_ID
python -m dejima plan --flow cle_to_koan
```

In `discover`, a human logs in through a headed browser and the user navigates to the specified screen. Selectors are investigated with minimal DOM/accessibility information. Real data is not sent to the shared folder or to an LLM. `pull` only reads, `plan` only reads/diffs, and only `apply` is allowed to write. A plan displays the target scope, number of operations, old and new values, conflicts, holds, config hash and expiry, and approval is tied to that plan hash. If anything changes, re-plan and re-approve. KOAN requires both production enablement and explicit approval.

## 11. Implementation order and acceptance tests

1. Implement the DSL/schema/adapter protocol, mock driver and compiler. Reject unknown instructions, columns and duplicate keys. Test that adding another fictitious application requires no core changes.
2. Implement the filesystem driver + SQLite snapshot + SQL mapping + diff + journal. Test Japanese paths, same-name stems, changes, deletions, read failures and online-only files.
3. Implement mock CLE/KOAN as local HTML fixtures and generate Playwright adapters. Confirm: creating one material, no-op on re-run, one update on content change, conflict with an existing same-name item, and no double creation on lost response (stop when unknown).
4. With grade fixtures, test 3 or more students, multiple exercises, not graded, late submission, ID mismatch, manual correction, finalized, and missing pages. After late grading, there is an update candidate for only one student. Real data is not used.
5. Read-only discovery of the real CLE/KOAN screens. Record in docs/ui-discovery the selector manifest, page transitions, stable IDs, list completeness, save unit, permitted API/CSV and permissions. Personal data is anonymized.
6. For one CLE test material chosen by the instructor, plan -> approve -> execute -> confirm. Also confirm the visibility scope. For KOAN, before writing real grades, confirm the grading formula, course correspondence, whether drafts are possible and the university's operational rules. No automatic finalization is done with real data.

### Evaluation metrics

Adapter creation effort, number of configuration lines, amount of generated code, number of core changes, read accuracy, update match rate, number of erroneous updates, number of delta updates, difference from full rewrite, number of writes on re-run, stop rate on UI changes, conflict detection, execution time. To evaluate generalization through the DSL, add another fictitious application and, in the future, researchmap/email, etc. The research novelty of the implementation is verified separately through a related-work survey.

## 12. Instructions to Claude Code

First read this file and check the existing repository. Do not fill in undecided items in the design on your own; record decisions, assumptions and unconfirmed items in IMPLEMENTATION_STATUS.md. Implement Phases 1-4 first and report the pytest results and the commands to reproduce them. Phase 5 proceeds only with legitimate read-only operations using a browser authenticated by the user. Do not request, store or log credentials. Changes to the real sites follow the approval procedure of Phase 6. If the design document and the code diverge, record the reason.

Initial completion criteria: 4 view definitions, 2 flows, DSL validation, executable adapter generation, a generic planner/executor, mock E2E tests, dry-run plan, delta updates, re-run safety, and explicit marking of places not yet confirmed on the real sites. Do not add CLE/KOAN-specific logic to the core.

## 13. Future extensions

For bidirectional propagation, treat updates by multiple peers to the same shared view as deltas, and add origin, version, provenance, echo suppression and conflict policy. Reverse mapping requires an explicit putback, and the conditions under which GetPut/PutGet etc. hold are verified. Back-propagation from an aggregated final grade to individual exercise scores is generally not unique, so it is not generated automatically. CRDTs are considered only for suitable data types such as commutative operations, sets and counters. Do not assume that side effects on external applications can be solved by CRDTs alone.
