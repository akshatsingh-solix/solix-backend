# MarkHub Sales CRM v2: build spec

Status: approved for build (Dec 2026). This is the contract every build step follows.
If code and this spec disagree, fix the code. If the spec is wrong, change the spec in the same commit and say why.

## 0. Goals (the owner's brief)

1. A CRM that helps reps, sales managers and leadership:
   - see how things are moving;
   - get insights;
   - get notified inside MarkHub;
   - know their deals, contacts and leads.
2. Create companies; link contacts to companies; create deals on a company with a linked contact.
3. A company that operates in several geographies has **several accounts** under the same company, each with its own deals and contacts.
4. A deal can have **multiple products**. Reps **must** enter a value per product. The deal total is the sum.
5. **Weighted value**: as a deal moves through the stages, its weighted value grows by a stage percentage of the total. The percentage can be tuned per **product line** and per **rep**.
6. **Fix linkage** between deals, companies and contacts, including the data already imported from Digiprise.
7. **Fix product tagging** of the imported deals. Many have no product line or a wrong one, and many carry several products in one field. The same capability is used when a new deal is created.
8. MarkHub must be **ready to connect Digiprise later** with no duplicates, no lost changes and no overwrite fights. Switching it on is configuration, not code.
9. Fix the verified issues in `/home/user/MarkHub-how-it-works.md` §7.
10. The UI takes its look and operating model from the reference apps:
    - **Pyrova**: quota cards, stage %, board with undo, deal panel, forecast, quote approvals, follow-ups, account health;
    - **Clozly**: rep worklist, contact workspace, timeline, product × qty;
    - **Sylva**: spaces per business unit, next best move, report builder;
    - **Solvik**: customer page, weighted funnel;
    - **Selvar**: quota pace, coverage, Copilot signals with one-click actions, "deals that need you", notification bell.

Evidence of today's defects (reproduction tests): `/tmp/claude-0/s/999354947863/scratchpad/crm/test_linkage_repro.py` (29/30 fail) and `test_digiprise_contract.py` (7/7 fail). Port both into `tests/` as real tests, adjusted to the new model, and make them pass.
Design notes from the audit: `/tmp/claude-0/s/999354947863/scratchpad/design/{linkage,digiprise_ready,ux_gap}.json`.

## 1. Vocabulary and hierarchy

| UI word | Collection | Meaning | Digiprise equivalent |
|---|---|---|---|
| **Company** | `crm_organizations` (new) | The parent organisation or group, e.g. "Acme Group". Optional for an account. | none (MarkHub-only) |
| **Account** | `crm_companies` (kept, so Radar/EchoLocate/leads links keep working) | One operating unit of a company: a legal entity, geography or business unit. Has country, region, owner, segment, pipeline. | Digiprise *company* (companyId) |
| **Contact** | `crm_contacts` | A person, belonging to one account at a time (history kept). | contact (contactId) |
| **Deal** | `crm_deals` | Belongs to exactly one account. Has 1..n product lines, a primary contact, and contact roles. | deal (dealId, accountId = companyId) |

- Every account may have `organization_id`. Rollups run at both levels: the company page shows all its accounts and their deals and contacts, by geography.
- Creating "a new account in another geography for an existing company" is a first-class flow.
- Existing `crm_companies` documents become accounts in place (same `id`). Placeholders created from deals become accounts with `placeholder: true` and go to the review queue.
- The migration creates an organisation for every set of accounts that clearly belong together:
  - same normalised name across countries;
  - or same registrable domain with different country/external id.

  Confident groupings (≥0.9) are applied automatically. The rest are suggested.

## 2. Identity and links (fixes linkage defects L1–L11)

- **Every record keeps its MarkHub `id` (uuid4) forever.** Fuzzy keys (`mk:`/`dom:`/`name:`/`email:`/`np:`) become `fingerprints: [..]`, used only to find candidates and never as identity.
- **`crm_external_ids`**: `{obj, system:"digiprise", external_id, markhub_id, claimed_at, claimed_by: import|sync|manual|push_ack}`, unique on `(obj, system, external_id)`.
- **`origin`** on every record: `digiprise_csv | digiprise_api | markhub`.
- **Resolver**, one function used by CSV, API and webhook. For each incoming record:
  1. look up by external id;
  2. else find a fingerprint candidate. If there is exactly one confident candidate, claim it (write the external id, log the claim);
  3. else insert.

  Re-importing with an ID column, or turning on the API, therefore **never duplicates**.
- **`crm_links`**: `{id, kind: deal_account|deal_contact|contact_account|account_org, from:{obj,id}, to:{obj,id}, role, primary:bool, origin: digiprise|manual|auto, confidence 0..1, evidence:[..], pinned:bool, status: active|suggested|rejected, created_by, at}`.
  - Precedence: pinned manual > Digiprise association > auto ≥ 0.9. Anything else is `suggested` and goes to the **Needs linking** queue.
  - `relink()` may only add or update `auto` links. It never overrides pinned or Digiprise links and never re-proposes a rejected suggestion for the same evidence.
  - Denormalised caches stay for readers: `deal.company_id` (= account id), `deal.contact_ids`, `deal.primary_contact_id`, `contact.company_id`, `company.organization_id`. They are rebuilt from active links.
- **Matching rules:**
  - Company key uses Unicode NFKC and strips legal suffixes only at the end. It is never empty: fall back to the normalised raw name, so Japanese names are kept.
  - Domains use registrable-domain logic (public suffix aware; e.g. `co.uk`, `com.au`) with an extended free-mail list, including regional providers.
  - Multi-entity: same domain + different country or different external id → different accounts.
  - Deal→contacts: split on `; , /` and newlines; case-insensitive; same account preferred; deleted or `in_source:false` contacts excluded; stale auto links removed.
  - A deal's match fingerprint must not depend only on a company name that can be re-spelled. Use the external id when present, else `(normalised name, created_date, amount bucket)` plus the account. Ambiguous matches go to review, never to a silent split. Row order must not drive matching.
  - Duplicate rows in one file merge field-by-field. Counts must be truthful.
- **Repair job for the already-imported data** (`POST /api/admin/crm/repair/links`, dry-run by default; also runs once automatically as a migration with `dry_run=false` only when the owner clicks Apply):
  1. back-fill `origin` and fingerprints;
  2. split collapsed accounts;
  3. re-key empty or colliding keys;
  4. build `crm_links` with confidence and evidence;
  5. merge placeholders at ≥0.9 confidence;
  6. re-link deal contacts;
  7. group accounts into organisations;
  8. write a before/after report;
  9. log every change in `crm_link_migrations` so the run can be **undone** (`POST /repair/links/{run_id}/undo`).
- **UI tools:** link chips everywhere with a "linked by" badge (Digiprise / you / auto 82%); Change account; Link/unlink contact; set roles and primary; Merge accounts; Merge contacts; Group under company; the Needs linking queue (accept / reject / pick another, keyboard triage).

## 3. Products and product lines (fixes the product-tagging defect)

- **`crm_products`** catalogue: `{id, name, family (product line), aliases[], list_price?, unit, active}`. Seed it from `crm_model.PRODUCT_FAMILIES` and every distinct product value seen in imported deals. Admins edit it (Settings → CRM → Products and product lines).
- **Product lines are the families**: Archiving, Application retirement, Enterprise AI, Data management, Services, Emagia, Add-ons, Other. Admins can add more.
- **Deal line items**: `deal.lines = [{id, product_id, product, family, qty, unit_price, discount_pct, value, currency, value_usd, fx_rate, fx_at, term_months?, confirmed: bool, source: manual|inferred|digiprise, confidence?, evidence?}]`.
  - `value = qty*unit_price*(1-discount_pct/100)`, or a flat value when qty/unit are blank.
  - `deal.amount = Σ line.value_usd`. When a deal has lines, the amount cannot be edited directly.
  - Store `amount_source: "lines" | "legacy"`.
- **Mandate:** a deal cannot be created, or moved to a stage at or beyond the pipeline's `require_lines_from` (default `qualified`), unless it has ≥1 line and every line has a product and a value > 0. This is enforced in the API (422 with a clear message and `code: "lines_required"`) and the UI shows the line-items dialog. Imported legacy deals are exempt until someone edits them. Then the rule applies, and the UI shows "Add product values" as a signal.
- **Product inference** (used by the repair job and by "suggest products" on new deals):
  1. Parse the products field with every separator (`; , / | + &`, " and ", newlines). Match each token against catalogue names and aliases, case- and punctuation-insensitive, with fuzzy fallback (token set ratio ≥ 0.85).
  2. Also scan deal name, description, notes, details/extra source columns and the pipeline (VVP and Japan pipelines may imply families). Each match carries evidence and a confidence: products field exact 0.95, alias 0.9, fuzzy 0.75, name/notes keyword 0.6.
  3. Produce proposed lines. When the import had one amount and several products:
     - split by catalogue list-price ratio when every product has a list price;
     - otherwise split evenly.

     Mark the lines `confirmed:false, source:"inferred"`.
  4. Lines ≥0.9 with an unambiguous single product are applied automatically (still `confirmed:false` for value splits on multi-product deals). Everything else goes to the **Needs product lines** queue, where the deal owner or an admin accepts, edits values or rejects. Accepting sets `confirmed:true`.
  5. Repair endpoint: `POST /api/admin/crm/repair/products` (dry run → report; apply; undo via `crm_link_migrations`-style log `crm_product_migrations`).
- Analytics by product line uses line values. The even split in today's analytics is removed. Deals still without lines show under "Unassigned".

## 4. Pipelines, stages and weighted value

- **`crm_pipelines`**: `{id, key: commercial|vvp|japan, name, digiprise_id: 7|8|9, stages:[{key, label, order, group: open|won|lost|no_opp, pct, forecast_category_default, digiprise_stage_id?, digiprise_names:[]}], require_lines_from, open_cap: 0.95, rep_factor_mode: off|manual|learned, active}`.
  - Seed all three pipelines from today's `crm_model.STAGES` (same keys; "stalled" becomes a flag, not a stage). Existing deals map by their `pipeline` text (Commercial default).
  - Stage % are editable per pipeline in Settings.
