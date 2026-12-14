# Runbook: SAP Cutover Agent (PoC)

For the person operating the agent during a cutover rehearsal or go-live. Commands are run
from the repository folder. "Simulated" times come from the agent's clock (time travel on
the Readiness page); "real" times are wall-clock.

## 1. Start, stop, status

| Task | Command / where |
|---|---|
| Start (build if needed) | `docker compose up --build -d` |
| Stop (keeps data) | `docker compose stop` |
| Restart the agent only | `docker compose restart agent` (safe: no duplicate emails or chats) |
| Logs (JSON lines) | `docker compose logs -f agent` / `docker compose logs -f ui` |
| Health | `docker compose ps` (healthy / unhealthy), Status page |

**Healthy agent:** it wrote a heartbeat in the last 3 × `POLL_INTERVAL_SECONDS`.

- **Agent unhealthy:**
  1. Read `docker compose logs agent`.
  2. Look for `standby`. It means another agent instance holds the lease, which is normal for up to about 90 s after a crash.
  3. Look for `tick_error` / `step_failed`. The Status page and the audit trail show which step failed and its error class.
- **UI unhealthy:** restart the UI with `docker compose restart ui`. The UI waits for a healthy agent.

**Only one agent may run.** A database lease (`app_state.agent_lease`) makes any second
instance wait in standby. Never use `--scale agent=2`. After a hard crash, the lease
expires after 3 × poll interval (real time) and a restarted agent takes over.

## 2. Access to the UI

- The UI listens on `127.0.0.1:8501` only. To reach it from another machine, use an SSH tunnel: `ssh -L 8501:localhost:8501 host`. Never open the port publicly: the PoC has **no login**.
- Reading pages:
  - "Viewing as" in the sidebar decides what a page shows.
  - Assignees see only their own tasks and mail.
  - A Workstream Lead sees their stream.
  - The Cutover Manager and Leadership see everything.
  - The **Status, Simulated Inbox, Simulated Teams and Test lab pages** are for the
    Cutover Manager only (simulation testing is done by the cutover management team). Every other role gets "Access denied", even with a typed URL.
    Leadership finds the dashboard email schedule on the Dashboard ("Dashboard email" section).
- Pages show headline numbers; details are in collapsed sections. Open one by clicking its line.
- **Choosing the viewer "Cutover Manager" needs `UI_ADMIN_PASSWORD`** (Phase 10b). Until
  the password is entered in the sidebar, the session is no viewer at all: Cutover Manager
  pages such as Status say "Access denied". "Lock (leave Cutover Manager)" in the sidebar ends
  it. After you rotate the password, every unlocked session falls back to locked.
  Leadership needs no password: a known PoC gap until real sign-in.
- The same unlock covers every **write action**:
  - time travel;
  - pause;
  - status override;
  - run-now buttons;
  - simulated replies;
  - Resend;
  - plan import;
  - sending the digest.
- With an empty `UI_ADMIN_PASSWORD`, nobody can view as Cutover Manager, so every write action is disabled.
- Failed unlock attempts are audited (`ui_unlock_failed`). Audit rows name the viewer, e.g. `ui:Cutover Manager`.
- **Admin tab (v0.23).** Choose the viewer "Admin" and enter `ADMIN_PASSWORD`. It is separate
  from `UI_ADMIN_PASSWORD`; neither unlock opens the other. "Lock (leave Admin)" ends it.
  - While `ADMIN_PASSWORD` is empty, the tab stays locked.
  - The Admin sees only the Admin tab; the Cutover Manager cannot open it.
  - Failed attempts are audited (`admin_unlock_failed`); changes are audited as
    `client_setting_changed`, `allowlist_replaced`, `allowlist_reverted`, `secret_set` and
    `secret_cleared`, with actor `ui:Admin`.
