# Azure readiness checklist

Derived from `CLAUDE.md` (architecture and golden rules) and the Phase 9 hardening review.
☐ = open, ☑ = done in the PoC. Each item names where the code change goes.

## Identity and access
- ☐ **Sign-in with Microsoft Entra ID** in place of the "Viewing as" picker. Options are App Service Easy Auth or MSAL in Streamlit.
  - Map the signed-in user to a `Principal` in `ui/viewer.py`.
  - Roles come from Entra groups: Cutover Manager, Workstream Lead (per stream), Leadership.
  - Remove `UI_ADMIN_PASSWORD` once SSO is in place. Until then (Phase 10b) it gates choosing the Cutover Manager viewer; Leadership is still unprotected.
- ☑ Role-based access is enforced in code (`engine/access.py`, `ui/guard.py`). Tools take the user from the session, never from LLM arguments.
- ☐ Put the UI behind a private endpoint or VNet integration. Never expose it publicly without SSO.
- ☐ Map an Entra group to the **Admin** viewer (v0.23 Admin tab) and remove `ADMIN_PASSWORD`. Keep it a DIFFERENT group from the Cutover Manager's (v0.27 separation of duties: `engine/cm_access.py` vs `engine/admin_access.py`). Keep Admin separate from the plan roles: it sees no task data and no chat (`engine/admin_access.py`).

## Secrets
- ☐ Move `ANTHROPIC_API_KEY`, the mail credentials and the database password to **Azure Key Vault**. Load them through managed identity into environment variables; the code reads only the environment.
- ☑ Secrets are masked in the UI and redacted in logs (`redact.py`), and `.env` is never committed or built into the image (`.gitignore`, `.dockerignore`).
- ☐ Set a key-rotation calendar (RUNBOOK §9).
- ☐ **Client secrets** (v0.23): add a Key Vault `SecretStore` behind `adapters/secret_store.make_secret_store()`; the local `DbSecretStore` (Fernet, `SECRETS_ENCRYPTION_KEY`) then retires. Keep the write-only UI and the `{"set": …}`-only audit.
- ☑ The secret store fails closed without its key, never shows or logs a value, and accepts only registered names (`SECRET_NAMES`, empty in 1a).

## Mail and chat (Microsoft Graph)
- ☐ **Graph `MailProvider`:**
  - set `is_real = True` (mandatory: there is no default);
  - send with `/users/{id}/sendMail` and read with a delta query on a dedicated folder;
  - **store the inbound message, then mark it read** (a crash must not lose a reply);
  - read SPF/DKIM results from the headers.
- ☐ **Graph `ChatProvider`:**
  - `POST /chats` with `chatType: group`;
  - `POST /chats/{id}/messages`;
  - `is_real = True`;
  - application permissions Chat.Create and ChatMessage.Send, approved by the tenant admin.
- ☑ Every send goes through reservation (idempotency) + `send_guard` + `OutboundGuard` (`engine/outbound_guard.py`), so a new adapter cannot bypass pause, DRY_RUN, the allow-list, the clock-offset check or the hourly cap.
- ☐ Replace `ALLOWLIST_EMAILS` with a curated Entra group, or keep the allow-list for the first live go-live.
- ☑ One effective allow-list (`engine/allowlist.effective_allowlist`): the Admin upload once applied, else `ALLOWLIST_EMAILS`; read from the database at run time by the guard, the adapter, the agent and the UI.

## Plan source
- ☑ v0.24 (1b): a read-only fetch layer `adapters/plan_fetch.PlanFetcher` (`stat()` with a version marker, `fetch()`), the production registry `FETCHERS = {"local"}` and the factory `engine/plan_location.make_plan_fetcher(settings, session)`. The plan watcher already supports an etag source (`version_reliable`: an unchanged etag is not downloaded); a fake remote source proves the importer works unchanged with downloaded bytes (tests only).
- ☑ The plan file in force is read from the database at run time (`plan.location`, Production Cutover page since v0.27), else `PLAN_PATH`; no hard-coded path. Size caps (10 MiB, 100 MiB unzipped) before any workbook is opened.
- ☑ v0.26 (1c, **mocks only, no real tenant yet**): `SharePointFetcher` registered as `"sharepoint"`; app-only Graph sign-in (client credentials, `Sites.Selected` + a per-site grant); tenant / client IDs in client_settings, the client secret in the secret store (`ms.client_secret`, shared with 1e Graph mail). cTag as the version (unchanged file = no download), downloads capped and imported through the same importer; every import audits the file's eTag / cTag / lastModified / modified-by. Outbound hosts: `login.microsoftonline.com`, `graph.microsoft.com`, plus exactly the plan URL's host for the download redirect (no token sent there). Client IT steps and every unverified assumption: `docs/CLIENT_IT_SETUP.md`.
- ☑ **Write-back decided (1c):** through Graph, off by default (`plan.writeback_enabled`, typed confirmation), one batched agent step, only Status / % Complete / Comments cells, conditional on the eTag, `PLAN_WRITEBACK_MODE=range` (Excel range update) or `upload` (fallback). 412 → one re-read, then `plan_writeback_conflict`; own writes never re-imported; any other change imported and audited as `plan_changed_externally` with a warning until the Cutover Manager acknowledges it. Under SharePoint the Test lab never resets, replaces or shifts the plan.
- ☐ Verify on the first real tenant: the assumptions list in `docs/CLIENT_IT_SETUP.md` (workbook API app-only, download redirect host, 412/423 behaviour, re-tagging after writes, literal-text prefix).
- ☐ Certificate or managed-identity sign-in instead of a client secret (another `TokenProvider` in `adapters/graph_client.py`; nothing else changes).
- ☐ Backlog (separate small fix): the LOCAL write-back (`ExcelPlanSource.update_tasks`) still writes a comment starting with `=` as a formula; the SharePoint writers already store such text literally.
- ☑ Plan reload on change, with own write-backs ignored (`engine/plan_watch.py`). With an API source, change detection becomes a version or eTag check.

