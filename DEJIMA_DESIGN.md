# Dejima: 個人データとアプリケーションの双方向連携基盤 — 設計仕様 v0.2

- 版: v0.2（2026-12-07）。v0.1（初期実装指示、`docs/archive/DEJIMA_DESIGN_v0.1.md`）と、実装中の設計判断 D1–D37 と、ChatGPT 設計レビュー（2026-12-07）を反映した。
- 実装: Dejima-web v0.8（Phase 2 完了時点。§7.3a の代数的 IVM を含む）。
- 本書は **設計仕様** だけを書く。実装の有無、テスト結果、実サイトの調査状況、未解決課題は `IMPLEMENTATION_STATUS.md` に書く。本書の各機能が「実装済み／mock でのみ検証／設計のみ」のどれにあたるかも、そちらの §2 の対応表で示す。
- 設計判断番号（D1…）と本書の節の対応は付録 A にまとめた。

---

## 1. 目的・範囲・原則

### 1.1 目的
既存のアプリケーションを置き換えずに、ファイルシステム、Web UI、API を同じ **relational view**（型付きの行、主キー、capability）として公開する。そのうえで、view 間の対応を SQL で宣言し、変更を差分だけ伝播する。

この基盤は Dejima の共有 view と双方向変換の考え方を援用する。ただし、外部アプリのトランザクションは制御できない。そのため、atomicity や exactly-once は保証しない。代わりに、伝播の各段階を検証可能で、再開可能で、補償可能にする（§9）。

### 1.2 応用例（基盤の一部ではない）
- (A) 講義資料: Filesystem（Dropbox フォルダ）→ CLE の講義 Document
- (B) 成績: CLE の成績表 → 換算 → KOAN の成績登録（一時保存まで）

ファイルシステム、CLE、KOAN は応用例にすぎない。core（`src/dejima`）にはアプリ固有の名前や処理を置かない。この規則は genericity テストで機械的に検査する。

### 1.3 原則
1. **アプリ固有の処理は宣言的な定義に閉じ込める。** 対象は view 定義（RVDL）、manifest（locator）、flow 定義、およびそこから生成される adapter であり、core は汎用の命令だけを実装する。
2. **LLM は定義の作成と調査に使う。** 通常の伝播は決定的なプログラムで実行する。実行時に LLM は要らない。
3. **実システムを更新する前に dry-run（plan）を作る。** 承認は plan hash に結び付ける。成績の登録や確定は、明示的な承認なしには実行しない。成績の確定は自動化の範囲外とする。
4. **機微情報はローカル処理に限る。** 学籍番号、成績、認証情報は共有フォルダに保存せず、LLM や共有ログにも出さない（§10）。
5. **未確認のことを推測で埋めない。** 調査していない locator は `unresolved` とし、その経路は BLOCKED になる。
6. **削除は伝播しない**（`delete: never`）。補償としての削除も、承認付きの明示的な操作に限る。

### 1.4 範囲外
CRDT、常時同期デーモン、任意の Web ページの完全自動理解、資料の自動削除、成績の自動確定、双方向同期（§13 の将来拡張）。

---

## 2. アーキテクチャ

```text
 外部システム        Filesystem        Web UI (CLE, KOAN)        API / CSV
                        |                   |                       |
 生成 adapter     read / write / read_changes（共通 protocol, driver は汎用）
                        |                   |                       |
 base views      fs_materials         cle_grades, ...          (任意)
 (差分取得)       └─ delta: stat ─┘    └─ delta: snapshot ─┘   └─ delta: changes
                        |
 derived views   published_materials, final_grades       ← SQL（read_view + transform）
 (IVM)           ΔV = f(ΔR)（partition-local な再計算。非局所なら全再計算）
                        |
 flows           mapping SQL → D（目標の行）。D も 1 つの derived view として増分保守
                        |
 planner         pending = {k | D[k] ≠ P[k]}（P = 伝播済み）→ target T と baseline B で判定表
                        |
 approval        plan hash に結び付いた明示承認（production gate）
                        |
 executor        stage 単位の journal → precondition → apply → postcondition → readback
                 失敗時: 再開（forward recovery）または補償（承認付き）
                        |
 local state     %LOCALAPPDATA%\dejima\state.db（snapshot, materialization, binding, baseline, journal）
```

core は CLE、KOAN、course ID、採点式、UI selector を一切知らない。新しい source や target は、定義の追加だけで扱えるようにする。read だけの source も扱える。各 adapter の read と write は独立に定義する。read の逆関数が存在するとは仮定しない。

---

## 3. 技術構成
- Python 3.12、Pydantic v2（DSL の IR 検証）、PyYAML（`safe_load`。重複キーは拒否）、SQLite（snapshot、journal、SQL 評価）、Playwright（Chromium）、Jinja2（コード生成）、pytest。
- SQL は単一の SELECT（WITH を含む）に限る。一時 DB と authorizer で副作用を禁止する。外部ファイルの読み込み、任意の Python 式、shell 実行は DSL から許さない。decimal は正規化した文字列で保持する。集約関数 `dsum()`、関数 `dadd/dmul/dround`、正規表現関数 `regex_extract/regex_match` を提供する。
- UI に公式の API や CSV の export/import がある場合は、許可された範囲でそれを優先する。browser automation は通常のユーザ操作を再現するだけとし、MFA、CAPTCHA、アクセス制限を回避しない。

## 4. ディレクトリ構成
```text
dejima/
  DEJIMA_DESIGN.md  IMPLEMENTATION_STATUS.md  README.md
  configs/{views,flows,selectors}/*.yaml, params.defaults.yaml   # アプリ固有の定義（共有可、実データなし）
  schemas/{view,flow,manifest}.schema.json
  src/dejima/   dsl, compiler, templates/, runtime, adapter, drivers/{filesystem,browser,mock,csvfile,view},
                mapping, ivm, planner, executor, store, credentials, discover, cli
  generated/    生成 adapter（決定的。手で修正しない）
  tests/{unit,integration,fixtures}/   docs/{ui-discovery,security,operations}.md, docs/archive/
```