- **Weighting rule (explainable):**
  - `line_weighted = value_usd × min(open_cap, pct(pipeline, stage, family) × rep_factor(owner, family))` for open deals. Won = 100%, lost/no_opp = 0%.
  - `pct(pipeline, stage, family)` = the product-line override for that stage if set (`crm_weighting.family_overrides[pipeline][family][stage]`), else the pipeline stage %.
  - `rep_factor`:
    - `off` → 1.0;
    - `manual` → the admin-set factor per rep, optionally per family;
    - `learned` → `1 + (rep_win_rate/team_win_rate − 1) × n/(n+20)`, where n = the rep's closed deals in the last 24 months, clamped to 0.75–1.25 and recomputed nightly.

    Default mode is `manual`, with every factor at 1.0.
  - `deal.weighted_amount = Σ line_weighted`. Store `deal.weighting = {lines:[{line_id, pct, rep_factor, weighted}], rule_version}` so the UI can show the breakdown ("Pricing 75% × Services override 80% × rep 1.05").
  - Moving backward lowers the value; skipping stages jumps it. Line edits recompute. Currency: convert at change time, store `fx_rate` and `fx_at` (static table in settings, editable; USD base).
  - Deal `probability` = weighted/amount, kept for back-compat.
- **Worked example** (Commercial; Archiving line $100k, Services line $50k with a Services override of 40% at presentation and 80% at pricing; rep factor 1.0):

  | Stage | Archiving | Services | Weighted |
  |---|---|---|---|
  | Qualified (20%) | 20k | 10k | 30k |
  | Presentation (30% / 40%) | 30k | 20k | 50k |
  | Pricing (75% / 80%) | 75k | 40k | 115k |
  | Contract (90%) | 90k | 45k | 135k |
  | Won | 100k | 50k | 150k |
- **Forecast category** per deal: `commit | best_case | pipeline | omitted`. It defaults from the stage and the rep can set it. Changes are events.
- **Movement events:** every change to stage, amount, lines, close date, owner, forecast category or weighting writes a `crm_deal_events` row carrying `weighted_before/after` and `amount_before/after`. The weighted waterfall for a period:
  - start → new → advanced → value up → value down → slipped (close date moved out of period) → won → lost → end;
  - it must reconcile exactly (there is a test).

## 5. Work management, insights, notifications

- **`crm_tasks`** `{id, type: call|email|meeting|todo, title, due_at, priority: high|medium|low, status: open|done, done_at, owner_email, deal_id?, company_id?, contact_id?, created_by, notes}`.
- **`crm_activities`** `{id, type: call|email|meeting|note|stage|system, at, by, deal_id?, company_id?, contact_id?, text, outcome?, duration_min?}`.
  - Notes move here; the deal note bug is fixed.
  - Meetings booked from the calendar land on the timeline.
  - EchoLocate emails and replies for linked contacts appear on the timeline (read-through).
- **Quotas:** `crm_quotas` `{id, owner_email, period: "2026-Q4", amount_usd, family?}`, plus team quota = Σ. Edited in Settings → CRM → Quotas.
- **Insights endpoints** (scoped by own/team/all as today):
  - **home per persona** (rep "My day", manager "Team", leadership "Overview"): won vs quota, pace, needed per week, commit, best case, weighted, coverage, win rate, cycle, avg deal, stage conversion, leaderboard, closing this month, deals that need you;
  - **forecast**: by month, by rep, by product line; weekly forecast snapshots;
  - **movement** (the weighted waterfall);
  - **board**;
  - **reports**: measure × grouping × period, CSV.
- **Signals** (rule-based, computed in the ops loop, stored in `crm_signals` with open/done/dismissed):
  - no touch in N days (default 14);
  - close date passed;
  - slipped twice;
  - single-threaded (≤1 contact) at or beyond presentation;
  - missing product values;
  - unconfirmed inferred lines;
  - discount above the threshold awaiting approval;
  - stalled beyond the pipeline median;
  - Radar intent on an account with an open deal (opportunity);
  - product_fit cross-sell for customers (opportunity).

  Each signal has a one-click action.
- **Notifications** (`crm_inbox`; do not reuse `db.notifications`, which holds lead emails): `{id, user_email, kind, title, body, link, entity:{obj,id}, at, read_at, dedupe_key}`.
  - Kinds: deal assigned to you; your deal moved by someone else; mention in a note (@email); task due today / overdue; deal stalled / no touch; close date passed; approval requested / decided; quota pace warning (weekly); Radar signal on your account with an open deal; import or sync finished or failed (admins).
  - Per-user preferences `{kind: on|off}`. Dedupe by `dedupe_key` per day.
  - Delivery is polling `GET /api/admin/inbox?since=` every 30 s while the tab is visible, plus a count endpoint. Optional daily email digest via the existing emailer, off by default.
- **Approvals:** a line discount above `approval_discount_pct` (default 15) sets `deal.approval = {status: pending|approved|rejected, requested_by, approver, at, note}`. It notifies the rep's manager, from `reports_to`. The deal cannot move to `contract` or `won` while pending.
- **Copilot (Sol):** add tools to `markhub_tools.py`: `crm_forecast`, `crm_quota_pace`, `crm_signals`, `crm_account_get`, `crm_contact_get`, `crm_pipeline_board`. All read-only, scoped, routed by the existing semantic router. Add router golden cases. The CRM home has an "Ask about the numbers" box that uses the existing staff assistant/MCP path if available; otherwise show answers from those tools.

## 6. Digiprise readiness (connection is config, not code)

- **One connection config** (`settings.digiprise_connection`): base_url, token, webhook secret, pull settings and push settings. Drop the separate Integrations `digiprise_url` and `DIGIPRISE_TOKEN` path; keep reading the old env vars as fallbacks with a deprecation note. One Settings card.
- **Mode:** `off | shadow | pull | two_way`.
  - **Shadow** pulls and diffs without writing. It produces a reconciliation report: matched by id, matched by fingerprint (to claim), Digiprise-only, MarkHub-only, field conflicts.
  - **First connect runbook:** connect → test → shadow → review the report → **claim** (writes external ids onto CSV records) → pull → two_way.
- **Field map** for Digiprise-native names (camelCase API fields):
  - deals: `dealId, opportunityName, accountId, pipelineId, stageId, amount, probability, closeDate, opportunityOwner/ownerId, sourceId/sourceName, notes, createdDate, modifiedDate`;
  - companies: `companyId, companyName, domainName, industry, city, phoneNumber, ownerUserId`;
  - contacts: `contactId, firstName, lastName, email, companyName, companyId?, contactOwner, leadSource, leadStatus`.

  Plus today's CSV aliases. An admin-editable field-mapping UI covers extra fields.
- **Reference maps:** pipelines (7/8/9) and stages (stageId → MarkHub stage key), owners (`crm_owner_map`: USERID/name → MarkHub email), lead sources. They are seeded from the CSV values now, editable, and auto-filled by `test`/shadow.
- **Pull:** watermark = max(Digiprise `modifiedDate`) seen, not the local clock.
  - On a page-cap hit or error: do not advance, report `partial: true`, and resume from a cursor.
  - Retry with backoff on 429/5xx and honour Retry-After.
  - Runs as its own background task with a lock, never inline in the ops loop or an HTTP request. "Sync now" queues it.
- **Webhook:**
  - verify;
  - ingest;
  - then record dedupe (dedupe only after success; failures return 5xx so Digiprise retries);
  - deletes resolve through `crm_external_ids`, mark `in_source:false`, write `removed` events;
  - incremental relink of the touched records only.
- **Push** (two_way): per-object adapters (company, contact, deal create/update; contact anonymise on erasure by contactId) through the ops outbox.
  - Idempotency key = `markhub_id:version`. `version` is incremented on every change, so a second edit in the same minute is not dropped.
  - Retry with backoff, dead-letter after retries, a replay button.
  - On create success the returned Digiprise id is written to `crm_external_ids` (`push_ack`), so the echo never duplicates.
  - Field ownership:
    - Digiprise-owned: name, stage, pipeline, owner, close date, amount when the deal has no lines;
    - MarkHub-owned: lines, weighting, tasks, activities, contact roles, organisations, signals.

    MarkHub pushes a deal's line summary into Digiprise `notes` or a mapped custom field when configured; amount = Σ lines.
  - Conflicts: per field, last writer by timestamp (Digiprise `modifiedDate` vs the MarkHub edit time, to the second). Ties go to the field's owner. Conflicts are logged and visible in Data and sync.
- **Other Digiprise touchpoints** go through the same outbox and config: MQL promotion (lead.upserted), Radar owner assignment, EchoLocate replies, suppression, erasure.
- **Storage purge:** remove the hard-coded one-time `crm_purge_2026_12_17` drop. Replace it with an explicit, owner-only, confirmed purge (Settings → Storage already has one). Startup must never drop data.
- **Health:** a sync health card (mode, last pull, lag per object, partial flag, outbox depth, dead letters, last webhook, conflicts). go-live checks use the single config.
- **Contract test suite** `tests/test_digiprise_contract.py` against a fake Digiprise (paging, cursors, 429, webhook, echo of creates) must pass. Port the scratch test.

## 7. API (all under `/api/admin/crm`, existing auth and scope rules; writes need `crm` edit)

Existing endpoints stay working; extend them where noted. New endpoints:

- **Organisations:** `GET/POST /organizations`, `GET/PATCH /organizations/{id}`, `POST /organizations/{id}/accounts` (create an account in a geography), `POST /organizations/merge`.
- **Accounts:** `POST /companies`, `PATCH /companies/{id}`, `POST /companies/merge` (`{keep_id, merge_ids}`), `GET /companies/{id}` (extended: organisation, sibling accounts, contacts with roles, deals, tasks, activities, health, links with origin).
- **Contacts:** `POST /contacts`, `PATCH /contacts/{id}` (incl. move account), `GET /contacts/{id}` (now scoped), `POST /contacts/merge`.
- **Deals:**
  - `POST /deals` (requires `company_id`, `primary_contact_id`, `pipeline`, `stage`, `lines[]` unless the stage is before `require_lines_from`);
  - `PATCH /deals/{id}` (stage, lines, close_date, owner, forecast_category, next_step, primary contact, contact roles);
  - `POST /deals/{id}/lines`, `PATCH/DELETE /deals/{id}/lines/{line_id}`;
  - `POST /deals/{id}/move` (`{stage}` → returns the weighted delta; used by the board);
  - `POST /deals/{id}/approval` (`request|approve|reject`).