- **Allow-list upload (Admin tab).**
  1. "Download template", fill in the addresses, upload the `.xlsx` and click Preview.
  2. Check the counts, the invalid rows and who would be added or removed. Nothing has changed yet.
  3. If `CUTOVER_MANAGER_EMAIL` is not on the new list, tick "I understand" first. Then click
     "Confirm and replace the list".

  The upload then IS the allow-list for sending AND for reading replies. The OutboundGuard reads it
  live; the agent reads it on its next run. Adding an address releases that person's earlier skipped
  notifications on a later run (subject to DRY_RUN and the pause). "Revert to .env list" goes back to
  `ALLOWLIST_EMAILS`. The Status page shows which list is in force.

## 3. Pause and resume (FR-09)

Readiness page → "Global pause" → enter a reason → **Pause agent**. While paused:
- no ready emails;
- no reply processing;
- no follow-ups, chats or digests;
- a message already queued is held back at the last moment.

**Resume** continues with only the *next* step of each overdue task (no burst).

**Follow-up ladder view.** Dashboard → "Follow-up ladder" and Readiness → "Follow-ups" show ONE
overdue task at a time (dropdown, most minutes late first). Each step is Done (time + recipient),
Next (due time), Pending (scheduled time, or "time unknown" when the task is not eligible),
Skipped (nobody to contact or not delivered, with the reason) or Held (global pause is on).
Times use `TIMEZONE`. Only Cutover Manager and Leadership viewers see escalation addresses.

**Circuit breaker.** The agent pauses itself when the real emails + chat posts of the last
hour reach `MAX_OUTBOUND_PER_HOUR` (events `circuit_breaker_tripped` and `pause_on`, actor
`agent`). Every UI page then shows a red "Circuit breaker tripped" banner until you resume.
Before resuming, check on the Plan & Validation audit log what was sent and why; raise the
cap only if the volume was expected.

## 4. Status override (FR-09)

Readiness page → "Status override" → task, new status, reason → **Save status**.
- It is audited (`task_status_override`) and written back to the Excel plan.
- It starts a new follow-up round: one new reminder ladder and one new FR-14 chat if the task is still overdue.
- Completed releases successors; they are emailed on the next loop.
- Use it to release tasks that are "On Hold - Manager". These are unclear replies, replies from the wrong sender, or an LLM outage.
- **Finding them:** Readiness → **Blocked** tab. It lists Blocked, On Hold - Manager and quarantined tasks with their status and reason. A quarantined task can't be released by an override: fix the plan (Plan & Validation) and reload it.
- **Finding any single task:** use the search box above the Readiness tabs. Every task is in exactly one category tab; Overdue may repeat it.

## 5. Plan changes

- **Edit the plan:** edit `data/plan/cutover_plan.xlsx` and save. Within about 10 s plus one loop, the agent re-imports it (`plan_reloaded` event).
  - Runtime status, % complete and comments stay as the agent recorded them.
  - Plan fields (names, dates, durations, assignees, predecessors) are refreshed.
- **A broken file** is reported once (`plan_reload_failed`) and the previous plan stays in force. Fix the file and save again.
- **Manual import:** Plan & Validation page (Validate, then Import), or `docker compose exec agent python -m cutover.agent.import_plan`.
- **Which file (v0.24):** the Production Cutover page (Cutover Manager, v0.27), "Plan source", shows the file in force (the choice in the plan folder, else `PLAN_PATH`) and the agent's last read. Status shows the same in one line; the Admin tab shows it read-only.
- **Switch to another plan file (Cutover Manager; v0.27, the Admin before):**
  1. Copy the new `.xlsx` into the plan folder (the folder of `PLAN_PATH`, `data/plan` on the host).
  2. Production Cutover → Plan source: pick it, press **Test source**. Check "Tasks found", "Would be added" and "Would be marked removed". Nothing changes yet.
  3. If tasks exist, type `CHANGE PLAN`, then **Save plan file**. The agent imports it on its next run; tasks that are not in the new file are marked removed (kept for audit).
  4. To go back: **Use .env PLAN_PATH again** (same typed word while tasks exist).
  
  Runtime status is kept per Task ID. The agent writes status back to the file in force.
- **Last read shows an error:** missing, locked, unreadable, wrong headers or too large (over 10 MiB, or 100 MiB unzipped). The previous plan stays in force; fix or replace the file and the next run picks it up.

### Plan layout: summary tasks (Phase 12)