---

## 5. RVDL v0.2（Relational View Definition Language）

YAML で書き、Pydantic IR に正規化する。未知のフィールド、重複キー、未定義の列、型の不一致は拒否する。

### 5.1 view の共通部
```yaml
version: 1
view: <name>
schema:
  columns: {<col>: {type: string|integer|decimal|boolean|datetime|path|sha256, nullable: bool,
                    compare: {...}, pattern: <regex>}}
  primary_key: [<col>...]
capabilities: [read, insert, update]      # delete は任意（既定は伝播しない）
scope: {kind: fixed, id: '${PARAM}:...'}  # scope が違う view どうしは比較も更新もしない
manifest: <manifest名>                    # browser の locator / page / table（D1）
safety: {sensitive: bool, production_gate: bool}
```
- キーに NULL は使えない。unknown、NULL、0 は区別する。decimal を暗黙に float にしない。
- `pattern` は target が受け付ける値の範囲を表す。範囲外の値は書かずに hold にする（D33）。
- `${PARAM}` は `%LOCALAPPDATA%\dejima\params.yaml`、環境変数、`configs/params.defaults.yaml` から解決する。解決できない参照は BLOCKED にする（D13、D22）。

### 5.2 read
```yaml
read:
  driver: filesystem | browser | mock | csv | view
  steps: [...]                 # 型付き命令列（下表）
  emit: {col: {from: field}}   # 1 表の射影
  transform: {sql: ...}        # 生の表（into）→ 型付きの行（D3）
  raw_types: {...}
  completeness: {required: true, min_rows: n, checks: [{sql, message}]}   # D33
  delta: {...}                 # 差分の取得方法（§7.2）
incremental: {...}             # derived view の増分保守（§7.3）
```

| driver | 命令 |
|---|---|
| filesystem | `scan_files`（root、include/exclude、recursive、`online_only: fail|hydrate|skip`）。symlink と root 外は拒否し、読み込み中の変更を検出する |
| browser | `navigate`, `follow`, `assert_scope`, `assert_visible`, `assert_unique`, `extract_rows`（pagination `load_more|scroll`、`stable_ms`）, `extract_each`, `click`, `fill`, `select`, `upload`（`expect_sha256`）, `wait_visible`, `wait_hidden`, `capture` |
| view | `read_view`（他の view の行を raw table として読む。D37） |
| mock / csv | 架空アプリ用とローカル CSV 用（D14） |

locator は manifest に記号として置く（D1）。指定方法は role+name、testid、label、text、css、frame、within のいずれか。`status: unresolved` の locator を使う経路は BLOCKED になる（D2、D31）。`forbidden: true` の locator（成績確定、削除など）を参照する定義はコンパイルエラーになる（D18）。クリック方法は `click: pointer|dispatch` で選ぶ。ファイル選択には `file_chooser: true` を使い、manifest に `file_picker: input` を指定するとページ読込前に File System Access API を隠す（D37）。自動サインインは manifest の `login:` に宣言する（D35）。

### 5.3 identity binding（外部キーを持てない target）
```yaml
identity:
  external_key: [lecture_no]   # flow のキー（target には保存できない）
  native_key: document_id      # target の ID
  recorded_columns: [sha256]   # target で観測できない列。書込み時に記録する（provenance=asserted、D5）
  claim: {match: [title], adopt_match: [...]}   # 新規作成した item の特定、未管理 item の取り込み（D4、D11、D36）
```
binding（native → external key）は local state に置く。read のとき、binding のある item は管理対象の行になり、ない item は未管理（unmanaged）になる。同じ claim 値を持つ未管理 item があれば、insert は `unmanaged_duplicate` で止める（D20）。

### 5.4 write
```yaml
write:
  driver: <省略時は read.driver>
  insert | update | delete:
    guard: {column: registration_status, in: [unregistered, draft]}   # D16
    verify: readback
    steps: [...]          # 単一段階の書込み（従来形）
    stages: [...]         # 多段階の書込み（§9.2）。steps と排他
  update_batch:           # 画面単位の一括保存（§9.5）
    max_rows: n
    steps: [..., {op: for_each_op, steps: [...]}, ...]
```
binding の参照先は次のとおり: `new.x`（目標の値）、`old.x`（現在の値）、`key.x`、`ctx.x`（param）、`cap.x`（§9.2 で捕捉した値）。

### 5.5 flow
```yaml
version: 1
flow: <name>
sources: [<view>...]
target: <view>
mapping:
  sql: SELECT ...                     # D: 目標の行。列名は target の列
  key: [...]
  managed_columns: [...]             # 比較と書込みの対象
  payload_columns: [...]             # 書込みにだけ使う（例: file_path）
  holds: {sql: SELECT <key>, reason}  # 保留の理由（D6）
  incremental: {partition_by: {...}, output: <col>}   # §7.3
policy:
  propagation: full | delta           # §7
  insert / update: approve | never
  delete: never;  conflict: stop
  on_target_change: keep | stop | overwrite      # D36
  unmanaged_duplicate: stop | adopt              # D36
  production_enabled: bool                       # production_gate のある target では必須（D10）
  plan_ttl_minutes: 60
```

### 5.6 derived view（D37）
```yaml
read:
  driver: view
  steps: [{op: read_view, view: fs_materials, into: materials}]
  transform: {sql: ...}
incremental:
  partition_by: {fs_materials: lecture_no}   # source view → partition 列。'*' は全体（broadcast）
  output: lecture_no                          # 出力の partition 列
```
- derived view は決定的に計算し、書込み経路を持たない。
- 読む view が incomplete なら、derived view も incomplete になる。
- 次のものは拒否する: 未知の view、循環。sensitive な view を読む derived view は、自身も `safety.sensitive: true` でなければならない。
- 読む view が read BLOCKED なら、derived view も BLOCKED になる。
- view hash には、読む view の hash を含める。

