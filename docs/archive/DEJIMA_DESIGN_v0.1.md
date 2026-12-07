# Bidirectional Integration of Personal Data and Applications
## 汎用 Relational View / Update Propagation 基盤 — 実装設計書 v0.1

対象: Claude Code。Windows / Python 3.12 を初期実装環境とする。本文は実装指示であり、CLE・KOANの認証後UIの調査結果ではない。

## 1. 目的と非目的

既存アプリケーションを置き換えず、ファイルシステム、Web UI、APIを同じ relational view interface で公開する。view定義とread/write mappingから実行可能なadapterを生成し、SQLで定義したアプリ間の対応に従って差分を伝播する。Dejimaの共有ビューと双方向変換の考え方を援用するが、外部アプリのトランザクションを制御できない点を明示する。

初期ケースは (A) filesystem → CLE 講義資料、(B) CLE gradebook → KOAN 成績。Aの資料とBの成績は独立したフローであり、資料のアップロードが直接成績更新を引き起こすわけではない。単方向を先に実装し、双方向は同じIFの将来拡張とする。CRDT、常時同期、任意Webページの完全自動理解、既存資料の自動削除、成績の自動確定は初期範囲外。

### 作業場所

- Repository: `<repository>`
- 資料source: `<MATERIALS_ROOT>`
- CLE outline: `https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/outline`
- CLE grades: `https://www.cle.osaka-u.ac.jp/ultra/courses/_238207_1/grades?gradebookView=list`
- KOAN: `https://koan.osaka-u.ac.jp/campusweb/campusportal.do?page=main&tabId=si`

共有フォルダにはソース、定義、匿名化fixture、設計・進捗のみを置く。実データ、成績snapshot、認証状態、ブラウザprofile、実行ログは `%LOCALAPPDATA%\dejima` 配下（アクセス制限）に置く。Dropbox同期フォルダ内にSQLiteの実行DBを作らない。

## 2. アーキテクチャ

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

CoreはCLE、KOAN、course ID、成績計算式、UI selectorを一切知らない。アプリ固有情報はYAML、adapter plugin、調査済みselector manifestに閉じ込める。新規source/targetは設定追加だけで対応可能な範囲を広げる。read-only sourceも許容する。SQLの結果をtargetのviewに合わせて変換し、targetとの差分を生成する。各adapterのread/write定義は独立であり、readの逆関数が常に存在するとは仮定しない。

## 3. 技術構成（初期選択）

- Python 3.12、Pydantic v2 (DSL IR validation)、PyYAML safe_load、SQLite (snapshot/journal/SQL)、Playwright Python (headed Chromium, browser automation)、Jinja2 (code generation)、pytest。
- CLIはargparseまたはTyper。依存versionはlockfileで固定。実行時にLLMを必須としない。Claude Codeは定義作成、selector調査、adapter拡張、テスト生成に使用する。
- SQLは単一のSELECT / WITH SELECTだけを許容し、読み取り専用の一時DBとauthorizer等で副作用を禁止する。外部ファイル読み込み、任意Python式、shell実行をDSLから許さない。
- UIに公式API/CSV export/importがあるなら調査し、許可された操作の範囲で優先可能。Browser automationは通常ユーザの正規操作を再現する。MFA/CAPTCHA/アクセス制限の回避は禁止。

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

YAMLをDSLの表記とする。viewは論理schema、主キー、read plan、write plan、対象範囲、snapshot完全性条件を定義する。列型は string, integer, decimal, boolean, datetime, path, sha256。nullableは明示する。キーにnullは禁止。decimalは浮動小数点に暗黙変換しない。unknownとNULLと0を区別する。

### 5.1 文法と意味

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

