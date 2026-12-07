# Dejima-web v0.8

既存アプリケーション（ファイルシステム、Web UI、API）を **Relational View** として公開し、
SQL で定義したアプリケーション間の対応に従って更新を伝播する汎用基盤のプロトタイプ。

- 設計仕様: [`DEJIMA_DESIGN.md`](DEJIMA_DESIGN.md)（設計仕様 v0.2。本実装 v0.8 に対応）
- 実装状況・設計判断・テスト結果・未解決課題: [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md)（現在の状態と未解決課題の一覧は §10）
- 運用・安全: [`docs/operations.md`](docs/operations.md), [`docs/security.md`](docs/security.md), 実サイト構造の調査記録 [`docs/ui-discovery.md`](docs/ui-discovery.md)

## 研究目的

個人や組織のデータは、API を持たない Web アプリケーションを含む多数のシステムに分散している。
Dejima は、各システムを **宣言的に定義された Relational View** として扱い、システム間の対応を SQL で書くことで、
データの同期・連携を **アプリケーション固有のコードを書かずに** 実現することを目指す。

- アプリケーション固有の処理は、View 定義（RVDL）と、それから生成される adapter に閉じ込める。汎用 core にはアプリ固有の処理を置かない。
- LLM は View 定義や adapter の生成・保守に利用し、通常の更新伝播は決定的なプログラムで実行する。
- 実システムへの更新は、dry-run（plan）で検証し、承認したものだけを実行する。
- 認証情報・個人情報はローカルにだけ置き、共有フォルダ・LLM には渡さない。

## アーキテクチャ

```
 [既存アプリ]                [Relational View]             [SQL]                 [Relational View]        [既存アプリ]
 Filesystem / Web UI  --read-->  base view  --derived view (SQL)-->  flow mapping (SQL)  -->  target view  --write--> Web UI
                      (driver +                (代数的 IVM で差分保守)     plan (dry-run)          (adapter: 生成)
                       locator manifest)                                    approve → apply
```

| 層 | 内容 |
|---|---|
| RVDL（`configs/views/*.yaml`） | schema・主キー・scope・read plan・write plan（insert/update/delete、stage と補償）・完全性検査・機微指定 |
| locator manifest（`configs/selectors/*.yaml`） | Web UI の要素（role+name / label / css）。未解決（unresolved）の locator を使う操作は BLOCKED |
| コード生成（`src/dejima/compiler.py`） | View 定義から adapter（`generated/*.py`）を生成。手修正しない |
| drivers（`src/dejima/drivers`） | filesystem, csv, browser（Playwright）, view（derived view）, mock |
| derived view / IVM（`ivm.py`, `sqlalg.py`, `zset.py`） | SQL → 関係代数 → Z-set の差分規則で ΔV を自動導出（partition key の宣言不要）。未対応 SQL は検出して partition / 全再計算へ fallback |
| update propagation（`planner.py`, `executor.py`） | flow の SQL mapping による desired 状態と target の比較（キー単位の判定表）、plan（dry-run）、承認付き apply、pending キー |
| 回復・補償（`runtime.py`, `store.py`） | stage journal、再開、UNKNOWN の人手解決、PARTIAL の補償、未確定書込みの照合 |
| 状態（`%LOCALAPPDATA%\dejima`） | state.db（materialization・baseline・binding・journal・plan・IVM 演算子状態）、browser profile、ログ、`params.yaml`。共有フォルダ配下は拒否 |

## 主要機能

- **Relational View 定義言語（RVDL）** と JSON Schema（`schemas/`）、定義の静的検査（`validate`）。
- **adapter の自動生成**（`compile`）。read / write の手順は宣言から生成される。
- **Derived View**: `read.driver: view` と SQL で他の view から導出（複数段の連鎖可）。
- **Incremental View Maintenance**:
  - 代数的 IVM（既定）: Selection, Projection, Join, Left Join, Group-by / Aggregation, Distinct, UNION ALL, スカラー副問合せ（非相関化）の差分規則。insert / delete / update を重複度つきの Z-set で統一的に扱う。
  - partition 方式（`incremental.partition_by` の宣言による。比較・fallback 用）、全再計算。`--ivm algebraic|partition|full` で選択。
  - base view の差分取得: snapshot 比較、`stat`（ファイルの size・mtime で再ハッシュを省略）、`changes`（変更ログ）。
- **Update Propagation**: plan（dry-run、書込みなし）→ 承認（plan hash）→ apply。delta 伝播（変化したキーだけを処理し、何もなければ target を読まない）、hold（保留理由）、conflict 検出、本番ゲート（`production_enabled`）。
- **Verified Initialization**（`init-delta`）: target と一致を確認できたキーだけを伝播済みと記録。
- **Compensation / Recovery**: 多段の書込み（stage）の journal、失敗後の再開、補償、UNKNOWN の解決。
- **機微データの保護**: `safety.sensitive` の view は値をコンソールに出さずローカルログへ。

## インストール（Windows / PowerShell）

前提: Python 3.12（`py -3.12`）。リポジトリは共有フォルダに置いてもよいが、venv と実行状態はその外に作る。

```powershell
git clone https://github.com/OnizukaLab/Dejima-web.git
cd Dejima-web
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1   # %LOCALAPPDATA%\dejima\venv を作成、依存と Chromium を導入
```