---

## 6. Adapter protocol とコード生成

```python
class Adapter(Protocol):
    def describe(self) -> ViewSchema
    def read(self, ctx) -> Snapshot            # rows, complete, diagnostics, unmanaged, asserted_columns
    def read_key(self, key, ctx) -> dict | None   # 不在 → None、読取失敗 → ReadFailure（None にしない）
    def read_changes(self, cursor, ctx) -> Changes  # delta.method: changes の view のみ（§7.2）
    def apply(self, mutation, ctx, journal) -> ApplyResult   # APPLIED|ALREADY_APPLIED|CONFLICT|FAILED|UNKNOWN|PARTIAL
```
`compile` は次の順に処理する: YAML → IR → 意味検証 → Jinja2 で決定的に Python を生成 → manifest と定義の hash を埋め込む（D12）。命令列は直線的なメソッドに展開する（`read_raw`、`write_<kind>`、stage ごとの `stage_<kind>__<name>`、`enter_…`、`post_…`、`comp_…`、`batch_update`）。driver runtime は汎用である。定義が変われば生成物は stale になり、読み込みを拒否する。生成物の raw table の型は manifest と driver から導出する（D23）。

---

## 7. 差分取得・Incremental View Maintenance・Update Propagation

### 7.1 用語
- base view R: 外部システムから読む view。
- derived view V = Q(R1..Rn): SQL で定義した view。
- flow の目標 D = M(S1..Sm): mapping SQL。D も derived view の一種として扱う。
- target T: 書込み先の view。
- B: キーごとの最後に検証した同期結果（baseline）。
- P: キーごとの伝播済みの D（`flow_inputs`）。
- 差分 ΔX = (X⁺, X⁻): キー単位の挿入と削除。更新は削除と挿入の組で表す。
- materialization: 各 view の最新内容を local state に保持したもの（`view_state`）。完全な状態だけを保存する。

### 7.2 base view の差分取得（宣言的）
```yaml
read:
  delta:
    method: snapshot | stat | changes | notify
    # stat:    filesystem。(size, mtime) が変わらないファイルは、前回の hash を再利用する（再ハッシュもダウンロードもしない）
    # changes: driver の read_changes(cursor) を使う（API の差分取得や変更ログ）。cursor は local state に置く
    # notify:  OS の変更通知を常駐 watcher が journal に記録する（将来）。使えなければ stat に fallback する
```
| method | 得るもの | 費用 | 健全性の前提 |
|---|---|---|---|
| snapshot（既定） | 全件を読み、materialization との差 → ΔR | 外部の全件読取 | 全件読取が complete であること |
| stat | 一覧と stat。変更・追加されたファイルだけ hash を計算 | 一覧と stat。変化分の hash | 内容が変わったら (size, mtime) も変わる。`refresh --full` で全 hash を取り直せる |
| changes | 外部システムが返す変更（upsert と削除）と新しい cursor | 変化分だけ | 変更ログが完全であること。cursor が無効なら snapshot に fallback し、ΔR は materialization との差にする |
| notify | 変更されたパスの集合 → その stat と hash | 変化分だけ | watcher が常に動いていること。取りこぼしの可能性があれば stat に fallback |

どの方法でも、後段の view の計算は差分（ΔR）で行う。差分取得の機能がない外部システム（Web UI）では snapshot を使う。

### 7.3 derived view の差分計算
derived view の transform は任意の SQLite SQL なので、一般の代数的な差分規則は自動導出しない。代わりに、**partition 局所性**を宣言させる。

**定義.** Q が partition 列 p について局所的であるとは、Q の出力のうち p = v の行が、各入力の p = v の行だけで決まること。すなわち Q(R) = ⋃_v Q(σ_{p=v} R) が成り立つことをいう。

**規則.** 影響を受ける partition を A = π_p(R⁺ ∪ R⁻) とする。Q_new|A = Q(σ_{p∈A} R_new) を計算し、materialization の A の部分をこれで置き換える。ΔV は、旧 V|A と新 V|A の差である。これは次の演算で成り立つ。

| 演算 | 条件 | ΔV |
|---|---|---|
| 選択 σ_c | 任意の c（param を含んでもよい。param の変更は §7.4） | 行局所なので A は変化した行のキー |
| 射影 π | 出力が p を保持する | 同上 |
| 結合 R ⋈ S | 等結合で、R.p = S.p が同じ partition 列（co-partitioned） | ΔR ⋈ S ∪ R' ⋈ ΔS を A ごとに再計算して得る |
| 集約 γ_{p, …} | group by が p を含む（グループ内最新、window の partition も同じ） | 影響グループだけを再集約 |
| broadcast な入力 | `partition_by: {T: '*'}`（例: 配点表） | T が変化したら全 partition（＝全再計算） |
| 非局所（全体集約、p 以外の結合） | `incremental` を宣言しない | 入力に差分があるときだけ全再計算し、materialization との差を ΔV とする |

- 入力に差分がなければ、どの view も再計算しない。
- 増分再計算では、partition 入力は A の行だけを、broadcast 入力（`'*'`）は全行を与える。
- **差分の所有**: 各 materialization は version（行が変わったときだけ増える）を持ち、consumer（derived view と flow の mapping）は計算に使った入力の version を記録する。入力の version が記録と違えば（入力だけが単独で refresh された、別の consumer が先に保守した、consumer の計算が入力の保存後に失敗した）、その差分はこの consumer には不明なので全再計算する。差分が他の処理に消費されて失われることはない。
- 局所性は**宣言**であり、SQL から導出しない（宣言違反は実行時検査で検出する）。SQL からの自動導出は §7.3a（Phase 2）。
- 実行時に検査する: 再計算で得た出力の partition 値が A に含まれなければ、局所性の宣言違反として停止する。
- 正しさの基準: 任意の変更列のあとで、増分保守の結果と全再計算の結果が一致すること。`dejima ivm-check --view V` で確認でき、テストのオラクルにもする。
- completeness check も同じ partition に制限して評価する。materialization は complete な状態だけを保持する。

