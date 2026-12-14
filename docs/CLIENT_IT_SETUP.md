# Client IT setup: SharePoint plan source (v0.26, Client Configurability 1c)

The cutover agent reads the client's cutover plan, an Excel file on SharePoint, through **Microsoft Graph**.
It signs in as an **application** (no signed-in user), and the client's IT limits it to **one SharePoint site**.
Optionally the agent writes three columns back to that file (Status, % Complete, Comments).

> **Status of this document.** No real Microsoft tenant has been used yet: everything was built and tested
> against mocks. Steps marked **(UNVERIFIED)** depend on behaviour that must be confirmed on the first real
> tenant (see "Assumptions to verify" at the end).

## What the client's IT does

1. **Create an app registration** (Microsoft Entra admin centre → App registrations → New registration).
   - Name, for example "Cutover agent".
   - Supported account types: **this organisational directory only**.
   - No redirect URI.
2. **API permission:** Microsoft Graph → **Application permissions** → **`Sites.Selected`** → Grant admin consent.
   - Do NOT add `Sites.Read.All`, `Sites.ReadWrite.All` or `Files.*.All`: they give access to every site.
3. **Grant the app the ONE site that holds the plan** (Sites.Selected gives no access until this is done).
   A SharePoint / Global administrator does this, for example with PnP PowerShell
   (`Grant-PnPAzureADAppSitePermission -AppId <client id> -DisplayName "Cutover agent" -Site <site URL>
   -Permissions Read`) or with Graph `POST /sites/{site-id}/permissions`:
   ```json
   {"roles": ["read"], "grantedToIdentities": [{"application": {"id": "<client id>", "displayName": "Cutover agent"}}]}
   ```
   - **Read** is enough when write-back stays off (the default).
   - **Write** only if the cutover team wants the agent to write Status / % Complete / Comments back, **or to
     shift the plan's schedule** (v0.28: moving the cutover start moves every planned Start/End date in the
     SharePoint plan; that needs write-back on, and therefore the write role on the site).
     Use the narrowest role that works: `write` **(UNVERIFIED: whether `write` suffices for the Excel workbook
     API, or whether some tenants need `fullcontrol`)**.
4. **Create a client secret** (app registration → Certificates & secrets → New client secret).
   - Note its **expiry date** (at most 24 months). The Admin enters it in the agent so it warns 30 days ahead.
   - Certificates are not supported yet (the design leaves room for them; on Azure a managed identity /
     federated credential is the better long-term choice).
5. **Make the agent the only writer of the plan during the cutover:** give every user other than the app
   **read-only** access to the plan file (or its library). The plan owner can still change the plan as a
   controlled change **before** the cutover starts; the agent imports every new version.
6. **Send to the cutover team, through a secure channel:**
   - the **tenant ID** (Directory ID GUID, or the tenant domain such as `contoso.onmicrosoft.com`);
   - the **client (application) ID**;
   - the **client secret value** (once; the Admin types it into a write-only field and it is never shown again);
   - the secret's **expiry date**;
   - the plan file's **direct URL**:
     `https://<tenant>.sharepoint.com/sites/<site>/<library>/<folder>/<file>.xlsx`
     (open the library in the browser, copy the file's path; **not** a "Copy link" sharing link such as
     `/:x:/s/...` and nothing after a `?`).

## Network

The agent contacts only `https://login.microsoftonline.com` (sign-in) and `https://graph.microsoft.com`, plus,
for downloads only, the exact SharePoint host of the plan URL (Graph redirects file downloads there; no sign-in
token is sent to it). Public Microsoft cloud only: sovereign clouds (GCC High, DoD, China) use other hosts and
are out of scope.

## What is done in the agent (v0.27: separation of duties)

Admin (client IT), **Admin tab**:

1. **Microsoft connection:** tenant ID, client ID, client secret (write-only), expiry date → **Test connection**.
   The Admin tab also shows the plan source **read-only** (source, location, last read, result, external-change
   flag) to check connectivity; the Admin cannot change it.

Cutover Manager, **Production Cutover page** (the Cutover Manager cannot open the Admin tab):

2. **Plan source:** SharePoint → file URL → **Test source** (reads the file, imports nothing; shows tasks found
   and how many would be added / marked removed) → type `CHANGE PLAN` if tasks exist → **Save**.
3. **Write-back** (optional, off by default): type `ENABLE WRITEBACK` → **Turn write-back on**.
4. **Schedule shift** (v0.28, before the cutover starts): Production Cutover → **Cutover start and schedule**.
   On SharePoint a plan with dates can only be shifted with **write-back on** (so the site grant must be
   **write**, see step 3 above). The shift is always ONE conditional upload of the whole workbook (whatever
   `PLAN_WRITEBACK_MODE` says) that may change only the four date/time columns of Task-ID rows. The agent
   refuses the shift when the workbook holds charts, drawings, images or pivot tables (openpyxl would drop them)
   or when a re-save would change data validations, conditional formats, merged ranges, defined names, sheet
   protection or hidden sheets. Keep the plan workbook free of those features if the schedule may need to move.

## Assumptions to verify on the first real tenant

1. With `Sites.Selected` plus a per-site grant, app-only tokens can call `/sites/{host}:/sites/{site}`,
   `/sites/{id}/drives`, `/drives/{id}/root:/{path}`, item metadata and `/content`.
2. The browser path URL of the file maps reliably to site → document library (matched by the library's
   `webUrl`) → item path. Sharing-link URLs are refused in 1c.
3. `GET …/content` answers 302 with a pre-authenticated download URL on **the same `{tenant}.sharepoint.com`
   host** as the plan URL, usable without an Authorization header. **A real tenant may redirect to another host**
   (for example a different SharePoint or CDN host); the agent would then refuse the download ("not an allowed
   Microsoft host") and the allow-list rule must be revisited.
4. `cTag` changes exactly when the content changes; `eTag` also changes on metadata-only edits.
5. `PUT …/content` honours `If-Match` with **412** under `Sites.Selected` write, and returns **423** while a user
   has the file open for editing.
6. The Excel **workbook API** (create session, range PATCH) works with **app-only** tokens under `Sites.Selected`.
   This has historically been limited; if it does not work, set `PLAN_WRITEBACK_MODE=upload` (fallback: edit a
   copy and conditional upload; it re-saves the workbook and may drop charts, images, data validation or
   conditional formatting).
7. A value sent to the range API with a leading apostrophe (`'=…`) is stored as literal text (Excel's rule), so
   an agent comment starting with `=`, `+`, `-` or `@` never becomes a formula.
8. After a workbook-API write SharePoint may change the eTag/cTag again later (autosave); the agent then relies on
   `lastModifiedBy.application.id` being its own client ID to recognise its own write.
9. 429 / 503 carry `Retry-After`; tokens live about 60–90 minutes.
10. The range PATCH is not conditional on the eTag by itself: the agent checks the eTag immediately before the
    session, leaving a short window in which a person's save could interleave (the next poll then imports it as an
    external change).
11. **Schedule shift (v0.28):** a `PUT …/content` with `If-Match` replaces the file all-or-nothing (never a half
    written file); a workbook re-saved by openpyxl opens in Excel Online with its date cells shown as dates; a
    download right after the PUT returns the new bytes (the agent verifies by reading back, and raises a blocking
    alarm otherwise); the `write` site role is enough for the PUT. All UNVERIFIED without a real tenant.