- **The two optional columns:**
  - `Parent Task ID`: on a child row, its parent's Task ID.
  - `Completion Mode`: `Auto`, or `Manual`/blank.
  
  If your plan uses other header names, set `PLAN_PARENT_COLUMN` / `PLAN_COMPLETION_MODE_COLUMN`. A plan without these columns works as before.
- **An Auto summary task completes by itself** once all its children are Completed (`task_status_changed` by `system:auto-complete`). No one is emailed about it.
- **A summary task "On Hold - Manager" with reason "child task(s) … left Completed"** means a child was reopened after the auto-complete. Check the child. When it is done again, override the summary task to Not Started (or Completed) with a reason; Not Started lets the code complete it again.
- **Import errors:**
  - `unknown_parent`, `parent_self` and `parent_cycle` quarantine the tasks named. Fix the Parent Task ID cells and save.
  - With `IMPORT_STRICT=true` they fail the whole import.
- **Upgrading to Phase 12** adds migration `0009_summary_tasks` (3 columns on `tasks`). Take a backup first (section 8): `docker compose exec agent python -m cutover.tools.backup_db`, then `docker compose up --build -d`.

### Plan columns "Reviewed" and "Category" (Phase 18)

- **`Category` is information only.** It never changes readiness, emails, reminders, escalation, the
  forecast or the readiness categories.
- **`Reviewed` gates the release** (`RELEASE_GATE_REVIEWED=true`, the default): a task is released (first
  email) only when its Reviewed value is Yes, in addition to every other rule (cutover start reached,
  predecessors done, assignee, planned start, no pause, not quarantined). Blank or No = held: the task
  shows under **Waiting** with "awaiting review", the Readiness page shows "N tasks awaiting review", and
  the forecast card says the forecast assumes they are released now. Nothing else on the Dashboard changes.
  - It applies only when the **last imported plan has a Reviewed column**; an older plan without it is
    never held. `RELEASE_GATE_REVIEWED=false` (in `.env`, then `docker compose up -d --force-recreate`)
    switches the gate off.
  - **When a review is done:** set Reviewed to Yes in the Excel and save. The agent re-imports the plan on
    its next loop (or use Test lab → Reload plan data); the change is audited (`task_plan_updated`), the
    task's status and the test cycle are untouched, and the task is released on the following loop.
    There is no in-app "mark reviewed" control.
  - Tasks already notified, in progress or completed are never affected by a later Reviewed change.
- **Header names:** `Reviewed` and `Category` by default; set `PLAN_REVIEWED_COLUMN` / `PLAN_CATEGORY_COLUMN`
  for other names. A plan without them works as before.
- **Warning `bad_reviewed`** (Plan & Validation and Test lab reports, "Warnings by type"): a Reviewed cell
  that is not Yes/Y/True/1 or No/N/False/0/blank. The task counts as **not reviewed**; fix the cell and save.
- **A changed value** is audited on re-import (`task_plan_updated`); for Reviewed, a task that becomes
  Yes is released on the next loop (above).
- **Upgrading to Phase 18** adds migration `0011_review_category` (2 columns on `tasks`; existing tasks:
  Reviewed No, no Category). Take a backup first (section 8):
  `docker compose exec agent python -m cutover.tools.backup_db`, then `docker compose up --build -d`.
  To undo: restore that backup (section 8).

### Teams replies (Phase 13c, mock Teams only)

- **Handling:** a reply posted in an agent chat is handled exactly like an email reply. The agent
  reads it on its next tick (step `chat_replies`), or press **Process replies now** on Simulated
  Teams → section 1.
- **Where to check:** section 1 of Simulated Teams shows how each reply was read and the
  decision. The Audit log shows `reply_processed` with `channel: teams`.
- **An email "TEAMS - reply from someone not asked into the chat"** means a person who isn't a
  member of that chat posted there. Nothing changed. Talk to the person; if they should act on
  the task, update the plan (assignee/backup) or override the status.
- **Pause** holds Teams replies like email replies.
- **Real Microsoft Teams is not connected:** replies only arrive through the mock chat.

### Cutover readiness by category and stream (Phase 19)