## Database
- ☐ **Azure Database for PostgreSQL Flexible Server.**
  - Set `DATABASE_URL=postgresql+psycopg://…` and add the `psycopg` driver (a new dependency, to be approved).
  - Run the migrations: `init_db()` at start-up does it.
  - Do one real test run of `pytest` against PostgreSQL. The PoC only checks offline (`tests/test_postgres_compat.py`).
- ☑ The audit table is append-only on PostgreSQL too (migration 0006 triggers).
  - ☐ Also grant the app role only `INSERT, SELECT` on `events`.
- ☐ Revisit migration 0002. It uses `batch_alter_table(recreate="always")`, which on PostgreSQL rebuilds `notifications` by reflection. That works, but check it on a copy first.
- ☐ Backups: rely on point-in-time restore (PITR, at least 7 days) instead of `tools/backup_db.py`, and test a restore before go-live.
- ☐ Read-only role for the UI. `make_readonly_engine` already sets `postgresql_readonly`.
- ☑ Test cycles (migration 0008) need no change on PostgreSQL.
  - Its PostgreSQL path drops the generated `dashboard_digests_slot_key_key` constraint by name.
    Check that name on a copy before the first upgrade.
  - The offline render in `tests/test_postgres_compat.py` covers it.

## Runtime
- ☐ Client files (logo; later more) to **Azure Blob Storage or Azure Files**: implement `adapters/file_store.FileStore` and select it in `make_file_store()`. The database stores keys, never paths.
- ☐ **Containers:** Azure Container Apps or App Service. Run the agent with **exactly one replica**. The database lease (`agent/lease.py`) also protects against a second one.
- ☑ Health probes: `python -m cutover.tools.healthcheck agent|ui` (exit code 0 or 1).
- ☐ Configure liveness and readiness probes to use them; the UI probe is `/_stcore/health`.
- ☐ Clock: real time only in production. Time travel blocks real sends, so keep the offset at 0. Consider hiding time travel in production.
- ☐ **Test lab:** hide the page in production, or leave it. Every destructive action already
  refuses without mock providers and `DRY_RUN=true`.
- ☑ **UI → agent work goes through `control_requests`** (`engine/control_requests.py`). An Azure
  UI (or an API) should use the same queue instead of writing runtime state itself.
  - The agent stays the only writer.
  - It re-checks every rule.
  - It never re-runs a request that was interrupted.
  - Exception (v0.23): Admin **configuration** (branding, allow-list; v0.26 the Microsoft connection) is written by the UI directly, in one
    audited transaction checked by `require_admin()`. Likewise (v0.27) the Cutover Manager's plan source (plan file,
    SharePoint source, write-back switch, external-change acknowledgement), checked by `require_cutover_manager()`. It is configuration, not runtime state: the agent reads it
    at the start of every run, and the guard reads the allow-list live at send time.

## Observability
- ☐ Ship the stdout JSON lines to **Log Analytics / Application Insights**. Alert on these events:
  - `step_failed`;
  - `standby` lasting more than 5 min;
  - `auto_pause`;
  - `plan_reload_failed`;
  - `forecast_slip_detected`;
  - `ui_unlock_failed` (until SSO replaces the password).
- ☑ Logs never contain email or chat text, prompts, secrets or SQL parameters, and email addresses are masked.

## Data protection
- ☐ Agree a retention period with data protection for `messages`, `interpretations` and `events`. These hold email text and personal data. Then add a purge job (append-only `events`: archive and drop by partition).
- ☐ Check the LLM data-processing terms for reply text sent to the model. Only the reply text and the task ID and name are sent, inside delimited data sections.

## Go-live gates
- ☐ Eval of the real model on the labelled replies (`python -m cutover.tools.eval_replies`) meets the agreed accuracy, with zero wrong COMPLETED decisions.
- ☐ Full rehearsal on the real plan:
  - DRY_RUN on;
  - an allow-list of the core team only;
  - a check of the backup and restore;
  - pause and override drills (RUNBOOK §3–4).