- **Links:** `GET /links?entity=` (with origin, confidence, evidence), `POST /links`, `PATCH /links/{id}` (pin/unpin, role, primary), `DELETE /links/{id}`, `GET /review/links` (the Needs linking queue), `POST /review/links/{id}` (`accept|reject|pick`).
- **Products:** `GET/POST/PATCH /products`, `POST /products/suggest` (`{name, text, pipeline}` → proposed lines), `GET /review/products` (the Needs product lines queue), `POST /review/products/{deal_id}` (`accept` with values / `reject`).
- **Repair:** `POST /repair/links`, `POST /repair/products` (`{dry_run}`), `GET /repair/runs`, `POST /repair/runs/{id}/undo`.
- **Pipelines and weighting:** `GET/PUT /pipelines`, `GET/PUT /weighting` (family overrides, rep factors, mode), `GET/PUT /quotas`.
- **Work:** `GET/POST /tasks`, `PATCH/DELETE /tasks/{id}`, `GET/POST /activities`.
- **Insights:** `GET /home?persona=rep|manager|leader&period=`, `GET /forecast`, `GET /movement` (extended with the weighted waterfall), `GET /board?pipeline=`, `GET /signals`, `PATCH /signals/{id}` (done/dismiss), `GET /search?q=` (global: deals, accounts, companies, contacts).
- **Inbox** (prefix `/api/admin/inbox`, any admin user, own items only): `GET /` (`?since&unread`), `GET /count`, `POST /read` (`{ids|all}`), `GET/PUT /prefs`.
- **Sync** (existing `/crm/connection*`, extended): mode, shadow report `GET /crm/connection/reconcile`, claim `POST /crm/connection/claim`, maps `GET/PUT /crm/connection/maps`, `GET /crm/connection/health`, dead letters `GET` and `POST .../replay`.

Every write: records events and activities, bumps `version`, enqueues a Digiprise push when mode is two_way, invalidates the CRM cache, and notifies per §5. Scope checks apply to every read by id (fixes the contact/lookup leak).

## 8. UI (Website/frontend, admin)

The full layout is in `/tmp/claude-0/s/999354947863/scratchpad/design/ux_gap.json` (sections 3.x).

- **Navigation:** group "Sales CRM" with Home · Pipeline · Accounts · Contacts · Tasks · Activity · Reports · Data & sync (admins).
- **Real routes:** `/admin/crm/deals/:id`, `/admin/crm/accounts/:id`, `/admin/crm/companies/:id`, `/admin/crm/contacts/:id`. Drawers stay as a quick look.
- **Header on every CRM screen:** pipeline switcher (All / Commercial / VVP / Japan), period, global search, **notification bell with count** (global, in AdminLayout), and "+ New" (deal, company, account, contact, task).
- **Home:**
  - Rep "My day" (Clozly/Pyrova/Selvar): quota pace bar, KPI cards with deltas and sparklines, Today tasks with Undo, Deals that need you (signals with one-click actions), closing this month, new for you.
  - Manager "Team": rep table with attainment, forecast tab, coaching, stage conversion.
  - Leadership "Overview": bookings vs target with pace, coverage, weighted forecast, revenue vs target chart, pipeline by stage per pipeline, bookings by product line and region, movement waterfall, leaderboard, top deals with risk, customer health.
- **Pipeline:**
  - **Board** (drag between stages, optimistic, an Undo toast showing the weighted delta, Won/Lost drop zones with a reason dialog, the line-items dialog when lines are required, keyboard moves, owner avatar filters, product-line filter);
  - **List** (inline edit, bulk);
  - **Forecast** (commit / best case / weighted / left to target, by month, by rep, by product line).
- **Deal workspace:** header with amount and weighted; a clickable **stage stepper** with %; a product lines table with per-line weighted and a breakdown tooltip; people with roles and primary; account and company card; timeline; tasks; buying checklist (MEDDIC fields); approval banner; Digiprise sync pill.
- **Company page** (organisation): its accounts by geography (map or list), totals and rollups, all deals and contacts, + New account in another geography.
- **Account page:** KPIs, deals, contacts, tasks, timeline, health, link tools, merge.
- **Contact page** (Clozly-style): header, quick actions (log call/email/meeting, task), deals with roles, timeline.
- **Create flows** (modal or wizard, with duplicate warnings via `/search`):
  - new company;
  - new account (pick company or create; geography required);
  - new contact (pick account);
  - new deal (pick account → primary contact (pick or create inline) → pipeline/stage → **product lines with values**, with "Suggest products" from name/notes → close date and owner).
- **Tasks** list and week calendar with "Book a meeting" linked to deal/contact. **Activity** feed plus insights (by person, by type).
- **Reports** builder: measure × group × period, chart plus table, CSV, save and share; Movement/Compare become templates.
- **Data and sync:** Needs linking queue, Needs product lines queue, repair runs (dry run → apply → undo), data quality, imports, Digiprise connection (single card: mode, maps, field mapping, shadow report, claim, health, dead letters).
- **Settings → CRM:** pipelines and stage %, product catalogue and product lines, product-line overrides, rep factors and mode, quotas, approval threshold, signal thresholds, notification preferences (per user).
- **Look:** reuse `theme.jsx`/`kit.jsx` (glass panels, KPI tiles, sparklines, count-up, recharts, sonner toasts with action). Add the shared pieces: StageStepper, KpiCard with delta and sparkline, PaceBar (won/commit/best/gap with a pace marker), UndoToast helper, AvatarStack, Chip with confidence, EmptyState. Support light and dark.
- Frontend has no unit tests; `CI=false yarn build` must pass with no new warnings.

## 9. Non-CRM fixes

Fix every **High** and **Medium** item in `/home/user/MarkHub-how-it-works.md` §7, plus the security Lows (regex injection, CSV formula injection, CORS default with credentials, login timing). Each fix gets a test where testable. Items that need an owner decision get a safe default and a note in the PR description instead of being skipped.

## 10. Definition of done

- `pytest -q` is fully green, with new tests for: identity/claim, links and review, the repair jobs (dry run / apply / undo), product inference and the line mandate, weighting (including the worked example), waterfall reconciliation, tasks/inbox/signals, approvals, scope on every by-id read, the Digiprise contract suite, and the non-CRM fixes.
- Frontend `CI=false yarn build` passes.
- `docs/crm.md`, `docs/GO-LIVE.md` (Digiprise runbook) and `.env.example` are updated.
- Nothing destroys data at startup.

## 11. The real Digiprise export (16 Dec 2026) and metric integrity

The owner supplied a fresh export: `/tmp/claude-0/s/999354947863/scratchpad/dpdata/raw/` (Company, Contact and Deal CSVs).

**DATA SAFETY:** both repos are public.
- Never commit these files, or any value taken from them: names, emails, phones, company names, domains, deal names, amounts, notes.
- Test fixtures must be synthetic: invented names that reproduce the *patterns*.
- Report findings in aggregate (counts and percentages only).
- Load the real files only locally (mongomock or a local mongod) for validation.

Facts from profiling. The build must handle all of these:

**Deals** (2,808 rows, 158 cols, multi-line Notes fields)
- **No Deal ID and no Company ID.** The company is the text column `Associated Company` (96% filled). The contact is the text column `contact`, only 24% filled and sometimes junk like ".".
- `Number of Associated Contacts` and `Number of Associated Line Items` exist, but the associations themselves are not exported.
- **Pipeline** values: `S` (2,730; this is the main/Commercial pipeline), `VVP` (69), `Partner Pursuits` (8), and blank (1). Pipelines are data driven:
  - seed `commercial` (aliases "S", "Commercial", "Sales", digiprise_id 7), `vvp` (8), `japan` (9) and `partner_pursuits`;
  - any unknown pipeline value creates an inactive pipeline that an admin maps.
- **Stages** use today's labels; the column names show HubSpot-style "(S)" suffixes, e.g. `Date entered "Closed Won (S)"`. Map stage names case- and suffix-insensitively. `Date entered current stage` and `Time in current stage` exist: use them for days-in-stage.
- **Amounts:**
  - `Total Amount` (100%), `Amount in company currency` (88%) and `Currency Code`. Currency is blank on 95%: treat blank as USD and flag it.
  - The deal is split by type into `LicenseAmount` (85%), `ServiceAmount` (87%) and `SupportAmount` (82%).
  - The per-product licence columns are essentially empty.
  - Also `Weighted amount`, `Forecast amount`, `Deal probability`, `AnnualRecurringRevenue` and `Term (Months)`.
- **Products:** `Product(s)` is 90% filled, with 47 distinct product tokens. 187 deals list several products in one `;`-separated field (up to 13).
  - Product inference must use these tokens (seed every one into the catalogue with its family).
  - It must use the License/Service/Support split as the first source of value split: service products such as Services, CDP PS Services, Training, Solix Academy, Managed Services, AI PS Services and Migration services get ServiceAmount; licence products share LicenseAmount by list-price ratio else evenly; SupportAmount becomes a "Support" line in the family of the main licence product.
  - Lines whose total does not equal Total Amount are flagged, and inferred lines stay `confirmed:false`.
- **Forecast category** values: Closed Won/Closed won (case), Closed No Opp, Pipeline, Closed Lost, Upside, Probable, Not forecasted, Committed. Map these to commit / best_case / pipeline / omitted (Committed→commit, Probable→best_case, Upside→best_case, Pipeline→pipeline, Not forecasted→omitted).
- **DealType** (Net New Prospect, Existing Customer: Services Only / Upsell-Cross-sell / Renewal, plus junk values) becomes a normalised `deal_type`. Junk values are flagged for review.
- Other useful fields: `Deal Region`, `Country/Region`, `Account Owner` vs `Deal Owner`, `ClosingRep`, `Notes`, `Notes From DigiPrise`, `Next step`, MEDDIC fields, `PrimaryDealSource`, `Competition`, `No Opp Reason`, `LastModifiedDate`.
- 18 duplicate deal names.