- **Where:** Dashboard, the first section under the header (open by default). Cutover Manager and Leadership only.
- **Filter bar at its top** (Phase, Distribution) applies to this section AND to "Progress by stream" below.
- **Expand all / Collapse all** open or close every category and stream. A single row also opens with a click;
  when the Dashboard refreshes (every 30 s) with changed numbers, the tree is redrawn with the Expand all /
  Collapse all state.
- **"(No category)" / "(No stream)" / "(none)"**: the plan cell is blank. Category is the plan's column
  (information only), not the Readiness categories.

### Progress by stream (Phase 18)

- **Where:** Dashboard → "Progress by stream" (open by default). Cutover Manager and Leadership only. Phase and
  Distribution come from the filter bar of the section above (Phase 19).
- **Read-only.** The counts use the same readiness categories as the Readiness page; "Not started / In
  progress" includes tasks whose status is In Progress. Reviewed and Category are the plan's
  information-only columns.
- **"Due next 2 h"** counts open tasks whose planned end falls in the next `DUE_SOON_MINUTES` (default
  120). "n tasks have no planned end" under the table: set dates or the cutover start to include them.
- **Export CSV** downloads the table as filtered. Each export is in the Audit log as `dashboard_export`
  (who, filters, number of rows).

### Delay what-if (Phase 12)

- **Where:** Dashboard → "Delay what-if". Cutover Manager only.
- **Use it to answer** "if task X slips by N, does go-live move?" before you decide to escalate or re-sequence.
- **It is read-only:**
  - no status, email, chat or audit row changes;
  - it uses the simulated now and the effective cutover start (Test lab or `CUTOVER_START`).
- **"Cannot forecast"** means the task or something upstream has no duration or start. Fix the plan, or set the cutover start.

### SharePoint plan source (v0.26)

- **Where to look:** Status shows `Plan source: SharePoint · <file> · last read … · eTag … · ok · N tasks`; the
  Production Cutover page (v0.27) shows the details, the write-back state and any error in safe words; the Admin
  tab shows the same status line read-only (no controls).
- **"changed OUTSIDE the agent"** (Production Cutover, Status; Dashboard for the Cutover Manager; a yes/no flag on
  Admin): someone saved the SharePoint plan. It was imported with the normal rules (`plan_changed_externally` in the
  Audit log, old and new eTag, who last modified it). Check the change, then press **Acknowledge** on the Production
  Cutover page (v0.27; Status before; audited). Red = during the cutover.
- **Sign-in failed / 403 / 404:** check the Microsoft connection (Admin → Test connection), the secret's expiry, the
  site grant and the URL. The last good plan stays in force meanwhile.
- **Write-back problem** (Status caption): "locked" = someone has the file open for editing; "conflict" = the file
  changed while writing (`plan_writeback_conflict`). The database keeps every status and the agent tries again on
  its next run. To stop writing: Production Cutover → Turn write-back off.
- **Test lab, Plan page Import, `import_plan`:** refused under SharePoint by design. Switch the source to Local file
  (Production Cutover, `CHANGE PLAN`) for rehearsals.

### Cutover start and schedule shift (v0.28, Production Cutover page)

- **What it does:** before the cutover starts, the Cutover Manager moves the cutover start and EVERY planned
  Start/End date of the plan in force by the same amount (absolute time, like the Test lab). Enter a new cutover
  start or a shift of ± N hours / days → **Preview shift** (reads the plan, writes nothing) → reason + `SHIFT
  SCHEDULE` (+ the daylight-saving checkbox when the preview says so) → **Queue schedule shift**. The agent does it
  on its next run and re-checks every rule. Audit: `plan_schedule_shifted` (reason, old/new start, delta, task
  count, file hashes, SharePoint eTags; no cell text). The start then shows "Production Cutover (schedule shift)".
- **Locked** (the page lists every reason): the cutover start is reached; a task is not Not Started; the new start
  is less than 15 minutes ahead; the simulated clock is offset; the plan source's last read is not ok or the last
  import failed; an external change is not acknowledged; a shift alarm is open; a shift is already queued.
  (Step B2 will add an explicit "production cutover started" flag to the same rule.)
