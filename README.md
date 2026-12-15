# SAP Neuro Cutover Manager Agent (PoC)

An agent that coordinates an SAP S/4HANA go-live cutover. It reads the cutover plan,
emails assignees when their task is ready, reads their replies, follows up on overdue
tasks up the hierarchy, forecasts the cutover end, opens a Teams-style group chat for
overdue tasks and keeps leadership informed through a dashboard, a chatbot and a
scheduled email.

Requirements: `docs/Cutover_Agent_Req.docx` (FR-01..FR-14). Engineering rules: `CLAUDE.md`.
Operations: [`docs/RUNBOOK.md`](docs/RUNBOOK.md). Moving to Azure:
[`docs/AZURE_READINESS.md`](docs/AZURE_READINESS.md).

## How it works

```
 Excel plan ──► import / reload ──► SQLite (tasks, events, notifications, ...)
                                        ▲          │
          agent container (one loop every POLL_INTERVAL_SECONDS)
          Test lab requests → plan reload → replies (LLM classifies) → follow-up ladder
          → overdue chats → forecast alert → ready emails → dashboard email
                                        │          ▼
          ui container (Streamlit): Dashboard · Chat · Status · Plan · Readiness ·
                                    Simulated Inbox · Simulated Teams · Audit log · Test lab
```

**Code decides, the LLM only reads and writes text.** Readiness, status changes, reminders,
escalation, forecasts and access rules are deterministic Python with tests. The LLM
(Anthropic API) only:

1. classifies reply emails into a fixed schema;
2. answers chat questions through read-only tools.

Anything unclear goes "On Hold - Manager".

| FR | What | Where |
|---|---|---|
| FR-01/02 | Read plan, readiness | `engine/plan_import.py`, `engine/readiness.py` |
| FR-03 | Email the assignee of a ready task | `engine/notifier.py` |
| FR-04/05 | Reminders, backup, escalation ladder | `engine/followups.py`; per-task view `ui/ladder_view.py` |
| FR-06..08 | Reply handling, no action on ambiguity | `engine/interpreter.py`, `engine/handlers.py` |
| FR-09 | Pause, status override | Readiness page, `db.set_paused`, `engine/task_repo.py` |
| FR-10/12/13 | Role-based chatbot and dashboard (Phase 12: conversation, charts, precision guard) | `engine/chat.py`, `engine/chat_guard.py`, `engine/leader_brief.py`, `engine/queries.py`, `ui/views/` |
| FR-11 | Forecast + hierarchical escalation to Leadership | `engine/forecast.py`, `engine/followups.py` |
| FR-13 | Scheduled dashboard email | `engine/dashboard_email.py` |
| FR-14 | Overdue group chat (mock Teams) | `engine/overdue_chat.py`, `adapters/chat_*.py` |

## Plan layout

The plan Excel layout is unchanged; columns are matched by header name. Phase 12 adds two
**optional** columns for summary (group) tasks. Their header names are settings:

| Column (default header) | Setting | Values |
|---|---|---|
| `Parent Task ID` | `PLAN_PARENT_COLUMN` | On a child row: the Task ID of its parent. Blank = top level. |
| `Completion Mode` | `PLAN_COMPLETION_MODE_COLUMN` | `Auto`, or `Manual` / blank (= Manual). Anything else: warning, treated as Manual. |

- A task is a **summary task** when at least one row names it as its parent.
- **Auto** summary task: the code completes it when every child is Completed. The actor is
  `system:auto-complete`, one audit event lists the children, and the actual end is the latest
  child's actual end. Its successors are then released as usual. It is never emailed and never
  gets reminders, escalations, Teams chats or digest lines. If a child is reopened afterwards,
  the summary goes to **On Hold - Manager** with an audited reason (never a silent revert).
- **Manual** summary task: an ordinary task that a person completes, shown with its group.
- **Never** put "Auto" in Assigned To; only the Completion Mode column turns on automation.
- **Children do not inherit** an Auto summary task's predecessors (warning
  `summary_predecessors_not_inherited`).
- **Dates and forecast:** an Auto summary task's Duration is ignored. Missing planned dates are
  derived from its children, and the forecast spans its children without counting anything twice.
