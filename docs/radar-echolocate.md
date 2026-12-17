# Radar and EchoLocate

How the admin finds accounts with a live competitive signal (the **Radar**), and
how it turns them into compliant, personalised outreach and pipeline
(**EchoLocate**). Code: `radar_model.py` (rules), `radar_service.py` (data),
`radar.py` (Radar API), `radar_collectors.py`, `radar_research.py`,
`radar_run.py` (daily job), `outbound.py`, `compliance.py`, `ops.py`.

## 1. Signals

A signal is public evidence that a company runs, or is struggling with, a
product Solix displaces. Every signal keeps a date and an evidence link.

Every source below fails over across free providers, paced to each free allowance. The full list,
sign-up links and the Data sources screen: [`radar-free-sources.md`](radar-free-sources.md).

| Type | Source | Notes |
|---|---|---|
| Competitor job | Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Recruitee, Workable, Personio boards (free); TheirStack, JSearch, Jooble, Reed, USAJOBS (free tiers); ATS X-ray through search engines; Crustdata (paid, capped) | A posting that names a competitor product, with the matching sentence |
| Problem job | Same | Archiving, retention, retirement or decommissioning work with no competitor named |
| DNS / certificate | Public DNS (MX, SPF; DNS-over-HTTPS backup), crt.sh and Cert Spotter, passive DNS (HackerTarget, OTX, urlscan) | Records, hosts and CNAMEs that fingerprint Mimecast, Proofpoint, Smarsh, Global Relay, Archive360 and others |
| News | Google News, Bing News, GDELT, NewsData | For strong accounts only: acquisitions, migrations, decommissioning, fines |
| Filing | SEC EDGAR full-text search (free) | 10-K, 10-Q, 8-K filings that name a competitor product |
| Tender | EU TED, SAM.gov, UK Contracts Finder (free) | Public tenders for archiving, retirement and records systems |
| Public spend | USAspending.gov (free) | US agencies already paying a competitor |
| LinkedIn | Logged by hand from an account | No lawful free feed exists |
| Website | Your own `/api/track` intent | Leads whose email domain matches the account |
| Website visits | Consenting visitors' networks (ipapi.is, IPinfo, Ipregistry, RDAP, reverse DNS) | Organisations browsing the site before anyone fills a form, with any competitor they read about; addresses never stored |
| Researching (intent) | Intent-data exports imported in Setup (G2 Buyer Intent, Bombora, TrustRadius, 6sense...) | Companies researching a competitor or the problem elsewhere |

Signals are stored once per `dedupe_key`; later sightings only refresh
`last_seen_at`. Staffing firms and consultancies are dropped.

## 2. Competitors and product lines

Each competitor maps to the Solix products that displace it, so a Radar
account gets a primary product line like an inbound lead:

| Competitor | Solix product |
|---|---|
| OpenText Documentum / Content Server | Enterprise Content Services |
| OpenText InfoArchive / Archive Center | Enterprise Archiving, Application Retirement |
| Informatica IDMC | Common Data Platform |
| Informatica Data Archive / ILM, IBM Optim | Database Archiving, Application Retirement |
| Smarsh, Global Relay, Mimecast, Proofpoint, Veritas Enterprise Vault | Email Archiving, Active Archiving for Compliance |
| Archive360 | Enterprise Archiving |
| Platform 3 Archon, JiVS | Application Retirement (SAP Archiving for JiVS) |
| Delphix | Enterprise Data Governance |

## 3. Strength, score and surge

- **Lead strength** comes from the posting's role: Strong for people who run the
  tool (IT, engineering, platform, data, developer, analyst), Medium for owners
  (manager, director, VP), Weak for administrative roles.
- **Account strength** is its strongest posting.
- **Score**: Strong 20, Medium 12, Weak 6 points per posting (16 for other
  signal types), each multiplied by a per-type weight and halved every 30 days
  (the same half-life as lead intent). Website intent and an approved deep dive
  add to it. A fresh Strong posting is about 20; two signals or a deep dive clear
  the outreach floor of 30.
- **Surge**: three or more new signals in seven days.

## 4. Routing

Named account first, then US state (California splits at ZIP 93600: north to
Hameed Hemmat, south to Brenda Goldstein), then country and region. The table
is editable in **Admin → Radar → Setup → Territories**; reps map to staff emails through
the Team list or the rep-email overrides. A person's owner choice is never
overwritten. Accounts the rules can't place are flagged "needs routing" and the
watchdog alerts on them.