`steps`は型付き命令列。v0.1の許可命令: navigate, assert_visible, click, fill, select, upload, wait_visible, wait_hidden, extract_rows, paginate, assert_scope, assert_unique, scan_files, stat, hash_file。browser locatorはrole+accessible name、testid、labelを優先し、CSSは限定使用。`locator_ref` は別manifestの記号を参照。未解決locator、曖昧な一致、未定義列、型不一致はcompile時または実行前にエラーとする。`bind`はold/new/key/context/rowからの型付き参照のみ。`upload`は許可されたroot内の実ファイルのみ。`extract_rows`は全列の抽出規則、paginationの終端判定、行数検証を持つ。任意コードの埋め込みは禁止し、必要なら明示登録したdriver pluginで拡張。

以下の事例YAMLは上記IRの具体化であり、記号locatorを調査後に埋める。driver固有のscan/extract/mutation planのshort formは正規化してstepsに変換する。未知フィールドは拒否する。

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

`read_key`で不在と読取失敗を区別する。`apply`はAPPLIED / ALREADY_APPLIED / CONFLICT / FAILED / UNKNOWNを返す。read-only adapterのapplyはUnsupportedOperation。実行前の旧値検査、書込み後readbackは共通executorの責務、UI固有の操作はadapterの責務。viewのscopeが違う場合は比較・更新禁止。

## 6. Example A: Filesystem → CLE 講義資料

### 6.1 Filesystem view（実装可能な定義）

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

一ファイルにつき一資料アイテム。拡張子リストと非再帰は初期仮定であり設定変更可能にする。日本語Unicode/Windows pathを扱い、同一キー正規化衝突は停止する。symlink/reparse pointによるroot外アクセス禁止。Dropbox online-onlyファイルが未取得の場合は明示的に失敗させる。scan前後のstat/hashで読取中の変更を検出する。全件scanが完了しない場合はsyncしない。

### 6.2 CLE materials view（認証後の調査必須）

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

この手順は概念例。実際のUltraの作成メニュー・添付・編集UIに合わせて調査後に置き換える。資料の公開設定は初期は非公開/下書きが可能ならそれを優先し、公開は別の承認操作。既存資料をタイトルだけで自動対応付けしない。

`source_key` は外部キー（relative_path）であり、CLEのnative IDではない。target read adapterはremote IDとローカルbinding tableのjoinを行い、管理対象viewを構成する。未管理アイテムは別のraw viewに保持し、手動登録・同名衝突の検出に利用。初回作成時はreadbackで一意に確認できたremote IDをbindingへ記録する。失敗や応答喪失時は自動再作成せず、候補を確認。CLEからsha256を直接取得できない場合は、許可されたダウンロードで検証するか、確認済みupload時のhashをjournalに記録し、観測値と推定値を区別する。外部変更を検証できない場合は自動置換を禁止する。

ファイル名変更は新規＋旧資料の未対応として扱い、初期は削除せず人間に提示。バイト内容が変わったときのみ置換候補を生成する。既存の資料更新機能が確認できない場合はupdate capabilityを無効化し、手動対処へ。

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

remote_idはtarget管理列、file_pathは書込payloadであってtargetとの比較対象ではない。管理対象から消えた行は報告するだけ。

## 7. Example B: CLE → KOAN 成績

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

実画面のgradebookがwide形式ならassessment列をunpivotしてlong形式へ。gradebookの一覧に成績値が出ない場合は許可されたCSV exportまたは個別grade UIを調査する。全学生・対象演習・全ページの取得を検証する。未提出、未採点、免除、採点済み、確定済みの区別を確認し、unknownを0にしない。学生IDは文字列で先頭ゼロ保持。表示名でjoinしない。assessmentの安定IDを使う。CLEとKOANのID体系が異なるなら明示的な対応表を用意し、一対一を確認。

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

KOAN course scope（年度・学期・科目コード・担当）および実際の成績形式、入力欄、下書き保存可否は未確認。初期はread-onlyとし、正規の編集画面の観察後にupdateを有効化する。下書き機能が存在しない場合、自動で確定ボタンに置き換えない。学生追加や削除、成績確定、確定取消は禁止。画面が一括保存形式の場合は別途batch adapterを実装し、保存前に全画面の差分が承認済みのものだけであることを確認する。無関係な行の値を変えない。