- **Local file:** backup to `backups/schedule-<UTC>-<file>`, the four date/time columns rewritten (atomic save),
  read back, imported. Any problem restores the previous file; nothing changes in the database.
- **SharePoint:** needs write-back on when the plan has dates (an undated plan only moves the start). One
  conditional upload; one retry on 412 only if the file is still the previewed one, else "preview again".
  Refused before anything is sent for charts / drawings / images / pivot tables or a changed workbook feature.
- **ALARM** ("could not be verified"): the upload's result did not match on read-back. Compare the plan with the
  backup named in the alarm, fix it by hand if needed, then type `CLEAR ALARM` + a reason → **Clear alarm**
  (audited). No further shift is possible until then.
- **Not for B1:** the Test lab's own "Cutover start time" still moves the start (and a local plan's dates) in any
  mode; refusing it in production is a B2 item.

### SharePoint (mock) hand test (dev copy only)

1. In the dev copy's own `.env` set `MS_GRAPH_MODE=mock` (keep `MAIL_PROVIDER=mock`, `CHAT_PROVIDER=mock`,
   `DRY_RUN=true`; otherwise the mock refuses to run), then copy a plan to
   `data-dev/mock-sharepoint/cutover_plan.xlsx` and restart (`docker compose up -d --build`).
2. Admin → Microsoft connection: any GUIDs, any secret → Test connection says "MOCK sign-in ok".
3. As the Cutover Manager: Production Cutover → Plan source → SharePoint (MOCK), URL
   `https://contoso.sharepoint.com/sites/Cutover/Shared Documents/cutover_plan.xlsx` → Test source → Save.
4. Edit `data-dev/mock-sharepoint/cutover_plan.xlsx` by hand = an external change; `cutover_plan.xlsx.locked` next to
   it = file locked. The mock's own writes show "Cutover agent (MOCK app)" as last modifier.

## 6. Messages that failed or were interrupted

Simulated Inbox → **In-progress test notifications** → Notification states. (Old tests are read-only and cannot be resent.) To read what was sent about one task, use the search box in that section and open the task's group: its emails are listed oldest first by kind (First notification, Reminder n, escalations, replies).
- **"reserved":** the agent stopped mid-send, so the email may or may not have arrived. Check with the recipient first, then **Resend** with a reason.
- **"failed":** the provider refused it. The reason shows the error class only.
- **"skipped":** it was not allowed: allow-list, pause or DRY_RUN. It is retried automatically once the cause is gone.
- **Follow-up steps are not re-sent.** If one was skipped because of an auto-pause, the ladder continues with the next step. Use **Resend** for the skipped one if needed.

## 7. Time travel (tests and rehearsals only)

Readiness page → +15 min / +1 h / +1 day / Jump / Reset.
- Real email is impossible while the offset is not zero.
- Time travel never affects the agent lease or health checks, which use real time.

## 8. Backup and restore

| Task | Command |
|---|---|
| Back up (online, while running) | `docker compose exec agent python -m cutover.tools.backup_db` → `data/backups/cutover-<UTC>.db`, keeps 14 |
| Back up before a rehearsal | the same, plus copy `data/backups/` off the host |
| Restore | `docker compose stop agent ui` → `docker compose run --rm agent python -m cutover.tools.backup_db --restore /data/backups/cutover-<UTC>.db` → `docker compose up -d` |

- The Test lab writes its own backups to the same folder:
  - `reset-<UTC>.db` and `reset-<UTC>-<plan>.xlsx` (Reset test);
  - `reload-<UTC>-<plan>.xlsx` (plan upload);
  - `shift-<UTC>-<plan>.xlsx` (shifting planned dates).

  They are never pruned. To undo one, copy the `.xlsx` back to `PLAN_PATH` while the agent is
  stopped; for a reset, also restore the `.db` as above.
- Restore refuses while an agent holds the lease (use `--force` only if you are sure it is stopped).
- Every backup is integrity-checked.
- Schedule a backup with cron on the host, e.g. hourly during go-live: `0 * * * * cd /path && docker compose exec -T agent python -m cutover.tools.backup_db`.

