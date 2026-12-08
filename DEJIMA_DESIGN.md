# Dejima: A Bidirectional Integration Platform for Personal Data and Applications — Design Specification v0.2

- Version: v0.2 (2026-12-07). Incorporates v0.1 (the initial implementation instructions, `docs/archive/DEJIMA_DESIGN_v0.1.md`), the design decisions D1–D37 made during implementation, and the ChatGPT design review (2026-12-07).
- Implementation: Dejima-web v0.8.1 (as of the completion of Phase 2, including the algebraic IVM of §7.3a; v0.8.1 = v0.8 with English documentation).
- This document contains **only the design specification**. Whether something is implemented, test results, the status of investigations of the real sites, and open issues are recorded in `IMPLEMENTATION_STATUS.md`. Which of "implemented / verified only with mocks / design only" applies to each feature of this document is also shown there, in the correspondence table of its §2.
- The correspondence between design decision numbers (D1…) and the sections of this document is summarized in Appendix A.

---

## 1. Purpose, Scope, and Principles

### 1.1 Purpose
Without replacing existing applications, expose file systems, Web UIs, and APIs as the same kind of **relational view** (typed rows, primary keys, capabilities). On top of that, declare the correspondences between views in SQL and propagate changes as deltas only.

This platform borrows the ideas of Dejima's shared views and bidirectional transformations. However, it cannot control the transactions of external applications. Therefore it does not guarantee atomicity or exactly-once delivery. Instead, it makes each stage of propagation verifiable, resumable, and compensable (§9).

### 1.2 Application examples (not part of the platform)
- (A) Lecture materials: Filesystem (a Dropbox folder) → lecture Documents in CLE
- (B) Grades: CLE gradebook → conversion → KOAN grade registration (up to temporary save only)

The file system, CLE, and KOAN are merely application examples. The core (`src/dejima`) contains no application-specific names or logic. This rule is checked mechanically by the genericity tests.

### 1.3 Principles
1. **Confine application-specific logic to declarative definitions.** These are view definitions (RVDL), manifests (locators), flow definitions, and the adapters generated from them; the core implements only generic instructions.
2. **LLMs are used for writing definitions and for investigation.** Normal propagation is executed by deterministic programs. No LLM is needed at run time.
3. **Produce a dry-run (plan) before updating a real system.** Approval is bound to the plan hash. Registration or finalization of grades is never executed without explicit approval. Finalizing grades is outside the scope of automation.
4. **Sensitive information is processed locally only.** Student IDs, grades, and credentials are not stored in shared folders and are not exposed to LLMs or shared logs (§10).
5. **Do not fill in unverified facts with guesses.** A locator that has not been investigated is marked `unresolved`, and any path that uses it becomes BLOCKED.
6. **Deletions are not propagated** (`delete: never`). Deletion as compensation is also limited to explicit operations with approval.

### 1.4 Out of scope
CRDTs, always-on synchronization daemons, fully automatic understanding of arbitrary Web pages, automatic deletion of materials, automatic finalization of grades, bidirectional synchronization (future extension in §15).

---

## 2. Architecture

```text
 External systems    Filesystem        Web UI (CLE, KOAN)        API / CSV
                        |                   |                       |
 Generated adapter  read / write / read_changes (common protocol, generic drivers)
                        |                   |                       |
 base views      fs_materials         cle_grades, ...          (optional)
 (delta capture)  └─ delta: stat ─┘    └─ delta: snapshot ─┘   └─ delta: changes
                        |
 derived views   published_materials, final_grades       ← SQL (read_view + transform)
 (IVM)           ΔV = f(ΔR) (partition-local recomputation; full recomputation if non-local)
                        |
 flows           mapping SQL → D (desired rows). D is also maintained incrementally as a derived view
                        |
 planner         pending = {k | D[k] ≠ P[k]} (P = propagated) → decision table using target T and baseline B
                        |
 approval        explicit approval bound to the plan hash (production gate)
                        |
 executor        per-stage journal → precondition → apply → postcondition → readback
                 on failure: resume (forward recovery) or compensate (with approval)
                        |
 local state     %LOCALAPPDATA%\dejima\state.db (snapshot, materialization, binding, baseline, journal)
```

The core knows nothing about CLE, KOAN, course IDs, grading formulas, or UI selectors. New sources and targets can be handled just by adding definitions. Read-only sources are also supported. The read and write of each adapter are defined independently. We do not assume that an inverse of read exists.

---

## 3. Technology Stack
- Python 3.12, Pydantic v2 (validation of the DSL IR), PyYAML (`safe_load`; duplicate keys are rejected), SQLite (snapshots, journal, SQL evaluation), Playwright (Chromium), Jinja2 (code generation), pytest.
- SQL is limited to a single SELECT (including WITH). Side effects are prohibited by using a temporary DB and an authorizer. The DSL does not allow reading external files, arbitrary Python expressions, or shell execution. Decimals are held as normalized strings. The aggregate function `dsum()`, the functions `dadd/dmul/dround`, and the regular-expression functions `regex_extract/regex_match` are provided.
- When a UI has an official API or CSV export/import, that is preferred within the permitted range. Browser automation only reproduces ordinary user operations and does not circumvent MFA, CAPTCHAs, or access restrictions.

## 4. Directory Layout
```text
dejima/
  DEJIMA_DESIGN.md  IMPLEMENTATION_STATUS.md  README.md
  configs/{views,flows,selectors}/*.yaml, params.defaults.yaml   # application-specific definitions (shareable, no real data)
  schemas/{view,flow,manifest}.schema.json
  src/dejima/   dsl, compiler, templates/, runtime, adapter, drivers/{filesystem,browser,mock,csvfile,view},
                mapping, ivm, planner, executor, store, credentials, discover, cli
  generated/    generated adapters (deterministic; do not edit by hand)
  tests/{unit,integration,fixtures}/   docs/{ui-discovery,security,operations}.md, docs/archive/
```

---

## 5. RVDL v0.2 (Relational View Definition Language)

Written in YAML and normalized into a Pydantic IR. Unknown fields, duplicate keys, undefined columns, and type mismatches are rejected.