### 7.3a 代数的 IVM（Phase 2: SQL から差分規則を自動導出）
§7.3 の partition 方式は宣言（`incremental.partition_by`）に依存する。Phase 2 では、view の SQL 定義そのものから関係代数の演算子木を構成し、演算子ごとの差分規則で ΔV を計算する。**利用者は partition key を宣言しない**。`incremental` 宣言は残すが、partition 方式（比較対象・fallback）のためだけに使う。

**実行方式は view 定義から分離する。** 実行時の選択 `--ivm algebraic | partition | full`（既定 algebraic）で決め、view 定義には書かない。algebraic で扱えない SQL は**検出して理由を記録し**、partition（宣言があれば）または full に fallback する。黙って誤った差分を出すことはしない。

#### (1) 差分の表現: 符号付き多重集合（Z-relation）
- 関係は「行 → 重複度 m ∈ ℤ」で表す。SQL の bag 意味論（重複行あり）をそのまま扱う。
- ΔR も同じ形で、insert は m=+1、delete は m=−1、update は「旧行 −1 ＋ 新行 +1」。重複行は m≥2、一部の削除は m を減らす。
- 状態 R と差分 ΔR の和 R ⊎ ΔR は行ごとに m を足し、m=0 の行を消す（consolidate）。状態の m は常に正（負になれば不整合として停止）。
- base view の ΔR は materialization の差（キー単位の旧行・新行）から作る。derived view の ΔV はそのまま下流 view の入力差分になる（**view の連鎖では差分だけを順に伝播する**）。

#### (2) SQL → 関係代数
対応する SQL（SQLite 方言の部分集合）を独自の構文解析器で演算子木に変換する。

| SQL | 演算子 |
|---|---|
| `FROM t`, 別名, 派生表 `(SELECT …) x`, `WITH` | Scan（入力表）、部分木（CTE は参照ごとに展開） |
| `WHERE c` / `HAVING c` | Select σ_c |
| `SELECT e AS a, …`（集約なし） | Project π（bag。`DISTINCT` は Distinct δ） |
| `JOIN … ON c` / `,`（cross）/ `LEFT JOIN … ON c` | Join ⋈_c / LeftJoin ⟕_c |
| `GROUP BY g` ＋ 集約関数（COUNT, SUM, MIN, MAX, AVG, `COUNT(DISTINCT)`, 登録集約 dsum/dmax/dmin） | Aggregate γ_{g; aggs}（集約なしの全体集約も可） |
| `UNION ALL` | Union ⊎ |
| 相関のないスカラー副問合せ `(SELECT …)` | 1 行関係との LeftJoin（`ON 1`）で列に置換（2 行以上は実行時に停止） |
| 等値で相関するスカラー集約副問合せ（例: `(SELECT max(x) FROM f g WHERE g.k = f.k)`） | 非相関化: γ_{k; agg}(…) との LeftJoin ⟕_{k}（COUNT は COALESCE(…,0)。COUNT bug 対策） |

列名は解決時に一意な平坦名（`"別名.列"`）へ書き換える。式（CASE、関数、演算、CAST、IS NULL、IN（リスト）、LIKE、BETWEEN など）は演算子の内部で SQLite がそのまま評価するので、全再計算と同じ関数・同じ NULL 意味論になる。

**未対応として検出するもの**（`Unsupported`。fallback の理由として記録）: ORDER BY＋LIMIT/OFFSET、window 関数・FILTER、UNION/INTERSECT/EXCEPT（ALL 以外）、RIGHT/FULL OUTER JOIN、USING/NATURAL、等値でない相関や集約でない相関副問合せ、EXISTS/IN（副問合せ）、再帰 CTE・CTE の列リスト、非決定的関数（random 等）・日時関数、group_concat、REGEXP/MATCH/COLLATE、許可リストにない関数、GROUP BY でない裸の列（SQLite は任意の行の値を返すため決定的でない）、別名のない出力式（列名が SQLite の実装依存）、集約ブロックの選択リスト・HAVING 中のスカラー副問合せ、曖昧・未知の列。ORDER BY のみ（LIMIT なし）は結果に影響しないので無視する。

#### (3) 差分規則（R_o: 旧状態、R_n = R_o ⊎ ΔR: 新状態）
| 演算子 | ΔV |
|---|---|
| σ_c(R) | σ_c(ΔR)（重複度を保つ） |
| π_e(R) | π_e(ΔR) を consolidate |
| R ⊎ S | ΔR ⊎ ΔS |
| R ⋈_c S（cross を含む） | ΔR ⋈_c S_o ⊎ R_n ⋈_c ΔS（重複度は積。双線形） |
| R ⟕_c S | 影響を受ける左行 A = 行(ΔR) ∪ {r ∈ R_o ∪ R_n : ∃s ∈ ΔS, c(r,s)}。ΔV = (R_n\|A ⟕_c S_n) ⊖ (R_o\|A ⟕_c S_o)。A 以外の左行の寄与は新旧で等しい |
| γ_{g;aggs}(R) | 影響グループ K = π_g(ΔR)。ΔV = γ(R_n ⋉_g K) ⊖ (V_o ⋉_g K)。旧側は保持している γ の出力 V_o から取る（再集約しない）。NULL のグループも `IS` で一致させる。全体集約は ΔR ≠ ∅ のとき 1 グループを再集約（空入力でも 1 行: COUNT=0 など） |
| δ(R) | ΔR の行ごとに旧重複度 m_o と新重複度 m_n を見て、0→正 なら +1、正→0 なら −1 |