依存は `requirements.lock`（pydantic, PyYAML, Jinja2, playwright, pytest）。
マシン固有のパラメータ（例: 講義資料フォルダ `MATERIALS_ROOT`）は `%LOCALAPPDATA%\dejima\params.yaml` に書く
（共有してよい非秘密の既定値は `configs/params.defaults.yaml`、環境変数 `DEJIMA_PARAM_<NAME>` でも上書き可）。

## 実行方法

スクリプト実行が無効な環境では `powershell -ExecutionPolicy Bypass -File .\scripts\dejima.ps1 <サブコマンド>` で実行する。

```powershell
.\scripts\dejima.ps1 --version
.\scripts\dejima.ps1 validate                       # 定義の検査（read / write の BLOCKED を一覧）
.\scripts\dejima.ps1 compile                        # generated/ を再生成
.\scripts\dejima.ps1 pull --view fs_materials       # 読み取りのみ
.\scripts\dejima.ps1 refresh --view published_materials   # 増分保守して差分を表示（--full で全件読取・全再計算）
.\scripts\dejima.ps1 ivm-check --view published_materials # 増分保守の結果 = 全再計算の結果 かを検査
.\scripts\dejima.ps1 plan --flow fs_to_cle          # dry-run：読み取り＋差分のみ。何も書かない
.\scripts\dejima.ps1 apply --plan <PLAN_ID> --approve <plan_hash の先頭8文字以上>
.\scripts\dejima.ps1 init-delta --flow fs_to_cle    # verified initialization
.\scripts\dejima.ps1 resolve --op <OP_ID> --native-id <ID>        # UNKNOWN 操作の人手解決
.\scripts\dejima.ps1 compensate --op <OP_ID> --approve <OP_ID の先頭8文字>
.\scripts\dejima.ps1 discover --view cle_lectures   # headed browser でログインと構造調査
.\scripts\dejima.ps1 credentials set --name <NAME>  # 自動サインイン用の ID/パスワードを OS の資格情報ストアへ（対話入力のみ）
.\scripts\dejima.ps1 --ivm partition plan --flow cle_to_koan     # IVM の方式を指定（既定 algebraic）
.\scripts\dejima.ps1 --reveal plan --flow cle_to_koan            # 自分の端末でのみ：機微 view の値を表示
.\scripts\test.ps1 -q                               # テスト
```

`safety.sensitive: true` の view（成績関係）を含む操作では、学籍番号・成績・エラー詳細をコンソールに出さず
`%LOCALAPPDATA%\dejima\logs\` に書く。成績の pull/plan は利用者自身の端末で実行し、AI アシスタントの会話には流さない。

## 応用事例

| flow | 内容 | 状態（v0.8） |
|---|---|---|
| `fs_to_cle` | Dropbox の講義資料フォルダ（`fs_materials`）→ derived view `published_materials`（各回の最新版、公開済みの回まで）→ CLE（Blackboard Ultra）の各回の講義資料 Document（`cle_lecture_docs`）。追加・版の置換 | 実サイトで追加・置換を実行済み |
| `cle_to_koan` | CLE の成績表（`cle_grades`）と課題一覧（`cle_gradable_items`）→ derived view `exercise_columns`・`final_grades`（100 点満点への換算、未採点等は hold）→ KOAN の成績入力（`koan_grades`）に **一時保存** | 実サイトで一時保存を実行済み。確定は禁止（locator を forbidden に指定） |

架空の応用（CSV 目録 → 図書館システム、`tests/fixtures/fictional`）で、core を変更せずに新しいアプリケーションを追加できることを検証している。

### 新しいアプリケーションを追加するには

1. `configs/views/<name>.yaml` に schema / scope / read steps / write steps を書く。
2. Web UI なら `configs/selectors/<app>.yaml` に locator を書く（未確定のものは `status: unresolved`）。
3. `configs/flows/<flow>.yaml` に SQL mapping と policy を書く。
4. `validate` → `compile` → `plan`。core（`src/dejima`）の変更は不要。

## テスト

```powershell
.\scripts\test.ps1 -q
```

- 単体: DSL・コード生成・SQL 型・CLI・汎用性（core にアプリ固有名がないこと）・代数的 IVM（ランダムな変更列で差分計算 = 全再計算）。
- 結合: 実サイトの構造を再現した mock（`tests/fixtures/mock_real.py`）での E2E、IVM、回復・補償、自動サインイン、架空アプリ。
- **v0.8 の結果: 237 passed, 2 skipped**（2026-12-07、Windows 11、Python 3.12.10）。

## 現状の制約

- Windows（PowerShell、`%LOCALAPPDATA%`、OS の資格情報ストア）を前提に開発・検証している。
- 一方向の伝播のみ。双方向同期・削除の伝播は範囲外。
- 代数的 IVM の集約は影響グループの再集約（COUNT/SUM の加減による更新は未実装）。RIGHT/FULL 結合、EXISTS/IN 副問合せ、非等値の相関副問合せ、window 関数、LIMIT、UNION（重複除去）は未対応（検出して fallback）。性能評価は未実施。
- CLE ではファイルの sha256 を観測できない（asserted として扱う）。
- conflict（concurrent / target_missing）の解消操作は未実装（人手で揃える）。
- 詳細は `IMPLEMENTATION_STATUS.md` §10。