### 7.3 Mapping / grading rules

実際の採点式は未提供なので、勝手に合計点や評語を決定しない。まず対象演習、配点、欠損時の扱い、丸め、合格判定、評語変換、手動調整を明示した設定とfixtureを担当教員が承認する。例: テスト専用にA1/A2の合計を文字列化する。下記SQLは本番で使わない。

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

上記HAVINGから除外された学生を削除や0点更新しない。保留理由を別reportで提示する。対象学生集合とKOAN登録者集合の差は検証エラーまたは保留。遅延提出で欠損が採点済みになった場合は当該学生のdesired rowのみ変化し、該当学生への更新候補を生成。提出済みでも未採点なら更新しない。

## 8. 差分更新・整合性

各runで source snapshot S、mapping結果 D、target snapshot T、前回正常同期済みbaseline B を取得する。初期は完全snapshotからSQLを再計算して差分だけ外部更新する（外部delta propagation）。これを真のincremental view maintenanceと混同しない。将来は変更行と依存キーから影響集合を求めるIVMを追加する。

| 条件（キー単位） | action |
|---|---|
| D = T | no-op、検証可能ならbaseline確立 |
| D ≠ T, T = B, D ≠ B | source側変更 → update候補 |
| D = B, T ≠ B | target側手動変更 → conflict/keep |
| D ≠ B, T ≠ B, D ≠ T | concurrent conflict → stop |
| baselineなし・既存値あり・不一致 | initial adoption conflict → 明示承認 |
| targetなし・desiredあり | insert許可時のみ候補 |
| desiredなし・targetあり | 初期は削除しない、保留報告 |

managed_columnsだけを比較する。比較時のnormalization規則（数値、改行、文字列）はview定義で明示。未知値を等値と見なさない。baselineは最後に確認できた同期結果であり、読取失敗時には進めない。source/target snapshotの完全性が不足すればplan生成を止める。キー重複、course mismatch、認証期限切れ、UI構造変更も停止条件。

### 8.1 Operation journal

SQLite: `snapshots(run_id, view_id, scope_id, captured_at, complete, schema_hash)`, `snapshot_rows(snapshot_id, key_json, row_json, row_hash)`, `bindings(view_id, scope_id, source_key, remote_id, verified_at)`, `baselines(flow_id, key_json, row_json, verified_at)`, `runs(run_id, flow_id, config_hash, status)`, `operations(op_id, run_id, key_json, before_json, after_json, status, attempts, error_class)`。

op_idはflow/scope/key/desired hash/baseline revision/run idに基づく安定ID（同一plan再開時に維持）。apply前にjournalへintentをcommit。処理順は precondition read → apply → readback → baseline commit。失敗時は後続操作を止める。タイムアウト後に成功か不明ならUNKNOWNとしてreadbackし、再試行前に確認する。外部UIにatomic compare-and-swapがない場合、preconditionとapply間にraceが残る。強いatomicity/exactly-onceを主張しない。

同一PCでの並行applyはfile lockで禁止。別PCから同時に実行しない運用を初期制約とする。誤更新の自動rollbackは行わず、逆操作可能性と旧値を示した補償planを別途承認する。

## 9. Code generation

`compile` はYAML→Pydantic IR→semantic validation→deterministic Jinja2 Python generation→import/type check→manifest hash生成。各viewに `generated/<view>.py` を出力し、read/write planを型付きdriver命令に変換する。汎用runtimeを再利用し、全ブラウザ処理を毎回生成する必要はない。ただし生成物は単なる空stubでなく、定義された処理を実行するadapter classとする。未解決selectorは明示的にblocked扱い。定義変更時に再生成でき、生成ファイルの手修正は原則禁止。