### Territory atlas (as of 3 Nov 2026)

`radar_model.py` carries the Solix Global Territories atlas: `ROSTER` (everyone, with role, region,
reporting line and BDR), `ATLAS_COUNTRIES`, `ATLAS_NAMED` (named accounts per rep), `OPEN_SEATS`,
`DEPARTED` and `RENAMED`. On first start after an atlas update, `radar_service.ensure_territory_atlas()`
runs once (recorded in `settings{key:"migrations"}` as `territory_atlas_<date>`):

* the saved territory table takes the atlas's owners, states, countries and named accounts; additions
  made by hand that the atlas doesn't contradict are kept;
* people who left (Matt Tobin, Akshay Kumar) come off the table and the Team list, and the accounts and
  leads they owned move to whoever covers their seat (Jason Russo, Samit Mandal);
* people new to the atlas join the Team list with a first.last@solix.com address. **Confirm these in
  Settings → Sales people**: the readiness check fails while a routed rep has no email;
* the previous table and team are kept in the migration record so it can be reversed by hand.

Named-account matching ignores case, accents, punctuation, "&"/"and", legal suffixes and a leading
"The" (`radar_model.match_key`), and the longest match wins, so "W. L. Gore", "Merck & Co." and
"Wärtsilä" match. A state or country held by an open seat routes to the person covering it with basis
"interim" (shown as "open seat, interim cover"); Turkey stays "needs routing" until its decision is made.

**Radar → Territories** shows the atlas: a US tile map by rep (grey = open seat under interim cover), each
region's lead, people, countries, named accounts, account counts and BDRs, open seats, and warnings
(a routed rep with no email, accounts needing routing). `GET /api/admin/radar/atlas` serves it.

When a positive reply is handed to sales, the lead also gets the owner's BDR from the roster
(`bdr`, `bdr_email`), and the BDR receives the same reply alert as the owner.

## 4b. Competitors are never prospects

Smarsh, OpenText, Proofpoint, Mimecast, Global Relay, Informatica, IBM, Veritas,
Archive360, Delphix/Perforce, Platform 3, JiVS and Solix itself
(`radar_model.is_vendor`: exact company name, legal suffixes dropped, or their
domains) are dropped at every source before they can become an account: their
own postings name their own product, their DNS fingerprints itself, and they
otherwise ranked as the strongest "accounts" and took the day's deep dives.
Vendor accounts that already exist are excluded on the next recompute
("Competitor (vendor), not a prospect"): kept with their signals for
competitive intel, never researched, digested or contacted. Add other names
in Radar settings `vendor_names`; set `vendor_override: true` on an account
to treat a vendor as a prospect (for example a partner deal).

## 5. Deep dives (Master Prospector)

Up to `research_per_run` accounts a day (Strong, two or more signal types, or
surging; not researched in 30 days), plus up to `research_backlog_per_run` (5)
accounts that have never had a deep dive, best score first, get a deep dive.
Accounts that already have a dive waiting don't count against the day's slots,
and a dive left "running" by a restart goes back in the queue after 30 minutes
(failed after 3 cut-offs, so one account can't block the queue). Run counts show
`never_researched`, the backlog still waiting. A deep dive has: numbered sources from their
own signals and fresh news, Solix facts from the site knowledge base, and a model
from `llm.py` (free tiers first). Without a model, a rules-based brief is drafted
from the signals. Every draft is checked:

- the first-touch email must not name a competitor (blocks approval);
- citations must point at real sources (blocks approval);
- pricing language and long emails are flagged.

Drafts wait in **Radar → Review** until a person approves them. Only an approved
deep dive scoring 6 or more marks an account **Ready for outreach**.

## 6. Account status

New → Researching → Ready → Contacted → Replied → Meeting booked → Opportunity →
Won, plus Lost, Not a fit and Excluded. The system only moves accounts forward.
A lead on the account reaching SQL, opportunity or won moves the account to
match, and also excludes it from automated outreach (the rep is working it).

## 7. EchoLocate outbound

1. **Contacts** come from deep dives, CSV import or the account drawer, with
   their source recorded (GDPR Art. 14). Email is checked for a mail server;
   with `REACHER_URL` set, the mailbox itself is verified. An address confirmed
   another way (a reply, Seamless) can be **marked verified**, which records who
   did it; a bounced or invalid address cannot.
2. **Gate** (`compliance.gate`), checked at enrollment, approval and every send:
   verified business email (a warning instead when Compliance allows unverified
   addresses), name, title, lawful basis, not suppressed, not in Germany or
   Poland, account not excluded, account has a signal and a score of at least
   30, a signed Legitimate Interest Assessment for the region, and not already
   in another active sequence. The region is the contact's country, else the
   account's HQ, else its routed territory and signal countries (most Radar
   accounts have no HQ on file). A sequence written for another region is
   refused.