- **KPIs:** the KPI counts (Tasks, Progress %, the readiness categories, Overdue) leave Auto
  summary tasks out. The Readiness "Summary tasks" tab shows them as `Summary (auto) · 12/19 done`.
- **Visibility:** Auto summary tasks are shown to the Cutover Manager and Leadership only.
- **Import errors** (the tasks named are quarantined, like a bad predecessor):
  - `unknown_parent`
  - `parent_self`
  - `parent_cycle`
  - `duplicate_task_id`
- **Import warnings:**
  - `auto_without_children`
  - `summary_manual` (info)
  - `summary_duration_ignored`
  - `summary_predecessors_not_inherited`
  - `bad_completion_mode`
  
  The Plan page and the Test lab show them in a "Summary tasks" section of the report.
- **Old plans:** a plan without the two columns imports exactly as before. This is guarded by
  `tests/test_plan_layout_snapshot.py`.

### Optional columns "Reviewed" and "Category" (Phase 18)

Two more **optional** columns, matched by header name (the names are settings). They are
**information only**: they never change readiness, emails, reminders, escalation, the forecast or
the readiness categories. A plan without them imports exactly as before.

| Column (default header) | Setting | Values |
|---|---|---|
| `Reviewed` | `PLAN_REVIEWED_COLUMN` | `Yes` / `Y` / `True` / `1` = Yes; `No` / `N` / `False` / `0` / blank = No (any case, trimmed). Anything else: warning `bad_reviewed` naming the task and value, treated as No. |
| `Category` | `PLAN_CATEGORY_COLUMN` | Free text, trimmed; blank allowed. |

They are stored on each task (migration `0011_review_category`) and audited on re-import like any
plan field. The Plan page and the Test lab list `bad_reviewed` under "Warnings by type".

## Chat: conversation, charts and the precision guard

Every role uses the same read-only, tool-using conversation, and the whole conversation is
sent each turn (`engine/chat.py`).

- **Brief:** the first general overdue or schedule question from Leadership gets the short
  brief, built by code (`cutover_brief`, `engine/leader_brief.py`):

  > 4 tasks are overdue, 1 of them critical. The cutover end is forecast 1 h 15 min late.
  > Would you like the list?

  The Cutover Manager gets the same sentences plus the top 10 at once.
- **Follow-ups:** a breakdown, a chart, one workstream or one task is answered exactly as
  asked, never with the brief again. Yes/No buttons just send "yes" / "no" as a message.
