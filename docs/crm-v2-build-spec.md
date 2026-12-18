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