- 集約は代数的（COUNT/SUM の加減）ではなく「影響グループの再集約」で計算する。MIN/MAX/COUNT DISTINCT/登録集約にも同じ規則が使え、正しさが簡単に保証できる（性能最適化は後回し）。
- 各演算子の出力状態（Z-set）を view ごとにローカル store（`ivm_state` 表）に保持する（機微 view の状態も共有フォルダに置かない）。**materialization の行・version・入力 version と同じトランザクションで保存する**（途中で落ちても状態と行がずれない）。
- 状態は view の状態 hash・入力の version・代数の版（`ALG_VERSION`）に対応づける。ずれたとき、状態がないとき（他の方式で保守されていた、初回）は、**空からの差分ではなく全演算子を下から評価し直して状態を作る**（build。結果は materialization との差として下流へ流す）。
- 状態の不整合（重複度が負、消すべき行が materialization にない＝`StateError`）は build し直す。スカラー副問合せが 2 行以上を返したとき（`NeedFull`）はその回だけ fallback（全再計算と同じく SQLite の結果に任せる）。エラーメッセージに行の値は含めない。
- 行の型: 入力表は全再計算と同じ列型（SQLite の型 affinity）で作り、中間結果では「列をそのまま参照する式」だけが affinity を引き継ぐ。

#### (4) view・flow・completeness への適用
- derived view の transform、flow の mapping と holds、derived view の completeness check（結果が空であるべき問合せ）を、同じ機構で保守する。
- ΔV を出力の型に変換し（全再計算と同じ coerce）、主キーで materialization に適用する。−行は一致する旧行を消し、＋行を追加する（重複キーは停止）。
- **正しさの基準**: 任意の変更列（insert/delete/update、重複行を含む）のあとで、代数的 IVM の結果が元の SQL を SQLite で全再計算した結果と一致すること（`ivm-check` とテストのオラクル）。
- 実装: `sqlalg.py`（構文解析・演算子木・非相関化）、`zset.py`（Z-set・演算子の全評価と差分規則。各演算子の式は SQLite の一時表上で評価）、`ivm.py`（方式の選択・fallback・保存）。refresh の stats に `ivm`, `delta_in`（入力差分の行数）, `delta_out`, fallback 時は `algebraic_fallback`（理由）を記録する。

### 7.4 定義と param の変更
view の状態は (view hash, その view が参照する param の値) に対応づける。どちらかが変われば、その view は全再計算する。そのうえで materialization との差を ΔV として下流へ流す。例: `LECTURE_UP_TO` を 8 から 9 にすると、published_materials は全再計算になり、ΔV は第 9 回の 1 行になる。

### 7.5 flow の伝播（propagation: delta）
1. sources を再帰的に増分保守し、ΔS を得る。
2. mapping を derived view として増分保守し、ΔD と materialized D を得る（`incremental` がなければ、入力に差分があるときに全再計算）。
3. pending ← pending ∪ keys(ΔD)。pending のうち D[k] = P[k] になったキーは除く。pending は永続化する。保留、競合、UNKNOWN で終わったキーは pending に残す（消費しない）。
4. pending が空なら NOOP とし、**target を読まない**。
5. pending があれば T を読み、pending のキーだけを判定表（§8）にかける。
6. P の確定（キー単位）は、書込みが検証されたとき（APPLIED、ALREADY_APPLIED、resolve）か、plan 時に D = T を観測したときに行う。削除は書かず、1 回だけ報告する。

`propagation: full`（既定）は従来の外部 delta propagation である。complete な snapshot から D を全計算し、T との差を書く。

### 7.6 Verified Initialization（`init-delta`）
既存の target に対して、伝播済みの状態を初期化する。**未検証のデータを伝播済みとして扱わない。**
1. D（materialized）と T を読む。identity target では、claim が一意に一致する未管理 item を binding する（local state のみ）。
2. キーごとに判定する。
   - `match`: 観測可能な managed 列がすべて一致する。
   - `mismatch`: 一致しない列がある。
   - `missing`: target に行がない。
   - `ambiguous`: claim の候補が複数ある。
3. `match` のキーだけを P と B に記録する。観測できない列（recorded/asserted、例: sha256）が含まれる場合は、`--accept-unobservable` を付けたときだけ記録する。その列は provenance=asserted として扱い、検証済みとは呼ばない。
4. それ以外のキーは記録しない。次の plan では pending として判定表にかかる（例: initial_adoption conflict、insert）。
5. 報告: キーごとの判定と、一致しない列名を示す。sensitive な flow では件数だけを示す。

---

## 8. 判定表（キー単位、managed 列のみ）

| 条件 | 結果 |
|---|---|
| D = T | noop（plan 時に baseline を確立または更新。D24） |
| D ≠ T, T = B | update（source の変更） |
| D = B, T ≠ B | target 側の手動変更 → `on_target_change`: keep / stop / overwrite |
| D ≠ B, T ≠ B, D ≠ T | conflict: concurrent |
| baseline なし、T の managed 列がすべて NULL | update（fill_empty、D15） |
| baseline なし、T に値がある、D ≠ T | conflict: initial_adoption（`--adopt` で update） |
| D あり、T なし、同じ claim の未管理 item がある | conflict: unmanaged_duplicate（adopt なら binding して update） |
| D あり、T なし、B なし | insert（policy が許すとき） |
| D あり、T なし、B あり | conflict: target_missing（自動で作り直さない） |
| D なし、T あり | hold または unmanaged（削除しない） |
| 同じキーに未完了の操作（PARTIAL / UNKNOWN）がある | conflict: unfinished_operation（再開・補償・resolve が先） |
| guard 不成立 / pattern の範囲外 | hold（D16、D33） |

計画の停止条件: snapshot が incomplete、キーの重複、scope の不一致、BLOCKED、認証切れ、UI 構造の変化（ReadFailure）。