### 5.1 Common part of a view
```yaml
version: 1
view: <name>
schema:
  columns: {<col>: {type: string|integer|decimal|boolean|datetime|path|sha256, nullable: bool,
                    compare: {...}, pattern: <regex>}}
  primary_key: [<col>...]
capabilities: [read, insert, update]      # delete is optional (not propagated by default)
scope: {kind: fixed, id: '${PARAM}:...'}  # views with different scopes are never compared or updated against each other
manifest: <manifest name>                 # browser locators / pages / tables (D1)
safety: {sensitive: bool, production_gate: bool}
```
- NULL cannot be used in keys. unknown, NULL, and 0 are distinguished. Decimals are never implicitly converted to float.
- `pattern` expresses the range of values the target accepts. Out-of-range values are not written but put on hold (D33).
- `${PARAM}` is resolved from `%LOCALAPPDATA%\dejima\params.yaml`, environment variables, and `configs/params.defaults.yaml`. Unresolvable references become BLOCKED (D13, D22).

### 5.2 read
```yaml
read:
  driver: filesystem | browser | mock | csv | view
  steps: [...]                 # typed instruction sequence (table below)
  emit: {col: {from: field}}   # projection of a single table
  transform: {sql: ...}        # raw table (into) → typed rows (D3)
  raw_types: {...}
  completeness: {required: true, min_rows: n, checks: [{sql, message}]}   # D33
  delta: {...}                 # how deltas are captured (§7.2)
incremental: {...}             # incremental maintenance of derived views (§7.3)
```

| driver | instructions |
|---|---|
| filesystem | `scan_files` (root, include/exclude, recursive, `online_only: fail|hydrate|skip`). Symlinks and paths outside the root are rejected, and changes during reading are detected |
| browser | `navigate`, `follow`, `assert_scope`, `assert_visible`, `assert_unique`, `extract_rows` (pagination `load_more|scroll`, `stable_ms`), `extract_each`, `click`, `fill`, `select`, `upload` (`expect_sha256`), `wait_visible`, `wait_hidden`, `capture` |
| view | `read_view` (reads the rows of another view as a raw table; D37) |
| mock / csv | for fictional applications and for local CSV files (D14) |

Locators are placed symbolically in the manifest (D1). They are specified by one of role+name, testid, label, text, css, frame, or within. A path that uses a locator with `status: unresolved` becomes BLOCKED (D2, D31). A definition that references a locator with `forbidden: true` (grade finalization, deletion, etc.) is a compile error (D18). The click method is chosen with `click: pointer|dispatch`. File selection uses `file_chooser: true`; specifying `file_picker: input` in the manifest hides the File System Access API before the page loads (D37). Automatic sign-in is declared in the manifest's `login:` (D35).

### 5.3 Identity binding (targets that cannot hold external keys)
```yaml
identity:
  external_key: [lecture_no]   # the flow's key (cannot be stored in the target)
  native_key: document_id      # the target's ID
  recorded_columns: [sha256]   # columns not observable in the target; recorded at write time (provenance=asserted, D5)
  claim: {match: [title], adopt_match: [...]}   # identifying newly created items, adopting unmanaged items (D4, D11, D36)
```
Bindings (native → external key) are kept in local state. On read, items with a binding become managed rows, and items without one become unmanaged. If an unmanaged item with the same claim value exists, an insert stops with `unmanaged_duplicate` (D20).

### 5.4 write
```yaml
write:
  driver: <defaults to read.driver>
  insert | update | delete:
    guard: {column: registration_status, in: [unregistered, draft]}   # D16
    verify: readback
    steps: [...]          # single-stage write (traditional form)
    stages: [...]         # multi-stage write (§9.2). Mutually exclusive with steps
  update_batch:           # per-screen batch save (§9.5)
    max_rows: n
    steps: [..., {op: for_each_op, steps: [...]}, ...]
```
Bindings can refer to the following: `new.x` (desired value), `old.x` (current value), `key.x`, `ctx.x` (param), `cap.x` (value captured in §9.2).

### 5.5 flow
```yaml
version: 1
flow: <name>
sources: [<view>...]
target: <view>
mapping:
  sql: SELECT ...                     # D: desired rows. Column names are the target's columns
  key: [...]
  managed_columns: [...]             # compared and written
  payload_columns: [...]             # used only for writing (e.g. file_path)
  holds: {sql: SELECT <key>, reason}  # reasons for hold (D6)
  incremental: {partition_by: {...}, output: <col>}   # §7.3
policy:
  propagation: full | delta           # §7
  insert / update: approve | never
  delete: never;  conflict: stop
  on_target_change: keep | stop | overwrite      # D36
  unmanaged_duplicate: stop | adopt              # D36
  production_enabled: bool                       # mandatory for targets with production_gate (D10)
  plan_ttl_minutes: 60
```

### 5.6 Derived view (D37)
```yaml
read:
  driver: view
  steps: [{op: read_view, view: fs_materials, into: materials}]
  transform: {sql: ...}
incremental:
  partition_by: {fs_materials: lecture_no}   # source view → partition column. '*' means the whole (broadcast)
  output: lecture_no                          # partition column of the output
```
- A derived view is computed deterministically and has no write path.
- If a view it reads is incomplete, the derived view is also incomplete.
- The following are rejected: unknown views and cycles. A derived view that reads a sensitive view must itself have `safety.sensitive: true`.
- If a view it reads is read-BLOCKED, the derived view is also BLOCKED.
- The view hash includes the hashes of the views it reads.

---

## 6. Adapter Protocol and Code Generation

```python
class Adapter(Protocol):
    def describe(self) -> ViewSchema
    def read(self, ctx) -> Snapshot            # rows, complete, diagnostics, unmanaged, asserted_columns
    def read_key(self, key, ctx) -> dict | None   # absent → None, read failure → ReadFailure (never None)
    def read_changes(self, cursor, ctx) -> Changes  # only for views with delta.method: changes (§7.2)
    def apply(self, mutation, ctx, journal) -> ApplyResult   # APPLIED|ALREADY_APPLIED|CONFLICT|FAILED|UNKNOWN|PARTIAL
```
`compile` proceeds in this order: YAML → IR → semantic validation → deterministic Python generation with Jinja2 → embedding of the manifest and definition hashes (D12). Instruction sequences are expanded into straight-line methods (`read_raw`, `write_<kind>`, per-stage `stage_<kind>__<name>`, `enter_…`, `post_…`, `comp_…`, `batch_update`). The driver runtime is generic. When a definition changes, the generated code becomes stale and loading it is refused. The types of the generated code's raw tables are derived from the manifest and the driver (D23).

---

## 7. Delta Capture, Incremental View Maintenance, and Update Propagation

