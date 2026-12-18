# CRM (Digiprise)

MarkHub holds a copy of the Digiprise CRM: deals, companies and contacts, linked to each other and to
Radar, EchoLocate, leads and Home. Digiprise stays the system of record; MarkHub reads it and shows it.

## Getting the data in

Settings → **CRM data** → Choose file. Import in this order, so every link resolves:

1. Companies
2. Contacts (linked to companies by company id, then domain, then name)
3. Deals (linked to companies and contacts; a deal whose company is missing gets a placeholder company)

Before anything is written you see the column matching. Unmatched columns are kept on the record as
extra fields, not dropped. Re-importing the same file is safe: unchanged rows stay unchanged, changed
rows are logged as movement, and rows that disappear are marked removed (and restored if they come back).

Large files upload in chunks with retries (default limit `CRM_MAX_UPLOAD_MB`, 300 MB).

Imports run one at a time, companies first, then contacts, then deals, whatever order the files were uploaded in.
Linking runs once, after the last file. Each import saves a checkpoint after every 500 rows, and the file is also
kept (compressed) in the database, because a restart or deploy wipes the server's disk. If the server restarts mid-import, the import is
shown as *Stopped: server restarted* and continues from its checkpoint within a few minutes, or straight away
with **Resume**. **Stop** ends a running import; rows already in are kept. Rebuild links also runs in the
background and shows in the same list.

## Live connection (when the Digiprise API is ready)

Settings → **Digiprise connection** (owner only unless delegated):

| Setting | What it does |
|---|---|
| API address, sign-in, token | Pull on a schedule (ops loop). The token is stored encrypted and never shown again. |
| Field mapping (Advanced) | Digiprise field → MarkHub field, per object. Defaults match the export columns. |
| Webhook | `POST /api/integrations/digiprise/webhook`, HMAC-signed. The secret is shown once when it is made. Events are de-duplicated by event id. |
| Test / Sync now / Change log | Check the connection, pull now, see every pull and webhook. |

API records and file imports go through the same path, so switching from files to the API changes nothing
downstream. `DIGIPRISE_API_TOKEN` and `DIGIPRISE_WEBHOOK_SECRET` can be set on the server instead.
Stored secrets are encrypted with a key derived from `JWT_SECRET`: rotating that secret means re-entering them.

## Old and incomplete records

Every deal carries a quality level (complete / partial / sparse) and plain warnings. Rules that keep the
numbers honest:

* **Close date first.** Digiprise stamped the migration date (27 Mar 2025) as the stage date on old won
  deals. Won revenue is dated by the close date; a future close date on a closed deal falls back and is flagged.
* **No stage = needs review.** Left out of pipeline and won totals until a stage is set, and shown on Overview.
* **Unusually large amounts** (≥ 25M) are flagged.
* **Missing currency** is assumed USD and flagged. Missing product shows as *Not recorded*.
* Deals before the legacy cut-off date (Settings → CRM data) are marked legacy and can be filtered.

Data quality tab lists every issue with a count and a link to the deals.

## What you can see

| Tab | For |
|---|---|
| Overview | Open pipeline, weighted, won this quarter and year vs last year, win rate, overdue, stalled; monthly won / new / lost; by product, by rep; biggest deals |
| Deals | Search and filter; open a deal to edit stage, amount, close date, next step and notes (kept through re-imports, logged) |
| Movement | Pipeline waterfall (start → new → won → lost → no-opp → amount and date changes → end) and every change, by rep and product |
| Compare | Any measure by rep, product, region, type, stage or month, split by a second dimension, vs the previous period or the same period last year; CSV; save as report |
| Reports | Saved and ready-made reports |
| Companies, Contacts | Linked records, deals and Radar account |

Who sees which deals: per role and per person (all / their team / their own), Settings → CRM data and Access.

## How it connects

* **EchoLocate (G1):** open deal, existing customer, or a loss within the cooling-off days blocks automated outreach.
* **Radar routing:** the Digiprise owner wins when that person is active.
* **Leads and accounts:** the lead and account drawers show the CRM company, deals and owner.
* **Home:** reps and managers see their pipeline, deals closing this quarter, overdue deals and the week's moves; executives
  get the same card with quota pace.