---

## 9. 実行・回復・補償（Compensation and Recovery）

### 9.1 operation journal
`operations(op_id, plan_id, key, before, after, status, attempts, native_id)`。op_id = H(flow, scope, key, desired hash, baseline revision, plan_id) であり、同じ plan を再開しても変わらない（D7）。処理順は次のとおり: intent を commit → precondition read → apply → readback → binding、baseline、P を commit。最初の失敗で run を止める。応答を失って結果が分からない場合は UNKNOWN にし、自動では再試行しない（`resolve` で観測に基づき決着させる。D27）。同じ PC での並行 apply は file lock で禁止する。

### 9.2 多段階の書込み（stages）
Web UI での 1 つの論理的な INSERT/UPDATE は、副作用のある複数の操作からなる（例: CLE では「ドキュメント」を押した時点で空の Document が作られる）。これを stage の列として宣言する。
```yaml
write:
  insert:
    stages:
      - name: create
        creates: true          # この stage で target の item が作られる（native id の捕捉対象）
        pre:  [...]            # precondition（副作用なしの assertion）。不成立なら FAILED（副作用なし）
        steps: [...]
        capture: {document_id: {from: url, pattern: '/document/(_\d+_\d+)'}}   # 任意
        post: [...]            # postcondition（副作用なしの assertion）
        compensate: [...]      # この stage の効果を取り消す手順（承認付きでのみ実行）
      - name: content
        enter: [...]           # 再開時にこの stage の開始地点へ戻る手順（cap.* を使える）
        steps: [...]
        post: [...]
        retry: safe | never    # 中断された stage を再実行してよいか（冪等性の宣言）
    verify: readback
```
- **stage journal** `op_stages(op_id, idx, name, status, captured, message)`。status は STARTED、DONE、FAILED、UNKNOWN、COMPENSATED。各 stage の開始前と終了後、および値を捕捉した直後に永続化する。
- **native id の捕捉**: `capture` があればその値を使う。`creates: true` の stage のあとで失敗したときは、op 開始前の native id の集合と比べて、新しく現れた未束縛の item がちょうど 1 つならそれを捕捉する。0 個または複数なら UNKNOWN にする。捕捉したら、ただちに binding（verified=False）を記録する。こうして、再 plan で同じ item をもう一度作ることを防ぐ。
- **結果**: すべての stage が DONE なら readback で検証して APPLIED にする。途中の stage で失敗したら PARTIAL にし、どの stage まで済んだか、何を捕捉したかを journal に残す。

### 9.3 再開（forward recovery）
同じ plan を再 apply すると（承認は plan hash に結び付いたまま）、PARTIAL の op は最初の未完了 stage から再開する。
1. 中断された stage（STARTED/UNKNOWN）に `post` があれば、まずそれを評価する。成立していれば DONE とみなす（journal ではなく **観測** で判断する）。
2. 成立しない場合: `retry: safe` なら `enter` → `steps` で再実行する。`never` なら UNKNOWN のまま止め、operator の判断を待つ。
3. 未着手の stage は `enter`（再開時のみ）→ `pre` → `steps` → `post` の順に実行する。
4. 最後に readback で検証する。

### 9.4 補償（compensation）
`dejima compensate --op <op_id> --approve <op_id の先頭8文字>` で実行する。DONE（と、post が成立した UNKNOWN）の stage の `compensate` を逆順に実行し、op を COMPENSATED にする。捕捉した binding は外し、P は確定しない（次の plan で再び pending になる）。補償は自動では実行しない。補償の手順に削除などの破壊的操作が含まれる場合は、その locator を `forbidden` または `unresolved` にしておけば実行できない。そのときは手作業で対処する。

### 9.5 一括更新（update_batch）
1 画面で全行を編集して 1 回保存する UI（例: KOAN の成績入力）のための書込み形式である。
- 承認された update の op を ≤ `max_rows` ごとの batch にまとめる。
- 各 batch の処理順:
  1. precondition: T を 1 回読み、各 op の before と guard を確認する。
  2. `steps` を実行する。中の `for_each_op` が op ごとの入力手順になる。
  3. 保存操作を 1 回行う。
  4. readback: T を 1 回読み、各 op の after を確認する。
  5. collateral check: plan に含まれない行が変わっていないことを確認する。
- 保存前の失敗は FAILED（副作用なし）、保存中または保存後の不確定は batch 全体の UNKNOWN になる（`resolve` は op ごとに観測で決める）。
- 一括保存の UI に行ごとの update を使うと、行数ぶん「画面を開く → 1 行入力 → 保存 → 確認画面」を繰り返すことになる。これは費用が大きいだけでなく、他の行の未保存の入力を巻き込む危険もある。

### 9.6 二重更新の防止
- 完了済みの op（APPLIED）は op_id で読み飛ばす（同じ plan を 2 回 apply しても書込みは 1 回）。
- 未決着の op が書こうとしていた行がちょうど D であり、観測できる列がすべて一致するときは「反映済み」として決着させる（観測できない列はその op が運んだ値を asserted として記録）。保存の応答喪失は再送ではなく観測で決着する。
- 未完了の op（PARTIAL/UNKNOWN）は、自動では再試行しない。新しい plan でも同じキーは `unfinished_operation` で止める。
- creates stage の直後に binding を記録する。
- identity insert の直前に、同じ claim の未管理 item がないか再検査する（D20）。
- upload の直前にファイルを再ハッシュし、plan 時の値と照合する（D26）。

---

