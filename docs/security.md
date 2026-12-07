# Security & data handling

- **What goes in the shared folder**: source code, view/flow/manifest definitions, generated adapters, anonymized fixtures, and design/progress documents only.
- **What stays local (`%LOCALAPPDATA%\dejima`)**: state.db (snapshots, baselines, bindings, journal, plans = includes grades),
  the browser profile (login session), `params.yaml`, discovery output, the venv. `state_home()` refuses locations under Dropbox.
- **Credentials** (D35): the ID/password for automatic sign-in are kept only in the OS credential store (Windows Credential Manager,
  `dejima:<name>`, per user, DPAPI-protected, non-roaming). They are not kept in files, configs, params, environment variables, logs or the shared folder.
  Registration is only via the interactive prompt of `dejima credentials set --name ou-idp` (TTY required; refused when run via an AI assistant's `!` or
  from a pipe). `credentials status` shows only whether credentials are registered and does not show the ID. Delete with `credentials delete`.
  - Conditions for entering them: input happens only when the page origin matches the manifest's `login.form_origin` (https, included in `transit_origins`),
    each locator matches exactly 1 element, and the password field is `type=password`. Nothing is entered into a fake login screen or a different origin.
  - Submission happens once per run. If rejected, a `login-rejected` marker stops further automatic attempts (to prevent account lockout).
    It is cleared by fixing the password and re-registering with `credentials set`.
  - Additional steps such as MFA are not automated (no one-time-code seed is stored). Complete them manually with `--login`.
  - Playwright traces, HAR and video are not used. Failure messages do not include input values (exceptions are not chained).
  - Anyone who can log in to the Windows user account can read the credentials. Protection of the PC account is a prerequisite.
  - Manual login (`--login`) remains available. The session stays only in the local profile.
  MFA/CAPTCHA/access restrictions are not circumvented.
- **LLM**: used to create definitions, adapters and tests. Normal propagation (read/plan/apply) is executed by deterministic programs and does not require an LLM.
  In Phase 5, on the user's instruction (2026-12-06), Claude Code retrieved **structure only** in the logged-in Chrome.
  At that time, due to insufficient masking, parts of student names entered the context (end of `docs/ui-discovery.md`). From then on, no investigation of the gradebook or KOAN
  with browser tools is done. Real data is read only by the local Playwright adapters, and values and error details of sensitive views
  (`safety.sensitive: true`) are not shown in the CLI but recorded only in the local log. Grade pull/plan is
  run on the user's own machine (output is not fed into the Claude conversation).
  **Caution**: the local log (`%LOCALAPPDATA%\dejima\logs\`) and state.db contain student IDs and grades in plain text.
  Do not put them in shared/synced folders (state_home refuses locations under Dropbox), and do not let AI assistants read them.
  `discover` does not print screen content to standard output; it shows only a count summary and the local save location.
- **SQL**: a single SELECT/WITH only. In-memory DB, `PRAGMA query_only`, authorizer (reads and permitted functions only). ATTACH/PRAGMA/DML/extension loading are refused.
- **Browser operations**: never navigates outside the manifest's `allowed_origins`. Locators must match uniquely. A definition that uses a `forbidden: true` locator
  (finalizing grades, deleting, etc.) is a compile error. Uploads are limited to regular files inside the source view's root.
- **Files**: symlinks/reparse points are not followed. Resolution outside the root is refused. Cloud online-only files are, by default, not hashed and fail.
- **Grades**: the KOAN view is `safety.production_gate: true`. Both the flow's `production_enabled: true` and plan-hash approval are required.
  Finalize, cancel finalization and adding/removing students do not exist in the definitions. The grading formula is TEST_ONLY only.
