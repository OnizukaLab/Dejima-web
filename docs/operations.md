# Operations

## 通常の流れ

1. `plan --flow F` — source/target を完全に読み、差分を計算して表示する（dry-run、書込みなし）。
   表示内容: scope、操作（旧値→新値）、conflict、hold（保留理由）、kept（手動変更を保持）、
   削除しない行、unmanaged item、警告（asserted 列など）、plan hash、有効期限。
2. 内容を確認したら `apply --plan ID --approve <plan hash 先頭8文字以上>`。
   - 拒否される条件: hash 不一致 / plan 期限切れ / plan 後に設定変更 / status が blocked・applied /
     production gate（`safety.production_gate: true` の target で flow が `production_enabled: true` でない）/
     policy が許可しない操作。
3. 操作ごとに journal intent → 前提条件 read（plan 時の旧値と一致するか）→ 実行 → readback → baseline。
   最初の失敗で停止。最後に target 全体を再読込し、plan 外の行が変わっていないか（collateral change）を検査。

## 停止時の対応

| 結果 | 意味 | 対応 |
|---|---|---|
| CONFLICT | plan 後に target が変わった／ガード（確定済み等）に抵触 | 再 plan |
| FAILED | 書込み前に失敗、または readback 不一致 | 画面を確認し再 plan |
| UNKNOWN | 書込みが起きたか不明（応答喪失など） | **自動再試行しない**。identity insert は `verify` で候補を確認し `resolve --op X --native-id Y` / `--not-created`。それ以外は `resolve --op X` が target を読んで判定（新値→APPLIED、旧値→NOT_APPLIED、どちらでもない→人手調査） |

同じ plan の `apply` 再実行は、完了済み操作を op_id でスキップして続行する（UNKNOWN は再試行しない）。

## 差分判定（キー単位、managed 列のみ）

`src/dejima/planner.py` 冒頭の表を参照。baseline は最後に readback で確認できた値。
target に値が無い（全 managed 列が NULL）行への初回書込みは `fill_empty` として通常の update、
値がある行への初回書込みは `initial_adoption` conflict（`plan --adopt` で明示的に update 化）。

## 実サイトでの read-only 実行（Phase 5b 以降）

1. ログイン: `discover --view cle_lectures`（CLE）/ `discover --view koan_grades`（KOAN）。Playwright 専用プロファイル
   （`%LOCALAPPDATA%\dejima\browser-profile`）が headed で開くので手動でログインし Enter。普段の Chrome のログインは使われない。
   CLE のログインはブラウザを閉じると保持されない（セッション cookie）。その場合は `--login` を付けて実行する:
   `dejima --login pull --view cle_lectures`。ブラウザが表示され、ログイン画面に飛ばされたら手動でログインすると
   （最大5分待つ）、同じブラウザのまま読み取りを続行する。`--login` なしでログイン画面に着いた場合は scope 不一致で停止する。
   **自動サインイン（D35）**: 一度だけ自分の端末で `dejima credentials set --name ou-idp` を実行し、大阪大学個人 ID と
   パスワードを登録する（Windows 資格情報マネージャに保存）。以後、ログイン画面に飛ばされたら自動で SSO にサインインする。
   最初は `--login`（ブラウザ表示）で試す。MFA などの追加画面が出たら手動で完了する（headless では停止する）。
   「rejected」で止まったら自動試行は無効になる。パスワードを確認して `credentials set` を再実行する。
   `credentials status` で登録の有無を、`credentials delete` で削除。
2. 資料（個人情報なし）: `pull --view cle_lectures` → `pull --view cle_materials` → `plan --flow fs_to_cle`。
3. 成績（sensitive）: `pull --view cle_grades` → `pull --view koan_grades` → `plan --flow cle_to_koan`。
   表示は件数・状態のみ。値は `--reveal`（自分の端末でのみ）またはローカルログで確認。
4. `complete=False` や `diagnostics` が出たら、件数とエラー種別だけを共有して manifest を直す（値は共有しない）。
5. SSO: navigation が `transit_origins`（IdP）を経由して戻る場合は待つ。IdP に留まる（ログイン画面）なら
   「sign-in page」で停止する → 1. を再実行。
6. write は CLE Document 編集 UI・KOAN 登録内容チェック画面の調査後まで BLOCKED（`apply` は "not writable" で拒否）。

## パラメタ

`configs/params.defaults.yaml`（共有可・非秘密）< `%LOCALAPPDATA%\dejima\params.yaml`（ローカル）< 環境変数 `DEJIMA_PARAM_<NAME>`。
未設定パラメタを使う view は実行時に Blocked。
