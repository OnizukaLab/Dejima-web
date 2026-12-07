# Security & data handling

- **共有フォルダに置くもの**: ソース、view/flow/manifest 定義、生成 adapter、匿名化 fixture、設計・進捗文書のみ。
- **ローカル（`%LOCALAPPDATA%\dejima`）に置くもの**: state.db（snapshot・baseline・binding・journal・plan＝成績を含む）、
  browser profile（ログインセッション）、`params.yaml`、discovery 出力、venv。`state_home()` は Dropbox 配下を拒否する。
- **認証情報**（D35）: 自動サインイン用の ID/パスワードは OS の資格情報ストア（Windows 資格情報マネージャ、
  `dejima:<name>`、ユーザ単位・DPAPI 保護・非ローミング）にのみ置く。ファイル・設定・params・環境変数・ログ・共有フォルダには
  置かない。登録は `dejima credentials set --name ou-idp` の対話プロンプトのみ（TTY 必須。AI アシスタントの `!` 実行や
  パイプからは拒否）。`credentials status` は登録の有無だけを表示し、ID は表示しない。削除は `credentials delete`。
  - 入力の条件: ページの origin が manifest の `login.form_origin`（https、`transit_origins` に含まれる）と一致し、
    各 locator がちょうど 1 要素で、password 欄が `type=password` のときだけ入力する。偽のログイン画面や別 origin には入力しない。
  - 送信は 1 実行 1 回。拒否されたら `login-rejected` marker で以後の自動試行を止める（アカウントロック防止）。
    パスワードを直してから `credentials set` で再登録すると解除される。
  - MFA などの追加段階は自動化しない（ワンタイムコードの seed は保存しない）。`--login` で手動完了する。
  - Playwright の trace・HAR・動画は使わない。失敗時のメッセージに入力値を含めない（例外を連鎖させない）。
  - Windows のユーザアカウントにログインできる人は資格情報を読み出せる。PC のアカウント保護が前提。
  - 手動ログイン（`--login`）も引き続き使える。セッションは local profile にのみ残る。
  MFA/CAPTCHA/アクセス制限の回避はしない。
- **LLM**: 定義・adapter・テストの作成に使う。通常の伝播（read/plan/apply）は決定的プログラムで実行し LLM を必要としない。
  Phase 5 ではユーザの指示（2026-12-06）により、Claude Code がログイン済み Chrome で**構造のみ**を取得した。
  その際マスキング不備で学生氏名の一部がコンテキストに入った（`docs/ui-discovery.md` 末尾）。以後、成績表・KOAN への
  ブラウザツールでの調査は行わない。実データの読取はローカルの Playwright adapter のみで行い、機微 view
  （`safety.sensitive: true`）の値・エラー詳細は CLI に表示せずローカルログにのみ記録する。成績の pull/plan は
  ユーザ自身の端末で実行する（Claude の会話に出力を流さない）。
  **注意**: ローカルログ（`%LOCALAPPDATA%\dejima\logs\`）と state.db には学籍番号・成績が平文で入る。
  共有・同期フォルダに置かない（state_home は Dropbox 配下を拒否）、AI アシスタントに読ませない。
  `discover` は画面内容を標準出力に出さず、件数サマリとローカル保存先のみ表示する。
- **SQL**: 単一 SELECT/WITH のみ。in-memory DB、`PRAGMA query_only`、authorizer（読み取りと許可関数のみ）。ATTACH/PRAGMA/DML/拡張読込は拒否。
- **ブラウザ操作**: manifest の `allowed_origins` 外へは遷移しない。locator は一意一致必須。`forbidden: true` の locator
  （成績確定・削除など）を使う定義は compile エラー。upload は source view の root 内の通常ファイルのみ。
- **ファイル**: symlink/reparse point は辿らない。root 外への解決は拒否。クラウドのオンライン専用ファイルは既定でハッシュせず失敗。
- **成績**: KOAN view は `safety.production_gate: true`。flow の `production_enabled: true` と plan hash 承認の両方が必要。
  確定・確定取消・学生追加削除は定義上存在しない。採点式は TEST_ONLY のみ。
