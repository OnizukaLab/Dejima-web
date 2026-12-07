# UI discovery (Phase 5) - conducted 2026-12-06 (read-only)

Method: against the Chrome in which the user was logged in, Claude Code used in-page JavaScript to retrieve **structural information only**
(element counts, attribute names, roles, patterns of data-* attributes; values replaced by their "shape" (9 = digit, a = letter)). No update operations and no save-button presses at all.
For the incident concerning the handling of personal data, see "Record" at the end.

---

## 1. CLE lecture materials (`/ultra/courses/<course>/outline`)

| Item | Observation |
|---|---|
| Item row | `div.content-list-item[data-content-id="_<n>_1"]` |
| Kind | Determined by the value of the in-row link `a[data-analytics-id]`: `content.item.coures.outline.document.link` (Ultra Document; the spelling "coures" is as in the real page), `content.item.course.outline.courseContent.link` (folder), `content.item.courses.outline.gradebook.item.assessment.link` (assignment) |
| Title | Text of the link above. Measured (2026-12-07): `N 講義資料` (N lecture materials), `N 演習課題` (N exercise assignment), `N 講義資料（講義映像配信）` (N lecture materials (lecture video streaming); folder). The "`第N回 …`" (session N ...) from the first investigation was a recording error. Items with release conditions additionally carry `conditionalRelease.link` |
| Link | document: `/ultra/courses/<course>/document/<content_id>?view=...&state=...` |
| Visibility | value of the in-row `input[data-analytics-id="course.content.visibility.button"]`: `VISIBLE` / `PARTIALLY_VISIBLE` (conditional) |
| Lazy loading | Button "`あと#個のコンテンツ項目をロード`" (load # more content items). Pressing it until it disappears yields all items (this time 2 presses, 18 items in total) |
| Structure | Lecture-materials Document x8, exercise assignments (assessment) x8, video folder x1, information Document x1 |

**The materials are actually "1 lecture = 1 Document", with "file blocks" inside it** (unlike the design document's "1 file = 1 item"):

| Item | Observation |
|---|---|
| File block | `div[role=region][aria-label="ファイル"][data-block-id="bbml-editor-id_<uuid>"]` (`ファイル` = file) (**not yet confirmed whether `data-block-id` is stable across reloads/edits** -> confirm with a real pull before using it as a native key) |
| File name | `aria-label="<ファイル名> のその他のオプション"` (more options for <file name>) of `button[data-analytics-id="document.panel.row.block.block.file.action.menu"]` in the block (preview: `ファイル <名> をプレビュー` (preview file <name>)) |
| Count | The **2 Documents investigated (out of 8)** each have 1 PDF file. The other Documents are unconfirmed |
| Hash | There is no download link on the page (inline display) -> sha256 cannot be observed (remains asserted) |
| Editing | `document.panel.edit.button` (**not operated**. The UI for adding blocks and replacing files has not been investigated) |
| Caution | `location.assign` with a relative URL navigated to the CDN origin (`*.cloudfront.net`). Navigate with absolute URLs |

### 1.1 Creating a lecture Document (2026-12-07, click operations with the user's permission; saved only during the real registration of session 9)

| Item | Observation |
|---|---|
| Add at the top | `button[id^="add-content-menu-button-start-"]` (shown only on hover -> click is dispatched) -> "`作成`" (create) in the menu `ul[id^="add-content-menu-start-"]` (`…contextualMenu.menuItem`) -> "`ドキュメント`" (document) in the panel, `a[analytics-id="course.content.document.create.link"]` (href contains `positionBefore=start`) |
| **Caution** | As soon as "`ドキュメント`" (document) is pressed, **a hidden, empty Document is created** (before saving). One was created during the investigation (`_3107957_1`, deleted by the user) |
| Title | `button[data-analytics-id="document.panel.enter-edit-mode-button"]` -> `input[data-analytics-id="document.panel.header-text-input"]` |
| File | `button[data-analytics-id="documents.emptySection.fileUpload.button"]` of the empty Document. It uses the File System Access API (`showOpenFilePicker`), so hiding the API before the page loads makes it fall back to file selection via `<input type=file multiple>`. After upload, the "`ファイルオプションの編集`" (edit file options) dialog (display name, display method) -> `…file-properties-dialog.dialogFooter.save.button` |
| Visibility setting | `div[role=combobox][aria-label="コンテンツの表示設定"]` (content visibility setting) -> `li[role=option][data-value="VISIBLE"]` (others: HIDDEN / PARTIALLY_VISIBLE = release conditions) |
| Save | `button[data-analytics-id="document.panel.save.button"]`. After saving, edit mode is exited and the button disappears (confirmed during the real registration of session 9) |

## 2. CLE gradebook

`?gradebookView=list` is the **list of assignments** (not students):
`table[role=grid] tr[role=row][data-column-id="_<n>_1"]`, columns = `項目名` (item name) / `カテゴリ` (category) / `最高点` (max score) / `期限日` (due date) / `採点ステータス` (grading status) / `投稿` (posted).

`?gradebookView=grid` is students x assignments:

| Item | Observation |
|---|---|
| Table | `table[role=grid][aria-label="成績"]` (`成績` = grades) |
| **Virtualization** | Vertically, virtual scrolling (confirmed): `aria-rowcount=96`, but only ~16-22 rows in the DOM. Scrolling yields 93 rows (matching the header "`学生 (93)`" (students (93))). Horizontally **not yet determined**: 10 cells per row (name, student ID, 8 scores), matching the 8 assignments. The 16 visible heading `th` are presumed to be duplicates (copies of the sticky header) -> deduplicate by column ID and decide 1-D/2-D by count diagnostics at run time |
| Row | `tbody tr[data-row-index][aria-rowindex]` |
| Student ID cell | `td[data-testid="course.grade.gradebook.gridview.tableDataCell.studentsId-<userPk>"]`, value in `span[title]`. Shape `99a99999` (8 alphanumeric characters, **handle as a string**) |
| Name cell | Has `td[data-cell-id]` (**must be excluded**) |
| Score cell | `td[data-testid="course.grade.gradebook.gridview.tableDataCell.<userPk>-<columnPk>"]`, `data-cell-id="<userPk>-<columnPk>"`. Text line 1 = score (integer / decimal / `-` / empty); line 2 is the fixed text "`選択して詳細パネルを開く`" (select to open the details panel) |
| State | In-cell icon `span[aria-label]` (29-44 characters; **contains the student name**). Only the counts of the keywords `採点済` (graded) / `提出物` (submission) were checked (meaning inferred). -> Policy: only "contains `採点済` and has a numeric score" is graded; everything else (including `-`) is unknown. The label itself is neither stored nor displayed |
| Column heading | `thead th[data-testid="course.grade.gradebook.gridview.<columnPk>"][aria-label="第N回 演習課題"]` (session N exercise assignment) |
| Export | No download button found in the toolbar (inside the settings menu not checked) |

## 3. KOAN grade registration

| Item | Observation |
|---|---|
| Entry | `campusportal.do?page=main&tabId=si` (redirected via SSO `ou-idp.auth.osaka-u.ac.jp` and back) |
| Menu | "`成績登録`" (grade registration) (`onclick="loadPortletMenu(...)"`) -> same-origin iframe `/campusweb/campussquare.do` |
| Course list | Columns: `曜日・時限` (day/period) / `年度` (academic year) / `開講期` (term) / `時間割コード` (timetable code; link) / `開講科目名` (course name) / `人数` (enrollment) / `未確定者数` (number not finalized) / `登録期間` (registration period) / `済` (done) / `ファイル出力` (file output; CSV, Excel) |
| Target course | 2026 / `秋～冬学期` (fall-winter term) / timetable code 082232 / `情報通信数学 II` (Mathematics for Information and Communication II) / `水1` (Wednesday period 1) |
| Input screen header | `年度・学期` (year/term) / `開講所属` (offering department) / `曜日・時限` (day/period) / `開講科目名` (course name) / `時間割コード` (timetable code) / `教員コード` (instructor code) / `教員氏名` (instructor name) / `未確定者数` (number not finalized). hidden: `nendo`, `jikanwaricd`, `jikanwariCd`, `kyokanCd`, etc. |
| Student table | Columns: `#` / `学生所属` (student affiliation) / `学年` (year) / `学籍番号` (student ID) / `学生氏名` (student name) / `氏名英字` (name in Latin letters) / `現況区分` (enrollment status) / `評価` (grade) / `個別` (individual) / `備考` (remarks). 93 rows |
| Row identity | hidden `gakuNo<N>` (N = 1..93, row number) = student ID. Shape `99A99999` |
| Grade input | `input[type=text][name=inputHyoka<N>][maxlength=3]`. Legend: 100-90 -> A+ ... 60 -> C-, 59-0 -> F, `N` (already earned) -> `認` (recognized), `X` -> `-` (for earlier requirement years: S/A/B/C/F/`欠席` (absent)). **Input values are presumed to be an integer 0-100 / N / X (inferred from the legend and maxlength; needs confirmation)** |
| Old value | hidden `backuphyoka<N>` |
| Individual finalization | `input[type=checkbox][name=kobetsuKakuteiFlg<N>]` -> **forbidden** (presumed to be the operation that finalizes a grade individually) |
| Rows displayed | `select[name=_displayCount]` (5...200, 9999 = everyone). Currently `全員` (everyone). Sort order `sortCode` |
| Save | `input[type=button][value="保存・登録内容チェック画面へ"]` (save / go to registration content check screen) (onclick `callBlocCheckFunc()`) -> confirmation screen (**not investigated**). "`ク リ ア`" (clear) (`defaultReset()`) |
| State | At the time of investigation, all 93 rows were blank, editable, and `現況区分` (enrollment status) = `在学` (enrolled) |

---

## Record: handling of personal data during the investigation (incident)

Because the masking in the investigation script was insufficient, the following entered the context of the LLM (Claude). Nothing was recorded in shared files or logs.
1. The name of 1 student contained in the button `aria-label` of a score cell in the CLE grade grid (a short kanji string passed the character-count mask).
2. When aggregating "the shape of cell line 1", name cells also had `data-cell-id`, so the leading parts of the romanized names of about 23 students.

Cause: a blacklist approach of "mask only digits" and "mask only long kanji strings". Countermeasure: from then on, switched to **a whitelist approach that returns only classification results into a fixed vocabulary and counts** (the KOAN investigation used this approach). Future processing of real data is done only by local programs, and the CLI also hides values of sensitive views by default.