## 10. 安全性と個人情報
- **承認**: `apply --approve <plan hash の先頭8文字以上>` で承認する（D10）。plan には有効期限があり、設定が変わったり target が plan 後に変化したりした場合は拒否する。production_gate のある target は、flow の `production_enabled: true` も必要とする。
- **成績**: 書込みは「一時保存」までに限る。確定、確定取消、学生の追加や削除の locator は `forbidden` にする。
- **機微 view**（`safety.sensitive: true`。derived view には推移的に伝わる）:
  - CLI はキーや値を表示せず、件数とエラー種別だけを表示する。詳細はローカルログ（`%LOCALAPPDATA%\dejima\logs`）に書く（D30）。
  - completeness の診断には、行の値を含めない。
  - 機微 view の取得と処理はローカルプログラムに限る。LLM（Claude Code）は機微 view の実データを含む実行も、その出力の閲覧も行わない。実行はユーザの端末で行い、共有するのは件数とエラー種別だけとする。
- **認証情報**: OS の資格情報ストアにのみ置く（D35）。入力は対話プロンプトだけで受け付け、自動サインインは宣言された origin でだけ行う。
- **実行状態**: Dropbox 等の共有フォルダに置かない（D21）。
- **UI 調査**: 調査用スクリプトは構造だけを返す（ホワイトリスト方式。分類語彙と件数）。
- **ブラウザのダイアログ**: click の locator に `dialog: {accept: <regex>, reject: <regex>}` を宣言したときだけ、メッセージが accept に一致し reject に一致しない dialog を受け入れる。それ以外の dialog はキャンセルし、click を失敗にする（メッセージは個人情報を含みうるので記録しない）。
- **2026-12-07 の運用変更**: 成績側の plan/apply の実行はユーザから Claude Code に委任された。実行は同じローカルプログラムで行い、Claude が見るのは CLI の件数と、ローカルで集計した件数（理由別・成績帯別）だけ。

---

## 11. 応用例 A: Filesystem → CLE 講義資料

| 層 | 定義 | 内容 |
|---|---|---|
| base | `fs_materials` | 資料フォルダの PDF（全講義）。`lecture_no` は `regex_extract(name, LECTURE_FILE_REGEX)`。`delta.method: stat`、`online_only: hydrate` |
| derived | `published_materials` | `lecture_no ≤ LECTURE_UP_TO` の講義ごとに最新の PDF。`incremental.partition_by: {fs_materials: lecture_no}` |
| flow | `fs_to_cle` | タイトル「N 講義資料」、VISIBLE、filename、sha256（payload は file_path）。delta、insert/update を承認付きで許可 |
| target | `cle_lecture_docs` | 講義 = Document 1 件。identity（external `lecture_no`、native `document_id`、claim `title`、recorded `sha256`） |

- **insert**（実サイトで検証済みの手順）: 2 つの stage からなる。
  - stage `create`（creates）: コンテンツ最上部の「+」→「作成」→「ドキュメント」。
  - stage `content`: タイトル → PDF のアップロード → ファイルオプションの保存 → 「学生に表示」→ 保存。
- **update**（内容変更、新しい版への置換。2026-12-07 実 UI で調査・実行済み）: 1 stage `replace`。Document を開く → 旧ファイル名のブロックが 1 個であることを確認 →「コンテンツを編集する」→ ブロックを削除 → 新 PDF をアップロード → ファイルオプション保存 → Document を保存。**保存まで何も確定しない**ので途中失敗は副作用なし（`retry: safe`）。公開設定には触れない（visibility は payload：新規作成時だけ指定し、更新では変えない）。readback で filename を照合し、sha256 は asserted。
- **補償**（作成途中の Document の削除、実 UI 調査済み）: outline でその id の項目が **非表示（HIDDEN）でちょうど 1 個**あることを確認 → その id の項目メニュー → 削除 → 確認ダイアログ（「ドキュメントを削除しますか？」。Document 名を表示しない）→ 削除。id は作成時に URL から捕捉したもの。公開済みなら停止する。
- **初期化の不一致**: baseline がなく D≠T のキーは、`on_target_change: overwrite`（source が正本）なら update（理由 `source_is_master`）、そうでなければ conflict。
- **伝播の例**:
  - `LECTURE_UP_TO` の増加 → insert 1 件。
  - 同じ講義の新しい版を追加 → filename と sha256 が変化 → update 1 件。
  - 同じファイル名で内容を変更 → sha256 が変化 → update 1 件（readback では観測できないので asserted）。
  - 再実行 → NOOP（target を読まない）。

## 12. 応用例 B: CLE → KOAN 成績（一時保存まで）

| 層 | 定義 | 内容 |
|---|---|---|
| base | `cle_grades`（sensitive） | 成績グリッドを縦スクロールで全件取得し、long 形式にする（student_id, assessment_id, assessment_title, score, status）。セル id は「列-学生」。`delta.method: snapshot` |
| base | `cle_gradable_items`（個人情報なし） | 採点可能項目の一覧（list view）から項目ごとの最高点 `max_points` |
| derived | `exercise_columns`（sensitive 規則による。個人情報なし） | 成績表の演習列（「N 演習課題」）と最高点。partition を宣言しないので全再計算する（小さい） |
| derived | `final_grades`（sensitive） | 採点式: **100点満点換算** `ROUND_HALF_UP(100 × Σscore / Σmax_points)`（`ddiv`）。未採点・未提出の課題がある学生は hold（登録しない）。出力は (student_id, grade, hold_reason)。`incremental.partition_by: {cle_grades: student_id, exercise_columns: '*'}`（演習列の追加・削除は全学生の再計算）。将来は Excel の期末試験 view（`exam_results`、csv/xlsx driver、student_id で co-partitioned）を JOIN する |
| flow | `cle_to_koan` | `final_grades` を KOAN の行に対応づける（course_id を付ける）。hold_reason のある学生は holds に回す。delta、update を承認付きで許可、production gate あり |
| target | `koan_grades`（sensitive, production_gate） | iframe 内の成績入力フォーム。`update_batch`: 変化した学生の欄を入力 →「保存・登録内容チェック画面へ」→ チェック画面で `registrationMethod=1`（一時保存）が選択されていることを確認 →「上記内容で一時保存または確定」→ readback。確定（個別確定チェック、`registrationMethod=7`）は forbidden |