* **Sol tools (MCP):** read-only `crm_overview`, `crm_deals_search`, `crm_deal_get`, `crm_compare`, `crm_movement`, `crm_lookup`,
  `crm_forecast`, `crm_quota_pace`, `crm_signals`, `crm_account_get`, `crm_contact_get`, `crm_pipeline_board`.
* **Go-live:** readiness checks CRM data is loaded and the sync is healthy.

## Accounts, companies and links

* **Company** (`crm_organizations`) groups **accounts** (`crm_companies`, one Digiprise company each: a legal entity or a
  country). One business in three countries is one company with three accounts, each with its own deals and contacts.
* **Identity:** every record keeps its MarkHub id. Digiprise IDs are in `crm_external_ids`. Every import, API pull and
  webhook goes through one resolver: it finds a record by its Digiprise ID, else by exactly one confident match (which it
  then claims), else adds it. Importing again with an ID column, or switching on the API, never duplicates records.
* **Links** (`crm_links`) say who linked what: Digiprise, a person ("you") or MarkHub ("auto", with a confidence and its
  evidence). A person's link always wins and Rebuild links never changes it. A link someone removed is not made again.
  Anything MarkHub is unsure about waits in **Needs linking** (accept, reject or pick another).
* Accounts on one domain stay separate when their country or Digiprise ID differs. Names are matched with Unicode-aware
  keys (Japanese names are kept) and legal forms are stripped only at the end. Free-mail addresses (including regional
  providers; add more in Settings) never link a person to an account.
* **Repair links** (Data and sync) fixes records imported before this: dry run first (a report, nothing written), then
  apply, and undo if needed. Every change it makes is logged in `crm_link_migrations`.

Code: `crm_model.py` (rules), `crm.py` (API and import), `crm_links.py` (identity, links, accounts, companies, repair),
`crm_sync.py` (connection), tests in `tests/test_crm.py`, `tests/test_crm_linkage.py` and `tests/test_crm_accounts_links.py`.

## Work, notifications and insights

* **Tasks** (`crm_tasks`): call, email, meeting or to-do, with a due date, priority and owner, on a deal, account or contact.
  Ticking off a call, email or meeting logs it on the timeline; Undo takes it off again.
* **Timeline** (`crm_activities`): calls, emails, meetings and notes. Deal notes are written here (older note events were
  copied in once). EchoLocate emails and replies to the record's people show on the timeline without being copied.
* **Inbox** (`crm_inbox`, `/api/admin/inbox`): each person sees only their own notifications. Kinds: deal assigned to you,
  your deal moved by someone else, @mention in a note, task due or overdue, no touch, stalled, close date passed, approval
  requested or decided, weekly quota pace, Radar intent on your account with an open deal, import or sync finished or
  failed (admins). One per person, kind and record a day. Each kind can be switched off; a daily email digest is off unless
  the person switches it on.
* **Signals** (`crm_signals`, recomputed every few minutes by the ops loop): no touch (Settings: `no_touch_days`, default
  14), close date passed, slipped twice, single-threaded, missing or unconfirmed product values, discount awaiting
  approval, stalled (more than twice the stage's median time, and at least 30 days), Radar intent and cross-sell. Each has
  a one-click action. Dismissed signals stay dismissed while the condition holds; a cleared condition removes the signal.
* **Insights:** `GET /home?persona=rep|manager|leader`, `/pace`, `/forecast` (weekly snapshots, manager's call),
  `/board?pipeline=`, `/search?q=`, `POST /query` (the Compare workspace and report builder; `/query/csv`; saved reports
  store the payload and `GET /reports/{id}/run` runs it in the reader's scope) and `/data-health`.
* **Metric integrity** (`crm_metrics.py`): every KPI is computed there. Each deal counts once; deals without a stage are
  held out; legacy deals are left out of trend KPIs; open pipeline leaves out deals whose close date has passed unless
  included; win rate is by count and by value without no-opp; product-line numbers use line values ("Unassigned" when a
  deal has none). Every answer carries a `quality` block (included, excluded by reason, assumed USD, unconfirmed lines,
  ambiguous links).

Code: `crm_work.py` (tasks, timeline, inbox, signals, upkeep), `crm_insights.py` (home, pace, forecast, board, search,
query, data health), `crm_metrics.py` (the measures). Tests: `tests/test_crm_work.py`.