3. **Personalisation**: a two-sentence opener grounded in the account's strongest
   signal or approved deep dive. It never names a competitor and never quotes
   prices, and it's rejected and replaced if it does.
4. **Approval** (on by default): enrollments wait in **Outbound → Approvals**.
5. **Sending**: within the daily cap and send window, through `dry_run` (records
   only), `smtp` (your existing transport, with a one-click List-Unsubscribe
   header, the postal address and an unsubscribe link) or `instantly` (the lead
   and every personalised step go to an Instantly campaign as custom variables).
6. **Replies** arrive from the Instantly webhook or are logged by hand, and are
   classified as interested, meeting, objection, referral, forward, out of
   office, not interested or unsubscribe:
   - interested or meeting: every other touch stops, the person becomes an MQL
     (meeting: SQL) lead in the existing funnel, and the owner gets an email.
     Slack and Digiprise are pushed;
   - objection: paused for 90 days;
   - out of office: paused until they're back;
   - referral or forward: new contacts are added;
   - not interested or unsubscribe: suppressed immediately.
7. **Guardrails**: a 7-day bounce rate over 3% pauses all sending. The watchdog
   alerts on a stalled Radar run (over 26 hours) or a stalled sender (over 45
   minutes while sending is on), on unassigned strong accounts, and on failed
   deliveries.
8. **A/B**: variants alternate until each has 50 first sends; then new
   enrollments get the variant with the higher positive-reply rate.
9. **Learning**: every Monday, with 20 or more outcomes, signal-type weights are
   re-learned from which accounts replied or booked meetings.

## 7b. Hardening from the EchoLocate engineering spec (Nov 2026)

The engineering spec for EchoLocate reviewed this implementation's design against its own; these came from it.