### 7.1 Terminology
- Base view R: a view read from an external system.
- Derived view V = Q(R1..Rn): a view defined in SQL.
- Flow's desired state D = M(S1..Sm): the mapping SQL. D is also treated as a kind of derived view.
- Target T: the view being written to.
- B: the last verified synchronization result per key (baseline).
- P: the propagated D per key (`flow_inputs`).
- Delta ΔX = (X⁺, X⁻): per-key insertions and deletions. An update is represented as a pair of a deletion and an insertion.
- Materialization: the latest contents of each view held in local state (`view_state`). Only complete states are stored.

### 7.2 Delta capture for base views (declarative)
```yaml
read:
  delta:
    method: snapshot | stat | changes | notify
    # stat:    filesystem. For files whose (size, mtime) is unchanged, the previous hash is reused (no rehashing and no download)
    # changes: uses the driver's read_changes(cursor) (API delta retrieval or change logs). The cursor is kept in local state
    # notify:  a resident watcher records OS change notifications in the journal (future). Falls back to stat if unavailable
```
| method | what it obtains | cost | soundness assumption |
|---|---|---|---|
| snapshot (default) | reads all rows; difference from the materialization → ΔR | full read of the external system | the full read is complete |
| stat | listing and stat; hashes computed only for changed or added files | listing and stat; hashes of the changed part | if the content changes, (size, mtime) also changes. `refresh --full` recomputes all hashes |
| changes | the changes returned by the external system (upserts and deletions) and a new cursor | only the changed part | the change log is complete. If the cursor is invalid, fall back to snapshot and take ΔR as the difference from the materialization |
| notify | set of changed paths → their stat and hash | only the changed part | the watcher is always running. If anything may have been missed, fall back to stat |

Whichever method is used, downstream views are computed from the delta (ΔR). For external systems without delta-retrieval capability (Web UIs), snapshot is used.

### 7.3 Delta computation for derived views
Because the transform of a derived view is arbitrary SQLite SQL, general algebraic delta rules are not derived automatically. Instead, the definition declares **partition locality**.

**Definition.** Q is local with respect to a partition column p if the rows of Q's output with p = v are determined only by the rows with p = v of each input. That is, Q(R) = ⋃_v Q(σ_{p=v} R) holds.

**Rule.** Let the affected partitions be A = π_p(R⁺ ∪ R⁻). Compute Q_new|A = Q(σ_{p∈A} R_new) and replace the A portion of the materialization with it. ΔV is the difference between the old V|A and the new V|A. This holds for the following operations.

| operation | condition | ΔV |
|---|---|---|
| selection σ_c | any c (may contain params; for param changes see §7.4) | row-local, so A is the keys of the changed rows |
| projection π | the output keeps p | same as above |
| join R ⋈ S | equi-join where R.p = S.p is the same partition column (co-partitioned) | obtained by recomputing ΔR ⋈ S ∪ R' ⋈ ΔS per A |
| aggregation γ_{p, …} | group by contains p (latest within group; window partitions are also the same) | re-aggregate only the affected groups |
| broadcast input | `partition_by: {T: '*'}` (e.g. a points table) | if T changes, all partitions (= full recomputation) |
| non-local (global aggregation, joins on columns other than p) | do not declare `incremental` | full recomputation only when an input has a delta; ΔV is the difference from the materialization |

- If there is no input delta, no view is recomputed.
- In incremental recomputation, partitioned inputs are given only the rows in A, and broadcast inputs (`'*'`) are given all rows.
- **Ownership of deltas**: each materialization has a version (incremented only when rows change), and each consumer (derived views and flow mappings) records the versions of the inputs used in its computation. If an input's version differs from the recorded one (the input alone was refreshed, another consumer maintained it first, or the consumer's computation failed after the input was saved), that delta is unknown to this consumer, so it performs a full recomputation. Deltas are never lost by being consumed by other processing.
- Locality is a **declaration** and is not derived from the SQL (violations of the declaration are detected by run-time checks). Automatic derivation from SQL is §7.3a (Phase 2).
- Checked at run time: if a partition value of the recomputed output is not contained in A, execution stops as a violation of the locality declaration.
- Correctness criterion: after any sequence of changes, the result of incremental maintenance equals the result of full recomputation. This can be checked with `dejima ivm-check --view V` and also serves as the test oracle.
- Completeness checks are also evaluated restricted to the same partitions. The materialization holds only complete states.

### 7.3a Algebraic IVM (Phase 2: automatic derivation of delta rules from SQL)
The partition approach of §7.3 depends on a declaration (`incremental.partition_by`). In Phase 2, a relational-algebra operator tree is constructed from the view's SQL definition itself, and ΔV is computed with per-operator delta rules. **Users do not declare partition keys.** The `incremental` declaration remains, but is used only for the partition approach (as a comparison baseline and fallback).

**The execution strategy is separated from the view definition.** It is chosen at run time with `--ivm algebraic | partition | full` (default algebraic) and is not written in the view definition. SQL that the algebraic approach cannot handle is **detected and the reason recorded**, and it falls back to partition (if declared) or full. It never silently produces an incorrect delta.

#### (1) Representation of deltas: signed multisets (Z-relations)
- A relation is represented as "row → multiplicity m ∈ ℤ". SQL bag semantics (with duplicate rows) is handled as is.
- ΔR has the same form: an insert is m=+1, a delete is m=−1, and an update is "old row −1 + new row +1". Duplicate rows have m≥2, and a partial deletion decreases m.
- The sum R ⊎ ΔR of a state R and a delta ΔR adds m per row and removes rows with m=0 (consolidate). The m of a state is always positive (if it becomes negative, execution stops as an inconsistency).
- The ΔR of a base view is built from the difference of the materialization (per-key old rows and new rows). The ΔV of a derived view directly becomes the input delta of downstream views (**in a chain of views, only deltas are propagated in order**).

#### (2) SQL → relational algebra
The supported SQL (a subset of the SQLite dialect) is converted into an operator tree by a custom parser.