## 9. Rotate a secret

1. Create the new key or password at the provider (Anthropic console, mail account).
2. Edit `.env` (never commit it). Change `ANTHROPIC_API_KEY`, `MAIL_PASSWORD` or `UI_ADMIN_PASSWORD`.
3. Run `docker compose up -d` (this recreates both containers with the new environment).
4. Revoke the old key or password at the provider.
5. Check that the Status page shows `****` and the agent log shows no `llm_not_configured` warning.

Changing `UI_ADMIN_PASSWORD` logs out every UI session that was unlocked.
Changing `ADMIN_PASSWORD` locks every unlocked Admin session.

**`SECRETS_ENCRYPTION_KEY` (v0.23 secret store).** Generate a key with
`docker compose run --rm agent python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
and put it in `.env`. If the key is missing or invalid, the store is locked: nothing is read or written.
Secrets stored under an old key can no longer be read after the key changes, so after a rotation set
each secret again in the Admin tab. Never back up `.env` together with the database.

## 10. LLM outage

- **Symptoms:** replies show intent "not classified" with an error class in Simulated Inbox → Reply as this person → Interpretation, and tasks go "On Hold - Manager".
- **What happens:** nothing is decided by guesswork (FR-08). The agent keeps sending ready emails, follow-ups, chats and digests.
- **What to do:**
  1. Wait for the API, or check the key (section 9).
  2. Release the held tasks with status overrides after checking each reply.
- **Chat during an outage:** every question gets the fallback answer. The Dashboard shows the
  same numbers.
- **"I could not verify that answer…" in Chat:** the model's answer contained a number, task
  ID, name or email that no tool returned for that question, even after one correction. Nothing
  wrong was shown. The audit event (`chat_query`) records `verification: failed`, without text.
  - Asking more specifically usually works.
  - If it happens often, check the model setting (`ANTHROPIC_MODEL`).

## 11. What is logged

- **Format:** JSON lines on stdout.
- **What a line contains:** metadata only (event, task IDs, counts, error class).
- **What it never contains:**
  - email or chat text;
  - LLM prompts;
  - secrets;
  - SQL parameter values.
- **Email addresses** are shortened to `ab****@domain`.
- **The full record** is in the audit table `events` (append-only), viewable on the Plan & Validation page.

## 12. Real mailbox (SMTP/IMAP, Phase 3b)

The PoC can use your own mailbox (Gmail tested). The agent sends with SMTP and reads ONE
label/folder over IMAP, read-only: it never marks, moves, flags or deletes mail.

**One-time setup (Gmail)**
1. Turn on 2-step verification, then create an **app password** (Google account → Security → App passwords).
2. Create the label `cutover-poc` (= `IMAP_FOLDER`).
3. Create a filter: *Subject contains* `[CUT:` → *Apply the label* `cutover-poc`. Replies keep the
   `[CUT:<ID>]` tag of our subject, so they land in the label.
4. In `.env`: `MAIL_USER`, `MAIL_PASSWORD` (app password), `MAIL_OWNER_NAME`, and put every
   address that may receive or send agent mail in `ALLOWLIST_EMAILS` (include `MAIL_USER`).
   Keep `DRY_RUN=true` for now.

**Self-test** (sends ONE email to yourself, reads it back from the label, prints PASS/FAIL):
```bash
# needs DRY_RUN=false for this one run; the agent may stay on MAIL_PROVIDER=mock
docker compose run --rm -e DRY_RUN=false agent python -m cutover.tools.test_mailbox
```
If it fails with "not found in 'cutover-poc'": Gmail may not filter mail you send to yourself.
Add a plus address (`you+cutover@gmail.com`) to `ALLOWLIST_EMAILS` and to the filter
(*To* `you+cutover@gmail.com`), then run with `--to you+cutover@gmail.com`.

**Switch the agent over**
1. `MAIL_PROVIDER=imap_smtp`, `DRY_RUN=true` → `docker compose up -d`. Emails are recorded as
   `dry_run` (Simulated Inbox) and nothing is sent. Check them.
2. Reset the simulated clock to zero (real mail is refused while it has an offset).
3. `DRY_RUN=false` → `docker compose up -d`. Real emails now go to allow-listed addresses only.

**What the agent reads.** Only mail in `IMAP_FOLDER` that (a) comes from an address in
`ALLOWLIST_EMAILS` other than `MAIL_USER` and (b) has exactly one `[CUT:<ID>]` tag in the subject.
Anything else is not downloaded, not stored and not logged. On the very first poll the agent
starts *after* the mail already in the folder (event `mailbox_cursor_started`), so replies from
earlier test runs are never acted on. Accepted replies are stored with quoted history and
signatures removed, capped at 4000 characters, with SPF/DKIM from Gmail's own
`Authentication-Results` header. A completion is accepted automatically only if both passed.

**Out-of-office replies.** Automatic mail is never shown to the LLM. An out-of-office reply from
the primary assignee hands the task to the backup (FR-04) once; with no backup, or when the
backup is away too, the task goes On Hold - Manager. Other automatic mail is recorded and ignored.

**Back to safe mode:** `MAIL_PROVIDER=mock` (or `DRY_RUN=true`) → `docker compose up -d`.
To stop everything at once, use the global pause (section 3).

## 13. Test lab: rehearse again (tests and rehearsals only)

**Never on a real cutover.** Reset, plan uploads, resetting statuses and shifting dates need
`MAIL_PROVIDER=mock`, `CHAT_PROVIDER=mock` and `DRY_RUN=true`. Deleting old tests needs only
the two mock providers. Nothing here can override that.

**Who and how:**

- Open the **Test lab** page as the Cutover Manager and unlock write actions (admin password).
- Each action also needs a typed confirmation word: `RESET`, `RELOAD`, `START` or `DELETE`.
- The page only **queues a request**. The agent carries it out at the start of its next loop,
  re-checking every rule.
- The page lists the last requests with their result (done / refused / failed, plus backups and
  counts).
- **"waiting for the agent"** means no agent is running: `docker compose start agent`.
- **"failed: the agent stopped while running this request"**: the agent never re-runs it. Check
  the backup it made, then decide (§8).

**A typical rehearsal:**

1. Readiness page → **Pause**.
2. Test lab → **Reset test** (`RESET`). This happens in order:
   - The database and the plan are backed up first (§8).
   - A new **test cycle** starts. The previous run is kept as an "Old test".
   - Every task goes back to Not Started, in the database and in the plan Excel (planned dates
     are kept).
   - The clock offset returns to 0.
   - **Kept:** People, the plan, the IMAP cursor, the pause flag and **all audit events** (one
     `test_cycle_started` event is added).
3. Test lab → **Cutover start time**:
   - Set "now + 10 minutes", or a date and time in `TIMEZONE`.
   - "Shift all planned dates by the same change" only matters for a plan with dates. It is off
     by default, and you see a preview first (how many tasks, by how much).
   - Clear the value to fall back to `CUTOVER_START`.
   - **No task is released before this time** (`RELEASE_GATE_CUTOVER_START=true`, the default): nobody is
     emailed, reminded, escalated or added to a Teams chat. Until then every open task shows under
     **Waiting** with "cutover start not reached (starts …)". Tasks already notified keep their status
     and follow-ups if you move the start later; moving it earlier (or into the past) releases the ready
     tasks on the agent's next loop, one email each. `RELEASE_GATE_CUTOVER_START=false` (in `.env`, then
     restart both containers) restores the old behaviour; with no cutover start set there is no gate.
4. Readiness page → **Resume**. The ready emails of the new cycle go out once, even though the
   old cycle sent the same ones (every idempotency key includes the cycle).

**Reload plan data** (`RELOAD`):

- Re-imports the plan file in force now (`PLAN_PATH`, or the choice on the Production Cutover page; the Admin's before v0.27); an upload overwrites that file. **Keep statuses** works in any mode, like the Plan page.
- An uploaded `.xlsx` is validated read-only first, and you see the full validation report.
- If the upload passes, the old plan is backed up (`reload-…`) and replaced, then imported.
- **Reset statuses** also starts a new test cycle (as in step 2).
- A refused or failed reload leaves the plan file as it was.

**Delete old tests:**

- In Simulated Inbox, open **Old test notifications**; in Simulated Teams, open **Old test chats**.
  At the top of the section, type `DELETE` and press **Delete all old-test notifications
  permanently** (Inbox) or **Delete all old-test chats permanently** (Teams).
- **Needs:** the unlocked Cutover Manager, and `MAIL_PROVIDER` and `CHAT_PROVIDER` set to mock. With
  a real provider the control is hidden and the agent refuses the request.
- Permanently removes the simulated messages, notifications, interpretations, follow-ups, chats
  and digest rows of **every finished cycle**.
- **Never** touches audit events, the test in progress, a mailbox, or a cycle that holds any
  record of a real send (such a cycle is refused and kept whole).
- One `test_cycles_deleted` event records the counts.

**Offline fallback** (the agent is stopped, e.g. the database needs attention):

```bash
docker compose stop agent
docker compose run --rm agent python -m cutover.tools.reset_test_state
docker compose start agent
```

- The **same reset with the same refusals** as the Test lab, and no override:
  `--i-know-this-is-poc` no longer exists.
- It also refuses while an agent holds the lease (`--force` only if you are sure it is stopped),
  on PostgreSQL, or when the database or plan file is missing.
- Exit codes: 0 done, 1 failed part-way (the message names the backup), 2 refused.
- It never reads `.env` and never connects to a mailbox.
- If it prints "database was reset but the plan Excel was not": close the plan in Excel and run
  it again (it is safe to repeat; it starts one more cycle).

## 14. Two isolated copies (demo + dev)

Two stacks can run side by side on one host. Each one has its own containers, database, plan,
backups, clock, pause flag and lease. They never see each other's data.

| | Demo copy | Dev copy |
|---|---|---|
| Folder | git worktree `../cutover-demo`, detached at a `v*-poc-baseline` tag | this folder |
| Compose project | `cutover-demo` (the folder name) | `COMPOSE_PROJECT_NAME` in this folder's `.env` |
| Data (`/data`) | `../cutover-demo/data` | `DATA_DIR=./data-dev` |
| UI | `http://localhost:8501` | `UI_PORT=8502` → `http://localhost:8502` |
| Mail | `MAIL_PROVIDER=mock`, `DRY_RUN=true`, its own `EMAIL_SUBJECT_PREFIX` | as configured |

- `docker-compose.yml` reads three variables: `ENV_FILE` (default `.env`), `DATA_DIR` (default
  `./data`) and `UI_PORT` (default `8501`). Compose takes them from the shell or from `.env` in the
  folder where it runs. If none is set, the stack is exactly the single stack of section 1.
- The app ignores these keys and `COMPOSE_PROJECT_NAME`: Settings has `extra="ignore"`.
- **Always run compose from the copy's own folder.** Never pass `-p` by hand, and never export
  `DATA_DIR` / `UI_PORT` / `ENV_FILE` / `COMPOSE_PROJECT_NAME` in your shell. A shell value overrides
  `.env` and would point a copy at the other copy's data or port.
- Create `DATA_DIR` (and its `plan/` subfolder) before the first `up`. If it is missing, Docker
  creates it as root.
- **Mail:** only one copy may use the real mailbox. Both copies import the same plan, so they send the
  same `[CUT:<ID>]` tags. With one shared mailbox, a reply could be processed by the wrong copy.
  The demo stays on mock mail.
- **Which copy am I looking at?** The port in the address bar (8501 demo, 8502 dev). On the Status page
  (Cutover Manager) the `email_subject_prefix` setting shows the copy's own prefix. `docker ps` shows
  which project publishes which port.
- **Refresh the demo to a new tag:**
  1. Back up: `docker compose exec agent python -m cutover.tools.backup_db`.
  2. Run `docker compose down`, then `git checkout --detach <tag>`.
  3. Check `git diff <old-tag> <tag> -- .env.example` for new settings.
  4. Run `docker compose up --build -d`.

  Database migrations only go forward. Never move the demo to an *older* tag on the same data;
  restore a backup taken at that tag instead.