| Area | What MarkHub does now | Code |
|---|---|---|
| Exactly-once sending | A send row is written *before* the provider call under a unique (enrollment, step) key. A send that may have gone out is never repeated; a refused one retries on the same row. Instantly gets a deterministic `idempotency_key` | `deliverability.py`, `outbound.send_step` |
| Webhooks | Instantly and Dripify events get a derived de-duplication key (they carry no event id); the hand-off row becomes step 1 rather than a second send; a bounce marks only the email that bounced; Instantly's own label after our classification is noted, and acted on only to stop contact | `outbound.instantly_webhook`, `dripify_webhook` |
| Deliverability | Bounce and complaint rates per sending domain, 7 days, judged only after 30 sends: 1% bounce or 0.1% complaints holds new enrollments; 2% bounce or 0.3% complaints pauses sending. Mailboxes verified 30+ days ago are re-checked before the first email | `deliverability.py` |
| Grounding | Every claim in an opener (model draft or human edit) is checked: each figure and named product or system must appear in its evidence (signals and deep dive for the prospect, Solix's published content for Solix), and claims about the prospect need semantic support. An unsupported claim blocks approval. `GROUNDING_JUDGE=1` adds a model judge | `grounding.py` |
| AI Act evidence (C-17) | Every enrollment and send carries the drafting model, prompt version (content hash) and approving reviewer; every model call is in `llm_calls` | `llm_log.py` |
| Replies | Opt-out phrases win over everything, without a model. A reply with mixed intents, low confidence or a colleague named in an auto-reply goes to **Outbound > Review** and pauses that person's sequences until someone decides | `outbound.classify`, `_hold_for_review` |
| Country rules | Allow-list per country (opt-out / role-relevant / generic address / consent), UK corporate subscribers only, logged role relevance and consent records; unknown countries take the strictest rule. Rows not confirmed by counsel are marked | `country_policy.py` |
| One channel per person | A shared ledger keyed on LinkedIn id and hashed email: the first channel owns the person for 90 days. Touches made outside MarkHub can be logged | `ledger.py` |
| LinkedIn | Dripify hand-off into campaigns built in Dripify's UI; 15 a day and 80 a week per seat; any seat error pauses the channel | `linkedin.py` |
| Seamless.AI | Research by LinkedIn URL, email or name plus company; only gate fields are kept, tagged by vendor and purgeable; do-not-email goes to suppression | `seamless.py` |
| Art. 14 and retention | The first email carries the notice with the named source. Sourced contacts with no notice by day 30, and non-responders after the retention period, are purged. **Report-only until switched on** in Compliance | `retention.py` |
| A/B | Sample size declared up front from a two-proportion power calculation (about 1,140 per variant to detect a doubling from 2%), then a significance test; otherwise the control stays | `outbound.ab_update` |
| Learning | "Contacted, no reply" counts as a no only 21 days after the first send | `outbound.learn` |
| Watchdog | Adds: model shutdown dates, approval backlog over 48 h, review lane over 24 h, sends stuck mid-call, daily model-call budget, and a ping to an external dead-man's switch (`DEADMAN_URL`) | `ops.watchdog` |

### 7c. Spec gaps closed in December 2026

A line-by-line audit against the engineering spec found these not yet built; they are now.

| Spec | What MarkHub does | Code |
|---|---|---|
| §12 step 7: a person reviews a weight change | The Monday re-learn stores a **proposal**; nothing changes until an admin approves it on Journey (Signal-weight review). "Apply without review" can be switched on; each applied change keeps what it replaced (last 20) | `outbound.learn`, `decide_learning`, `GET/POST /api/admin/outbound/learn…` |
| Step 16: BDR assignment | The owner's BDR from the territory roster is set on the lead and alerted on a positive reply | `radar_service.bdr_for`, `outbound.promote_to_lead` |
| G3 confidence gate | Also blocks sales, marketing, HR, recruiting, assistant, intern and student titles, and accounts with no known employee count or revenue (switchable: `require_company_size`) | `compliance.gate` |
| G10 Europe volume | At most `eu_account_email_cap` (100) emails per EU/UK account, ever | `compliance.gate` |
| §3 state machine | The sender itself refuses a draft nobody approved while approval is required: it goes back to *pending approval* | `outbound.send_step` |
| Priority service level | Strong accounts not in outreach 24 hours after turning Strong are counted (SLA gate on Qualify) and listed under Needs you. `strength_since` records when an account reached its tier | `pipeline._qualify`, `radar_service._compute` |
| §10 first touch | The shipped first email has no link; sequences with a link in the first email or touches under 3 days apart carry a warning, in the list and live in the editor | `outbound.lint_sequence` |
| C-18 chatbot disclosure | Sol introduces itself as Solix's AI assistant | `ConciergeWidget.jsx` |
| Go-live | A readiness checklist (below) | `golive.py` |

### 7e. CRM link (December 2026)

| Spec | What MarkHub does | Code |
|---|---|---|
| G1 exclusion from a fresh `active_deals` snapshot | The gate reads the CRM copy: open deal, customer, or a loss inside the cooling-off days blocks outreach | `crm.gate_findings`, `compliance.gate` |
| Territory routing gated on the DigiPrise workflow | The Digiprise deal owner routes the account when active; otherwise the territory roster | `radar_service` |
| W8 DigiPrise push / read-back | Push stays one-way through the outbox; the CRM pull and webhook are a separate read path | `ops.digiprise`, `crm_sync.py` |

Full CRM guide: [`crm.md`](crm.md).

### 7d. Go-live readiness (Journey → Go-live readiness)

`GET /api/admin/pipeline/readiness` checks three lists. **Sandbox** must be clear before testing with
real accounts (nothing leaves while the provider is dry run or the live-send switch is off); **Live**
must be clear before the server's `OUTBOUND_LIVE_SENDING` switch is turned on. Each check says what it found and
the exact fix.

| List | Checks |
|---|---|
| Platform | `JWT_SECRET` 32+ characters, `UNSUBSCRIBE_SECRET`, an AI model key, watchdog ran in the last hour, `DEADMAN_URL` |
| Sandbox | every routed rep has an email; accounts needing routing; dry run / switch off; human approval on; a send has gone through the journey |
| Live | signed LIA per region; DPIA reference and date, and RoPA reference (Compliance → Records); sender name and postal address; `PUBLIC_API_URL`; an email provider; `INSTANTLY_WEBHOOK_SECRET` when Instantly sends; SPF, DMARC (policy shown) and DKIM on the sending domain, looked up live; `REACHER_URL` verifier; country rules confirmed by counsel; website-visitor signal review (C-22) recorded or the source off; retention enforcement; `#replies` Slack; DigiPrise; the live-send switch itself |

Operating sequence: clear Platform and Sandbox → run a week in dry run with real accounts and approvals →
clear Live → turn on `OUTBOUND_LIVE_SENDING` with a low daily cap → raise the cap as bounce and complaint rates hold.

## 8. Compliance

- **Suppression**: unsubscribes, bounces, not-interested replies, rep DNCs and
  erasures. Erasures keep only a SHA-256 of the address.
- **Erasure** (Art. 17): one request deletes the person from contacts, leads,
  submissions, browsing, chats, trial accounts, registrations and outreach
  history, and queues deletion in Instantly and Digiprise.
- **LIA register**: sending to a region stays blocked until its LIA is signed by
  an admin or a user with the Compliance role.
- **Blocked countries**: Germany and Poland by default (UWG §7, PKE Art. 398), on top of the country policy engine (7b).

## 9. Running it

- **Daily**: `.github/workflows/radar-daily.yml` at 05:00 UTC runs
  `python radar_run.py daily` against the same MongoDB. Set the repository
  secrets it lists. **Run now** in the admin does the same in the API process.
- **Continuous**: inside the API, the outbox delivers every minute, the sender
  runs every 10 minutes, and the watchdog every 30 minutes. `POST /api/ops/tick`
  with `X-Ops-Token` lets an external scheduler drive the same work.
- **Import** the original Leads Radar from **Radar → Setup → Import** (its
  `radar.html` or JSON). Owner, Status and Notes columns are kept.
- **Going live**: [`GO-LIVE.md`](GO-LIVE.md) lists every account, key and
  setting, in order.
- **Legacy**: `GET /api/admin/radar/legacy.json` returns the original page's
  JSON contract, and `export.xlsx` the workbook layout.

## 10. How the pieces link

One person is one **lead** (by email); one company is one **account** (by
domain or name). Every feature writes to those two, so each screen can show
and link to the others.

| When this happens | It also updates |
|---|---|
| A form, chat booking, trial or event registration | The lead (score, stage, first touch); its account (website-intent signal, score, status); any outbound contact with that email (linked, active sequence stopped, #pipeline hand-off) |
| An account gains a domain (import, collector, edit) | Earlier leads and contacts with that email domain are linked to it |
| An account has an owner | Its unowned leads take that owner (logged on the lead); a lead someone else owns is flagged in #conflicts, never moved |
| An outbound email is sent | Account status Contacted; the lead's first touch is credited to outbound if the email came first |
| A reply is classified | Interested/meeting: sequence stopped, lead MQL/SQL, account Replied/Meeting booked, owner emailed, Slack and Digiprise. No/unsubscribe: suppressed, lead marked do-not-contact |
| A lead's stage changes | Its account moves forward (never back) and is excluded from automated outreach at SAL+; the gate blocks cold email to people at SQL+; #pipeline and Digiprise hear about SQL/opportunity/won/lost |
| An event check-in | The lead's score and timeline, then its account |
| An erasure | Every collection above, plus account history and queued Slack/Digiprise/email jobs; only a hash remains on the suppression list |

**Measured where**: the lead page timeline (forms, pages, stages, asset
emails, outbound emails and replies, owner changes, suppressions, check-ins);
the account drawer (signals, deep dive, contacts, website leads, history);
Outbound → Overview (sends, bounce, replies, day-30 checklist); the dashboard
(lead sources including *Outbound (Radar)*, pipeline from Radar accounts and
outbound, and the account funnel from signal to won). The leads list filters
`linked=radar|outbound|dnc` and `channel=outbound` open the leads behind each
number.

## 11. One view of the journey (Admin → Pipeline → Journey)

`pipeline.py` reads every part above together, in the order a lead travels, for the Journey screen and the
sidebar counts. Read-only; each block appears only for users who can see its feature.

| Endpoint | What it returns |
|---|---|
| `GET /api/admin/pipeline` | The five spec stages plus the learning loop (numbers, gates G1–G11 and R1–R3 with their state, work waiting on a person), the control plane (sending mode, live-send switch, LIAs, watchdog, alerts) and every connector's sync state (Radar, website, Seamless.AI, verifier, Instantly, Dripify, DigiPrise, Slack, AI models) with when it last spoke |
| `GET /api/admin/pipeline/badges` | Approvals, reply review, deep dives and form inbox waiting, for the sidebar |