**Companies** (93,188 rows)
- No Company ID column. `Owner User Id` (66%) is the Digiprise USERID: seed the owner map from it together with `Company owner`.
- 3,570 duplicate company names and 2,077 duplicate domains, so name-only matching of deals to companies is often ambiguous. Use the resolver's scoring (country/region, owner, `associateddeals`/`open_deals` counts, closed-won amount, domain) to choose between candidates. Anything below 0.9 confidence goes to Needs linking.
- `Type`, `Lifecycle Stage`, `Is Named Account?`, `Health Status`, `Next Renewal Date`, `Total Revenue` and `closedwonamount` feed account health and renewals.

**Contacts** (100,000 rows, exactly)
- The file may have been cut at an export limit. Detect and warn when a file holds exactly 100,000 rows.
- `Contact ID` (100%) is the Digiprise contactId: use it as the external id.
- `Company name` is 85% filled, and 70% of those match the company file.
- `company_domain` and `hs_email_domain` are present. `associateddeals` is a count.
- `IS_DELETED` is present, and `Active` matters.

**Metric integrity** (leadership has been misled by wrong numbers). Every KPI must be computed by one shared metrics module, and every KPI response carries a `quality` block: `{included, excluded:{reason:count}, assumed_usd, unconfirmed_lines, ambiguous_links}`. The UI shows it as a small "based on N deals · M excluded" note with a drill-down. Rules:
- Count each deal once (dedupe by external id or claim). Legacy deals before the cut-off are excluded from trend KPIs but kept in history.
- Won or lost in a period uses `closed_on`: the actual close date, else the date entered Closed Won/Lost, else the stage date, never a future date. Open pipeline excludes past-dated deals unless the user includes them, and they are flagged as overdue.
- Amounts use USD-converted line values when lines exist, else Amount in company currency converted, else Total Amount (flagged).
- Win rate = won / (won + lost) by count and by value. No-opp is excluded from win rate and shown separately.
- Product-line metrics use line values. Deals without lines are "Unassigned", never split evenly.
- Pipelines are reported separately and together; Partner Pursuits can be excluded with a toggle.
- Owner metrics resolve owners through the owner map. Deactivated owners are shown as such.
- A **Data health** page shows completeness and link quality: % deals with a confirmed account, % with a contact, % with confirmed product lines, currency-assumed count, ambiguous links, duplicates. Each figure has a "fix" queue link.

**Real-data validation** (local only): load the three real files through the real import path into an in-memory database. Run link repair and product repair. Produce `/tmp/claude-0/s/999354947863/scratchpad/dpdata/report.md` containing aggregate before/after link quality, product tagging coverage, KPI totals with old vs new logic and their differences, and the queue sizes. Use it to tune thresholds. Commit only the code and threshold changes, never the data.

## 12. Compare workspace (comparison windows and tabs)

A dedicated **Compare** area in the CRM. It is the reporting workbench for filtering, sorting, date ranges and building reports.
- **Up to 4 side-by-side panes** (tabs on narrow screens). Each pane has its own filter set:
  - date range with presets (this/last month, quarter, half, year, YTD, custom; date basis created / close / closed_on / stage-entered);
  - pipeline, stage group, owner/team, region/country, product line/product, deal type, source, forecast category, account segment, amount range, data-quality filter (confirmed only / include flagged).
- Panes can be "period vs previous period", "vs same period last year", "rep vs rep", "product line vs product line", "region vs region", or fully custom.
- **Measures:** count, amount, weighted, won, lost, win rate, average deal, cycle days, pipeline created, conversion between two stages, slipped, coverage. Grouping by any dimension, with an optional split.
- **Output:** a chart (bar/line/stacked/funnel/waterfall) plus a sortable table with deltas (absolute and %) between panes, highlighting significant changes. Row drill-down opens the matching deal list (filters carried over), and deal lists are sortable and filterable on every column.
- **Save as report** (name, shared or private, schedule an optional weekly email digest), export CSV/XLSX, a shareable URL (state in the query string), duplicate pane, reset.
- **Backend:** one generic query endpoint `POST /api/admin/crm/query` `{measures, group_by, split_by, filters, date_basis, date_range, compare:[...]}`. It returns rows, totals, deltas and the `quality` block. It uses the shared metrics module, applies scope, and is safe (allow-listed fields and operators only, no raw Mongo from the client). Saved reports store this payload. The existing Compare/analytics endpoints are kept as thin wrappers.

## 13. Sol for CRM (the Copilot)

A staff-only AI assistant inside the CRM. It is a chat panel available on every CRM screen and a full page at `/admin/crm/copilot`. It is the same Sol brand, but a separate staff agent with access to the CRM. It must be the smartest one in the room: it answers from the live data, exactly, and shows its working.

- **Grounding through tools, not guesswork.** Sol answers by calling tools that read the live CRM through the same scoped services the UI uses:
  - the generic query (§12);
  - deal, account, company and contact get/search;
  - timeline/activities/notes search (text search over notes and activities);
  - forecast, quota pace, signals, movement, board;
  - data health;
  - Radar account intel and EchoLocate status for linked accounts.

  Numbers in answers must come from tool results. A final answer containing figures is checked against the tool outputs of that turn, and a mismatch triggers a retry.
