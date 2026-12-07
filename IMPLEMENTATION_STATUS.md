# IMPLEMENTATION_STATUS — Dejima-web v0.8

ChatGPT / 担当教員 / Claude Code の情報共有用。設計判断・設計変更・進捗・テスト結果・未解決課題をここに記録する。
**現在の状態と未解決課題の一覧は §10（Phase 2 終了時点）。** §1–§9 は時系列の記録で、その中の「未解決」は当時のもの（§10 で解消済み／継続を整理）。
（最終更新: 2026-12-07, Claude Code。設計仕様は `DEJIMA_DESIGN.md` v0.2、旧版は `docs/archive/DEJIMA_DESIGN_v0.1.md`。本ファイルは実装状況だけを記録する）

---

## 0. 環境

| 項目 | 内容 |
|---|---|
| Python | 3.12.10（`winget install Python.Python.3.12 --scope user` で導入。導入前はPython未インストールだった） |
| venv | `%LOCALAPPDATA%\dejima\venv`（Dropbox外。共有フォルダにvenvを置かない） |
| 依存 | pydantic 2.14.4, PyYAML 6.0.4, Jinja2 3.1.6, playwright 1.65.3 (Chromium), pytest 9.2.0 → `requirements.lock` |
| 実行状態 | `%LOCALAPPDATA%\dejima\`（state.db, plans, snapshots, browser profile, params.yaml）。環境変数 `DEJIMA_HOME` で上書き可（テストは一時dir） |
| `__pycache__` / pytest cache | 作らない: `PYTHONDONTWRITEBYTECODE=1`（`scripts/*.ps1`）、`sys.dont_write_bytecode`（tests/conftest.py）、pytest `-p no:cacheprovider`（pyproject） |

---

## 1. 設計書 v0.1 レビュー

設計書の方向性（view = typed rows + key + capability、SQL mapping、S/D/T/B の4者比較、journal、承認とreadback）は妥当。以下は実装上の判断・改善点。

### 1.1 そのまま採用
- RVDL を YAML で記述し、Pydantic IR に正規化、未知フィールド拒否。
- adapter protocol（describe / read / read_key / apply）と ApplyResult の5状態。
- 外部 delta propagation（完全snapshotからの再計算 + 差分のみ書込み）。IVMとは呼ばない。
- 差分判定表（§8）、managed/payload 列の区別、delete never、conflict stop。
- 承認は plan hash に紐付け、変更があれば再plan。KOAN は production gate + 明示承認。

### 1.2 改善・具体化（理由付き）

| # | 変更 | 理由 |
|---|---|---|
| D1 | **locator manifest にページURLも置く**（view は `page_ref` で参照） | 同じ view 定義を「mock サイト用 manifest」と「実サイト用 manifest」で差し替えてテストできる。テストが実際の configs/views を検証することになる。 |
| D2 | **未調査 locator は `status: unresolved`** とし、compile は失敗ではなく view を `blocked` と報告 | 推測した selector を実サイトに当てない。validate/compile は通り、どこが未確定かが一覧できる。 |
| D3 | **raw 抽出 + SQL 正規化 (`read.normalize.sql`)** を view 層に導入 | gradebook の wide→long unpivot、表示値→型変換などを Python ではなく宣言的 SQL で行う。アプリ固有処理を core に入れずに済む。 |
| D4 | **identity binding を汎用機能化**（`identity: {external_key, native_key, claim}`） | CLE の remote ID ↔ source_key の対応は CLE 固有ではなく「外部キーを持てない target」一般の問題。core は binding table と claim（新規作成直後に一意な未管理行を特定）だけを知る。 |
| D5 | **asserted 列（`recorded_columns`）** | CLE から sha256 を観測できない。upload 確認時の値を binding に記録し、snapshot 上では provenance=`asserted` とする。planner は asserted 列について「T = B」を観測で確認できないことを plan に明示する（下記 1.3）。 |
| D6 | **hold（保留理由）SQL `mapping.holds`** | HAVING で除外された学生の理由を、決定的 SQL で report 化。core は「key + reason を返す SELECT」としか知らない。 |
| D7 | **op_id = H(flow, scope, key, desired hash, baseline revision, plan_id)** | 設計書は run id を含めつつ「同一plan再開時に維持」としており矛盾。plan_id を使い、apply の再開（別run）でも同じ op_id を保つ。 |
| D8 | **decimal は SQLite 上で正規化文字列（TEXT）として保持**し、`dsum()` 集約・`dadd/dmul/dround()` 関数を提供 | SQLite の SUM は float を返し `CAST(SUM(score) AS TEXT)` が `17.0` や `0.30000000000000004` になる。テストSQLは `dsum(score)` を使う（設計書の `CAST(SUM(...))` から変更）。 |
| D9 | **Dropbox オンライン専用ファイル検出** | 実フォルダの全ファイルが属性 `0x500020`（RECALL_ON_DATA_ACCESS, UNPINNED）= オンライン専用であることを確認。hash 計算はダウンロードを誘発するため、既定 `online_only: fail` で明示的に失敗。`hydrate` を明示した場合のみ読む。 |
| D10 | **承認は `--approve <plan hash の先頭8文字以上>`** | 単なる `--approve` フラグではなく、表示された plan の hash を入力させ、承認対象を明確化。production gate のある flow はさらに flow 設定 `production_enabled: true` が必要。 |
| D11 | **claim は title だけでなく複数列で一意性確認、非一意なら UNKNOWN で停止** | 実フォルダに `第10回：6章.pdf` / `.pptx` / `(音声付き).pptx` など同一stem・類似名が多い。title=stem のみでの同定は曖昧。 |
| D12 | **コード生成はステップ列を直線的な Python メソッドに展開**（`def write_insert(self, rt, b)` 内に `rt.click(...)` 等を列挙）。driver runtime（命令の実装）は汎用 | 設計書 §9「汎用runtime再利用、ただし空stubでない」の具体化。生成物に定義hash・compiler version を埋め込み、決定的に再生成。 |
| D13 | **`${PARAM}` は `%LOCALAPPDATA%\dejima\params.yaml` または環境変数から解決**、未解決なら blocked | KOAN の course scope 等、未確認・非公開値を共有フォルダに置かない。 |
| D14 | CSV driver（read-only）を追加 | 学生ID対応表など、ローカル非共有ファイルを view として扱う汎用手段。 |

### 1.3 未確定事項（勝手に埋めない）
- CLE Ultra の資料一覧・Document 内ファイルブロックの構造は 2026-12-06 調査済み（§6）。**Document 編集（ファイル追加・置換）UI と公開設定は未調査**。実定義の write steps は推定手順で locator unresolved（BLOCKED）。初期の概念版 write steps と mock は `tests/fixtures/concept/` に残し、書込み経路のテストに使用。
- CLE gradebook の表示形式（wide/long）、成績値の表示有無、CSV export の有無、ステータス表現。
- KOAN の科目 scope、成績形式、入力欄、下書き保存の有無、一括保存か否か。
- 採点式（対象演習・配点・欠損・丸め・評語）。テストでは `TEST_ONLY` 式のみ使用。
- CLE 学籍番号と KOAN 学籍番号が同一体系か。
- asserted sha256 の扱い: 現実装では「CLE 側で外部変更を検出できない」ことを plan に警告表示し、update（置換）は `asserted` 列に依存する場合も承認必須（policy=approve）。自動置換はしない。

---

### 1.4 実装中に追加した設計判断
| # | 判断 | 理由 |
|---|---|---|
| D15 | **target の managed 列がすべて NULL かつ baseline なし → `fill_empty`（通常 update）**。値がある場合のみ `initial_adoption` conflict | 設計書 §8 の「既存値あり・不一致」を文字通り解釈。KOAN の未入力行への初回登録が毎回 conflict になるのを避ける |
| D16 | **guard（例: `registration_status in [unregistered, draft]`）を planner で先に評価**し、書込不能行は hold。executor でも直前に再評価 | 確定済み行を adoption conflict と誤分類しない／plan〜apply 間の確定も拒否 |
| D17 | **apply 後に target 全体を再読込し、plan に含まれない行の変化（collateral change）を検査** | KOAN が画面一括保存形式でも「無関係な行の値を変えない」ことを検証（設計書 §7.2） |
| D18 | manifest locator の `forbidden: true`（成績確定・削除）。使用する定義は compile エラー | 確定操作を定義レベルで到達不能にする |
| D19 | **`stopped` plan の再 apply（resume）を許可**。完了済み op は op_id でスキップ、UNKNOWN は再試行しない | 設計書 §8.1「同一plan再開時に op_id 維持」 |
| D20 | identity target で insert 前に「同じ claim 値を持つ未管理アイテム」があれば plan 時点で `unmanaged_duplicate` conflict、apply 直前にも再検査 | 手動登録済み資料との重複作成防止、応答喪失後の二重作成防止 |
| D21 | 実行状態ディレクトリが Dropbox 配下なら起動拒否（`DEJIMA_ALLOW_SHARED_STATE=1` で明示解除のみ） | 成績・認証状態の共有フォルダ混入を機械的に防ぐ |
| D22 | CLE course ID・資料 root を `${CLE_COURSE_ID}` / `${MATERIALS_ROOT}` としてパラメタ化（`configs/params.defaults.yaml`） | 同じ view 定義を mock サイトで E2E テストし、来年度の科目にも再利用できる |
| D24 | **D = T を観測した時点（plan 時）で baseline を確立／更新**（ローカル状態のみ） | apply を経ずに一致した行（既存値が偶然一致、応答喪失したが実際は反映済み）で、次回の source 変更が誤って adoption/concurrent conflict になるのを防ぐ（レビュー指摘） |
| D25 | apply 結果に **verification = observed / partial / asserted** を付与。変更列がすべて観測不能（CLE の sha256 のみ変化）なら「NOT verified by readback」と journal に明記 | 内容のみの差し替えは CLE 上で検証できない。検証済みと偽らない |
| D26 | `upload` に `expect_sha256` を追加：アップロード直前にファイルを再ハッシュし plan 時の値と一致しなければ中止 | 少なくとも「承認した内容」を送ることは保証する |
| D27 | `resolve`：identity insert は `--native-id`/`--not-created`、それ以外は**観測で判定**（新値=APPLIED、旧値=NOT_APPLIED、どちらでもない＝拒否） | KOAN 等の update で応答喪失した場合の解決経路（レビュー指摘） |
| D28 | ブラウザの遷移失敗・HTTP 4xx/5xx・許可外 origin へのリダイレクト、read 中の任意の driver 例外を `ReadFailure` に変換 | 停止条件として扱い、「0 行」と誤認しない／トレースバックで落ちない |
| D23 | 生成コードの raw table 型は manifest（extract_rows 列）/ driver（scan_files）から導出。mock/csv で transform を使う場合は `raw_types` 必須 | 0 行でも transform SQL が型付きで実行できる |

---

## 2. 実装計画と進捗

| Phase | 内容 | 状態 |
|---|---|---|
| 1 | DSL (RVDL) / Pydantic IR / semantic validation / compiler (Jinja2) / adapter protocol / mock driver / 架空アプリでcore無変更 | **完了** |
| 2 | filesystem driver, SQLite store, SQL mapping (authorizer), planner, executor, CLI | **完了** |
| 3 | mock CLE/KOAN (local HTTP) + Playwright browser driver、資料 E2E | **完了**（mock） |
| 4 | 成績 fixture、gate の negative test | **完了**（mock） |
| 5 | 実 CLE/KOAN の read-only discovery | **構造調査 実施（2026-12-06）**→ `docs/ui-discovery.md`。View/adapter 改訂（§6） |
| 5b | 調査結果に基づく View/adapter 実装（read 経路） | **完了（mock で検証）**。実サイトでの read-only pull はユーザ操作待ち（§6.4） |
| 6 | 教員選定の資料1件で実 CLE への plan→承認→apply | **完了**（2026-12-07、第9回の講義資料 Document を insert。§6.4） |
| 7 | 設計 v0.2（ChatGPT レビュー対応）: verified init、IVM、FS→CLE update、stage／回復／補償、final_grades と一括更新 | **実装・mock 検証済み**（§7。実サイトの update・回復・KOAN 書込みは UI 未調査のため BLOCKED） |

### 実装物
- `src/dejima/`（core, 約3,400行）: `dsl.py`（RVDL→IR・検証）, `compiler.py` + `templates/adapter.py.j2`（adapter 生成）, `runtime.py`（生成 adapter の基底: 射影/transform SQL/identity binding/claim）, `adapter.py`（protocol）, `mapping.py`（安全な SQL 評価・decimal関数）, `planner.py`, `executor.py`, `store.py`, `cli.py`, `discover.py`, `drivers/{filesystem,browser,mock,csvfile}.py`
- `configs/`（調査後の実定義）: view 5（fs_materials, cle_lectures, cle_materials, cle_grades, koan_grades）、flow 2（fs_to_cle, cle_to_koan）、manifest 2（read 経路 resolved、write 経路 unresolved）
- `generated/`: 5 adapter。read は全て実行可能、cle_materials / koan_grades は write BLOCKED
- `tests/fixtures/concept/`: 初期設計の概念版 view/flow と mock manifest（書込み経路の E2E 用、D34）
- `tests/fixtures/mock_real.py`: 調査した実構造（load more、遅延描画 Document、仮想スクロール成績グリッド、KOAN iframe フロー）の mock
- `schemas/{view,flow,manifest}.schema.json`
- `tests/`: unit / integration、mock サイト（`tests/fixtures/mock_sites.py`）、mock manifest、架空アプリ（CSV 目録→図書館システム）

### 生成コードの例（`generated/koan_grades.py`、2026-12-07 の実定義から生成）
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
（write の locator は未調査で unresolved → `BLOCKED_WRITE`。実行時は apply 前に拒否される）

---

## 3. 進捗ログ
- 2026-12-06: 設計書レビュー、環境構築（Python 3.12 を winget で導入、venv を LOCALAPPDATA に作成）、本ファイル作成。
- 2026-12-06: Phase 1–4 実装。実フォルダに対し `pull --view fs_materials` を実行 → 42/42 ファイルがオンライン専用のため **ダウンロードせずに停止**することを確認（D9）。
- 2026-12-06: real configs の `validate` → fs_materials は実行可能、CLE/KOAN 3 view は BLOCKED（未調査 locator を列挙）。
- 2026-12-06: Phase 5 構造調査（ユーザのログイン済み Chrome、read-only）。CLE 資料・成績表・KOAN の順。**個人情報インシデント 2 件**（§6.0）。
- 2026-12-07: D29–D34 実装。blocked の read/write 分離、CLI 出力境界（sensitive）、browser driver 汎用拡張、実定義の全面改訂、実構造 mock と統合テスト 14 件（遅延描画・SSO 経由を含む）。

## 4. テスト結果

再現: `.\scripts\test.ps1 -q`（または `%LOCALAPPDATA%\dejima\venv\Scripts\python.exe -m pytest -q`、作業フォルダで）

```
178 passed, 2 skipped in 2004.36s (0:33:24) (2026-12-07 夕, Phase 1 完了時: 全体実行 1 回、失敗なし)
166 passed, 2 skipped in ~23min (2026-12-07, D38–D43, Windows 11, Python 3.12.10, Playwright Chromium headless)
(全体実行 165 passed・1 failed → 下記の修正後、該当ファイル 14 passed と高速スイート 101 passed を再実行)
(D37 時点: 126 passed, 2 skipped)
(2026-12-06 時点: 85 passed, 1 skipped)
`.\scripts\dejima.ps1 validate` / `.\scripts\test.ps1` も PowerShell から実行確認済み
skipped: symlink テスト（Windows で symlink 作成権限なし）
```

| 区分 | 主なテスト |
|---|---|
| DSL | 実 config 検証と BLOCKED 一覧、mock manifest で全 view 解決、未知フィールド/未知命令/未定義列/nullable PK/未知型/capability 不整合/forbidden locator/locator 引数不一致/upload 非path/read命令のwrite使用/production gate 未指定/SQL 出力不足/副作用 SQL（DELETE, ATTACH, PRAGMA, 複文, randomblob, load_extension）/キー不一致 の拒否 |
| SQL・型 | dsum で 0.1+0.2=0.3、SUM の float を decimal 列に拒否、四捨五入、NULL/unknown/0 区別、先頭ゼロ保持 |
| compiler | 決定的生成（再生成で無変更）、直線コード、定義変更で stale 拒否、BLOCKED 注記、`generated/` が最新 |
| 汎用性 | `src/dejima` にアプリ固有名（cle/koan/course id/osaka/講義/成績…）が無い。架空アプリを YAML のみで追加し全サイクル動作 |
| 架空アプリ | insert→再実行 no-op、1行だけ update、手動変更 kept、concurrent conflict、initial adoption、source 削除は報告のみ、承認 hash 必須、期限切れ拒否、設定変更後拒否、plan〜apply 間の target 変化で停止、応答喪失 UNKNOWN・自動再試行なし |
| filesystem | 日本語名・同一 stem、フィルタ、内容変更、root 不在は ReadFailure、NFC/NFD 衝突停止、オンライン専用ファイルをハッシュしない、読取中変更検出 |
| E2E 資料 (A) | 2件作成（同一stemの pdf/pptx を区別）→再実行 no-op（作成数不変）→内容変更1件 update（置換、再作成なし）、同名未管理アイテム conflict、**応答喪失 → UNKNOWN・二重作成なし → resolve → 残り1件のみ insert**、CLE 側削除は再作成せず conflict、root 外 upload 拒否、許可外 origin 拒否、別コース scope で停止 |
| E2E 成績 (B) | 分類（17.5 / 0.3 / 2 を更新、要採点・未提出・確定済み・KOAN未登録を hold、CLE に無い学生は NO-SOURCE）、出荷設定は production gate で拒否、apply は承認行のみ書込み・確定ボタン不押下・collateral なし、遅延採点で1名だけ update、再採点 update と KOAN 手動修正の保持、ページ欠落で停止、既存値は adoption conflict、KOAN scope 不一致で停止、plan〜apply 間の確定で書込みなし |
| CLI | validate/compile、BLOCKED view の pull 拒否、plan→承認なし apply 拒否→承認 apply→verify、JSON schema が最新 |
| Phase 5b（実構造 mock） | outline の load more → 講義 Document 4件のみ抽出（課題・フォルダ・案内を除外）、遅延描画 Document 内のファイルブロック抽出（未束縛は unmanaged）、fs→CLE plan（第3回のみ insert、同名手動アップロードは unmanaged_duplicate、複数 PDF・Document 無し・回番号無しは hold）、CLE write は "not writable" で拒否、**仮想スクロール 30 名×3 列を完全取得**・状態分類・スナップショットに氏名が入らない、セル欠落で incomplete（診断に学籍番号を含まない）、KOAN iframe フロー read（locked/draft/unregistered）、年度 scope 不一致で停止、表示件数≠全員で incomplete、cle→KOAN plan（未採点・値域外 117・locked・KOAN 未登録を hold、値は理由に含めない）、CLI plan 出力に学籍番号・氏名が出ない |
| 出力境界・blocked 分離 | sensitive plan は件数のみ表示（--json でも）・詳細はローカルログ、重複キーエラーで値を出さない、--reveal で表示、write のみ未解決なら plan 可・apply 拒否 |
| レビュー後追加 | no-op plan で baseline 確立→次の変更は update、応答喪失したが反映済みの update→再 plan no-op→次の変更で conflict なし、UNKNOWN update の観測による resolve（APPLIED / NOT_APPLIED）、source・mapping・target の重複キーで停止、内容のみ差し替えが asserted と報告される、plan 後に変更されたファイルはアップロードしない、`discover` を mock サイトで headless 実行（画面内容を標準出力に出さない）、discover の URL が params.defaults を使う |

## 5. 未解決課題・次の作業
1. **Phase 5**: 構造調査は実施済み（§6）。書込み UI（CLE Document 編集、KOAN 確認画面）は未調査。次は実サイトでの read-only pull（§6.4）。
2. **資料フォルダのオンライン専用問題**: 全ファイルが Dropbox オンライン専用。同期するには (a) フォルダを「オフラインで利用可能」にする、または (b) `online_only: hydrate` を明示（音声付き pptx 等で数百MB〜GBのダウンロードが発生）。どちらにするか要判断。
3. **同期対象の範囲**: include は設計書どおり pdf/pptx/docx/txt/zip。実フォルダには `(音声付き).pptx`（~100MB）や同一回の pdf/pptx 両方がある。どれを CLE に載せるか、タイトルを stem にするかは教員判断。
4. **CLE の sha256 は観測不可（asserted）**: Document 内はインライン表示でダウンロードリンクが無い（調査結果）。CLE 側で手動差し替えされても検出できない。
5. **採点式・評語・ID 対応**: TEST_ONLY 式のみ。実式（対象演習・配点・欠損・丸め・評語変換）と CLE/KOAN の学籍番号対応は教員の確定待ち（ID が異なる場合は csv driver で対応表 view を追加可能）。
6. **KOAN**: 入力画面と行構造は調査済み。保存→「登録内容チェック画面」以降は未調査（write BLOCKED）。入力値域は推論。`production_enabled: false` のまま。
7. **性能**: `read_key` は全件 read（browser では1操作ごとに一覧を再読込）。件数が多い場合は view ごとの単一キー read plan を追加する。
8. **`concurrent` / `target_missing` conflict の解消手段が未実装**: 現状は plan が blocked になり、人手で source か target を揃えるしかない。「target 値を採用して baseline 更新」「source を優先して上書き（承認付き）」等の明示操作を追加する必要がある。
9. plan 後にファイルが変わった場合、insert では「追加」ボタン押下後に hash 不一致を検出するため結果が UNKNOWN になる（実際には何も作成されないが、`resolve --not-created` が必要）。hash 検査を書込み手順の前に移すと改善できる。
10. 双方向同期・削除は範囲外（設計書 §13）。一方向の incremental 伝播は D37 で実装（`policy.propagation: delta`）。
11. ~~成績側の次の設計~~ → D43 で実装（`cle_grades` → `exercise_columns`／`final_grades`（derived）→ `cle_to_koan`（delta）→ `koan_grades`（update_batch））。換算式は TEST_ONLY のまま教員の確定待ち。未解決は §7.5。
12. CLE の調査で作成された非表示の空 Document（`_3107957_1`「新しいドキュメント2026/12/07」）はユーザが削除する。

---

## 6. Phase 5: UI 調査結果と対応（2026-12-06）

### 6.0 インシデント（最初に報告）
ユーザ指示「学籍番号・成績は LLM に入れない」に対し、構造調査スクリプトのマスキング不備（ブラックリスト方式）で
**CLE 成績表から学生氏名が Claude のコンテキストに入った**：(1) 1 名の氏名（セルボタンの aria-label）、
(2) 約 23 名の氏名ローマ字の先頭部分（氏名セルも `data-cell-id` を持っていたため「形」集計に混入）。
学籍番号・点数の値は出ていない（形 `99a99999` などに置換済み）。共有ファイル・ログには記録していない。
対策: 以後は固定語彙への分類と件数のみ返すホワイトリスト方式（KOAN 調査はこの方式で実施）。成績表・KOAN への
ブラウザツールでの追加調査は行わない。機微 view の CLI 出力を伏せる（D30）。
（当初方針「Claude Code は実ページを開かない」は、ユーザ指示により「ログイン済み Chrome で構造のみ取得」に変更された。）

### 6.1 主な発見
- **CLE 資料は「1 講義 = 1 Ultra Document（第N回 講義資料）」の中のファイルブロック**。設計書の「1 ファイル = 1 コンテンツ項目」と異なる → View モデル変更（D29）。
- CLE アウトラインは「あとN個をロード」で遅延読込。CLE 成績グリッドは縦方向仮想スクロール（93 名中 ~20 行のみ DOM に存在）。
- CLE 成績の状態表示（アイコン aria-label）は学生氏名を含む → ローカル分類のみ。
- KOAN 成績登録: 同一オリジン iframe 内。学籍番号は hidden `gakuNo<N>`、入力 `inputHyoka<N>`(maxlength=3、0–100/N/X と推定)、
  個別確定チェックボックス `kobetsuKakuteiFlg<N>`（forbidden）、保存は「保存・登録内容チェック画面へ」→ 確認画面（未調査）。
- 対象科目: 2026 / 秋～冬学期 / 時間割コード 082232。

### 6.2 設計変更（理由）
| # | 変更 | 理由 |
|---|---|---|
| D29 | `cle_materials` を「Document 内ファイルブロック」単位に。補助 view `cle_lectures`（講義 Document 一覧）を追加し、flow SQL で講義番号により fs ファイル→Document を対応付け | 実 UI の構造。新規ファイルの挿入先 Document を決めるため |
| D30 | view に `safety.sensitive: true`。CLI は sensitive view を含む操作で値・キー・エラー詳細を表示せず件数とエラー種別のみ表示、詳細はローカルログ（`%LOCALAPPDATA%\dejima\logs`）へ | エラーメッセージ経由の漏洩も塞ぐ（レビュー指摘） |
| D31 | blocked を read / write に分離。read が解決済みなら pull/plan（dry-run）は可能、write 未解決なら apply を拒否 | 実データでの dry-run を先に可能にする |
| D32 | browser driver 拡張（汎用）: iframe 内 locator（`frame`）、read 用ナビゲーションクリック `follow`（`kind: navigation` の locator のみ）、pagination `load_more` / `scroll`（仮想スクロール、キー重複除去）、`extract_each`（一覧各行の URL を開いて子表を抽出）、列の複数要素結合、scope の属性照合 | CLE/KOAN の実構造をアプリ固有コードなしで表現するため |
| D33 | `completeness.checks`（raw table 上の SQL で完全性を検証）、列の値域 `pattern`（target が受け付けない値は hold） | 仮想スクロールの取りこぼし検出、KOAN の入力値域 |
| D34 | 従来の概念版 view（1ファイル=1項目の CLE、簡易 KOAN）と mock は `tests/fixtures/concept/` へ移し、書込み経路のテストとして維持 | 既存テスト資産を保持 |
| D35 | 自動サインイン（ユーザ要求 2026-12-07）。ID/パスワードは OS の資格情報ストア（Windows 資格情報マネージャ、DPAPI、`CRED_PERSIST_LOCAL_MACHINE`。ctypes で直接呼ぶので追加パッケージなし）にのみ保存（target `dejima:<name>`）。入力は `dejima credentials set` の対話プロンプト（getpass、TTY 必須）だけで、argv・環境変数・ファイルからは受け付けない。手順は manifest の `login:`（credential、form_origin、detect/start、username/password/submit locator）に宣言し、core に IdP 固有の処理は置かない。driver は次の場合だけ入力する: ページの origin が `form_origin` と一致し（`transit_origins` に含まれ、https 必須）、各 locator が 1 要素で、password 欄が `type=password`。シークレットは入力直前に取得する。試行は 1 実行 1 回。拒否されたら marker（`%LOCALAPPDATA%\dejima\login-rejected\<name>`、秘密は含まない）で以後の自動試行を止め、`credentials set` で解除する（アカウントロック防止）。fill/submit の例外は連鎖させず汎用メッセージにする。MFA など追加段階は自動化せず、headless では停止、`--login` ではユーザの手動完了を待つ。従来の「SSO; never acted on」を改める | ブラウザ終了で CLE セッションが失われ、毎回の手動ログインが運用上の障害（ユーザ要求） |
| D36 | 講義資料同期のユーザ決定（2026-12-07）をすべて view/flow 定義で表現し、core には汎用機能だけを追加した。(a) フォルダ側の範囲: 講義番号が CLE の進捗（`cle_lectures` の最大回、`FS_TO_CLE_UP_TO: auto`、数値でも上書き可）以下のファイルだけを対象にし、それより後の講義は対象外（hold にしない）。(b) 同じ講義の PDF が複数あれば更新日時が最新のものを使う（`fs_materials` に `modified` 列を追加。同時刻なら hold）。(c) フォルダが原本: 汎用 policy `on_target_change: overwrite`（CLE 側の変更を上書き）と `unmanaged_duplicate: adopt`、identity の `claim.adopt_match`（既定は `match`）を追加。`plan --adopt` のときだけ、候補が 1 つの未管理項目を束縛し、ローカルファイルで置換する update を作る（`adopt_unmanaged`）。apply 直前に候補がまだ未束縛・同じ対応であることを再確認し、違えば CONFLICT で止める。cle_materials は `adopt_match: [document_id]`（別名の旧ファイル、例: 第6回 5章 → 5章v2 も置換対象）。重複 upload 防止の `match`（document_id, filename）は従来どおり | ユーザ: フォルダ側に filter 条件が必要／複数 PDF は最新／フォルダが原本。流れは 講義資料: Dropbox→CLE、採点: CLE→KOAN。2 つの連携をハードコードせず必ず relation view を経由する |
| D37 | **derived view と incremental 伝播**（ユーザ設計 2026-12-07）。(a) derived view: view 定義の `read.driver: view` と `read_view` 命令（他の view の行を raw table として読む）＋`transform.sql`。決定的に計算され、書込み経路は持たない。読む view が incomplete なら derived も incomplete。検証: 未知 view・循環の拒否、sensitive な view を読む derived は自身も `safety.sensitive` 必須、読む view の read が BLOCKED なら derived も BLOCKED、view_hash に読む view の hash を含める（定義変更で stale）。CLI の出力境界も読む view まで遡って判定。(b) flow の `policy.propagation: delta`: mapping 結果 D を前回伝播済みの D（store の `flow_inputs`、managed 列）と比べ、Δ（追加・変更・削除）のキーだけを従来の判定表にかける。変化の無いキーは target が違っても触らない（make と同様）。伝播済みの記録は、書込みが検証されたとき（apply／resolve）またはすでに D=T のとき（plan 時）にキーごとに確定。削除は書かず 1 回だけ報告。(c) `dejima init-delta --flow F`: 現在の D を view 全体として「伝播済み」と記録（sources だけを読み、ローカル状態のみ変更）。紐づけは講義単位ではなく view 単位（ユーザ指示）。(d) 講義資料: base view `fs_materials`（全講義の PDF、`lecture_no` 列を追加）→ derived view `published_materials`（`lecture_no <= LECTURE_UP_TO` の講義ごとに最新 PDF。同時刻の複数 PDF は completeness check で incomplete）→ flow `fs_to_cle`（delta、insert のみ）→ target `cle_lecture_docs`（講義 = Document 1 件、identity: external `lecture_no`、native `document_id`、claim `title`）。挿入はコンテンツ最上部に「N 講義資料」Document を作り、PDF をアップロードし、「学生に表示」にして保存。(e) 汎用 driver 機能: locator の `click: dispatch`、`file_chooser: true`（ボタンが開くファイル選択に答える）、manifest の `file_picker: input`（ページ読込前に `showOpenFilePicker` を隠し、`<input type=file>` に落とす）。(f) 定義 YAML の重複キーを拒否（同名 locator が後勝ちで上書きされる事故を検出したため）。(g) completeness check が失敗した snapshot では重複キーで例外にせず、check の診断を優先 | ユーザ: Dropbox 側は全講義を含む view 1 つ、そこから第9回までを filter した view を定義し、その view と CLE を同期。view の incremental な更新を検知して第9回の PDF だけを upload。紐づけは view 全体の単位でよく、一度紐づけたら make と同様に差分だけ伝播 |

### 6.3 未確定（ユーザ確認が必要）
- KOAN 入力値域（0–100 整数 / N / X）は推論。実際の採点式・丸めとともに確認が必要。
- CLE `data-block-id` の安定性、Document あたりのファイル数（8 件中 2 件のみ確認）、成績状態アイコンの意味。
- 既存の手動アップロード済みファイルはすべて「未管理」として検出される。束縛（adopt）時に local hash を「検証済み」として記録しない。
- 講義によってローカル PDF が複数ある／CLE 側に Document がまだ無い講義がある。どれを載せるか。

### 6.4 実装（2026-12-07）と次の手順
- 実装: D29–D34（§6.2）。アプリ固有のコードは追加していない（genericity テスト通過）。追加した汎用機能: `follow`、`extract_each`(+`match`/`carry`)、`frame`、pagination `load_more`/`scroll`（コンテナ自動検出）、`cells`（横持ち→縦持ち）、列の `classify`/`all`/`input_value`、scope の `attr`、`completeness.checks`、列 `pattern`、SQL 関数 `regex_extract`/`regex_match`、CLI の sensitive 出力境界と `--reveal`。
- 実定義の要点:
  - `cle_lectures`: outline から「第N回 講義資料」Document を抽出（`LECTURE_TITLE_REGEX`）。
  - `cle_materials`: 各講義 Document を開いてファイルブロックを抽出。native key = `data-block-id`（安定性未確認）。
  - `fs_to_cle`: PDF のみ、ファイル名の「第N回」で講義 Document に対応付け。複数 PDF・Document 無し・回番号無しは hold。
  - `cle_grades`（sensitive）: グリッドを縦スクロールで全行取得、列見出しは列 ID で重複除去、状態は「採点済」かつ数値のみ graded。完全性チェック 4 種。
  - `koan_grades`（sensitive, production gate）: ポータル→成績登録→時間割コード→ iframe 内フォーム。行番号 N で `inputHyoka<N>` と `gakuNo<N>` を結合。表示件数=全員でなければ incomplete。locked = disabled/readonly/個別確定チェック済み。
  - `cle_to_koan`: TEST_ONLY（「第N回 演習課題」全列の合計、全て graded のときのみ）。値域外は hold。
- **次の手順（ユーザ操作、Claude の会話には出力を流さない）**:
  1. Playwright 用プロファイル（`%LOCALAPPDATA%\dejima\browser-profile`。普段の Chrome のログインは引き継がれない）でログイン: `.\scripts\dejima.ps1 discover --view cle_lectures` と `... discover --view koan_grades`（headed で開くので手動ログインし、Enter）。セッション切れの pull は SSO ホストへのリダイレクトで安全に停止する。
  2. 資料側（個人情報なし。結果を共有してよい）: `pull --view cle_lectures` → `pull --view cle_materials` → （資料フォルダをオフライン利用可にした上で）`plan --flow fs_to_cle`。
  3. 成績側（自分の端末のみ）: `pull --view cle_grades`、`pull --view koan_grades`、`plan --flow cle_to_koan`。表示は件数のみ。`diagnostics` 件数・`complete` を確認し、問題があればエラー種別だけ共有。
- 追加（advisor レビュー後）: 遅延描画対策として table の `stable_ms`（行数が一定時間変化しないまで待つ）と load_more の再確認を実装（mock で遅延を再現し、未対策なら「0 ファイル・complete=True」になることを確認済み）。SSO は manifest の `transit_origins`（IdP）を経由する遷移を受動的に待ち、IdP に留まれば停止。
- **ユーザ判断待ち（追加）**: `fs_materials` の include は pdf/pptx/docx/txt/zip のままだが、`fs_to_cle` は PDF しか使わない。オンライン専用ファイルをダウンロード（hydrate）する場合、音声付き pptx（~100MB）まで対象になるため、include を `*.pdf` に絞るか判断が必要。
- 2026-12-07 初回実 pull: `discover` でログイン済みでも、次の headless pull は CLE トップ（`/?new_loc=...`）へ転送され scope 不一致で停止（安全側）。CLE のログインがブラウザ終了で失われる（セッション cookie）と判断し、汎用の `--login`（headed で開き、要求ページに着くまで最大5分、手動ログインを待つ）を追加。
- 2026-12-07 2回目の実 pull（`--login`）: ログイン後、outline の「コンテンツ項目をロード」ボタンの click が 15 s timeout。Playwright のログでは、hover 時に出る「上記の新しいコンテンツを追加」ボタン（`aria-haspopup=menu`）がロードボタンに重なり、pointer events を奪っていた（click はそこに届かず、何も作成されていない）。汎用の `pagination.click: pointer|dispatch` を追加。`dispatch` は click イベントを対象要素にだけ送るので、重なった要素は押されない。cle.yaml では `dispatch` を使う。失敗理由（`intercepts pointer events` 等）を ReadFailure に要約して出すようにした。mock（`overlay`）で再現し、dispatch では成功して overlay の click 0 回、pointer では理由付きで失敗することをテストした。
- 2026-12-07 D35 自動サインイン: ログアウト状態の公開ページだけで構造を調べた（新しい一時プロファイル、入力なし）。CLE `/?new_loc=...` には `#loginsaml`（SSO ボタン）、IdP `ou-idp.auth.osaka-u.ac.jp/idp/sso_redirect` には `#USER_ID` / `#USER_PASSWORD` / `input[name="cmdForm.Submit"]`。IdP ページには MFA 方式の案内リンクがあり、パスワード送信後に MFA が出るかは未確認。KOAN の IdP 経由も未確認。mock テスト 9 件: 成功、資格情報なし（従来どおり停止）、IdP セッションあり（フォームなし）、誤パスワード（POST 1 回、以後停止、再設定で回復）、未宣言 origin 上の偽フォーム（入力 0）、追加段階（headless 停止、`--login` 待機）、CLI 経由で秘密がコンソール・ログ・state に出ないこと、定義検証、Windows 資格情報マネージャの往復（ダミー値、opt-in）。テストは autouse fixture で実ストアを読まない。**Claude は実サイトで自動サインインを含む実行をしない**（資格情報を使う実行はユーザの端末で行う）。
- 2026-12-07 実 pull（資料側、ユーザ要望により以後 Claude Code 側で実行。成績側は引き続きユーザ端末のみ）:
  - 自動サインイン: headless で成功。パスワード送信後の MFA は出なかった。
  - `LocatorError: column kind: 2 elements in row 7`: 公開条件付きの項目に `components.directives.content-item-base.conditionalRelease.link` が追加される。outline のリンク locator を `a[data-analytics-id^="content.item."][data-analytics-id$=".link"]` に限定し、mock（`conditional`）に再現テストを追加。
  - 0 rows・complete=True: 実タイトルは「8 講義資料」「8 演習課題」で、調査記録の「第N回 …」（ui-discovery の記述が誤り）と違った。`LECTURE_TITLE_REGEX` を `^(?:第)?(\d+)(?:回)? 講義資料$`、`exercise_regex` を同様に両形式対応へ変更。さらに「どの Document もパターンに一致しない」ときは completeness check で incomplete にする（パターン不一致を「講義なし」と読まない）。テスト追加。
  - 結果: `cle_lectures` 8 行（第1–8回、complete）、`cle_materials` 未管理 8 ブロック（各講義 PDF 1 個、例「第8回：復習.pdf」）。`pull --show` は未管理行も表示するようにした。
  - `fs_materials`: 資料フォルダの 41 ファイルが Dropbox オンライン専用のため、`online_only: fail` で安全に停止（暗黙のダウンロードなし）。**ユーザ判断待ち**: フォルダをオフライン利用可にするか、include を `*.pdf` に絞って `online_only: hydrate` にするか。
  - ユーザ決定: 動画（音声付き pptx）はスキップ（各動画に対応する PDF が必ずある）。`fs_materials` を `include: ['*.pdf']`、`online_only: hydrate` に変更 → 15 PDF、complete。
  - `plan --flow fs_to_cle`（dry-run、書込みなし）: status=BLOCKED。conflicts 7（第1–5,7,8回: CLE に同名ファイルが手動アップロード済み = unmanaged_duplicate）、holds 8（第6回: ローカル PDF 2 個「5章」「5章v2」、第9–14回: CLE に講義 Document なし）。sha256 は CLE から観測できない（asserted）。
  - **ユーザ判断待ち**: (1) 既存の手動アップロード 7 件を管理対象として取り込む（`plan --adopt`）か。取り込む場合、CLE 側ファイルの内容がローカルと同じことは検証できない。(2) 第6回はどちらの PDF を使うか（CLE には「第6回：5章.pdf」）。(3) 第9–14回の Document が無い講義は、Document が作られるまで hold のままでよいか。
  - ユーザ決定 → D36 を実装。実 `plan --flow fs_to_cle`（dry-run）: 第9–14回は対象外、第6回は最新の「5章v2」を選択、holds 0、conflicts 8（すべて CLE の手動アップロード = unmanaged_duplicate）。`plan --adopt`: status=ready、8 件とも `update adopt_unmanaged`（CLE の既存ブロックを束縛してローカル PDF で置換。第6回は CLE「5章.pdf」→「5章v2.pdf」）。apply は CLE 編集 UI 未調査のため `not writable` で拒否される（未実行）。
- 2026-12-07 D37 と第9回の実登録（ユーザが追加・参照のクリック操作を許可。削除はユーザが行う）:
  - CLE 作成 UI の構造調査: outline 最上部の「+」（`add-content-menu-button-start-…`、hover 時のみ表示）→「作成」→「ドキュメント」（`…/outline/create/document?…&positionBefore=start`）。**「ドキュメント」を押した時点で、非表示・空の Document「新しいドキュメント2026/12/07」（`_3107957_1`）が作成された**（保存前に作られる）。以後の調査はこの非表示 Document 上で保存せずに行った。**この Document はユーザが削除する**。
  - タイトル: `document.panel.enter-edit-mode-button` → `input[data-analytics-id="document.panel.header-text-input"]`。表示設定: `div[role=combobox][aria-label="コンテンツの表示設定"]`、選択肢 `li[role=option][data-value=VISIBLE|HIDDEN|PARTIALLY_VISIBLE]`。ファイル: 空 Document の「ファイルのアップロード」は File System Access API（`showOpenFilePicker`）を使い、Playwright では答えられない → ページ読込前に API を隠すと `<input type=file multiple>` のファイル選択になる。アップロード後に「ファイルオプションの編集」ダイアログ（表示名・表示方法、保存）が開く。
  - 途中で調査スクリプトのクリック操作が Claude Code の権限判定で拒否された（CLE の認証とは無関係）。ユーザの明示許可後に再開。
  - 実行: `init-delta --flow fs_to_cle`（`LECTURE_UP_TO=8`: 第1–8回を伝播済みとして記録）→ plan NOOP（Δ 0、8 unchanged）→ `params.defaults.yaml` の `LECTURE_UP_TO` を 9 に変更 → plan READY: Δ +1、`INSERT {lecture_no: 9}`（「9 講義資料」「第9回：6章.pdf」VISIBLE）のみ → 承認付き apply: **APPLIED、readback で title/filename/visibility を確認**（sha256 は観測不可で asserted）→ 再 plan NOOP（9 unchanged）。outline の最上部に「9 講義資料／学生に表示」（`_3108005_1`）を確認。
- 実 pull で確認すること（優先順）: KOAN/CLE の SSO 経由（`transit_origins`）が実際に通るか、 outline の `a[data-analytics-id$=".link"]` が 1 項目 1 個か、成績グリッドの学生数表示（`thead` 内「学生 (N)」）の locator が一意か、横方向仮想化の有無（完全性チェックで検出）、KOAN の `iframe` が 1 個か、`data-block-id` が再読込で不変か。

---

## 7. 設計 v0.2 への対応（ChatGPT 設計レビュー、2026-12-07）

レビューの指示順（設計書更新 → 実装計画 → 実装・評価）で進めた。設計仕様は `DEJIMA_DESIGN.md` v0.2 に移し（付録 A に D1–D43 と節の対応）、本ファイルには実装状況だけを書く。

### 7.1 設計変更（D38–D43）
| ID | 内容 | 理由 |
|---|---|---|
| D38 | 設計書を v0.2 に全面改訂し、仕様（DEJIMA_DESIGN.md）と実装状況（本ファイル）を分離。旧版は `docs/archive/` | レビュー項目 1 |
| D39 | **Verified Initialization**: `init-delta` は D と target を読み、キーごとに match / mismatch / missing / ambiguous / unobservable を判定。**match のキーだけ**を P（flow_inputs）と baseline に記録し、それ以外は pending のまま次の plan の判定表にかける。観測できない列（例: CLE の sha256）は `--accept-unobservable` のときだけ asserted として記録。identity target では claim が一意な未管理 item を binding（local state のみ） | 未検証データを伝播済みとして扱わない（レビュー項目 2） |
| D40 | **IVM**（`src/dejima/ivm.py`、汎用）: 全 view と flow の mapping を local state に materialize（`view_state`／`view_meta`、状態 hash = 定義 hash＋参照 param 値）。base view の差分取得を `read.delta.method` で宣言（`snapshot` 既定／`stat`: filesystem で size・mtime 不変なら hash 再利用＝再ハッシュも hydrate もしない／`changes`: driver の変更ログを cursor で読む。ログが途切れていれば snapshot に fallback／`notify`: 設計のみ、定義すると検証エラー）。derived view と mapping は `incremental.partition_by`（入力ごとの partition 列、`'*'` は broadcast）で partition 局所性を宣言し、影響 partition A だけ再計算。宣言なし・broadcast 入力の変化・定義/param 変更は全再計算し、materialization との差を Δ とする。実行時検査: 出力の partition が A の外なら停止。pending キー集合を永続化（`flow_pending`）し、pending が空なら **target を読まない**。CLI `refresh --view V [--full]`、`ivm-check [--view V]`（materialization と全再計算の比較） | レビュー項目 3（全再計算をやめ、差分から差分を計算） |
| D41 | **FS→CLE の update**: `cle_lecture_docs` に update（stage `replace`: Document を id で開く → 編集 → 既存ファイルのメニュー → 置換 → ファイルオプション保存 → 保存）。新版追加（filename と sha256 が変化）、同名で内容変更（sha256 のみ変化、readback で観測不可 → asserted）、再実行 no-op を mock で検証。実サイトの置換 UI は未調査なので locator は unresolved（update は BLOCKED） | レビュー項目 4 |
| D42 | **stage／回復／補償**（汎用）: write op を `stages`（name, creates, pre, steps, capture, post, enter, compensate, retry: safe\|never）で宣言。stage ごとの journal（`op_stages`）、op 状態 PARTIAL。同じ plan の再 apply で再開（完了 stage は飛ばし、中断 stage は post の観測で判定、判定できなければ `retry: safe` のときだけ再実行）。creates stage の直後に新 item を識別して binding を記録（二重作成防止）。`compensate --op --approve <op8>` で完了 stage を逆順に補償。plan は未決着の op があるキーを `unfinished_operation` conflict にし、D=T を観測したら決着（SETTLED）。BLOCKED は `write: [kind]` と `recovery: [kind.stage.part]` に分け、回復経路だけ未解決なら通常の書込みは可能・再開/補償は拒否 | レビュー項目 5 |
| D43 | **成績**: `cle_grades` → derived `exercise_columns`（演習列一覧）／derived `final_grades`（sensitive、採点式はここ。出力 student_id, grade, hold_reason。`partition_by: {cle_grades: student_id, exercise_columns: '*'}`）→ flow `cle_to_koan`（対応づけのみ、delta、incremental）→ `koan_grades`。**KOAN は一括保存の画面**（全学生の入力欄を 1 画面で「保存・登録内容チェック画面へ」→確認画面で保存）なので、汎用 `write.update_batch`（`for_each_op` で変化した行だけ入力し、1 回保存、1 回 readback。1 行でも precondition 不一致なら何も書かない。応答喪失は batch 全体 UNKNOWN）を追加。一時保存まで、確定ボタンは forbidden、`production_enabled: false` | レビュー項目 6 |

### 7.2 実装状況（区別を明示）
| 項目 | 状態 |
|---|---|
| verified init（D39） | **実装済み**。実 CLE では未実行（下記 7.5-1） |
| IVM: snapshot／stat／changes、**宣言された** partition 局所性による部分再計算、broadcast、全再計算 fallback、入力 version による差分の所有、pending 永続化、target 非読取 NOOP、refresh／ivm-check | **実装済み**（汎用。架空定義と実定義の両方でテスト） |
| IVM: SQL からの代数的な差分規則の自動導出 | **設計のみ**（§15。現在は局所性を宣言させ、違反は実行時に検出） |
| IVM: `changes` を持つ実 driver | **mock のみ**（`mock_changes`。実システムの API は未接続） |
| IVM: `notify`（OS 変更通知） | **設計のみ**（定義すると検証エラー） |
| FS→CLE insert（2 stage） | **実サイトで実行済みの手順**（第9回）。stage 分割後も手順は同一 |
| FS→CLE update（置換） | **mock のみ**（仮の selector）。実サイトでは BLOCKED |
| 中断 insert の再開・補償（Document の再オープン、削除） | **mock のみ**。実サイトでは `recovery` が BLOCKED（再開は "not possible yet" で拒否、二重作成なし） |
| 汎用 stage／journal／PARTIAL／compensate／unfinished_operation | **実装済み**（架空アプリで全 stage の失敗注入をテスト） |
| final_grades／exercise_columns／cle_to_koan delta | **実装済み**（実構造 mock で検証）。採点式は TEST_ONLY |
| KOAN update_batch | **定義・汎用 executor は実装済み、架空アプリで検証**。KOAN の確認画面は未調査で BLOCKED |
| 個人情報 | 成績系の実行は Claude は行わない。CLI の `refresh`／`ivm-check` も sensitive view は件数のみ表示（キーは detail＝ローカルログ） |

### 7.3 実装メモ
- 新規: `src/dejima/ivm.py`（Maintainer: refresh／refresh_flow／check）、store の `view_state`／`view_meta`／`file_cache`／`flow_pending`／`op_stages`、DSL の `DeltaDef`／`IncrementalDef`／`StageDef`／`CaptureDef`／`BatchDef`、driver 命令 `mock_changes`／`mock_assert`、生成 adapter の `read_changes_raw`／stage メソッド／`write_update_batch`（COMPILER_VERSION 0.3.0）。
- planner: delta flow は Maintainer で D を保守し、pending キーだけ判定（`plan["ivm"]` に各 view の保守方式・変化行数・統計、`plan["target_read"]`）。full flow は従来どおり。
- 実定義: `fs_materials` に `delta: {method: stat}`、`published_materials` と `fs_to_cle` に `incremental`（partition = lecture_no）。CLE の Document を id で開くページ `cle.document_view` を追加（リンク形は調査済みだが直接開いたことはないので unresolved）。
- 差分の所有（advisor レビューで指摘）: 当初は「この実行で入力に差分がなければ再計算しない」だけだったため、`refresh --view <base>` を単独で実行した後や、同じ入力を持つ別の consumer が先に保守した後、consumer の計算が入力の保存後に失敗した後に、差分が失われて伝播されない穴があった。materialization に version を持たせ、consumer は使った入力 version を記録し、食い違えば全再計算するように修正（テスト 4 件）。
- 個人情報: IVM／mapping のエラーメッセージからキー値を除いた（partition 違反・重複キー）。`ivm-check` を `--view` なしで実行すると全 view（成績を含む）を対象にするので sensitive 扱い（件数のみ表示）。
- **挙動の変更**: 応答喪失（UNKNOWN）した insert のキーは、従来の `unmanaged_duplicate` ではなく `unfinished_operation` conflict になる（未決着の操作を先に決着させる、D42）。target に行が無い場合は、喪失した書込みが作ったかもしれない未管理 item を `candidates` として conflict に付け、従来どおり `resolve --native-id` で解決できる（`test_e2e_fs_to_cle` を更新）。
- **挙動の変更**: delta flow は pending のキーだけを判定するため、source に無く target にだけある行（例: KOAN にだけいる学生）は `unmanaged_target` に報告されなくなった（full flow では従来どおり報告）。
- 実装中に見つけて直した不具合: broadcast 入力（`'*'`）を増分再計算で partition 絞り込みしてしまい、該当学生の行が消える（grades の実構造テストで検出、オラクルに broadcast view を追加して再発防止）。D24（応答喪失したが反映済み）と unfinished_operation の衝突（D≠T のときだけ conflict、D=T なら決着）。

### 7.4 テスト（追加分）
- `test_ivm.py`（9）: ランダム変更列 25 回で増分＝全再計算（集約・co-partitioned 結合・選択・非局所 view・broadcast・param 変更）、影響 partition だけ再計算、宣言違反の検出、定義検証、pending と全比較の一致、hold/conflict キーは pending に残る、NOOP で target 非読取、stat キャッシュ（30 ファイル中 変更 2 件だけ hash、`--full` で全件）、変更ログ cursor と途切れ時の fallback。
- `test_recovery.py`（15）: 全 stage・全位置の失敗注入（再開で item 1 個）、post なし `retry: never`、補償の承認、補償なし定義の拒否、crash 後再開、batch（成功／1 行 conflict で全行未書込み／応答喪失で全 UNKNOWN）、定義検証。
- `test_e2e_lecture_docs.py`（6、実定義＋CLE 編集 UI の mock）: insert→no-op、新版と内容変更が update（同じ Document、再実行で upload なし）、実 manifest では update 拒否、中断 insert の再開（Document は 1 個）、補償（承認付き）、実 manifest では回復も拒否。
- `test_derived_delta.py`（10）: verified init（match のみ記録、missing、変更行は source_changed update）。
- `test_ivm.py` 追加分（5）: 入力だけ単独 refresh → consumer は全再計算、同じ入力の 2 consumer、入力保存後の失敗からの回復、`refresh` 単独後の plan が更新を伝播、エラーメッセージにキー値が出ない。
- `test_real_structures.py`: CLI の `refresh --view final_grades`、`ivm-check`（--view なし／あり）で学籍番号・氏名が出ない。
- `test_real_structures.py`: verified init（第3回のファイル名不一致を mismatch、sha256 unobservable）、final_grades の学生単位増分（1 名の再採点 → final_grades 1 行だけ変化、演習列の追加 → 全再計算・全員 hold、ivm-check 一致）、KOAN batch が BLOCKED・確定を含まない。

### 7.5 未解決課題（2026-12-07 夕の Phase 1 完了で 1–5 は解消。§8 参照）
1. ~~**実 CLE で verified init を未実行**~~: 実 state には D39 以前の（検証しない）init-delta の記録が残っており、第6回は CLE が旧ファイルのまま「伝播済み」と記録されている。D39 は実データにはまだ効いていない。実データでは第6回（CLE「第6回：5章.pdf」、ローカル最新「5章v2」）が mismatch になる見込み。実行は CLE の read と local state の変更のみ（ユーザ判断で実行可）。`--accept-unobservable` を付けるか（sha256 は観測不可）の判断が必要。
2. **CLE の置換 UI（update）が未調査**: Document 編集 → ファイルメニュー → 置換。調査には既存 Document の編集画面を開く必要があり、保存しなくても「変更」操作に当たるため許可が必要（例: ユーザが削除予定の非表示 Document `_3107957_1` 上で調査）。
3. **回復経路が未調査**: 作成途中 Document の id 取得（エディタ URL）、id での再オープン、削除（削除はユーザの操作）。
4. **KOAN の確認画面以降が未調査**: update／update_batch とも BLOCKED。一括保存で全学生の入力欄を送る際、変更していない学生の既存値が保持されることの確認が必要。
5. 採点式（TEST_ONLY）、評語変換、Excel 期末試験 view（設計のみ、`final_grades` に student_id で co-partitioned に JOIN する想定）。
6. `stat` の健全性の限界: size と mtime を保ったまま内容が変わると検出しない（`refresh --full` で回復）。
7. `notify`（常駐 watcher）と実 API の `changes` は未実装。

---

## 8. Phase 1 完了（2026-12-07）

### 8.1 Filesystem → CLE
- **verified init（実 CLE）**: 8 キーを記録（第9回 verified、第1–5, 7, 8回 asserted＝`--accept-unobservable`、タイトルとファイル名の一致を確認）。第6回は mismatch（filename）。2 回目以降の init では、観測できない列（sha256）を含むキーは記録値と一致しても asserted に分類する（修正）。
- **visibility**: 同期対象外（payload）。新規作成時だけ指定し、更新では変更しない（ユーザ決定）。
- **置換 UI（実調査）**: ブロック削除 → アップロード → 保存（保存まで未確定）。編集ボタンはファイルオプション（表示名・表示方法）だけで置換なし。
- **補償（実調査）**: 調査用 Document `_3108394_1` をユーザ許可のもと削除（削除前に id・タイトル・HIDDEN・メニュー 1 個を確認、前後の outline 差分で消えたのが `_3108394_1` だけであることを確認）。確認ダイアログは Document 名を表示しないため、補償定義では「その id の項目が HIDDEN で 1 個」を前提条件にした（公開済みは削除しない）。compensation は実定義で実行可能（BLOCKED 解除）。
- **テスト**（モックを実 UI に合わせて改修）: 新規 insert／NOOP、新版と同名内容変更の update、公開条件とタイトルの維持、init の mismatch の update、保存前の中断（副作用なし・同じ plan で再開）、保存後の応答喪失（観測で決着、再アップロードなし）、同じ plan の二重 apply（書込み 1 回）、作成中断からの再開（二重作成なし）、承認付き補償、公開済み Document の補償拒否。
- **応答喪失の決着（planner）**: 未決着 op が書こうとしていた行がちょうど D で、観測可能な列がすべて一致すれば反映済みとして決着し、観測不能列は asserted で記録する。
- **第6回の差し替え（実行）**: plan `P20261207T072941-f80c1d`（UPDATE 1 件）をユーザ承認後に apply → APPLIED（readback で filename 一致、sha256 asserted）。読み直しで「第6回：5章v2.pdf」・PARTIALLY_VISIBLE（公開条件維持）、再 plan は NOOP。

### 8.2 CLE → KOAN
- **換算式**（ユーザ指定）: base → derived で 100 点満点に換算。最高点は CLE の採点可能項目一覧（新 base view `cle_gradable_items`）から読む（実値: 10/18/10/10/10/12/17/18、計 105）。`ROUND_HALF_UP(100×Σscore/Σmax)`。未採点・未提出の課題がある学生は登録しない（hold）。汎用関数 `ddiv(a,b,n)` を追加。
- **KOAN チェック画面（実調査、構造のみ、フォーム無変更）**: 保存ボタンは 1 個「上記内容で一時保存または確定」、`registrationMethod`（1 一時保存＝既定／7 確定）で動作が変わる。定義: 保存直前に一時保存の選択を確認、確定ラジオは forbidden、dialog は「一時保存」を含み「確定」を含まないものだけ受理。
- **実データで見つかった不具合と修正**:
  1. CLE 成績セル id は「列-学生」（定義は逆を仮定）→ 修正、モックも同形式に。
  2. 成績表の見出しが本体より後に描画される（見出し 0 件で読んだ）→ 見出しの ready と stable_ms。
  3. KOAN 入力画面に年度・時間割コードの hidden が 2 組（空の ObservationForm と値のある downloadForm）→ scope を downloadForm に限定。
  4. KOAN 学生表がレイアウト行の中にある（`tr:has(...)` が 93 件一致）→ 最内側の行 `tr:not(:has(tr))` に限定（実画面で 93 名とも一意・同じ行番号を確認）。1 回目の apply はここで入力前に停止（FAILED、副作用なし）。
  5. 汎用ドライバ: SSO の戻りで URL の query が落ちたら 1 回だけ開き直す／follow 後に network idle を待つ／assert_scope は一致するまで（timeout まで）待つ／click の dialog 宣言。
- **実行**: plan `P20261207T104033-e58956`（update 65、hold 28、conflict 0）→ apply APPLIED=65。読み直し: draft（一時保存済み）65、空欄 28、確定 0。再 plan は NOOP（hold 28）。承認時の plan（61/32）との差 4 名は不具合 2 の読み取り誤り（全 8 課題が未採点と読まれた）による。
- **運用**: ユーザが成績側の実行を Claude Code に委任（件数のみ閲覧）。`cle_to_koan.policy.production_enabled: true`。

### 8.3 未解決・次の作業
1. 保存ボタン後の確認ダイアログ・完了画面は「dialog なしで完了」と推定（readback で成功を確認）。dialog の有無を記録していない。
2. 未提出の扱い（現在は hold）。期末試験 view（Excel）は未実装。
3. ~~Phase 2~~ → §9 で実装済み。


## 9. Phase 2: 汎用 Relational View 操作系と代数的 IVM（2026-12-07）
設計は DEJIMA_DESIGN.md §7.3a。

### 9.1 実装
| 要件 | 実装 |
|---|---|
| 1. SQL → relational algebra | `sqlalg.py`: SQLite SELECT 部分集合の独自構文解析器 → 演算子木（Scan, Select, Project, Distinct, Join(inner/left), Aggregate, Union）。CTE・派生表は展開、列は一意な平坦名に解決。相関スカラー集約副問合せは grouped LeftJoin に非相関化（COUNT bug 対策つき）、非相関スカラー副問合せは `ON 1` の LeftJoin |
| 2. σ π ⋈ γ の差分規則 | `zset.py` `Engine.delta`。σ/π/⊎ は Δ に適用、⋈ は双線形、⟕ は影響左行の再計算、γ は影響グループの再集約（旧側は保持出力）、δ は 0 の跨ぎ |
| 3. insert/delete/update の統一表現 | Z-set（行 → 重複度）。insert +1、delete −1、update は −旧 +新。重複行は m≥2 |
| 4. 自動導出・partition key 不要 | view の transform / completeness check / flow の mapping・holds の SQL から自動で演算子木を作る。宣言は不要 |
| 5. 連鎖 | derived view の ΔV（materialization の差）が下流 view の入力差分になる |
| 6. partition 方式の維持 | `--ivm partition` で従来方式。algebraic で扱えない SQL は理由を stats `algebraic_fallback` に記録して partition（宣言あり）か full へ |
| 7. 全再計算との一致 | テスト（下記）。`ivm-check` は従来どおり全再計算と比較 |
| 8. 既存 view 定義との互換 | 実定義の全 SQL（7 本）を代数で保守できる。模擬サイトの e2e は既定（algebraic）で全件通過。final_grades は両方式でパラメタ化、fs_to_cle・cle_to_koan は partition → algebraic の方式切替を検証。実ローカル状態で `ivm-check`（published_materials、ファイルシステムのみ） |

- 実行方式は view 定義と分離: CLI `--ivm algebraic|partition|full`（既定 algebraic）、`Context.ivm`。
- 演算子状態は store の `ivm_state` 表に、行・version・入力 version と同一トランザクションで保存。状態がない・古い（状態 hash／入力 version／`ALG_VERSION`）ときは全演算子を下から評価して build。`StateError` は build し直し、`NeedFull`（スカラー副問合せが 2 行以上）はその回だけ fallback。
- plan の `ivm.flow_stats` に flow の stats（方式・fallback 理由）を出す。

### 9.2 設計判断
- 集約は COUNT/SUM の加減ではなく影響グループの再集約。MIN/MAX/COUNT DISTINCT/登録集約（dsum 等）に同じ規則が使え、正しさを保証しやすい（性能は後回し）。
- 式の評価は SQLite に任せる（各演算子を一時表上の SQL として実行）。全再計算と同じ関数・NULL・型 affinity の意味論になる。affinity は「列をそのまま参照する式」と CAST だけが引き継ぐ。
- 決定的でない構文（GROUP BY でない裸の列、別名のない出力式）は未対応として検出する。
- 方式切替の初回は build（全評価）。materialization との差は 0 になることをテストで確認。
- flow の build 後の初回 plan は target を 1 回読む（従来の full と同じ保守的動作）。次回以降は読まない。

### 9.3 テスト
- `tests/unit/test_algebraic_ivm.py`（49）: 手書き SQL 25 本 × 6 seed（すべての seed が最後まで差分で通ること） のランダム insert/delete/update（重複行・部分削除・NULL キー含む）で、毎回 delta 結果 == SQLite 全再計算（値と型、bag）。途中で状態を dump/load。未対応 SQL 12 種の検出。重複・部分削除、グループ間移動とグループ消滅、左行の最後の一致の喪失、空入力の全体集約。実定義の SQL 7 本（exercise_columns, final_grades, published_materials と check, cle_to_koan mapping/holds, fs_to_cle mapping）を同じ方法で。
- `tests/unit/test_algebraic_ivm.py` には、非集約のスカラー副問合せ（0 行→NULL、1 行、2 行→NeedFull）も含める。
- `tests/integration/test_algebraic.py`（7）: スカラー副問合せが 2 行になった回だけ fallback し、次回は build、その次は差分に戻る。 partition 宣言なしの架空 view 連鎖（集約・選択・broadcast 結合・param 変更）で 30 ステップ毎回全再計算と一致、非等値相関の fallback 理由、連鎖で上流の差分だけが渡る（delta_in=2）、方式切替で差分 0、状態破損からの回復、flow mapping の代数的保守。
- 既存: `test_ivm.py` は `ivm=partition` に固定（従来方式の検証）、オラクルは `ivm=full`。`test_real_structures.py::test_final_grades_are_maintained_per_student` は両方式でパラメタ化。
- 模擬サイトの互換: `test_e2e_lecture_docs.py` / `test_e2e_grades.py` に「partition で反映 → algebraic に切替 → 書き込み提案なし → 次の変更は algebraic の差分で 1 件」。
- 実ローカル状態（実サイトへのアクセス・apply なし）: `--ivm algebraic ivm-check --view published_materials` → 1 回目 build（changed=0）、2 回目 none、check OK。
- 全体: 235 passed, 2 skipped in 2307.20s（Phase 1 時点 178 passed から +57）。その後の修正（completeness.min_rows・主キー NULL 検査の追加、テスト厳格化 +2）後: 高速スイート 157 passed、模擬サイト e2e 42 passed（1999s）。

### 9.4 未解決課題
1. 集約の差分は影響グループの再集約（入力の状態を保持）。COUNT/SUM の加減による定数時間更新は未実装（性能評価の段階で）。
2. 未対応: 外部結合の RIGHT/FULL、EXISTS/IN 副問合せ、非等値相関副問合せ（例: 順位）、window、LIMIT、UNION（重複除去）。これらは partition / full に fallback。
3. 状態はすべての演算子の出力を保持する（中間状態の削減は未実装）。
4. 既定を algebraic にしたため、実環境で次に plan するときは演算子状態の build が起き、target を 1 回読む（書き込み提案は出ない想定。模擬サイトで確認済み）。
5. 実サイトの CLE 成績 view を使う `final_grades` は実ローカル状態での ivm-check を行っていない（base view の再読み取りがサイトアクセスになるため）。模擬サイトで検証済み。

### 9.5 最終確認（2026-12-07 夜）
- **実 CLE・KOAN での互換性**（`--ivm algebraic` 既定、plan のみ。apply なし。出力は件数・方式だけを確認し、全文はローカル `%LOCALAPPDATA%\dejima\logs\phase2_plan*.txt`）:

| plan | 状態 | IVM |
|---|---|---|
| fs_to_cle 1 回目 | NOOP（unchanged 9）、CLE 読まず | published_materials は変化なし、flow mapping は build（algebraic、delta_out 0、9 行） |
| cle_to_koan 1 回目 | NOOP（unchanged 65、hold 28）、KOAN 読まず | CLE 成績・課題一覧を読み changed 0。exercise_columns・final_grades・mapping を build（algebraic、delta_out 0、65 行） |
| 2 回目（両 flow） | NOOP | 派生 view・flow とも `none`（再計算なし）、target 読まず |

  partition 方式で作られた既存の同期状態から、algebraic への移行で差分が出ないこと（＝書き込み提案なし）を実データで確認した。
- **汎用性の確認**: core（`src/dejima`）にアプリ名・日本語リテラル・URL なし。コメント 2 か所（講義資料・成績の例示）を一般的な表現に変更。`test_genericity.py` の検査語を拡張（lecture, grade(s), student, KOAN の列名、日本語文字）。core の Phase 1–2 の追加（`ddiv`、click の dialog 宣言、query 消失時の再遷移、assert_scope の待機、未確定書込みの判定、代数的 IVM）はいずれもアプリ名を持たない汎用機能で、適用は View 定義・locator 宣言側で行う。
- **定義側の暫定物**（§10 に記載）: partition 宣言（`incremental:`）が 3 定義に残る（`--ivm partition` 用の任意宣言。algebraic では不要）。`cle_materials`／`cle_lectures` は現行 flow から参照されない旧定義（書込み BLOCKED、locator unresolved 3 件）。テストが read 経路の検証に使っている。
- **全体テスト**: 下記 §10.1。

## 10. 現在の状態と未解決課題（Phase 2 終了時点、2026-12-07）

### 10.1 状態
- Phase 1（実 Filesystem → CLE、実 CLE → KOAN 一時保存）と Phase 2（代数的 IVM）は完了。
- KOAN は一時保存まで（確定は禁止、`koan.check.finalize_method` は forbidden）。
- 全体テスト（Phase 2 の全修正・汎用性検査の拡張後）: **237 passed, 2 skipped in 2224.41s**。

### 10.2 未解決課題（継続）
| # | 区分 | 内容 | 出典 |
|---|---|---|---|
| 1 | IVM | 集約は影響グループの再集約。COUNT/SUM の加減による更新・中間状態の削減は未実装（性能評価は未実施、現段階では不要） | §9.4 |
| 2 | IVM | 未対応 SQL（RIGHT/FULL 結合、EXISTS/IN 副問合せ、非等値相関、window、LIMIT、UNION）は partition/full に fallback（拡張は現段階では不要） | §9.4 |
| 3 | 定義 | `cle_materials`／`cle_lectures` は旧定義（未使用・書込み BLOCKED）。テストの整理とあわせて削除または fixture へ移す | §9.5 |
| 4 | 定義 | partition 宣言（`incremental:`）を残すか（algebraic 既定では不要。比較・fallback 用） | §9.5 |
| 5 | CLE | sha256 は観測不可（asserted）。CLE 側の手動差し替えを検出できない | §5-4 |
| 6 | KOAN | 保存後の確認ダイアログ・完了画面の有無を記録していない（readback で成功は確認） | §8.3-1 |
| 7 | 成績 | 未提出の扱い（現在 hold）、評語変換、期末試験 view（Excel）は未実装 | §8.3-2, §7.5-5 |
| 8 | 実行 | `concurrent`／`target_missing` conflict の解消操作がない（人手で揃える） | §5-8 |
| 9 | 実行 | plan 後にファイルが変わると insert が UNKNOWN になる（hash 検査を書込み前に移すと改善） | §5-9 |
| 10 | 差分取得 | `stat` は size・mtime を保った内容変更を検出しない（`refresh --full` で回復）。`notify` と実 API の `changes` は未実装 | §7.5-6, 7 |
| 11 | 性能 | `read_key` は全件 read | §5-7 |
| 12 | 運用 | 調査で作られた CLE の非表示の空 Document の削除（ユーザ操作。実施状況は未確認） | §5-12 |
| 13 | 範囲外 | 双方向同期・削除の伝播 | §5-10 |

### 10.3 解消済み（主なもの）
§1.3 の CLE 成績表・KOAN 画面・採点式・学籍番号の対応、§5-1, 6, 11、§6.3 の KOAN 入力（一時保存で確認）、§7.5-1〜4（Phase 1 で実行・確認）、§8.3-3（Phase 2）。§5-2（オンライン専用）・§5-3（同期範囲）は現行定義で運用中（要確認があれば教員判断）。

### 10.4 次のフェーズ
新しいアプリケーションへの適用を通じて、Relational View 定義と read/update adapter の自動生成・開発支援を高度化する（設計書 §15）。

## 11. v0.8 の登録（2026-12-07）
Phase 2 完了時点の実装を Dejima-web **v0.8** として GitHub（Private）に登録した。
- バージョン: `pyproject.toml` / `dejima.__version__` = 0.8.0（`dejima --version`）。
- 登録前の確認: 認証情報・個人情報・成績データ・実行ログ・状態 DB・browser profile・講義資料がリポジトリに含まれないこと（いずれも `%LOCALAPPDATA%\dejima` 側。テストの学籍番号・氏名はダミー）。個人固有のローカルパス（講義資料フォルダ）は `configs/params.defaults.yaml` から外し、ローカルの `params.yaml` に移した（実行時の params は移動前と同一であることを確認）。
- 追加: `scripts/install.ps1`（venv・依存・Chromium の導入）、README の全面改訂、`--version`。
- テスト結果（v0.8）: 237 passed, 2 skipped。

