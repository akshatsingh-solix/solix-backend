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
* **Home:** reps and managers see their pipeline, deals closing this quarter, overdue deals and the week's moves.
* **Sol tools (MCP):** read-only `crm_overview`, `crm_deals_search`, `crm_deal_get`, `crm_compare`, `crm_movement`, `crm_lookup`.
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