- **Agentic loop:** plan → call tools (several, in parallel when independent) → reason → answer, with a cap of 8 tool rounds. Streaming over SSE: status lines ("Reading 42 open deals…"), then the answer.
- **Answers** include: inline charts (the chart spec is rendered by the UI with recharts), tables, and links/chips to the exact records ("Acme UK · $120k"). They also state the data-quality caveats from the `quality` block.
- **Actions** (with confirmation, using the existing tool registry's dry-run + single-use confirmation pattern): create or save a report (writes `crm_reports` from a query payload and opens it in Compare), create a task, draft a follow-up note, set a reminder, open a filtered view. No silent writes. Destructive actions are never available to the Copilot.
- **Knows the user:** scope (own/team/all) is enforced inside every tool; it never sees records the user cannot see. It knows the user's role, quota and today's date and period, and remembers the conversation (stored per user in `crm_copilot_threads`, 90-day retention). Each user's threads are private.
- **Suggested questions** on open, e.g. "Who is behind quota?", "What should I focus on this week?", "Which deals slipped this month and why?", "Compare Q4 vs Q3 bookings by product line", "Create a report of open Archiving deals in EMEA over $100k", "Summarise everything about <account>".
- **Models:** use `llm.py` with tool calling. CRM data is internal, so the Copilot uses only providers marked private or no-training (`privacy_mode: private_only`, configurable in Settings → AI). It does not fall back to free-tier providers unless an admin explicitly allows it. If none is configured, it shows a clear setup message. All calls are logged in `llm_calls`, and tool calls are audited in `tool_audit` with the user.
- **Quality bar:** an eval set `evals/crm_copilot_golden.json` (synthetic fixture data, 40+ questions with exact expected numbers or records, including multi-step and comparison questions and permission tests). `evals/crm_copilot_eval.py` runs offline with a scripted fake LLM to check tool routing and number verification. The live mode is used when keys exist. The offline gates must pass in CI.
- **UI:** a slide-over panel (Cmd/Ctrl+J) and a full page. Threads list, streaming answer, tool-progress lines, charts, record chips, "Save as report", "Open in Compare", copy, thumbs up/down feedback (stored and used to tune prompts). Light and dark themes.

## Build notes

### BE1: identity, links, accounts and companies, link repair

API notes for later steps and the frontend (all under `/api/admin/crm`):
- `crm_links.py` holds identity (`Resolver`, `resolve_external(obj, external_id)`), the link engine (`plan_links`, `apply_plan`,
  `link_all`, `link_some(deal_ids, contact_ids)`), organisations, merges, the Needs linking queue and the repair job. Its router is
  included before `crm.router`.
- Records: `origin` (`digiprise_csv|digiprise_api|markhub`) and `fingerprints` on every record. `match_key` stays as a plain
  (no longer unique) index: `dp:<external id>` or the record's first fingerprint. Merged records are kept with `merged_into`
  and `in_source:false`; readers filter `merged_into: {$exists: false}`. GET of a merged account or contact returns the kept one.
- Accounts: `placeholder: true` for accounts made from a deal's company name; `aliases` remembers merged names (used for matching).
  `organization_id` is the cache of the active `account_org` link.
- Contacts: `company_link = {origin, confidence, evidence?}` is the badge for the contact's account link; `company_history` lists
  previous accounts after a move. Deals: `primary_contact_id`, plus `company_external_id` and `contact_external_ids` (mapped
  from "Associated Company ID" / companyId / accountId and "Associated Contact IDs" / contactIds).
- New mapped fields: deal `pipeline_id`, `stage_id`, `owner_user_id`, `lead_source_id`; company `owner_user_id`; contact
  `company_external_id`, `owner_user_id`, `status_id`, `source_id`, `inactive` (from "Active").
- Endpoints: `GET/POST /organizations`, `GET/PATCH /organizations/{id}` (PATCH accepts `account_ids` to group accounts),
  `POST /organizations/{id}/accounts` (country required), `POST /organizations/merge`; `POST /companies` (409 with
  `detail.duplicates` unless `force`), `PATCH /companies/{id}` (`organization_id: ""` removes it from its company),
  `POST /companies/merge`; `POST /contacts` (`company_id` required; 409 on an existing email unless `force`),
  `PATCH /contacts/{id}` (`company_id` moves the person: a pinned manual link), `POST /contacts/merge`;
  `GET /links?entity=deal:<id>` (also `?obj=&id=`), `POST /links` (`{kind, from:{obj,id}, to:{obj,id}, role?, primary?}`),
  `PATCH /links/{id}` (`pinned`, `role`, `primary`), `DELETE /links/{id}`; `GET /review/links?kind=` (items grouped per record:
  `{id, kind, from, current, suggestions[]}`), `POST /review/links/{link_id}` (`{action: accept|reject|pick, to_id?}`);
  `POST /repair/links` (`{dry_run}` default true, 202, background), `GET /repair/runs` (`can_undo` on the newest applied run),
  `GET /repair/runs/{id}` (report `{before, after, counts}`), `POST /repair/runs/{id}/undo` (202; `/repair/links/{id}/undo` also works).
- `GET /deals/{id}` adds `links`, `organization`, and per contact `role`, `primary`, `link_id`, `linked_by`. `GET /companies/{id}` adds
  `organization`, `siblings`, `links`, `placeholder`, and `deal_roles` per contact. `GET /contacts/{id}` adds `links` and `role`/`primary`
  per deal. Every link carries `linked_by` (`Digiprise | you | manual | auto`) and `confidence`.
- Roles allowed on deal contacts: primary, champion, economic_buyer, decision_maker, technical_buyer, influencer, user, blocker, other.

Decisions (the simplest option that meets the brief):
- Storage: a contact's confident auto or Digiprise account link is kept on the contact (`company_id` + `company_link`) instead of a
  `crm_links` row (the export has ~100k contacts). Manual, suggested and rejected contact links are rows. `GET /links` shows the
  implicit link with id `implicit:<contact id>`; PATCH/DELETE on it work (pinning makes it manual, deleting rejects it).
- A deal whose account is uncertain is parked on a placeholder account (an active auto link, confidence 0.5, evidence
  `placeholder`) so the EchoLocate gate and rollups still see it, and its candidate accounts are `suggested` rows. The queue lists
  both. A placeholder nothing points at any more is removed on the next relink, and its name becomes an alias of the real account.
- Accounts without a Digiprise ID are the same account when they share the domain (or, without a domain, the name key) and their
  countries do not differ. Duplicate rows of one file merge field by field (first non-blank wins); a later file still updates values.
- Deals without an ID are found by name + created date; when several deals share them, exact amount, amount bucket, company key,
  owner, close date and stage choose. Exact twins resolve to a stable choice and are counted as `ambiguous_matches`.
- Unpinned manual links rank below Digiprise links (pinned manual > Digiprise > unpinned manual > auto).
- Repair cannot split accounts collapsed by older imports (the source rows were not kept). Re-importing the company file splits them
  (the resolver keeps different countries apart); the report counts accounts on a bare public suffix.
- Organisation grouping runs in the repair job only (not in every relink): same domain with several countries or IDs (0.95 when the
  names start alike, else suggested), or the same name across countries (0.9 when the domains agree, else suggested). Suggested
  companies carry `suggested: true` and are hidden from `GET /organizations` unless `include_suggested=true`.
- Repair "undo" is allowed for the newest applied run only.
- Account and contact edits in MarkHub are recorded in `local_edits`; protecting them from a later import is the Digiprise sync step.


### BE2: products, lines, pipelines, weighting, deal writes

API notes for later steps and the frontend (all under `/api/admin/crm`):
- `crm_lines.py` is pure (no I/O): catalogue matching, product parsing and inference, line math, default pipelines, weighting
  (`weigh`, `learned_factors`) and `weighted_waterfall`. `crm_deals.py` holds the I/O, the background jobs and the router
  (included between `crm_links.router` and `crm.router`). `crm.ingest` calls `crm_deals.derive` for every deal.
- Deal fields: `lines[{id, product_id, product, family, kind (license|service|support), qty, unit_price, discount_pct,
  currency, value, value_usd, fx_rate, fx_at, term_months?, source (manual|inferred), confirmed, confidence?, evidence?}]`
  (a line's key is `id`; `weighting.lines[].line_id` points to it),
  `amount` (= sum of line `value_usd` when lines exist), `amount_source` (`lines|legacy`), `source_amount` (the imported amount,
  kept so removing the last line restores it), `product_families`, `line_products`, `product_review`
  (`auto|pending|done|rejected`), `product_proposal` (lines not yet applied), `product_flags` (plain-text reasons),
  `pipeline_key`, `forecast_category` (`commit|best_case|pipeline|omitted`), `weighted_amount`, `probability`
  (= weighted / amount), `weighting {lines[{line_id, family, pct, rep_factor, weighted, override?, capped?}], rule_version,
  pipeline, stage}`, `needs_lines`, `mandate`, `approval {status (pending|approved|rejected), discount_pct, approved_pct?, by?,
  at?, note?}`, `version`, `total_amount` (raw "Total Amount" when the currency is not USD and it differs).
- Deal rows (`GET /deals`) add `pipeline_key, amount_source, product_review, needs_lines, line_products, version,
  primary_contact_id, line_count, unconfirmed_lines, approval`. `GET /deals/{id}` adds the pipeline with stages (pct),
  `needs_lines` and `forecast_categories`. `GET /meta` adds `product_lines` (with "Unassigned"), `pipeline_list`,
  `forecast_categories`. Settings add `fx_rates` (merged over the built-in table) and `approval_discount_pct` (default 15).
- Endpoints: `POST /deals` (201; codes `unknown_pipeline`, `unknown_stage`, `lines_required`, `approval_pending`), `PATCH
  /deals/{id}` (lines, forecast_category, primary_contact_id, roles, owner), `POST /deals/{id}/move` (returns `deal`,
  `weighted_before`, `weighted_after`, `weighted_delta`, `weighting`), `POST /deals/{id}/lines`, `PATCH|DELETE
  /deals/{id}/lines/{line_id}`, `POST /deals/{id}/approval` (`action: request|approve|reject`; 403 unless admin, the
  owner's manager or the named approver; 409 `not_pending`; 422 `no_approval_needed`); `GET|POST /products`, `PATCH
  /products/{id}`, `GET|PUT /product-lines`, `POST /products/suggest`, `GET /review/products`, `POST
  /review/products/{deal_id}` (`action: accept|reject`, optional `lines`); `GET|PUT /pipelines`, `GET|PUT /weighting`, `GET|PUT
  /quotas`; `POST /repair/products` (`dry_run`, or `undo_run_id`) runs on the existing repair runs framework (kind
  `products`; `GET /repair/runs` shows it). `GET /movement` adds `weighted_waterfall {steps, reconciles, start, end, scope}`.
- Errors on writes use `detail = {code, message}`.

Decisions:
- Lines are applied automatically only when the values come from the deal itself (one product, or the licence / service /
  support split) with no guessed split, no unknown product and no total mismatch, and every match is at least 0.9.
  Multi-product deals with a guessed split (list-price ratio, else even) are applied but stay `pending` with confirmed:false.
  A total mismatch is never applied; it goes to the queue as a proposal. Imports infer too, so new imports are tagged.
- Inferred lines have stable ids and are never `confirmed`. Lines confirmed or added by a person, and deals reviewed or
  rejected, are never changed by imports or by the repair job. A rejected deal is not proposed again.
- Support amounts go into the main licence product's line (kind support). A service amount with no service product named
  becomes a generic Services line.
- The line mandate applies to MarkHub writes only: creating a deal, moving its stage, or editing lines on a deal at or after
  the pipeline's `require_lines_from` stage. Imports are never blocked; legacy deals are exempt until a person edits them.
- Pipelines: Digiprise pipeline ids 7, 8 and 9 map to Commercial, VVP and Japan; "S" maps to Commercial; "Partner Pursuits"
  has its own pipeline. An unknown pipeline name creates an inactive pipeline for the admin to set up. "stalled" is a flag
  (no activity for `stalled_days`), never a stage you move to.
- Weighting: lost, no-opportunity and review stages weigh 0; won weighs 1. Rep factors are keyed by the owner's name.
  `rep_factor_mode` is set per pipeline. The learned factor is one factor per rep across product lines (not per line),
  computed nightly from 24 months of closed deals. A weighting setting change reweighs open deals in the background and
  writes "reweighted" events.
- Product lines can be added and deactivated, not renamed. Changing a product's line updates the lines that use it.
- Waterfall scope: open deals due by the period end. Stage moves are netted into "Advanced"; pulled-in close dates are netted
  into "Slipped". Events from one change are grouped, so start + steps = end exactly.
- `probability` is no longer a tracked change (it follows weighting). The forecast category set by a stage default writes no
  event. Approval inbox items use the §5 `crm_inbox` shape (`user_email`, `dedupe_key`); its indexes come with the §5 step.
- Digiprise push keys use the deal version: `crm:<event>:<deal id>:<version>`.
- Fixes: a stage edit kept locally now recomputes probability, weighted value and closed date; imports honour the legacy
  cut-off and `stalled_days` settings; `region()` returns "Not recorded" for countries it does not know (it used to say
  Europe); analytics by product and product line use line values, with an "Unassigned" bucket instead of an even split.

Real export check (in memory, aggregates only): the import tags 73.5% of deals, and the repair job raises this to 74.9%. The
job adds 7 products and 9 aliases and leaves 830 deals in the queue (157 have no product named). Deals without lines are
6.3% of open and won value. 187 deals carry more than one product.


### BE3: tasks, activities, inbox, signals, insights, search, Sol tools

API notes for the frontend (all under `/api/admin/crm` unless noted):
- Modules: `crm_metrics.py` (pure: measures, the §11 rules, the quality block, the generic query), `crm_work.py` (tasks,
  activities, inbox, signals, `maintain()` for the ops loop), `crm_insights.py` (home, pace, forecast, board, search, query,
  data health). Their routers are included before `crm.router`; the inbox router has prefix `/api/admin/inbox`.
- Tasks: `GET /tasks?status=open|done|all&owner=me|all|<email>&due=overdue|today|week|later|none&deal_id|company_id|contact_id`
  returns `{tasks[{..., bucket, deal_name?, company_name?, contact_name?}], counts{overdue,today,week,later,none,done}, today}`.
  `POST /tasks` (201; owner defaults to you; reps can assign to themselves and their team only), `PATCH /tasks/{id}`
  (`status: done|open` is tick/Undo; `outcome` goes on the logged activity), `DELETE /tasks/{id}` (204).
- Activities: `POST /activities {type: call|email|meeting|note, text, at?, outcome?, duration_min?, deal_id|company_id|contact_id}`
  (201; `@person@company.com` in the text notifies them). `GET /activities?deal_id|company_id|contact_id` is the timeline:
  rows have `source: markhub|echolocate`; EchoLocate rows are `read_only` with `direction: out|in`. Without an entity it is
  the scoped feed. `GET /activities/summary?days=30` gives `by_type` and `by_person`.
- Inbox: `GET /api/admin/inbox?since=&unread=&limit=` returns `{items[{id, kind, kind_label, title, body, link, entity, at,
  read, read_at?}], unread, now}`; poll with `since=<now from the last answer>`. `GET /count`, `POST /read {ids}|{all:true}`,
  `GET|PUT /prefs {kinds:{kind: bool}, digest: bool}` (GET returns `kinds{kind:{label,on}}`). Links in items point at
  `/admin/crm/deals/:id`, `/admin/crm/accounts/:id`, `/admin/crm/contacts/:id` or `/admin/crm/tasks?task=`.
- Signals: `GET /signals?status=open|done|dismissed|all&kind=risk|opportunity&rule=&deal_id=&company_id=&mine=` returns
  `{signals[{id, key, rule, kind, title, reason, entity, deal_id?, deal_name?, company_id, company_name, owner, owner_email?,
  value, stage, pipeline, status, action}], by_rule, rules}`. `action = {type: create_task|log_activity|edit_field|add_lines|
  review_lines|approval|open|create_deal, label, method?, path?, body?, field?, link?, alt?}`: the UI runs `method path body`
  (or opens `link`). `PATCH /signals/{id} {status: open|done|dismissed, note?}`.
- `GET /home?persona=rep|manager|leader&period=&pipeline=&exclude_partner=`: `{persona, scope, period, pace, kpis{won, open,
  weighted, commit, best_case, pipeline, coverage, win_rate, cycle_days, avg_deal, needed_per_week, overdue}` (each `{value,
  previous?, delta?, delta_pct?, spark?}`), `closing_this_month, deals_that_need_you, leaderboard, stage_conversion, quality}`;
  rep adds `tasks{overdue,today,week}, new_for_you, mini_board, hottest_contacts`; manager and leader add `reps,
  recent_results`; leader adds `bookings{period,year}, revenue_12m, pipeline_by_stage, bookings_by_family,
  bookings_by_region, movement (weighted waterfall), top_deals (with risks), customer_health`. Persona defaults from the
  person's dashboard. `period` takes this_quarter (default), next_quarter, this_month, this_year, ytd, 2026-Q4, 2026-11 or 2026.
- `GET /pace?period=&persona=&owner=` (pace plus `reps[]` attainment), `GET /forecast?period=&pipeline=&owner=&family=
  &include_overdue=` (`cards, by_month, by_rep (with call), by_family, snapshots, quality`), `PUT /forecast/call {owner,
  period: YYYY-Qn, amount|null, note?}` (the rep's manager or an admin; history kept), `GET /board?pipeline=&owner=&family=&q=
  &closed_days=30` (`columns[{key,label,group,pct,count,amount,weighted,deals[card with risks]}]`), `GET /search?q=&types=
  deal,account,company,contact` (scoped; q at least 2 characters), `GET /data-health` (`items[{key,label,value,total,pct,
  good,fix{label,link}}]`).
- Generic query: `POST /query` with `{measures[], group_by, split_by?, filters{field: [values] | {in|not_in: [..]} |
  {gte,lte}}, date_basis: closed_on|created_date|close_date|entered_stage_date, date_range{preset|start,end}, compare[{label?,
  shift: prev|yoy | filters | date_basis | date_range}] (max 3), conversion{from,to}?, options{include_legacy,
  include_overdue, exclude_partner, confirmed_only}, sort?, limit?}`. Measures: count, amount, weighted, open, open_count,
  won, won_count, lost, lost_count, no_opp_count, win_rate, win_rate_value, avg_deal, cycle_days, arr, overdue,
  pipeline_created, slipped, slipped_count, conversion, coverage. Filters: pipeline, stage_group, stage, owner, team, region,
  country, family, product, deal_type, source, forecast_category, company_id, quality, license_type, deployment,
  owner_active, legacy, amount and days_in_stage (ranges). Returns `{measures[{key,label,money,rate}], panes[{label, period,
  filters, totals, quality}], rows[{key,label,values,compare[],deltas[{measure:{abs,pct,significant}}]}], totals, deltas,
  quality, payload}`. `POST /query/csv` gives the same as CSV. Reports accept `query` (the payload); `GET
  /reports/{id}/run?format=json|csv` runs it in the reader's scope.
- `GET /analytics` is now a wrapper over the metrics module: it adds `quality` (and `compare_quality`), and
  `include_overdue` (default false: open deals with a past close date are left out of open pipeline and counted as
  `overdue_amount`/`overdue_count`). Deals without a stage are no longer counted in analytics rows.
- Settings add `no_touch_days` (default 14). Users carry `inbox_prefs` (only kinds switched off) and `inbox_digest`.
- New collections: crm_tasks, crm_activities, crm_inbox (indexes now created), crm_signals, crm_forecast_snapshots,
  crm_forecast_calls. The ops loop calls `crm_work.maintain()` every 5 minutes.

Decisions:
- Legacy deals (created before the cut-off) are left out of home, pace, forecast and signals (trend KPIs). The generic query
  and Analytics keep them by default (`options.include_legacy`, history views) and say so in the quality block.
- "Stalled beyond the pipeline median" = more than twice the median days in that stage for open deals of the same
  pipeline (at least 5 deals), and at least 30 days; with fewer deals the old stalled flag is used.
- Signals on legacy deals are not raised. The very first signal run seeds quietly (no notifications), so nobody gets a flood
  on day one; after that a new signal notifies its owner for no touch, stalled, close date passed and Radar intent.
- "No touch" counts activities, MarkHub and Digiprise changes (events), the deal's last activity date, its created date
  and the day it entered its stage.
- Conversion between two stages uses how far each deal got: current stage for open deals, won counts as reaching every
  stage, lost deals count only when `max_stage_order` is known (imports do not carry it).
- Quotas for any range are prorated from the periods they were set for (quarter, month or year), whole-business quotas only.
- Deal assignment and "moved by someone else" notify at once for MarkHub edits; owner changes brought by imports or the
  Digiprise sync notify through the ops loop. Import/sync results are read from `crm_imports` and the connection state,
  so the import and sync code is unchanged.
- `people_map` reads the editable roster (`settings.territories.roster`, which holds Sales people reporting lines) and the
  team. People in `former` (handed over or removed) are never active unless they are back on the team; the static atlas
  departures stay inactive too. Team scope and approval managers use it. Sales people and territory edits now refresh the
  CRM cache at once.
- Data health "duplicates" counts deals that share a name and created date (likely duplicates); exact Digiprise-ID
  duplicates are already counted once.
- The Compare "account segment" filter is not offered: deals do not carry the account segment yet.

Real export check (deal file only, in memory, aggregates only): of 2,808 deals, 678 (24%) are legacy and 1 has no stage, so
trend KPIs use 2,129. Won year to date is unchanged; open pipeline is 95.7% of the old figure because 34 open deals with a
past close date move to "overdue". 23% of counted deals have an assumed USD amount and 73% have unconfirmed inferred lines.
Closed-no-opportunity is 37% of closed deals and is no longer in the win rate. The first signal run opens about 1,050
signals (no touch 483, unconfirmed lines 279, single-threaded 181, stalled 75, close date passed 34) in under 2 seconds.


### BE4: Digiprise connection readiness

API notes for the frontend (all under `/api/admin/crm/connection`, owner only for writes; core control):
- `GET ""` returns the one connection: `mode` (`off|shadow|pull|two_way`), `base_url`, `token_set`, `token_source`
  (`saved|environment`), `events_url`, `push_events`, `webhook_enabled`, `objects`, `page_style`, `page_size`, `max_pages`,
  `interval_minutes`, `push{company,contact,deal}`, `push_paths`, `paths`, `ref_paths`, `deprecated[]` (plain sentences for
  each legacy source still in use) and `state` (last sync, watermarks, cursors, shadow run; no lease). `PUT ""` takes any
  of those (paths are `"METHOD /path"`, URLs https). Moving to `two_way` releases held pushes.
- `PUT /maps` takes `owners[{user_id, name?, email?}]`, `remove_owners[]`, `pipelines{pipeline_key: digiprise_id|null}`,
  `stages[{pipeline, stage, digiprise_stage_id}]`, `deal_sources|contact_sources|contact_statuses{id: label}` and
  `fields{obj: {digiprise_field: markhub_field or ""}}`. `GET /maps` (and both answers) return `pipelines[]`, `stages[]`,
  `owners[]`, the three source maps, `fields{obj: {mapping, markhub_fields}}`, `unmapped` from the last pull and
  `owners_without_email`.
  `POST /maps/seed` seeds owners from imported records.
- `POST /test` returns `{ok, checked_at, objects{obj: {..., mapped[], modified_field}}, maps{kind: {filled}}}`.
- `POST /sync {full?}` answers 202 `{queued, started}` (409 when the mode is off). It never pulls inside the request.
- `GET /reconcile?obj=&status=id|claim|new|ambiguous|markhub_only|claimed|conflicts` returns `{run{counts, complete, ...}, rows, total}`.
  `POST /claim {obj?, external_ids?}` answers 202 (409 without a shadow run).
- `GET /conflicts?obj=` returns `{conflicts[{obj, record_id, external_id, field, markhub, digiprise, winner, reason, at}], total}`.
- `GET /dead-letters` (dead letters and held pushes), `POST /dead-letters/replay {ids|all}`, `POST /dead-letters/{id}/replay`.
- `GET /health`: mode, last pull, `partial`, per-object watermark, lag (hours since the object last caught up) and
  `resuming`, outbox pending/held/dead letters, webhook 24 h counts, conflicts in 7 days, unmapped counts, `problems[]`, `ok`.
- The webhook answers 503 when an ingest fails (Digiprise retries) and when the connection is off; in shadow mode it
  classifies instead of writing. New outbox statuses for target `digiprise`: `held` and `dead_letter`.
- `GET /api/admin/ops/integrations` still returns `digiprise_url` and `digiprise_enabled`, read from the connection, plus
  `digiprise_moved: true`; `PUT` writes them onto the connection.
- The start-up purge (`crm_purge_2026_12_17`) and the import 409 that waited for its marker are gone. Start-up never
  deletes CRM data. The owner-only purge stays and also resets the pull watermarks, cursors and shadow run.

Decisions (the simplest option where §6 is open):
- One settings document (`digiprise_connection`). An older one with `enabled` or `webhook_enabled` and no `mode` reads as
  `pull`. Fallbacks: `DIGIPRISE_BASE_URL`; token saved, else `DIGIPRISE_API_TOKEN`, else `DIGIPRISE_TOKEN` (deprecated);
  events URL from the old Integrations field or `DIGIPRISE_URL` (both deprecated).
- Two kinds of push share target `digiprise` in the outbox. Lead events (lead.updated, replies, suppression, erasure)
  go to the events URL whenever "send lead events" is on, in any mode. Record pushes (`payload.obj/op/markhub_id`) go only
  in `two_way`; in other modes they wait as `held` and go out when two-way is turned on.
- A record from a file or pull without a Digiprise ID is never created in Digiprise: its pushes are held until the
  record is claimed. Only records made in MarkHub (`origin: markhub`) are created. A deal waits until its account has a
  Digiprise ID; the account is queued for create first when it was made in MarkHub.
- Updates send only the changed fields. Idempotency key `markhub_id:version` (anonymise: `markhub_id:erase`). Items for one
  record go out in order: a later one waits while an earlier one is pending.
- Conflicts per field: the base is the value the MarkHub edit started from (`local_edits.field.from`). Digiprise still
  at the base keeps MarkHub's edit; Digiprise equal to MarkHub drops the edit; both changed compares Digiprise's
  `modifiedDate` with the edit time to the second (date-only values by day). A tie or no Digiprise time: MarkHub if its
  push is still queued, else the field owner (`crm.DIGIPRISE_OWNED`).
- Unmapped owner IDs and stage IDs never overwrite the stored owner or stage; they are counted in `state.unmapped` and
  shown on health. A Digiprise owner value is treated as an ID when it has no space and has a digit or is all capitals.
- Lag on health is hours since each object last finished a pull, not the age of Digiprise's newest change (a quiet CRM
  is not a lagging sync). Health warns past two intervals plus a day.
- Shadow rows store only IDs, status, name and differing fields; a run also keeps an ID-only row per matched MarkHub
  record so "only in MarkHub" can be counted, and up to 200 sample rows of those. Shadow rows expire after 30 days,
  conflict log rows after 90.
- A stale map entry (pointing at a record that no longer exists) is dropped and re-pointed instead of making a copy.
- Erased contacts are never reimported; the anonymise push goes only when the contact has a Digiprise ID.
- MQLs and later lead stages become CRM contacts (`origin: markhub`, `lead_status`) only in two-way mode; a Radar owner
  change becomes an account owner edit (and push) only in two-way mode, for accounts linked to the Radar company.
- More than 2,000 records touched in one pull relink everything; otherwise only the touched records are relinked.
- Existing tests changed by the spec: the start-up purge tests in `tests/test_storage.py` now check that start-up never
  deletes CRM data, that imports do not wait for a marker, and that the owner purge resets the pull; the purge-marker
  setup lines were removed from the CRM test modules.

### BE-COPILOT: Sol for CRM (§13)

Code: `crm_copilot.py` (router `/api/admin/crm/copilot`, mounted before `crm.router`), tools registered in the tool registry on surface `copilot`. Eval: `evals/crm_copilot_golden.json` (55 synthetic cases: routing, multi-step, comparison, permission) and `evals/crm_copilot_eval.py` (offline scripted fake LLM; `tests/test_crm_copilot.py::test_offline_eval_gate` runs its gates in the suite).

API
- `GET /threads?limit=` → `{threads[{id, title, created_at, updated_at, message_count}], retention_days}`; `GET /threads/{id}` (own only, else 404); `DELETE /threads/{id}` (204).
- `POST /messages {message, thread_id?, context?: {obj: deal|company|contact|organization, id}}` → `text/event-stream`. Events, in order: `{event:"thread", thread_id, message_id, title}`, `{event:"status", text, tool?, ref?, round?}`, `{event:"tool", tool, ref, ok, ...}`, `{event:"action", action}`, `{delta}` chunks, then `{event:"answer", text, charts[], records[], caveats[], verified, unverified[], tools[]}` and `{done:true}`; `{error}` on failure. 503 `{code, message}` when Sol for CRM is off or no allowed provider is set up; 503 when busy.
- `POST /confirm {thread_id, action_id, decision: confirm|cancel}` runs the stored, dry-run-checked action with its single-use token (tied to the person and the exact arguments).
- `POST /feedback {thread_id, message_id, rating: up|down, comment?}` (stored on the message and in `crm_copilot_feedback`).
- `GET /suggestions` → `{suggestions[], ready, privacy, code?, message?, providers?}` (codes `copilot_off`, `copilot_not_configured`); `GET /settings`, `PUT /settings {enabled?, privacy?: private_only|any}` (admin only). Sol control overview (`/api/admin/sol`) gains `crm_copilot {enabled, privacy, answer_chain, ready}`.
- Chart spec: `{id, type, title, x: "label", series[{key, label, rate?}], data[]}` (max 50 rows) built from a tool result's exact data (never typed by the model). Record chips: `{obj, id, name, link, amount?, stage_label?, owner?, company_name?, ...}`.

Decisions
- Privacy lives in Sol control settings as `crm_copilot_privacy` (default `private_only`) and `crm_copilot_enabled` (default on), not a new settings document.
- Number check: every figure in the answer must appear in this turn's tool results (with rounding tolerance) or be a sum, difference, ratio or percentage change of two figures from one result. Dates, years and counts ≤ 12 are not checked. Up to 2 retries; what still fails is returned in `unverified` and flagged, never hidden.
- Scope fix found by the scope tests: `GET /forecast` and pace with `owner=` set to a rep outside the caller's scope leaked that rep's quota. Quota names are now limited to the caller's scope (`crm_insights._named_owners`).
- Retention: threads 90 days after the last message, feedback a year (storage.py rules, so the owner can see and adjust them).

### BE-DATA: real export validation and tuning (§11)

The owner's export of 16 Dec 2026 was loaded locally (never committed) through the chunked upload and import path. Link repair and product repair then ran as a dry run and as apply, followed by metrics, Data health and a shadow reconciliation against a fake Digiprise. The tests in `tests/test_crm_real_export.py` reproduce every pattern found, using invented data. Aggregate results are in the local report only.

Decisions:
- **CSV dialect.** Only the delimiter is sniffed. The header line has no quotes, so sniffing it chose `doublequote=False` and split every row that contained `""` or a multi-line note.
- **The company export's "Owner User Id" holds a person's name.** That name seeds the owner map. A real ID is mapped only when at least 80% of its records agree on the owner. In shadow mode a name in that column never replaces the owner column.
- **Twin deals.** The exact spelling of the name now breaks ties, so re-importing changes nothing.
- **Queue tuning used more evidence, not lower thresholds.** Auto links still need 0.9 and fuzzy names are only ever suggested. The new evidence is:
  - same-name accounts narrowed to those Digiprise counts deals on;
  - the contact's region among several accounts on one domain;
  - names of merged company rows kept as aliases (at most 20 per account);
  - same-name accounts whose domains share one label grouped under one company.
- **Needs product lines** leaves out closed lost and no-opportunity deals with no amount; the proposal stays on the deal. **Needs linking (contacts)** lists people with deals first, then the most recently active.
- **Storage.** Accounts and contacts no longer store fingerprints; they are derived when needed.
- **Analytics by pipeline.** Rows keep `pipeline_key` as `key` (for filters), and `label` is now the pipeline's name.
- **After deploy, re-import the three files.** The old code split quoted rows into fragments, and the repair job cannot remove them. Re-importing claims the existing records and adds nothing twice. The contact export has exactly 100,000 rows (the export limit), so export it again in parts by created date.

### BE5: platform, security, leads, content, SEO and Sol fixes (§9)

Every item from `MarkHub-how-it-works.md` §7 in these areas was checked against the current code first. None had been fixed by an earlier step. Tests: `tests/test_platform_fixes.py`, `tests/test_content_ops_fixes.py` and new cases at the end of `tests/test_sol.py`.

API and contract changes (for the frontend)
- `POST /api/auth/password` answers 200 `{access_token}` instead of 204. The old token stops working, so the admin must store the new one (until it does, a password change signs the person out).
- New `POST /api/auth/logout` (204) ends every session the person has. JWTs carry `tv` (token version). A password change, an admin reset, disabling a user and the `ADMIN_PASSWORD_RESET` recovery also end sessions.
- Idempotency: `/api/auth/*` is never stored. A response carrying a token, password or secret is remembered only as done, so a retry with the same key answers 409 `{code: "already_done"}` (user create or reset: reset again to see a new password).
- Public `POST /api/submissions`: only demo, contact, newsletter, career, partner and download (422 otherwise). 10 forms per address per 10 minutes and 5 per email per hour (429). A hidden `website` field filled in answers 201 and stores nothing. The site form can add that hidden field.
- `GET /api/content` and `/api/content/{slug}`: gated items carry a teaser body (first 3 blocks) and `body_gated: true`. The list takes `offset`, defaults to `limit=1000` and returns `total`.
- `POST /api/content/{slug}/unlock` works for any gated item and returns `{body, url?}`. It needs a download submission whose `resource_slug` is this slug and is less than 24 h old. `GET /api/content-access/{slug}` adds `body` for gated items. Frontend follow-up: after the form (and for an email access link), replace the teaser with the returned `body`, and call unlock for gated text without a file too.
- `POST /api/admin/ops/outbox/{id}/retry`: 409 unless the item failed or is a dead letter.
- SEO `/url`, `/keyword` and `/topics`: anyone but admins and editors gets the cached copy, or 403 "Not looked up yet" when nothing is cached.
- Sol SSE: a provider failing mid-answer sends `{error, incomplete: true}` and the partial turn is saved with `incomplete: true`.
- Sol control config gains `share_contact_details` (default false).

Decisions
- **Settings is now `none` by default for sales, editor, viewer and compliance.** It covers the ops outbox and runs, alert settings, the alert email log (`/notifications` moved from Dashboard to Settings), users and internal-traffic rules. `GET /api/admin/team` and `POST /api/admin/internal/this-browser` are open to all staff. Dashboard stays `view` because it holds each role's home page. An access setup an admin already saved keeps its saved values.
- **Stored secrets** use `MARKHUB_SECRET_KEY`. Old values can go in `MARKHUB_SECRET_KEY_OLD`, and the `JWT_SECRET`-derived key is the last fallback. Secrets readable only by an older key are re-encrypted at start-up (in the ops process); a value no key can read is left untouched. `render.yaml` generates the new key.
- **Sol privacy.** `privacy_mode` keeps its `any` default, so Sol keeps answering where no private provider is set up. Contact details are private by default instead: unless every provider that may answer is marked private or `share_contact_details` is on, the prompt names the saved fields without their values, and emails, phone numbers and the saved name are masked in the history and the message. Company and job title are business context and stay.
- **Answer cache** keys on a hash of the knowledge content (ids, URLs, text), not the rebuild counter.
- **LLM rest and health are per lane:** `sol` (default; also Sol's admin tests), `copilot` and `agents` (openers, reply labels, deep dives, grounding, the weekly summary). A model that is gone or out of its daily allowance (rest of an hour or more) rests in every lane. The Sol control screen shows the `sol` lane.
- **Sol `llm_calls`** are sampled: one row per (provider, model, ok) per hour per process, which is enough for the model-shutdown watchdog and keeps Atlas small.
- **tool_audit**: visitor chats write no route rows and no rows for successful reads; their writes and failures are still audited.
- **Live Sol eval**: the server's `SOL_EVAL_KEY` (16+ characters) in `X-Sol-Eval-Key` skips the per-address hourly and daily limits (the per-session limit stays). A refusal test with an error is a failure, and a `security_pass_rate` gate of 1.0 is added.
- **Visitor ingest** writes only the fields it computes, with compare-and-set on a new `rev` field (up to 5 attempts) and a per-visitor lock in the process. Events are stored only after the visitor update has won.
- **Chat captures** count as a submission only when the conversation's email first arrives or changes. Later details update the profile without points (`record_submission(count=False)`). Bookings link the chat's visitor id.
- **Human demotion** sets `stage_manual`. Score alone never promotes the lead again; a new demo, trial or contact form clears it. A manual MQL records `mql_product`.
- **Migrations**: only starting one stays the owner's bulk-data control. Preview and cancel follow the migration role check (admin, editor).
- **Promo codes**: a save keeps the server's `uses` and any `max_uses` the form didn't send. A `$inc` landing between the read and the write of one save can still be lost; that window is a few milliseconds.
- **Outbox keys**: an atomic insert-if-missing plus a unique partial index `key_unique` (string keys only), replacing `key_1`. If older duplicates stop the unique index from building, the plain index is put back and a warning is logged. Only the index changes; no item is deleted. The Digiprise record outbox from BE4 is unchanged; its replay paths still reset items in place.
- **Lifespan**: `server.py` uses a FastAPI lifespan in place of `on_event`. The e2e suites (`test_iteration2/3`, `test_solix_api`) read only `REACT_APP_BACKEND_URL` and `E2E_ADMIN_*`, with no `/app` paths.

### BE6: outbound, Radar and compliance fixes (MarkHub-how-it-works §7)

Every listed High and Medium item was checked against the code first. None had been fixed by an earlier step, so all were done here.

**Outbound**
- **Provider at send time.** `outbound.resolve_provider` runs on every step:
  - LinkedIn goes to Dripify.
  - A live provider that has already sent a real step is kept.
  - Otherwise the sequence's provider is used, then the setting, then `dry_run`.
  - A dry-run enrollment that becomes live starts again at step 0, because the simulated steps reached nobody. Its simulated `sends` rows are taken over (`claim_send`), so nothing is sent twice.
  - A dry run no longer writes the ledger or marks the account "contacted". `test_radar_echolocate` was updated for this deliberate change.
- **Full gate at send time.** `compliance.gate` runs again before each step. A failure pauses the enrollment ("Held at send time: ...", `paused_from` kept); it does not stop it, so a person can fix the cause and resume. `test_echolocate_hardening` stubs the gate because its enrollments are bare fixtures.
- **Edits.**
  - Only `pending_approval`, `scheduled` or `paused` enrollments that have never sent or been handed off can be edited; anything else returns 409.
  - An edit clears `approved_by`, `approved_at` and `approval_record`. When approval is required, a scheduled draft goes back to `pending_approval`.
  - An opener-only edit replaces the old opener inside each step body, which is what SMTP sends.
- **Halts reach Instantly and Dripify.** Pause, stop and reply (including objection, OOO and inbound engagement) on a handed-off enrollment queue `instantly_remove` / `dripify_remove` in the outbox and stamp `provider_removed_at`.
  - Instantly deletes the lead from that campaign only (`/leads/list` filtered by email, then `DELETE /leads/{id}`).
  - Dripify: `DRIPIFY_REMOVE_PATH`, default `/campaigns/{campaign}/leads/remove`. This is unconfirmed, so check it against Dripify's API docs.
  - Resume hands off again from the step after the last one delivered, with a fresh idempotency key.
- **Instantly hand-off.** Each `body_N` now ends with the same footer SMTP mail carries: postal address and unsubscribe link, plus the Art. 14 notice on the first touch when that is on. They are also sent as `footer` and `footer_first`.
- **Instantly sending domain.** `instantly_sending_domain` can be set in outbound settings (lowercased, domain-validated). If unset, it is learned from the webhook's `email_account`.
- **A/B tests.** `outbound.tick` runs `ab_update` once a day (`settings.key = ab_update`).
- **Bounces and replies for SMTP/Resend** (new `inbound_email.py`):
  - `POST /api/outbound/webhooks/resend` is Svix-signed (`RESEND_WEBHOOK_SECRET`, 5-minute tolerance). Hard bounces mark the send `bounced`, mark the email invalid, suppress it as "bounced" and feed the email-source score. Complaints suppress with the sending domain. Soft bounces are ignored. Deliveries mark sent rows as delivered.
  - `POST /api/outbound/webhooks/inbound-email` takes a header secret (`INBOUND_EMAIL_SECRET`) and a raw MIME message or parsed JSON/form fields. RFC 3464 delivery reports (and `X-Failed-Recipients`) become bounces. Auto-submitted mail other than OOO is ignored. Anything else is a reply, with the quoted original stripped, and goes to `outbound.handle_reply`.
  - IMAP (`IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD`, optional `IMAP_PORT`, `IMAP_FOLDER`) is polled every ten minutes from the ops loop, 50 unread messages at a time, in a thread.
  - Every path dedupes through `webhook_events` (one small doc per event).

**Compliance**
- `POST /api/admin/compliance/kill-switches` takes `paused`, `enroll_hold`, `linkedin_paused`, `sending_enabled` and `reason`.
  - Any admin can switch in the safe direction (pause, hold, turn sending off) during an incident.
  - Switching back needs the core "sending" control; otherwise 403.
  - The full settings PUT stays owner-only.
  - Frontend follow-up: the stop buttons should call this endpoint.
- `PUT /api/admin/compliance/retention {enforce}` is for admin or compliance roles.
- `compliance.source_label` never returns a raw source value. Unknown sources read as "public business sources".
- Erasure also deletes `outreach_ledger` rows by the person's email and LinkedIn keys.

**Radar**
- **reps_see_own_only** was never read: `radar_settings()` dropped the key. It is now in `DEFAULT_RADAR`. Scope is enforced on:
  - reps, confirm (audit included), signals, research (list, create and patch), promote;
  - `legacy.json`, `export.xlsx` and digest preview (403 for another owner).
- **Provider test** checks headroom first: "Not tested, to save credits". A successful test is charged.
- **Cooldowns** of 5 minutes or more are saved in a new small `provider_cooldowns` collection (no index; expired rows are deleted on load) and reloaded after a restart.
- **DNS fingerprints** match whole host labels, or a dotted pattern as the host or a parent domain. Short patterns no longer match inside other words.
- **Intent CSV size** takes the lower bound of a range ("1,001-5,000" is read as 1001; "10K+" as 10000).
- **Draft deep dives** add no points. Only approved research scores.
- **Digiprise "lost"**: a status set from Digiprise is stamped `status_from_crm` and worked out again on each recompute, so an aged-out loss clears. A person's manual status clears the stamp.
- **Run now and the scheduled run.**
  - Only runs by `schedule`/`scheduler`/`system` (or with no `by`) count for the day's scheduled slot, so the digest still goes out.
  - A lease in `settings` (`radar_run_lease`), renewed by the heartbeat, allows one run at a time: Run now returns 409 and the scheduler waits.
  - A resume only takes over a stale run of the same kind.
- **crt.sh** is no longer "always on". It follows `RADAR_KEYLESS_SOURCES`, which tests turn off, so the suite makes no crt.sh call.

**Product fit**
- `crm.rollup_companies` keeps up to 20 product names from won deals (`won_products`, not stored when empty).
- `radar_summary` maps them to product_fit slugs (`product_fit.crm_product_slug`: a name table, then keyword fallbacks).
- `recommend` treats CRM customers and their won products as owned. This gives up-sell and cross-sell plays instead of a re-pitch.

**New env vars:** `RESEND_WEBHOOK_SECRET`, `INBOUND_EMAIL_SECRET`, `IMAP_HOST`, `IMAP_PORT`, `IMAP_USER`, `IMAP_PASSWORD`, `IMAP_FOLDER`, `DRIPIFY_REMOVE_PATH`.