| SQL | operator |
|---|---|
| `FROM t`, aliases, derived tables `(SELECT …) x`, `WITH` | Scan (input table), subtree (a CTE is expanded at each reference) |
| `WHERE c` / `HAVING c` | Select σ_c |
| `SELECT e AS a, …` (no aggregation) | Project π (bag; `DISTINCT` is Distinct δ) |
| `JOIN … ON c` / `,` (cross) / `LEFT JOIN … ON c` | Join ⋈_c / LeftJoin ⟕_c |
| `GROUP BY g` + aggregate functions (COUNT, SUM, MIN, MAX, AVG, `COUNT(DISTINCT)`, registered aggregates dsum/dmax/dmin) | Aggregate γ_{g; aggs} (global aggregation without grouping is also allowed) |
| `UNION ALL` | Union ⊎ |
| uncorrelated scalar subquery `(SELECT …)` | replaced by a column via a LeftJoin with a one-row relation (`ON 1`) (stops at run time if 2 or more rows) |
| scalar aggregate subquery correlated by equality (e.g. `(SELECT max(x) FROM f g WHERE g.k = f.k)`) | decorrelation: LeftJoin ⟕_{k} with γ_{k; agg}(…) (COUNT becomes COALESCE(…,0), to avoid the COUNT bug) |

Column names are rewritten during resolution into unique flat names (`"alias.column"`). Expressions (CASE, functions, arithmetic, CAST, IS NULL, IN (list), LIKE, BETWEEN, etc.) are evaluated by SQLite as is inside the operators, so they have the same functions and the same NULL semantics as full recomputation.

**Detected as unsupported** (`Unsupported`; recorded as the reason for fallback): ORDER BY + LIMIT/OFFSET, window functions and FILTER, UNION/INTERSECT/EXCEPT (other than ALL), RIGHT/FULL OUTER JOIN, USING/NATURAL, correlated subqueries that are non-equality or non-aggregate, EXISTS/IN (subquery), recursive CTEs and CTE column lists, non-deterministic functions (random, etc.) and date/time functions, group_concat, REGEXP/MATCH/COLLATE, functions not on the allow list, bare columns not in GROUP BY (SQLite returns the value of an arbitrary row, so it is not deterministic), output expressions without aliases (column names depend on the SQLite implementation), scalar subqueries in the select list or HAVING of an aggregate block, and ambiguous or unknown columns. ORDER BY alone (without LIMIT) does not affect the result and is ignored.

#### (3) Delta rules (R_o: old state, R_n = R_o ⊎ ΔR: new state)
| operator | ΔV |
|---|---|
| σ_c(R) | σ_c(ΔR) (multiplicities preserved) |
| π_e(R) | π_e(ΔR), consolidated |
| R ⊎ S | ΔR ⊎ ΔS |
| R ⋈_c S (including cross) | ΔR ⋈_c S_o ⊎ R_n ⋈_c ΔS (multiplicities multiply; bilinear) |
| R ⟕_c S | affected left rows A = rows(ΔR) ∪ {r ∈ R_o ∪ R_n : ∃s ∈ ΔS, c(r,s)}. ΔV = (R_n\|A ⟕_c S_n) ⊖ (R_o\|A ⟕_c S_o). The contributions of left rows outside A are equal in old and new |
| γ_{g;aggs}(R) | affected groups K = π_g(ΔR). ΔV = γ(R_n ⋉_g K) ⊖ (V_o ⋉_g K). The old side is taken from the retained γ output V_o (not re-aggregated). NULL groups are also matched with `IS`. Global aggregation re-aggregates the single group when ΔR ≠ ∅ (one row even for empty input: COUNT=0, etc.) |
| δ(R) | for each row of ΔR, look at the old multiplicity m_o and the new multiplicity m_n: +1 if 0→positive, −1 if positive→0 |