- 採点式は **derived view に置き**、flow には置かない。flow は対応づけだけを行う。
- 成績が変わった学生だけが ΔD になる（例: 遅れて採点された 1 名だけが update）。
- KOAN の書込みは一括保存の UI なので、update_batch が必要である（§9.5）。チェック画面は 2026-12-07 に構造だけ調査（フォーム無変更でボタンを押しただけ）。保存ボタンは選択に応じて一時保存または確定を行うので、選択の確認を保存の直前に置く。
- 2026-12-07 実行: 65 名を一時保存（28 名は hold で空欄、確定 0）、直後の plan は NOOP。

---

## 13. CLI
```text
[--ivm algebraic|partition|full]           # 全コマンド共通: derived view・flow の保守方式（§7.3a、既定 algebraic）
validate | compile | discover --view V [--login]
pull --view V [--show] [--reveal]          # read のみ。materialization は更新しない（差分を消費しない）
refresh --view V [--full]                  # 増分保守（--full: 全件読取と全再計算）
ivm-check [--view V]                       # 増分の結果 = 全再計算の結果 を検査（--view なしは全 derived view）
init-delta --flow F [--accept-unobservable]   # verified initialization（§7.6）
plan --flow F [--adopt]                    # dry-run。書込みなし
apply --plan P --approve HASH8             # 承認した plan を実行する。PARTIAL は再開する
resolve --op OP [--native-id ID | --not-created]
compensate --op OP --approve OP8           # 補償（§9.4）
verify --run R | credentials set|delete
```

## 14. テストと評価
- 架空アプリ（CSV 目録 → 図書館システム）を定義だけで追加し、core を変更せずに全サイクルが動くこと。
- IVM のオラクル: ランダムな変更列のあとで、増分保守の結果が全再計算の結果と一致すること。代数的 IVM（§7.3a）は演算子単位（SQL の部分集合と実定義の SQL）と maintainer 単位（連鎖・方式切替・fallback・状態破損）で検査する。target を読まない NOOP。外部読取の回数と再ハッシュの件数。
- 回復: stage k（すべての k）の後に失敗を注入し、再開または補償したとき、desired 状態の item がちょうど 1 つ（または 0 個）になること。
- 実構造の mock（CLE の outline、Document、仮想スクロールの成績グリッド、KOAN の iframe）で、実際の定義を検証する。
- 評価指標: 定義の行数、生成コード量、core の変更数、read の精度、誤更新数、書込み数（full rewrite との比較）、外部読取の回数と費用、再実行時の書込み数、UI 変更時の停止率、conflict の検出、回復の成功率。

## 15. 将来の拡張
- 双方向: origin、version、provenance、echo suppression、putback の成立条件（GetPut/PutGet）。集約から個別の値への逆伝播は自動生成しない。
- ~~代数的な差分規則の自動導出~~ → §7.3a で実装（Phase 2）。残り: 集約の加減による更新、未対応 SQL の拡張、性能評価。
- 次フェーズ: 新しいアプリケーションへの適用を通じた、Relational View 定義と read/update adapter の自動生成・開発支援の高度化（LLM は定義・adapter の生成に使い、通常の伝播は決定的なプログラムで行う原則は維持）。
- `delta.method: notify` の常駐 watcher。API の差分取得を持つ実 driver。

---

## 付録 A. 設計判断と節の対応
| D | 内容 | 節 |
|---|---|---|
| D1, D2 | manifest に page/locator を置く。unresolved → BLOCKED | 5.2 |
| D3 | raw の抽出と SQL での正規化 | 5.2 |
| D4, D5, D11, D20 | identity binding、asserted 列、claim、未管理の重複 | 5.3 |
| D6 | holds SQL | 5.5 |
| D7, D19, D27 | op_id、再開、resolve | 9.1 |
| D8 | decimal（TEXT 保持、dsum） | 3 |
| D9 | オンライン専用ファイルの扱い | 5.2 |
| D10 | plan hash による承認 | 10 |
| D12, D23 | 直線的なコード生成、raw の型の導出 | 6 |
| D13, D22 | param | 5.1 |
| D14 | csv driver | 5.2 |
| D15, D16, D24 | fill_empty、guard、plan 時の baseline | 8 |
| D17 | collateral check | 9.5 |
| D18 | forbidden locator | 5.2, 10 |
| D21 | 共有フォルダでの実行状態を拒否 | 10 |
| D25, D26 | verification の種別、upload 前の再ハッシュ | 9.6 |
| D28 | 読取失敗 → ReadFailure | 8 |
| D29 | CLE の構造に合わせた view | 11 |
| D30 | 機微 view の出力境界 | 10 |
| D31 | read と write の BLOCKED 分離 | 5.2 |
| D32, D33 | browser の汎用命令、completeness checks、pattern | 5.2 |
| D34 | 概念版 view を test fixture にする | 14 |
| D35 | 自動サインイン | 10 |
| D36 | on_target_change、unmanaged_duplicate、adopt | 5.5, 8 |
| D37 | derived view、propagation: delta、init-delta | 5.6, 7.5 |
| D38 | 本書 v0.2（仕様と実装状況の分離） | — |
| D39 | Verified Initialization | 7.6 |
| D40 | 差分取得の宣言、partition 局所の IVM、materialization、pending | 7.2–7.5 |
| D41 | fs→CLE の update（内容変更、版の置換） | 11 |
| D42 | stages、stage journal、再開、補償、unfinished_operation | 9.2–9.4, 9.6 |
| D43 | final_grades（採点式を derived view に）、update_batch | 9.5, 12 |
| D44 | 代数的 IVM: SQL → 関係代数 → Z-set の差分規則（partition key 宣言不要）。実行方式 `--ivm` を定義から分離、未対応は検出して fallback | 7.3a, 13 |