- **Analysis tools** (Leadership, Cutover Manager, Workstream Leads, always within the
  viewer's scope):
  - `overdue_by`: by workstream/stream, team, phase, system or owner;
  - `find_tasks`: filters and paging;
  - `completion_curve`;
  - `delay_what_if`: Cutover Manager only.
  
  **Workstream = the plan's Stream column**, the same field the Workstream Lead role uses;
  Team is a separate dimension. Assignees keep the original tools.
- **Charts and tables:** the model calls `make_chart` / `show_table` with a `result_id` of an
  earlier tool result. It chooses the type (bar/pie for groupings, line for the completion
  curve) and the value, but the numbers are copied by code. Every chart has a table view.
- **Precision guard** (`engine/chat_guard.py`): every number (digits or words), task ID,
  task name and email in an answer must come from this question's tool results. The model
  gets one correction round; after that the viewer sees "I could not verify that answer…".
  The unverified text is never shown, logged or stored.

## Delay what-if (Cutover Manager)

On the Dashboard, the Cutover Manager can open **Delay what-if** to see what happens if one
task finishes later:

1. Pick a task from the searchable dropdown.
2. Enter a delay in minutes or hours.
3. Press **Run**.

It reruns the FR-11 forecast on an in-memory copy of the plan and shows:
- the predicted end now, and the predicted end with the delay;
- the extra delay on the cutover end (0 when slack absorbs it, and how much was absorbed);
- whether the task is on the critical path;
- the tasks the delay pushes past their planned end;
- the new critical path.

It **writes nothing and sends nothing**, and uses no LLM. Missing schedule data is shown as
"cannot forecast" with the reason. Completed tasks and Auto summary tasks cannot be delayed;
delay a child task instead. Access is checked in code (`engine/whatif.py`), not only by
hiding the section.

## Readiness categories (Phase 14)

Every task is in **exactly one** category. The six categories add up to the plan total minus Auto
summary tasks. One classifier, `engine/categories.py`, is used by the Readiness page, the Dashboard
tiles and charts, the chat tools and the dashboard email, so the wording is identical everywhere.

| Category | Meaning |
|---|---|
| **Ready - Notified** | The agent has emailed the assignee; waiting for their reply. Also holds In Progress tasks, and a ready task whose email is due on the next tick. |
| **Waiting** | Not started yet; a predecessor is not completed, or its planned start time has not arrived. |
| **Blocked** | Blocked, On Hold - Manager, or quarantined (a plan error). The Cutover Manager releases the first two with a status override; a quarantined task needs the plan fixed. |
| **Unassigned ready** | Ready to start but no assignee, so nobody can be emailed. |
| **Held by pause** | Ready, but the global pause is on. |
| **Completed** | Done. |

- **Overdue** is an overlay: a task past its planned end and not completed, in any category.
- **Readiness page tabs:** the six categories, Overdue (with the follow-up ladder), then Summary
  tasks (Cutover Manager and Leadership only).
  - Each tab has a one-line description, and each tile has a tooltip.
  - A search box (task ID or name) filters every tab.
  - "Status values" explains each status.
  - The old "Ready" and "All tasks" tabs are gone.
- **Classification only:** what the agent emails is still decided by `engine/readiness.py`, which
  is unchanged.

## Test lab (rehearsals)

The **Test lab** page lets the Cutover Manager rehearse the cutover again and again. Like every
UI write action, it needs the admin password (`UI_ADMIN_PASSWORD`). Each action also needs a
typed confirmation word.

- **Reset test** (`RESET`): backs up the database and the plan, then starts a new **test cycle**.
  Every task goes back to Not Started, in the database and in the plan Excel; planned dates are
  kept. The clock offset returns to 0. The previous run stays readable as an "Old test".
- **Reload plan data** (`RELOAD`): re-imports the plan now, optionally from an uploaded `.xlsx`.
  An upload is validated first, and you see the same report as on the Plan page. You choose to
  keep or reset statuses.
- **Cutover start time** (`START`): a date and time in `TIMEZONE`, or "now + N minutes". It is
  stored in the database, overrides `CUTOVER_START`, and the page shows the effective value and
  its source. Optionally, "Shift all planned dates by the same change" moves the plan's
  Start/End cells. This is off by default, and you see a preview first.
- **Simulated Inbox, Simulated Teams and Test lab are for the Cutover Manager only**, unlocked
  with the admin password. Only the cutover management team runs simulation tests. Other roles
  don't see these pages in the menu, and a typed URL shows "Access denied".
- **Simulated Inbox** has three collapsed sections:
  1. **Reply as this person:** the reply form, "Process replies now" and, under them, how the
     agent read each reply in the test in progress.
  2. **In-progress test notifications** (cycle, start time and count in the header):
     - **General (not task-specific)** comes first: emails with no task, such as the dashboard
       digest.
     - Then one collapsed group **per task**, in natural task-ID order (TS-LEG-002 before
       TS-LEG-010, letters case-insensitive). Each title shows the task name, the number of
       emails, and the kind and time of the latest one.
     - Inside a task, its emails and replies are **oldest first**, each one to open: "First
       notification", "Reminder 1", "Reminder 2", the ladder escalations, "Reply from …". Opening
       one shows the recipient, state, reason, provider, subject and body.
     - Then the notification states with Resend.
  3. **Old test notifications:** "Delete all old-test notifications permanently" at the top, then
     each finished cycle ("started … – ended …", count; combined above 5 cycles) grouped the
     same way, with each task's emails as a plain list, plus that cycle's interpretations.
     Read-only.
  
  The **Recipient** filter (default "All recipients") applies to all three sections. The
  **search box** (task ID or name) filters the task groups in sections 2 and 3.
- **Simulated Teams** has three collapsed sections:
  1. **Chat actions and agent decisions:** "Run overdue chats now" and who the agent asked in
     or left out, and why.
  2. **In-progress test chats:** chats grouped by **task ID**, one line per task (name, message
     count, latest message, newest activity first). Open one to read its thread, oldest first.
     A search box finds a task by ID or name.
  3. **Old test chats:** "Delete all old-test chats permanently" at the top, then the same
     grouping inside each finished cycle. Read-only.
- **Teams replies** go through the **same reply pipeline as email** (`engine/handlers.handle_reply`):
  the same intents, confidence threshold, status changes, On Hold - Manager for anything
  doubtful, and the same rules for completed tasks and overrides. Only the intake differs:
  - **Task:** comes from the chat thread (the agent's own `chat_posts` row), never from the text.
  - **Sender:** must be someone the agent asked into that chat. Anyone else is recorded and
    audited, nothing changes, and the Cutover Manager gets one email per sender and thread.
  - **Old tests:** a reply in a chat of a finished test is refused.
  - **Where to try it:** Simulated Teams → section 1, "Reply as this person" (task limited to
    tasks with a chat thread, person limited to that thread's members), then "Process replies
    now", or wait for the agent's next tick. The interpretation table shows how each reply was
    read. Replies appear in the task's thread with the author's name.
  - **Out of scope:** real Microsoft Teams. `ChatProvider.fetch_replies()` is the drop-in point
    for a Graph adapter (chat messages delta query; the sender is the Entra-authenticated user).
    No acknowledgement is posted back into the chat.
- **Deleting old tests:** both delete buttons need a typed `DELETE`, and mock mail and mock
  Teams. They remove the simulated data of **all finished cycles**. **Audit events and the
  test in progress are never deleted.**

How it stays safe:

- **The UI only queues a request; the agent carries it out** (`engine/control_requests.py`). The
  agent stays the only writer, and it re-checks every rule itself.
- **When the agent is not running**, the request waits, and the page says so.
- **Test mode only:** reset, uploads, resetting statuses, shifting dates and deleting need
  `MAIL_PROVIDER=mock`, `CHAT_PROVIDER=mock` and `DRY_RUN=true`. (Deleting needs only the two
  mock providers.) The UI has no override.
- **Separate cycles, separate keys:** every idempotency key includes the test cycle (migration
  0008), so an old rehearsal can never suppress a new one's emails.
- **The hourly send cap counts across all cycles.**

## Admin tab (v0.23, Client Configurability 1a)

A separate **Admin** viewer configures the client deployment. Nothing in the Admin tab talks to
an outside service, and with nothing configured every screen and every agent action is exactly as
before.

- **Access:** choose "Admin" under "Viewing as" and enter `ADMIN_PASSWORD`. This is a separate password
  from `UI_ADMIN_PASSWORD`, and unlocking one never unlocks the other. While `ADMIN_PASSWORD` is empty, the tab
  stays locked. The Admin sees **only** the Admin tab: no task data and no chat, because Admin is not a
  plan role. The Cutover Manager cannot open the tab. Every write also checks the Admin in the engine
  (`engine/admin_access.require_admin`).
- **Separation of duties (v0.27):** the Admin (client IT) cannot point the agent at a plan or switch write-back
  on; the plan source lives on the Cutover Manager's **Production Cutover** page (see below). The Admin tab shows
  the plan source **read-only** (source, location in force, last read, result, external-change flag) so IT can
  check connectivity. Every client setting has one owner: `client_settings.set_value` / `clear_value` write only
  Admin keys (branding, Microsoft connection), `set_plan_value` / `clear_plan_value` only the Cutover Manager's
  `plan.*` keys (`engine/cm_access.require_cutover_manager`). `tests/test_admin_access.py` keeps the two writer
  lists (`ADMIN_WRITERS`, `CM_WRITERS`) and `tests/test_cm_access.py` proves both refusal directions.
- **Branding:** an optional client name (up to 60 characters, plain text) and logo (PNG or JPG only,
  checked by content, at most 1 MB and 4096 px, re-encoded as a PNG of at most 512 px with no metadata).
  Both appear on every page for every role, and Remove clears them. Files go through
  `adapters/file_store.FileStore` (local folder `FILE_STORE_DIR`; Azure Blob or Files later).
- **Client settings:** a key/value store (`client_settings` table, `engine/client_settings.py`).
  Precedence: a valid database value, then `.env`, then the safe default. In 1a only the branding keys
  are editable (v0.24 adds the plan source keys, see "Plan source"; since v0.27 the Cutover Manager writes those,
  the Admin sees them read-only in the table). Safety settings (DRY_RUN, providers, caps, gates, thresholds, paths, secrets) can never
  be edited there.
- **Secrets:** `adapters/secret_store.py` encrypts with Fernet using `SECRETS_ENCRYPTION_KEY`. A missing
  key locks the store (fail closed). The tab shows only whether a secret is set, and when it changed.
  No secret is used yet in 1a.
- **Allow-list upload:** an `.xlsx` whose first sheet has a column named Email, Email ID, Email Address
  or E-mail ("Download template" gives a sample). The upload replaces the whole list after a preview:
  - the preview shows rows read, valid, invalid with reasons, duplicates, and who would be added or
    removed;
  - nothing changes until Confirm;
  - an upload with no valid address is refused;
  - if `CUTOVER_MANAGER_EMAIL` is missing from the new list, Confirm needs an "I understand" tick;
  - formulas are refused and never evaluated;
  - limits: 2 MB and 2,000 addresses.

  Once an upload is applied, **it is the effective allow-list**. Otherwise `ALLOWLIST_EMAILS` from
  `.env` is used, and "Revert to .env list" returns to it. An empty list sends nothing.
  `engine/allowlist.effective_allowlist()` is the one function every reader uses: the OutboundGuard and
  the IMAP adapter read it live, and the agent tick, the UI pages and the CLIs read it through
  `resolve_settings()`. Assignees who are not on the list are skipped as before, and their
  notifications are sent once their address is added. The history and the audit events hold counts
  and the uploader only, never addresses.

## Plan source (v0.24, Client Configurability 1b)

The agent reads the plan through a small read-only interface, `adapters/plan_fetch.PlanFetcher`
(`stat()` = file there, version and size; `fetch()` = the content). Only a local file exists in 1b
(`LocalFileSource`); SharePoint through Microsoft Graph is a later phase and plugs in through the
factory `engine/plan_location.make_plan_fetcher()` without changing the importer.

- **Which file is in force:** a valid Cutover Manager choice (v0.27; Admin before) (`plan.location`, a file **name** in the plan folder,
  that is the folder of `PLAN_PATH`), else `PLAN_PATH` from `.env`. With nothing set
  everything is exactly as before: `engine/runtime_config.resolve_settings()` returns the same Settings
  object (`engine/allowlist.resolve_settings` is a thin alias of it). The agent tick, every UI page and the
  CLIs read the file in force from there: the plan watcher, the Plan page, the Test lab (upload, reset,
  shift) and the status write-back all use the same file.
- **Production Cutover page, "Plan source"** (Cutover Manager only, v0.27; the Admin tab before): source type, the file in force and where it
  comes from, the agent's last read (time, ok or error, version marker, size, tasks found). Pick another
  `.xlsx` from the plan folder; **Test source** reads it and runs every import rule without writing
  anything, and shows the task count, how many tasks would be added and how many existing tasks would be
  marked removed. While tasks exist, Save (or "Use .env PLAN_PATH again") needs the typed word
  `CHANGE PLAN`. Each change is one `client_setting_changed` audit event (file names only). The agent
  imports the new file on its next run.
- **Status page:** one line with the plan source and the last read result.
- **Untrusted file:** file names are validated (no path, no `..`, `.xlsx` only, a symbolic link out of
  the folder is refused). Every workbook read or write-back refuses a file over 10 MiB or over 100 MiB
  unzipped before openpyxl opens it. Formulas are never evaluated.
- **Failures** (missing, locked, unreadable, wrong headers, too large) keep the last good plan in force;
  the error shows on the Production Cutover page, the Admin tab (read-only) and the Status page.
- **Write-back:** the plan file is still written by the agent (Status, % Complete, Comments; the Test lab
  reset, upload and date shift), always to the file in force. `PLAN_PROVIDER` is not used by the code.

## SharePoint plan source (v0.26, Client Configurability 1c)

Built and tested **against mocks only**: no Microsoft tenant has been used yet. Client IT steps and the list of
assumptions to verify: `docs/CLIENT_IT_SETUP.md`.

- **Microsoft connection (Admin tab):** tenant ID, client ID, client secret (write-only, encrypted in the secret
  store, shown as set / not set), optional secret expiry date (warning 30 days ahead and after expiry on Admin and
  Status), **Test connection** (signs in, one harmless read; safe words only). Shared with 1e Graph mail.
- **Plan source (Production Cutover page, Cutover Manager only since v0.27):** Local file or SharePoint. SharePoint takes the file's direct URL (https,
  `*.sharepoint.com`, `/sites/<site>/<library>/.../<file>.xlsx`, no credentials, no `?` part) and a poll interval
  (default 60 s, 30–3600). **Test source** downloads once and imports nothing. Changing the source while tasks
  exist needs `CHANGE PLAN`.
- **Reading:** the agent checks the file's version every poll; an unchanged cTag is never downloaded. A new version
  goes through the same importer and size caps as a local file; the audit event records its eTag, cTag,
  lastModified and modified-by. Any failure (sign-in, 401/403/404, throttling, network, bad file) keeps the last
  good plan and shows the reason in safe words on Production Cutover, Admin (read-only) and Status.
- **Write-back (off by default):** Cutover Manager (Production Cutover page) + `ENABLE WRITEBACK`. One batched agent step writes only Status,
  % Complete and Comments cells that differ from the database, as literal text, conditional on the eTag
  (`PLAN_WRITEBACK_MODE=range` default, `upload` fallback). Conflicts: one re-read and retry, else
  `plan_writeback_conflict`. The database status is never lost. With write-back off, statuses stay in the database
  and the audit log.
- **External changes:** a version that is neither imported nor the agent's own write is imported as usual and
  audited as `plan_changed_externally`; a warning stays on Production Cutover, Status and (Cutover Manager)
  Dashboard, and a flag on Admin (read-only), until the Cutover Manager presses **Acknowledge** on the Production
  Cutover page (v0.27; Status before; audited, checked in the engine). Stronger warning when the cutover is in progress.
- **Schedule shift (v0.28, Production Cutover → Cutover start and schedule):** before the cutover starts the
  Cutover Manager moves the cutover start and every planned Start/End date of the plan in force (local file or
  SharePoint) by one delta: preview, reason, `SHIFT SCHEDULE`, run by the agent. Only the four date/time columns of
  Task-ID rows are written; on SharePoint one conditional upload with write-back on, refused for workbooks with
  charts / drawings / images / pivot tables; verified by reading back (else a blocking alarm), then imported as an
  intentional change. Locked once the cutover start is reached or any task has started (docs/RUNBOOK.md).
- **Controlled plan:** under SharePoint the Test lab never resets, reloads or shifts the plan, the Plan page does
  not validate / import locally, and `import_plan` without `--path` refuses.
- **Dev copy without Microsoft:** `MS_GRAPH_MODE=mock` (PROTECTED; only with mock mail, mock chat and DRY_RUN=true)
  serves the file named in the URL from `MS_MOCK_DIR` (`/data/mock-sharepoint/`); every screen says MOCK. See
  docs/RUNBOOK.md "SharePoint (mock) hand test".
- **Safety:** only `login.microsoftonline.com`, `graph.microsoft.com` and, for the download redirect only, the
  plan URL's own host are ever contacted (https). The client secret and tokens never appear in logs, events,
  settings, errors or chat; tests scan for them.

## Quick start

```bash
cp .env.example .env            # then edit .env (never commit it)
#   ALLOWLIST_EMAILS=...        exact addresses that may receive mail
#   CUTOVER_MANAGER_EMAIL=...
#   UI_ADMIN_PASSWORD=...       long random value; needed for every UI write action
#   ADMIN_PASSWORD=...          optional; a DIFFERENT value; unlocks the Admin tab
#   SECRETS_ENCRYPTION_KEY=...  optional Fernet key for the secret store (see .env.example)
#   CUTOVER_START=2026-12-05T08:00   anchors a plan without dates
#   ANTHROPIC_API_KEY=...       optional; without it replies go On Hold for the manager
mkdir -p data/plan && cp data/sample/Cutover_Sample_File.xlsx data/plan/cutover_plan.xlsx
docker compose up --build -d
```

- **Open the UI** at http://localhost:8501. It binds to this machine only.
- **Run actions:** pick "Cutover Manager" under "Viewing as" in the sidebar, then unlock with `UI_ADMIN_PASSWORD`.
- **Load the plan:** the agent imports the plan file by itself within one loop.

**Safe by default.** `MAIL_PROVIDER=mock` and `CHAT_PROVIDER=mock` mean nothing leaves the machine:
emails and chats appear on the Simulated Inbox and Simulated Teams pages. Every send passes
one class, `engine/outbound_guard.OutboundGuard`, which checks:

- the idempotency key (never the same notification twice);
- the global pause;
- the allow-list (exact addresses, no wildcards);
- `DRY_RUN`;
- the zero-clock-offset check;
- the hourly cap `MAX_OUTBOUND_PER_HOUR`, a circuit breaker that pauses the agent and shows a red banner;
- a last check right before the provider call.

**Real mailbox.** `MAIL_PROVIDER=imap_smtp` sends with SMTP and reads one IMAP label read-only
(`adapters/mail_imap_smtp.py`). Set-up, the self-test `python -m cutover.tools.test_mailbox`
and the switch-over steps are in `docs/RUNBOOK.md` section 12.

## Configuration

All settings are environment variables, validated at start-up (`src/cutover/config.py`).
`.env.example` lists every one with its safe default. Secrets live only in `.env` / the
environment, are masked on the Status page and redacted in logs.

v0.23: client settings that the Admin may change at run time are stored in the database
(precedence: a valid database value, then `.env`, then the safe default; see "Admin tab").
The effective allow-list is the Admin upload once one is applied, else `ALLOWLIST_EMAILS`.
v0.24: the plan file in force is the choice in the plan folder (Cutover Manager since v0.27), else `PLAN_PATH` (see "Plan source").
v0.26: `MS_GRAPH_MODE`, `MS_MOCK_DIR` and `PLAN_WRITEBACK_MODE` are protected env settings; the Microsoft connection
is an Admin setting, the SharePoint source a Cutover Manager setting since v0.27 (see "SharePoint plan source").

## Dashboard: Cutover readiness by category and stream (Phase 19)

Cutover Manager and Leadership only (checked in code), directly before "Progress by stream", **open by default**
(the second documented exception to collapsed sections). Read-only; counts from
`engine/stream_progress.category_tree()`, i.e. the same mapping as Progress by stream.

- **A three-level tree:** the plan's Category ("(No category)" for blank) → Stream ("(No stream)") → the
  tasks (Task ID, name, assignee, Readiness status label, Reviewed, planned end or "no planned end"; natural
  task-ID order). Category, stream and total rows show the counts and the distribution bar.
- **Shared filter bar** (top of this section, once): Phase pills (All phases, the plan's phases, "(none)" for
  a blank phase) and Distribution "Task execution status" / "Review status". Progress by stream uses the same
  selection, so the two sections always agree; it keeps its own Category pills, Pending only and Export.
- **Expand all / Collapse all.** Initially the categories are shown and their streams and tasks are
  collapsed. Rows are native `<details>` elements, not Streamlit expanders (no expander inside an expander).
- No export for this section.

## Dashboard: Progress by stream (Phase 18)

Cutover Manager and Leadership only (checked in code), under the Dashboard header, **open by
default** (the one exception to the collapsed-section rule). It replaces the old "Progress by
phase and stream" chart. Read-only; every number comes from the shared readiness classifier
(`engine/stream_progress.py`), Auto summary tasks excluded.

- **One row per Stream** (blank = "(No stream)", sorted by name) and a total row: a distribution
  bar, Reviewed (count and %), Complete, Not started / In progress (Waiting, Ready - Notified incl.
  status In Progress, Unassigned ready, Held by pause), On Hold (Blocked, On Hold - Manager,
  quarantined), Total, Pending (Total − Complete) and **Due next 2 h** (not Completed, planned end
  from the plan or derived by the forecast within `DUE_SOON_MINUTES`, default 120; tasks without a
  planned end are never counted and the footnote says how many).
- **Filters:** Phase and Category pills (from the plan's values; hidden when no task has one),
  "Pending only", and Distribution: Task execution or Review status (the plan's Reviewed column).
- **Export CSV:** the table as filtered; role-checked; cells starting with `=`, `+`, `-`, `@` (or
  tab / CR) get a leading apostrophe; each export writes the audit event `dashboard_export` (actor,
  filters, row count; never cell contents).

## UI layout and theme (Phase 10)

- **Layout.** Each page keeps its headline numbers visible: KPI tiles, the forecast headline
  alert and the Readiness header. Every other part is a collapsed one-line section with a
  title, a count and a short description (`ui/layout.py`). Click a section to open it.
  Exception: the Dashboard's "Progress by stream" starts open (Phase 18).
  Charts show their table view in a "Chart | Table" tab inside the section.
- **Cutover Manager = password.** Choosing that viewer needs `UI_ADMIN_PASSWORD` (sidebar
  unlock, once per browser session; `ui/guard.py`). The same unlock covers all write actions.
- **Status page: Cutover Manager only.** The page code refuses every other role
  (`viewer.require_role`). The menu also hides it for them (`ui/nav.py`), but that is
  cosmetic. Leadership sees the dashboard email schedule on the Dashboard instead.
- **Theme "Harbour".** `.streamlit/config.toml` sets a light theme; `ui/theme.py` holds the
  same palette for the Plotly charts. `tests/test_theme.py` keeps the two in sync and checks:
  - every text-on-colour pair is ≥ 4.5:1;
  - neighbouring status colours stay apart under protan / deutan / tritan simulation;
  - status is never shown by colour alone: legend icons, hatched Held by pause / Blocked / On Hold
    segments, counts in their own columns, table views.

## Tests

The host has no Python dependencies; tests run in the image.
Recommended (does not load .env at all):

```bash
docker compose build agent
docker run --rm -v "$PWD/src:/app/src" -v "$PWD/tests:/app/tests" \
  -v "$PWD/data/sample:/app/data/sample:ro" -v "$PWD/.streamlit:/app/.streamlit:ro" \
  -v "$PWD/pyproject.toml:/app/pyproject.toml:ro" \
  -e COVERAGE_FILE=/tmp/.coverage -w /app --entrypoint python \
  cutover-agent-agent -m pytest -q -p no:cacheprovider --cov --cov-report=term
```

**Tests ignore .env by design.** `docker compose run agent ...` injects
.env (env_file), so `tests/conftest.py` removes every Settings variable
before any test is collected, and refuses any test database under /data.
The suite is written for the safe defaults (Asia/Kolkata, 20/30-minute
timers, DRY_RUN, mock providers) and passes the same way under
`docker run` and `docker compose run`. A test that needs a setting sets
it with `monkeypatch.setenv`. Guarded by `tests/test_env_isolation.py`.

The suite has about 1,690 tests (v0.26: 1690 passed + 1 expected failure). Notable ones:

- **End-to-end:** `tests/test_e2e_scenario.py` runs a whole cutover on a generated plan through the real agent loop with time travel.
- **Coverage:** about 93% of `src/cutover`, measured with branch coverage. The Streamlit view scripts are tested with AppTest and are not counted in that figure.
- **Real model:** `python -m cutover.tools.eval_replies` checks the reply classifier against the real model. Run it manually; it needs an API key.

## Layout

See the folder list in `CLAUDE.md`. Main entry points:

- `python -m cutover.agent.main`: the agent loop;
- `streamlit run src/cutover/ui/app.py`: the UI;
- `python -m cutover.agent.import_plan`: import the plan from the command line;
- `python -m cutover.tools.backup_db`: back up or restore the database;
- `python -m cutover.tools.healthcheck agent|ui`: container health checks;
- `python -m cutover.tools.test_mailbox`: real mailbox self-test (one email to yourself, PASS/FAIL);
- `python -m cutover.tools.loadtest`: load-test harness (v0.31), mock adapters and a fake classifier only; run it in a throwaway `docker run --rm --network none` container. Scenarios, targets and the recorded baselines: docs/LOADTEST.md;
- `python -m cutover.tools.reset_test_state`: TEST-ONLY offline fallback for the Test lab's Reset test, for when the agent is stopped. It has the same refusals and no override (RUNBOOK §13).