- Aggregation is computed not algebraically (adding/subtracting COUNT/SUM) but by "re-aggregating the affected groups". The same rule works for MIN/MAX/COUNT DISTINCT/registered aggregates, and correctness is easy to guarantee (performance optimization is deferred).
- The output state (Z-set) of each operator is kept per view in the local store (the `ivm_state` table) (the states of sensitive views are also never placed in shared folders). **It is saved in the same transaction as the materialization's rows, version, and input versions** (so the state and the rows do not diverge even if the process crashes midway).
- The state is associated with the view's state hash, the input versions, and the algebra version (`ALG_VERSION`). When they diverge, or when there is no state (it was maintained by another strategy, or this is the first run), **the state is built by re-evaluating all operators bottom-up, not by a delta from empty** (build; the result is passed downstream as the difference from the materialization).
- State inconsistencies (negative multiplicity, a row to be deleted that is not in the materialization = `StateError`) trigger a rebuild. When a scalar subquery returns 2 or more rows (`NeedFull`), only that run falls back (leaving it to SQLite's result, as in full recomputation). Error messages do not include row values.
- Row types: input tables are created with the same column types (SQLite type affinity) as in full recomputation, and in intermediate results only "expressions that reference a column directly" inherit affinity.

#### (4) Application to views, flows, and completeness
- The transforms of derived views, the mappings and holds of flows, and the completeness checks of derived views (queries whose result should be empty) are maintained by the same mechanism.
- ΔV is converted to the output types (the same coercion as in full recomputation) and applied to the materialization by primary key. A − row removes the matching old row, and a + row is added (duplicate keys stop execution).
- **Correctness criterion**: after any sequence of changes (insert/delete/update, including duplicate rows), the result of algebraic IVM equals the result of fully recomputing the original SQL with SQLite (the oracle for `ivm-check` and tests).
- Implementation: `sqlalg.py` (parsing, operator trees, decorrelation), `zset.py` (Z-sets, full evaluation and delta rules of operators; each operator's expressions are evaluated on SQLite temporary tables), `ivm.py` (strategy selection, fallback, persistence). The refresh stats record `ivm`, `delta_in` (number of rows in the input delta), `delta_out`, and on fallback `algebraic_fallback` (the reason).

### 7.3b Query delta: incremental maintenance of view-definition changes (v0.9, D45)
A change of a view's definition (its SQL, or the value of a parameter it uses) is treated like a change of its data: the *definition delta* (query delta) is derived from the old and the new definition and propagated with the ordinary delta rules, together with any data delta of the inputs.

- **Old definition kept.** With the algebraic method, every materialization records the definition it was computed with: the SQL of each part (transform, completeness checks; mapping, holds), the input column types, the output schema and key, and the values of the parameters the SQL uses (`view_meta.def_json`, saved in the same transaction as the rows and the operator states). Values stay in the local store; stats report parameter *names* only.
- **Matching.** The old and the new SQL are compiled to operator trees (operator naming is deterministic per statement, so equal SQL gives equal trees). The trees must have the same shape (operator kinds, output columns and affinities, scans, join kinds, number of groups/aggregates). An operator is *changed* when its SQL text differs or when a parameter it uses has a different value.
- **Supported change: selection predicates.** For a changed σ with old predicate p_o and new predicate p_n, over its child's old state C_o and the child's delta ΔC:
  Δσ = σ_{p_n}(ΔC) ⊎ σ_{p_n ∧ ¬p_o}(C_o) ⊖ σ_{p_o ∧ ¬p_n}(C_o).
  Both predicates are evaluated in one SQL statement over C_o; the old values of the parameters are bound under renamed parameters (rendered from the predicate's expression tree, not by text substitution), and truth is taken NULL-safely (`CASE WHEN p THEN 1 ELSE 0 END`, the semantics of `WHERE`). The operators above apply their ordinary delta rules (σ, π, ⋈, ⟕, γ, δ), so simultaneous data deltas and several changed σ (e.g. the filter of a CTE referenced twice, and the same filter in a completeness check) are handled in one pass. Example: raising `lecture_no <= 9` to `<= 10` (by the parameter or by editing the literal) emits exactly the rows of lecture 10 from the stored state; nothing is re-read from the file system and nothing else is recomputed.
- **Other changes are detected** (a changed projection, join condition or aggregate, a parameter used outside a σ, an added/removed σ, a different input/output schema, different parts): the operator states are rebuilt from the materialized inputs (never by reading the external system again), and the delta is the difference with the materialization (stats `definition_delta: "rebuilt: <reason>"`). This is always correct; only its cost differs.
- **Cascade cut-off.** A view compares *its own* recorded definition, not the definition hash (which includes the hashes of the views it reads). When only an upstream definition changed, the view receives an ordinary data delta; when a definition changed but the result did not, the view's version is not bumped and every downstream view and flow is `none` (the target is not read).
- Stats: `change` (`definition: true`, `parameters: [names]`), `definition_delta` (`query delta: N changed selection(s)` or `rebuilt: …`).
- Correctness criterion: after the definition change plus any data change, the maintained result equals the full evaluation of the new definition over the new inputs, and the emitted delta equals new result − old result (unit tests over random data, `tests/unit/test_query_delta.py`).

### 7.4 Changes to definitions and params
A view's state is associated with (view hash, values of the params that the view references). For the algebraic method a change is maintained as a query delta (§7.3b) or, when the change is not supported, by rebuilding the operator states from the materialized inputs; for the partition and full methods the view is fully recomputed. Either way the difference from the materialization is passed downstream as ΔV. Example: changing `LECTURE_UP_TO` from 9 to 10 is a query delta of published_materials, and ΔV is the single row for lecture 10. A base view whose definition or parameters changed is read again in full and diffed with its materialization. The propagation history of flows (P, baselines, bindings, pending keys) is keyed by flow and key, independent of definitions, and is never reset by a definition change.

### 7.5 Flow propagation (propagation: delta)
1. Recursively maintain the sources incrementally and obtain ΔS.
2. Maintain the mapping incrementally as a derived view and obtain ΔD and the materialized D (without `incremental`, fully recompute when an input has a delta).
3. pending ← pending ∪ keys(ΔD). Remove from pending the keys for which D[k] = P[k] now holds. pending is persisted. Keys that ended in hold, conflict, or UNKNOWN remain in pending (they are not consumed).
4. If pending is empty, the result is NOOP and **the target is not read**.
5. If pending is non-empty, read T and run only the pending keys through the decision table (§8).
6. P is committed (per key) when a write is verified (APPLIED, ALREADY_APPLIED, resolve) or when D = T is observed at plan time. Deletions are not written and are reported only once.

`propagation: full` (the default) is the traditional external delta propagation. D is fully computed from a complete snapshot, and the difference from T is written.

Since v0.9 the keys of ΔD are added to pending **in the same transaction** that saves D (step 3 is atomic with step 2): a failure between maintaining D and planning cannot lose a change.

### 7.6 Verified Initialization (`init-delta`)
Initializes the propagated state for an existing target. **Unverified data is never treated as propagated.**
1. Read D (materialized) and T. For identity targets, bind unmanaged items whose claim matches uniquely (local state only).
2. Classify each key.
   - `match`: all observable managed columns match.
   - `mismatch`: some column does not match.
   - `missing`: the target has no row.
   - `ambiguous`: there are multiple claim candidates.
3. Record only the `match` keys in P and B. If unobservable columns (recorded/asserted, e.g. sha256) are involved, record them only when `--accept-unobservable` is given. Those columns are treated as provenance=asserted and are not called verified.
4. Other keys are not recorded. In the next plan they go through the decision table as pending (e.g. initial_adoption conflict, insert).
5. Report: the classification of each key and the names of the mismatching columns. For sensitive flows, only counts are shown.

### 7.7 Persisted deltas and resumption (v0.9, D46)
- Every version of a materialization logs, per changed key, the row before the change (`view_log`, written in the same transaction as the rows; the last 200 versions per view are kept).
- Each consumer (derived view, flow mapping) records the input versions its state was computed from. When an input is ahead of that (the input was refreshed without this consumer, or the run failed after the input was saved), the consumer takes the unseen delta from the log (stats `resumed_inputs`) instead of rebuilding; only when the log does not cover the gap are the operator states rebuilt from the materialized inputs.
- Unpropagated deltas of flows are the persisted pending keys (§7.5). Failed or interrupted writes remain in the operation journal and are resumed by applying their plan again (§9.3); `sync` does this automatically after approval (§7.8).

### 7.8 Dependency graph and make-like synchronization (v0.9, D47)
- Views and flows form a DAG (`dag.py`): a derived view depends on the views it reads, a flow on its sources and it writes its target. Cycles are definition errors. Maintenance visits the graph in dependency order: base views are read (data delta), derived views and flow mappings receive the deltas of their inputs and their own definition delta (§7.3b), and a node without input delta and without definition change is `none`.
- `dejima sync --flow F` (and `make F`) brings the target of F up to date:
  1. regenerate adapters whose definition changed (deterministic code generation; `compile`);
  2. plan (dry-run): change detection along the graph and delta propagation; the report shows, per node, the maintenance mode, the number of changed rows and why (data changed, definition changed, parameters changed (names), upstream delta, query delta / rebuilt, resumed from the change log);
  3. nothing pending → **NOOP** (the target is not read);
  4. otherwise show the plan and ask for **explicit approval**: an interactive yes for the plan shown, or `--approve <plan-hash prefix>`; without a terminal and without `--approve`, nothing is written;
  5. apply, then **verify** by planning again: the result must be NOOP;
  6. a plan blocked only by the unfinished operations of one stopped plan offers to resume exactly that plan (finished operations and stages are skipped), then continues.
- `dejima status [--flow F]` shows the graph in dependency order with the materialized versions, whether the definition or parameters changed since the last refresh (parameter names), and the pending keys, without reading any system.
- The `Makefile` makes every flow in `configs/flows` a target (`make fs_to_cle`, `make plan-fs_to_cle`, `make status`); nothing in it is specific to an application.

---

## 8. Decision Table (per key, managed columns only)

| condition | result |
|---|---|
| D = T | noop (establish or update the baseline at plan time; D24) |
| D ≠ T, T = B | update (change in the source) |
| D = B, T ≠ B | manual change on the target side → `on_target_change`: keep / stop / overwrite |
| D ≠ B, T ≠ B, D ≠ T | conflict: concurrent |
| no baseline, all managed columns of T are NULL | update (fill_empty, D15) |
| no baseline, T has values, D ≠ T | conflict: initial_adoption (update with `--adopt`) |
| D present, T absent, an unmanaged item with the same claim exists | conflict: unmanaged_duplicate (with adopt: bind and update) |
| D present, T absent, B absent | insert (when the policy allows it) |
| D present, T absent, B present | conflict: target_missing (not recreated automatically) |
| D absent, T present | hold or unmanaged (not deleted) |
| the same key has an unfinished operation (PARTIAL / UNKNOWN) | conflict: unfinished_operation (resume, compensate, or resolve first) |
| guard not satisfied / value outside pattern | hold (D16, D33) |

Conditions that stop planning: incomplete snapshot, duplicate keys, scope mismatch, BLOCKED, expired authentication, change in UI structure (ReadFailure).

---

## 9. Execution, Recovery, and Compensation

### 9.1 Operation journal
`operations(op_id, plan_id, key, before, after, status, attempts, native_id)`. op_id = H(flow, scope, key, desired hash, baseline revision, plan_id), and it does not change when the same plan is resumed (D7). The processing order is: commit the intent → precondition read → apply → readback → commit binding, baseline, and P. The run stops at the first failure. If the response is lost and the outcome is unknown, the op becomes UNKNOWN and is not retried automatically (it is settled based on observation with `resolve`; D27). Concurrent applies on the same PC are prohibited by a file lock.

### 9.2 Multi-stage writes (stages)
A single logical INSERT/UPDATE in a Web UI consists of multiple operations with side effects (e.g. in CLE, an empty Document is created as soon as `ドキュメント` (Document) is pressed). This is declared as a sequence of stages.
```yaml
write:
  insert:
    stages:
      - name: create
        creates: true          # the target item is created in this stage (subject to native id capture)
        pre:  [...]            # precondition (side-effect-free assertion). If not satisfied, FAILED (no side effects)
        steps: [...]
        capture: {document_id: {from: url, pattern: '/document/(_\d+_\d+)'}}   # optional
        post: [...]            # postcondition (side-effect-free assertion)
        compensate: [...]      # steps that undo this stage's effects (executed only with approval)
      - name: content
        enter: [...]           # steps that return to this stage's starting point on resume (may use cap.*)
        steps: [...]
        post: [...]
        retry: safe | never    # whether an interrupted stage may be re-executed (idempotency declaration)
    verify: readback
```
- **Stage journal** `op_stages(op_id, idx, name, status, captured, message)`. status is STARTED, DONE, FAILED, UNKNOWN, or COMPENSATED. It is persisted before each stage starts, after it ends, and immediately after a value is captured.
- **Capturing the native id**: if there is a `capture`, its value is used. When a failure occurs after a `creates: true` stage, the set of native ids before the op started is compared with the current one; if exactly one new unbound item has appeared, it is captured. If there are zero or several, the op becomes UNKNOWN. Once captured, a binding (verified=False) is recorded immediately. This prevents creating the same item again on re-plan.
- **Outcome**: if all stages are DONE, the op is verified by readback and becomes APPLIED. If an intermediate stage fails, it becomes PARTIAL, and the journal records how far the stages got and what was captured.

### 9.3 Resumption (forward recovery)
When the same plan is re-applied (the approval remains bound to the plan hash), a PARTIAL op resumes from the first unfinished stage.
1. If the interrupted stage (STARTED/UNKNOWN) has a `post`, evaluate it first. If it holds, the stage is regarded as DONE (decided by **observation**, not by the journal).
2. If it does not hold: with `retry: safe`, re-execute via `enter` → `steps`. With `never`, stop with UNKNOWN and wait for the operator's decision.
3. Stages not yet started are executed in the order `enter` (only on resume) → `pre` → `steps` → `post`.
4. Finally, verify by readback.

### 9.4 Compensation
Executed with `dejima compensate --op <op_id> --approve <first 8 characters of op_id>`. The `compensate` steps of the DONE stages (and of UNKNOWN stages whose post holds) are executed in reverse order, and the op becomes COMPENSATED. The captured binding is removed, and P is not committed (the key becomes pending again in the next plan). Compensation is never executed automatically. If the compensation steps include destructive operations such as deletion, marking that locator `forbidden` or `unresolved` makes them impossible to execute. In that case the situation is handled manually.

### 9.5 Batch update (update_batch)
A write form for UIs in which all rows are edited on one screen and saved once (e.g. KOAN's grade entry).
- Approved update ops are grouped into batches of ≤ `max_rows`.
- Processing order for each batch:
  1. precondition: read T once and check each op's before value and guard.
  2. Execute `steps`. The `for_each_op` inside them is the per-op input procedure.
  3. Perform the save operation once.
  4. readback: read T once and check each op's after value.
  5. collateral check: confirm that rows not included in the plan have not changed.
- A failure before saving is FAILED (no side effects); uncertainty during or after saving makes the whole batch UNKNOWN (`resolve` decides per op based on observation).
- Using per-row updates for a batch-save UI would repeat "open the screen → enter one row → save → confirmation screen" once per row. This is not only costly but also risks dragging in unsaved input for other rows.

### 9.6 Preventing double updates
- Completed ops (APPLIED) are skipped by op_id (applying the same plan twice writes only once).
- When the row that an unsettled op tried to write is exactly D and all observable columns match, the op is settled as "already applied" (for unobservable columns, the values carried by that op are recorded as asserted). A lost response to a save is settled by observation, not by resending.
- Unfinished ops (PARTIAL/UNKNOWN) are not retried automatically. In a new plan, too, the same key stops with `unfinished_operation`.
- The binding is recorded immediately after a creates stage.
- Immediately before an identity insert, re-check that there is no unmanaged item with the same claim (D20).
- Immediately before an upload, the file is rehashed and compared with the value at plan time (D26).

---

## 10. Safety and Personal Information
- **Approval**: approve with `apply --approve <at least the first 8 characters of the plan hash>` (D10). A plan has an expiry time, and it is rejected if the configuration has changed or the target has changed after the plan. Targets with production_gate also require `production_enabled: true` in the flow.
- **Grades**: writes are limited to temporary save (`一時保存`). The locators for finalization, cancelling finalization, and adding or removing students are made `forbidden`.
- **Sensitive views** (`safety.sensitive: true`; propagates transitively to derived views):
  - The CLI does not display keys or values; it displays only counts and error types. Details are written to the local log (`%LOCALAPPDATA%\dejima\logs`) (D30).
  - Completeness diagnostics do not include row values.
  - Retrieval and processing of sensitive views are limited to local programs. The LLM (Claude Code) neither performs executions involving the real data of sensitive views nor views their output. Execution takes place on the user's machine, and only counts and error types are shared.
- **Credentials**: kept only in the OS credential store (D35). Input is accepted only through interactive prompts, and automatic sign-in is performed only on declared origins.
- **Execution state**: not placed in shared folders such as Dropbox (D21).
- **UI investigation**: investigation scripts return only structure (allow-list approach; classification vocabulary and counts).
- **Browser dialogs**: only when a click locator declares `dialog: {accept: <regex>, reject: <regex>}` is a dialog accepted whose message matches accept and does not match reject. All other dialogs are cancelled and the click fails (the message is not recorded, since it may contain personal information).
- **Operational change on 2026-12-07**: the user delegated execution of plan/apply on the grades side to Claude Code. Execution is performed by the same local program, and all Claude sees are the CLI counts and locally aggregated counts (by reason and by grade band).

---

## 11. Application Example A: Filesystem → CLE Lecture Materials

| layer | definition | content |
|---|---|---|
| base | `fs_materials` | PDFs in the materials folder (all lectures). `lecture_no` is `regex_extract(name, LECTURE_FILE_REGEX)`. `delta.method: stat`, `online_only: hydrate` |
| derived | `published_materials` | the latest PDF for each lecture with `lecture_no ≤ LECTURE_UP_TO`. `incremental.partition_by: {fs_materials: lecture_no}` |
| flow | `fs_to_cle` | title `N 講義資料` (N lecture materials), VISIBLE, filename, sha256 (payload is file_path). delta; insert/update allowed with approval |
| target | `cle_lecture_docs` | one Document per lecture. identity (external `lecture_no`, native `document_id`, claim `title`, recorded `sha256`) |

- **insert** (procedure verified on the real site): consists of 2 stages.
  - stage `create` (creates): `+` at the top of the content → `作成` (Create) → `ドキュメント` (Document).
  - stage `content`: title → upload the PDF → save the file options → `学生に表示` (Visible to students) → save.
- **update** (content change, replacement with a new version; investigated and executed on the real UI on 2026-12-07): 1 stage, `replace`. Open the Document → confirm that there is exactly one block with the old file name → `コンテンツを編集する` (Edit content) → delete the block → upload the new PDF → save the file options → save the Document. **Nothing is committed until the save**, so a failure midway has no side effects (`retry: safe`). The visibility setting is not touched (visibility is a payload: specified only on creation and not changed on update). readback checks the filename; sha256 is asserted.
- **Compensation** (deleting a partially created Document; investigated on the real UI): confirm in the outline that there is **exactly one item with that id and it is hidden (HIDDEN)** → that id's item menu → delete → confirmation dialog (`ドキュメントを削除しますか？` (Delete the document?); the Document name is not shown) → delete. The id is the one captured from the URL at creation time. If the Document is already published, execution stops.
- **Initialization mismatch**: a key with no baseline and D≠T becomes an update (reason `source_is_master`) if `on_target_change: overwrite` (the source is the master copy); otherwise it is a conflict.
- **Propagation examples**:
  - Increasing `LECTURE_UP_TO` → 1 insert.
  - Adding a new version for the same lecture → filename and sha256 change → 1 update.
  - Changing the content under the same file name → sha256 changes → 1 update (asserted, because it cannot be observed by readback).
  - Re-running → NOOP (the target is not read).

## 12. Application Example B: CLE → KOAN Grades (up to temporary save)

| layer | definition | content |
|---|---|---|
| base | `cle_grades` (sensitive) | retrieves all rows of the grade grid by vertical scrolling and converts them to long format (student_id, assessment_id, assessment_title, score, status). Cell ids are "column-student". `delta.method: snapshot` |
| base | `cle_gradable_items` (no personal information) | the maximum points `max_points` per item, from the list of gradable items (list view) |
| derived | `exercise_columns` (sensitive by rule; no personal information) | the exercise columns of the gradebook (`N 演習課題` (N exercise assignment)) and their maximum points. No partition is declared, so it is fully recomputed (it is small) |
| derived | `final_grades` (sensitive) | grading formula: **converted to a 100-point scale** `ROUND_HALF_UP(100 × Σscore / Σmax_points)` (`ddiv`). Students with ungraded or unsubmitted assignments are put on hold (not registered). Output is (student_id, grade, hold_reason). `incremental.partition_by: {cle_grades: student_id, exercise_columns: '*'}` (adding or removing an exercise column recomputes all students). In the future, an Excel final-exam view (`exam_results`, csv/xlsx driver, co-partitioned on student_id) will be JOINed |
| flow | `cle_to_koan` | maps `final_grades` to KOAN rows (attaching course_id). Students with a hold_reason are routed to holds. delta; update allowed with approval; production gate enabled |
| target | `koan_grades` (sensitive, production_gate) | grade entry form inside an iframe. `update_batch`: enter the fields of the changed students → `保存・登録内容チェック画面へ` (Save / go to registration check screen) → on the check screen, confirm that `registrationMethod=1` (temporary save) is selected → `上記内容で一時保存または確定` (Temporarily save or finalize with the above contents) → readback. Finalization (the per-item finalize checkbox, `registrationMethod=7`) is forbidden |

- The grading formula is **placed in a derived view**, not in the flow. The flow only performs the mapping.
- Only students whose grades changed appear in ΔD (e.g. only the one student graded late is updated).
- Because KOAN's write UI is a batch-save UI, update_batch is required (§9.5). The check screen was investigated for structure only on 2026-12-07 (the button was merely pressed without changing the form). Since the save button performs either a temporary save or finalization depending on the selection, the check of the selection is placed immediately before the save.
- Execution on 2026-12-07: 65 students were temporarily saved (28 were on hold and left blank, 0 finalized), and the plan immediately afterwards was NOOP.

---

## 13. CLI
```text
[--ivm algebraic|partition|full]           # common to all commands: maintenance strategy for derived views and flows (§7.3a, default algebraic)
validate | compile | discover --view V [--login]
pull --view V [--show] [--reveal]          # read only. Does not update the materialization (does not consume deltas)
refresh --view V [--full]                  # incremental maintenance (--full: full read and full recomputation)
ivm-check [--view V]                       # checks incremental result = full recomputation result (all derived views if no --view)
init-delta --flow F [--accept-unobservable]   # verified initialization (§7.6)
plan --flow F [--adopt]                    # dry-run. No writes
apply --plan P --approve HASH8             # executes an approved plan. Resumes PARTIAL ops
sync --flow F [--approve HASH] [--dry-run] # make-like: plan -> NOOP | show, approve (interactive or HASH), apply, verify (§7.8)
status [--flow F]                          # dependency graph: versions, definition/parameter changes, pending keys
resolve --op OP [--native-id ID | --not-created]
compensate --op OP --approve OP8           # compensation (§9.4)
verify --run R | credentials set|delete
```

## 14. Testing and Evaluation
- Add a fictional application (CSV catalog → library system) through definitions alone, and confirm that the full cycle works without changing the core.
- IVM oracle: after random sequences of changes, the result of incremental maintenance equals the result of full recomputation. Algebraic IVM (§7.3a) is tested at the operator level (an SQL subset and the SQL of the real definitions) and at the maintainer level (chains, strategy switching, fallback, state corruption). NOOP without reading the target. Number of external reads and number of rehashes.
- Query delta (§7.3b): random data before and after a definition change; the maintained result equals the new definition's full evaluation and the emitted delta equals the difference. Make-like sync (§7.8): file added / modified, published range raised (parameter and SQL literal), file added together with a definition change, definition changes in the middle and at the end of a two-level chain, a definition change without effect (cascade stops, target not read), NOOP on re-run, resumption after a failed write and after a failure between view saves (change log), no write without approval.
- Recovery: inject a failure after stage k (for every k), and confirm that after resuming or compensating there is exactly one item in the desired state (or zero).
- Verify the actual definitions against mocks of the real structures (CLE's outline, Document, the virtually scrolled grade grid, KOAN's iframe).
- Evaluation metrics: number of definition lines, amount of generated code, number of core changes, read accuracy, number of erroneous updates, number of writes (compared with a full rewrite), number and cost of external reads, number of writes on re-run, stop rate on UI changes, conflict detection, recovery success rate.

## 15. Future Extensions
- Bidirectional: origin, version, provenance, echo suppression, conditions for a valid putback (GetPut/PutGet). Backward propagation from aggregates to individual values is not generated automatically.
- ~~Automatic derivation of algebraic delta rules~~ → implemented in §7.3a (Phase 2). Remaining: updates by adding/subtracting aggregates, extending the supported SQL, performance evaluation.
- Next phase: more advanced automatic generation and development support for Relational View definitions and read/update adapters, through application to new applications (keeping the principle that LLMs are used to generate definitions and adapters while normal propagation is performed by deterministic programs).
- A resident watcher for `delta.method: notify`. Real drivers with API delta retrieval.

---

## Appendix A. Correspondence between Design Decisions and Sections
| D | content | section |
|---|---|---|
| D1, D2 | pages/locators placed in the manifest. unresolved → BLOCKED | 5.2 |
| D3 | raw extraction and normalization in SQL | 5.2 |
| D4, D5, D11, D20 | identity binding, asserted columns, claim, unmanaged duplicates | 5.3 |
| D6 | holds SQL | 5.5 |
| D7, D19, D27 | op_id, resumption, resolve | 9.1 |
| D8 | decimal (held as TEXT, dsum) | 3 |
| D9 | handling of online-only files | 5.2 |
| D10 | approval by plan hash | 10 |
| D12, D23 | straight-line code generation, derivation of raw types | 6 |
| D13, D22 | params | 5.1 |
| D14 | csv driver | 5.2 |
| D15, D16, D24 | fill_empty, guard, baseline at plan time | 8 |
| D17 | collateral check | 9.5 |
| D18 | forbidden locators | 5.2, 10 |
| D21 | rejecting execution state in shared folders | 10 |
| D25, D26 | kinds of verification, rehash before upload | 9.6 |
| D28 | read failure → ReadFailure | 8 |
| D29 | views matched to CLE's structure | 11 |
| D30 | output boundary for sensitive views | 10 |
| D31 | separation of read and write BLOCKED | 5.2 |
| D32, D33 | generic browser instructions, completeness checks, pattern | 5.2 |
| D34 | conceptual views used as test fixtures | 14 |
| D35 | automatic sign-in | 10 |
| D36 | on_target_change, unmanaged_duplicate, adopt | 5.5, 8 |
| D37 | derived views, propagation: delta, init-delta | 5.6, 7.5 |
| D38 | this document v0.2 (separating the specification from the implementation status) | — |
| D39 | Verified Initialization | 7.6 |
| D40 | declaration of delta capture, partition-local IVM, materialization, pending | 7.2–7.5 |
| D41 | fs→CLE update (content change, version replacement) | 11 |
| D42 | stages, stage journal, resumption, compensation, unfinished_operation | 9.2–9.4, 9.6 |
| D43 | final_grades (grading formula in a derived view), update_batch | 9.5, 12 |
| D44 | algebraic IVM: SQL → relational algebra → Z-set delta rules (no partition key declaration needed). Execution strategy `--ivm` separated from definitions; unsupported SQL detected with fallback | 7.3a, 13 |
| D45 | query delta: the old definition is kept with the materialization; selection-predicate changes are propagated as deltas, other changes rebuild from the materialized inputs; the cascade compares each node's own definition | 7.3b, 7.4 |
| D46 | per-version change log of materializations; consumers resume unseen deltas from it; pending keys saved atomically with D | 7.5, 7.7 |
| D47 | dependency DAG of views and flows; `sync` (plan → NOOP or approval → apply → verify, resume of stopped plans), `status`, Makefile | 7.8, 13 |