Compiler checks: column/PK/capability整合、mapping outputとtarget型、managed/payload列、scope、locator resolution、write verify、許可domain、path root、production gate、未知フィールド、SQL制約。生成物に定義hashとcompiler versionを含める。再生成時に同じ入力→同じ内容。DSL schemaとサンプルのvalidationテストを作る。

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

`discover`はheaded browserで人間がログインし、ユーザが指定画面まで移動。最小限のDOM/アクセシビリティ情報でselectorを調査する。実データを共有フォルダ・LLMへ送信しない。`pull`はreadのみ、`plan`はread/diffのみ、`apply`だけが書込を許す。planは対象scope、操作件数、旧値・新値、conflict、保留、config hash、有効期限を表示し、承認はそのplan hashに紐付ける。変更があれば再plan・再承認。KOANはproduction enableと明示承認の両方が必要。

## 11. 実装順序と acceptance tests

1. DSL/schema/adapter protocol、mock driver、compilerを実装。未知命令・列・重複キーを拒否。別の架空アプリを追加してcore変更不要であることをテスト。
2. filesystem driver + SQLite snapshot + SQL mapping + diff + journalを実装。日本語path、同名stem、変更、削除、読取失敗、online-onlyをテスト。
3. mock CLE/KOANをローカルHTML fixtureで実装し、Playwright adapterを生成。資料一件作成、再実行no-op、内容変更一件update、同名既存conflict、応答喪失で二重作成なし（不明時停止）を確認。
4. grade fixtureで学生3名以上、複数演習、未採点、遅延提出、ID不一致、手動修正、確定済み、ページ欠落をテスト。遅延採点後は一人分だけ更新候補。実データは使わない。
5. CLE/KOANの実画面をread-only discovery。selector manifest、ページ遷移、stable ID、一覧完全性、保存単位、許可されたAPI/CSV、権限をdocs/ui-discoveryに記録。個人情報は匿名化。
6. 教員が選択したCLEテスト用資料1件をplan→承認→実行→確認。公開範囲も確認。KOANは実成績の書込前に採点式・科目対応・下書き可否・大学の運用ルールを確認。実データでの自動確定は行わない。

### 評価指標

adapter作成工数、設定行数、生成コード量、core変更数、read精度、更新一致率、誤更新数、差分更新件数、full rewriteとの差、再実行時の書込み数、UI変更に対する停止率、conflict検出、実行時間。DSLによる汎用化の評価には別の架空アプリと、将来のresearchmap/メール等を追加する。実装の研究新規性は別途関連研究調査で検証する。

## 12. Claude Codeへの指示

最初にこのファイルを読み、既存repositoryを確認する。設計の中で未確定事項は勝手に埋めず、IMPLEMENTATION_STATUS.mdに決定・仮定・未確認項目を記録する。Phase 1–4をまず実装し、pytestの実行結果と再現コマンドを報告する。Phase 5はユーザが認証したブラウザを用いて正規のread-only操作だけで進める。認証情報を要求・保存・ログ出力しない。実サイトに対する変更はPhase 6の承認手順を守る。設計書とコードで齟齬が出た場合は理由を記録する。

初期完了条件: 4つのview定義、2つのflow、DSL validation、実行可能なadapter生成、汎用planner/executor、mock E2Eテスト、dry-run plan、差分更新、再実行安全性、実サイト未確認箇所の明示。CLE/KOAN固有ロジックをcoreに追加しない。

## 13. 将来の拡張

双方向の場合は同一共有viewに対する複数peerの更新をdeltaとして扱い、origin・version・provenance・echo suppression・conflict policyを追加する。逆方向mappingは明示的なputbackを要求し、GetPut/PutGet等の成立条件を検証する。集約された最終成績から個別演習点への逆伝播は一般に一意でないので自動生成しない。CRDTは可換な操作や集合・カウンタ等、適切なデータ型に限定して検討する。外部アプリへの副作用をCRDTだけで解決できると仮定しない。
