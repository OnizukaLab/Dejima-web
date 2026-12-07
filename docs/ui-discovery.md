# UI discovery (Phase 5) — 2026-12-06 実施（read-only）

方法: ユーザがログイン済みの Chrome に対し、Claude Code がページ内 JavaScript で**構造情報のみ**を取得
（要素数・属性名・role・data-* 属性のパターン、値は「形」(9=数字, a=英字) に置換）。更新操作・保存ボタン押下は一切なし。
個人情報の扱いについての事故は末尾「記録」を参照。

---

## 1. CLE 講義資料（`/ultra/courses/<course>/outline`）

| 項目 | 観察結果 |
|---|---|
| アイテム行 | `div.content-list-item[data-content-id="_<n>_1"]` |
| 種別 | 行内リンク `a[data-analytics-id]` の値で判別：`content.item.coures.outline.document.link`（Ultra Document。綴り coures は実物どおり）、`content.item.course.outline.courseContent.link`（フォルダ）、`content.item.courses.outline.gradebook.item.assessment.link`（課題） |
| タイトル | 上記リンクのテキスト。実測（2026-12-07）: `N 講義資料`, `N 演習課題`, `N 講義資料（講義映像配信）`(フォルダ)。初回調査の「第N回 …」は記録の誤り。公開条件付き項目には `conditionalRelease.link` が別に付く |
| リンク | document: `/ultra/courses/<course>/document/<content_id>?view=...&state=...` |
| 公開状態 | 行内 `input[data-analytics-id="course.content.visibility.button"]` の value: `VISIBLE` / `PARTIALLY_VISIBLE`（条件付き） |
| 遅延読込 | ボタン「あと#個のコンテンツ項目をロード」。無くなるまで押すと全件（今回 2 回、計 18 アイテム） |
| 構成 | 講義資料 Document ×8、演習課題(assessment) ×8、映像フォルダ ×1、案内 Document ×1 |

**資料の実体は「1 講義 = 1 Document」、その中の「ファイルブロック」**（設計書の「1ファイル=1アイテム」と異なる）:

| 項目 | 観察結果 |
|---|---|
| ファイルブロック | `div[role=region][aria-label="ファイル"][data-block-id="bbml-editor-id_<uuid>"]`（**`data-block-id` が再読込・編集後も不変かは未確認** → native key として使う前に実 pull で確認） |
| ファイル名 | ブロック内 `button[data-analytics-id="document.panel.row.block.block.file.action.menu"]` の `aria-label="<ファイル名> のその他のオプション"`（プレビュー: `ファイル <名> をプレビュー`） |
| 数 | 調査した Document **2件（8件中）** はいずれも PDF 1ファイル。他の Document は未確認 |
| ハッシュ | ダウンロードリンクはページ上に無い（インライン表示）→ sha256 は観測不可（asserted のまま） |
| 編集 | `document.panel.edit.button`（**未操作**。ブロック追加・ファイル置換 UI は未調査） |
| 注意 | 相対 URL で `location.assign` すると CDN オリジン (`*.cloudfront.net`) に遷移した。絶対 URL で遷移すること |

### 1.1 講義 Document の作成（2026-12-07、ユーザ許可のもとクリック操作。保存は第9回の実登録時のみ）

| 項目 | 観察結果 |
|---|---|
| 最上部への追加 | `button[id^="add-content-menu-button-start-"]`（hover 時のみ表示 → click は dispatch）→ メニュー `ul[id^="add-content-menu-start-"]` の「作成」（`…contextualMenu.menuItem`）→ パネルの「ドキュメント」`a[analytics-id="course.content.document.create.link"]`（href に `positionBefore=start`） |
| **注意** | 「ドキュメント」を押した時点で、**非表示・空の Document が作成される**（保存前）。調査中に 1 件作成（`_3107957_1`、ユーザが削除） |
| タイトル | `button[data-analytics-id="document.panel.enter-edit-mode-button"]` → `input[data-analytics-id="document.panel.header-text-input"]` |
| ファイル | 空 Document の `button[data-analytics-id="documents.emptySection.fileUpload.button"]`。File System Access API（`showOpenFilePicker`）を使うため、ページ読込前に API を隠すと `<input type=file multiple>` のファイル選択になる。アップロード後「ファイルオプションの編集」ダイアログ（表示名・表示方法）→ `…file-properties-dialog.dialogFooter.save.button` |
| 表示設定 | `div[role=combobox][aria-label="コンテンツの表示設定"]` → `li[role=option][data-value="VISIBLE"]`（ほか HIDDEN / PARTIALLY_VISIBLE=リリース条件） |
| 保存 | `button[data-analytics-id="document.panel.save.button"]`。保存後に編集モードを抜けてボタンが消える（第9回の実登録で確認） |

## 2. CLE 成績表

`?gradebookView=list` は**課題の一覧**（学生ではない）:
`table[role=grid] tr[role=row][data-column-id="_<n>_1"]`、列 = 項目名 / カテゴリ / 最高点 / 期限日 / 採点ステータス / 投稿。

`?gradebookView=grid` が学生×課題:

| 項目 | 観察結果 |
|---|---|
| 表 | `table[role=grid][aria-label="成績"]` |
| **仮想化** | 縦方向は仮想スクロール（確認済み）: `aria-rowcount=96` だが DOM には ~16–22 行のみ。スクロールで 93 行（ヘッダ「学生 (93)」と一致）。横方向は**未確定**: 1 行のセル数は 10（氏名・学籍番号・点数 8）で課題数 8 と一致。見出し `th` が 16 個見えたのは重複（固定ヘッダの複製）と推定 → 列 ID で重複除去し、実行時の件数診断で 1-D/2-D を判断 |
| 行 | `tbody tr[data-row-index][aria-rowindex]` |
| 学籍番号セル | `td[data-testid="course.grade.gradebook.gridview.tableDataCell.studentsId-<userPk>"]`、値は `span[title]`。形 `99a99999`（8桁英数、**文字列として扱う**） |
| 氏名セル | `td[data-cell-id]` を持つ（**除外が必要**） |
| 点数セル | `td[data-testid="course.grade.gradebook.gridview.tableDataCell.<userPk>-<columnPk>"]`, `data-cell-id="<userPk>-<columnPk>"`。テキスト1行目 = 点数（整数 / 小数 / `-` / 空）、2行目は固定文言「選択して詳細パネルを開く」 |
| 状態 | セル内アイコン `span[aria-label]`（29–44文字。**学生氏名を含む**）。キーワード `採点済` / `提出物` の件数のみ確認（意味は推定）。→ 方針: 「`採点済` を含み、かつ数値の点数」のみ graded、それ以外（`-` を含む）は unknown。ラベル自体は保存・表示しない |
| 列見出し | `thead th[data-testid="course.grade.gradebook.gridview.<columnPk>"][aria-label="第N回 演習課題"]` |
| エクスポート | ツールバーにダウンロードボタンは見当たらない（設定メニュー内は未確認） |

## 3. KOAN 成績登録

| 項目 | 観察結果 |
|---|---|
| 入口 | `campusportal.do?page=main&tabId=si`（SSO `ou-idp.auth.osaka-u.ac.jp` 経由でリダイレクトされ戻る） |
| メニュー | 「成績登録」（`onclick="loadPortletMenu(...)"`）→ 同一オリジン iframe `/campusweb/campussquare.do` |
| 科目一覧 | 列: 曜日・時限 / 年度 / 開講期 / 時間割コード(リンク) / 開講科目名 / 人数 / 未確定者数 / 登録期間 / 済 / ファイル出力(CSV, Excel) |
| 対象科目 | 2026 / 秋～冬学期 / 時間割コード 082232 / 情報通信数学 II / 水1 |
| 入力画面ヘッダ | 年度・学期 / 開講所属 / 曜日・時限 / 開講科目名 / 時間割コード / 教員コード / 教員氏名 / 未確定者数。hidden: `nendo`, `jikanwaricd`, `jikanwariCd`, `kyokanCd` 等 |
| 学生表 | 列: # / 学生所属 / 学年 / 学籍番号 / 学生氏名 / 氏名英字 / 現況区分 / 評価 / 個別 / 備考。93 行 |
| 行の識別 | hidden `gakuNo<N>`（N=1..93、行番号）＝学籍番号。形 `99A99999` |
| 評価入力 | `input[type=text][name=inputHyoka<N>][maxlength=3]`。凡例: 100-90→A+ … 60→C-, 59-0→F, `N`(既修得)→認, `X`→`-`（要件年度以前は S/A/B/C/F/欠席）。**入力値は 0–100 の整数 / N / X と推定（凡例と maxlength からの推論。要確認）** |
| 旧値 | hidden `backuphyoka<N>` |
| 個別確定 | `input[type=checkbox][name=kobetsuKakuteiFlg<N>]` → **forbidden**（個別に成績確定する操作と推定） |
| 表示件数 | `select[name=_displayCount]`（5…200, 9999=全員）。現在 全員。並び順 `sortCode` |
| 保存 | `input[type=button][value="保存・登録内容チェック画面へ"]`(onclick `callBlocCheckFunc()`) → 確認画面（**未調査**）。「ク リ ア」(`defaultReset()`) |
| 状態 | 調査時点で全 93 行が空欄・編集可・現況区分=在学 |

---

## 記録：調査中の個人情報の扱い（インシデント）

調査用スクリプトのマスキングが不十分で、以下が LLM（Claude）のコンテキストに入った。共有ファイル・ログには一切記録していない。
1. CLE 成績グリッドの点数セルのボタン `aria-label` に含まれていた学生 1 名の氏名（短い漢字列が文字数マスクを通過）。
2. 「セル1行目の形」を集計した際、氏名セルも `data-cell-id` を持っていたため、約 23 名分の氏名ローマ字の先頭部分。

原因: 「数字だけマスク」「長い漢字列だけマスク」というブラックリスト方式。対策: 以後は**固定語彙への分類結果と件数だけを返すホワイトリスト方式**に切り替え（KOAN 調査はこの方式）。今後の実データ処理はローカルプログラムのみで行い、CLI も機微 view の値を既定で伏せる。
