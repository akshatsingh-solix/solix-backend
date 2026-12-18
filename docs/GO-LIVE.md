# Going live: Radar and EchoLocate

Everything below is set from the Render dashboard, the GitHub repository
settings or the admin. No code changes are needed. Steps are in the order to do
them; each says who does it and whether it costs anything.

## Open follow-ups (noted 25 Nov 2026)

Deferred on purpose; nothing is broken without them. Tick them off here when done.

- [ ] **`DEADMAN_URL`** (5 min, free, do this first). The watchdog checks MarkHub every 30 minutes, but if the API
      itself is down it can't tell anyone. Sign up at healthchecks.io, create a check (period 30 min, grace 15 min,
      alerts to email or Slack), copy its `https://hc-ping.com/...` URL into Render → Environment → `DEADMAN_URL`.
      Within half an hour the check should show "up". From then on, silence is the alert.
- [ ] **`TOOL_CONFIRM_SECRET`** (1 min). A separate key for the one-time confirmation codes the AI tools need before
      any change. Today they're signed with the login secret (`JWT_SECRET`), which works; a separate key can be reset
      on its own without logging staff out. Any random string of 48+ characters in Render → Environment.
- [ ] **Keep-awake check.** Render's "free instance will spin down" banner is normal, but MarkHub pings itself every
      10 minutes to stay awake. If requests still take ~50 s after a quiet spell, confirm `PUBLIC_API_URL` is
      `https://solix-backend-mf5w.onrender.com` and `KEEP_AWAKE` isn't `0`.
- [ ] **Watch memory for a week** after the 25 Nov fixes (deploy `b790d5e`): MarkHub → Outbound → Health → "API memory"
      should stay well under 400 MB, and Render's "exceeded its memory limit" emails should stop.
- [ ] **Check the daily Radar run completes** (fix of 25 Nov). It had been freezing the API on Render's 0.1 CPU, so
      Render restarted the instance mid-run and the run restarted from scratch every 3 hours, never finishing. Now:
      long loops pause so health checks are answered; the run checkpoints after each step and every 50 accounts
      scored; a run that goes quiet for 15 minutes is resumed from its checkpoint (never skipped, never started over,
      no digest emailed twice), as many times as it takes. After 3 interruptions in a day the watchdog also says so
      (`radar_interrupted`). Since the second 25 Nov fix, collect saves each source (job boards, job market,
      filings, tenders, DNS...) as soon as it finishes: before, the whole day's signals were written only at the very
      end of collect, so a restart anywhere in it created no new accounts at all. The run also beats every minute
      while alive, and a run left over from the previous day is closed instead of resumed. In the run record, check
      `companies_new`, `signals_new` and `progress.collect_done`. After the next 05:00 UTC run, Ops > Health > "Radar daily run" should show a successful
      run, and Render should show no "HTTP health check failed" events. If interruptions keep showing up, move the
      run to GitHub Actions (free, 2 CPUs): add the `MONGO_URL` and `DB_NAME` repository secrets, set
      `RADAR_DAILY_UTC=off` on Render, and add a `schedule:` trigger to `.github/workflows/radar-daily.yml`.
- [ ] **Before any live outreach**: the checklist in section 9b (counsel on country rules, contact countries,
      retention purge, privacy notice URL), then `OUTBOUND_LIVE_SENDING=1`.

The Radar's free data sources (backup providers for search, jobs, people, emails,
company size, website visitors, DNS and tenders) have their own step-by-step
guide: [`radar-sources-go-live.md`](radar-sources-go-live.md).

| | Free | Paid (optional) |
|---|---|---|
| Hosting, database, daily job | Render free, MongoDB Atlas free, GitHub Actions | |
| AI (openers, reply labels, deep dives) | Groq or Gemini free keys | |
| Alerts | Slack incoming webhooks | |
| Signals | Job boards, DNS, news, SEC, EU tenders | Crustdata job index (credits) |
| Sending | Google Workspace / Microsoft 365 mailbox on a secondary domain | Instantly (existing subscription), ~$10/yr for the domain |
| Mailbox verification | Mail-server check, "Mark verified", bounce auto-pause | Reacher on a VPS with port 25 open (~€4/month) |

## 1. Merge and deploy (admin, 10 minutes)

Done on 2026-10-21: solix-backend #17, #18 (submissions lock) and #19
(cross-links), then Website #38 and #39. Before any real email goes out, also
merge **solix-backend #20**: it stops overlapping runs from sending the same
email twice, which step 3b makes likely.

Sign in to the admin: **Radar** and **Outbound** appear in the section bar.

## 2. Render environment (admin, 10 minutes)

Render → *solix-backend* → **Environment**. Generate random values with
`python -c "import secrets; print(secrets.token_urlsafe(32))"`.

| Variable | Needed for | Value |
|---|---|---|
| `PUBLIC_API_URL` | download and unsubscribe links in emails, Instantly webhook | set by `render.yaml` to `https://solix-backend-mf5w.onrender.com` (the older `solix-backend.onrender.com` is no service) |
| `UNSUBSCRIBE_SECRET` | signing unsubscribe links | generated by `render.yaml`, so rotating `JWT_SECRET` never breaks them |
| `MARKHUB_SECRET_KEY` | encrypting stored secrets (Digiprise token and webhook secret, file-storage secret) | generated by `render.yaml`. Set it once and keep it. Secrets saved before it existed (keyed from `JWT_SECRET`) move to it at the next start; after that `JWT_SECRET` can be rotated. To rotate this key, put its old value in `MARKHUB_SECRET_KEY_OLD` for one restart |
| `OPS_TOKEN` | the external scheduler in step 3b (`POST /api/ops/tick`) | random; without it the tick answers 401 |
| `GROQ_API_KEY` or `GEMINI_API_KEY` | openers, reply classification, deep dives | free key from console.groq.com or aistudio.google.com. Without one, openers come from the deep dive and replies are labelled by rules |
| `SMTP_HOST` `SMTP_PORT` `SMTP_USER` `SMTP_PASSWORD` `EMAIL_FROM` (or `RESEND_API_KEY` + `EMAIL_FROM`) | **every email the backend sends**: lead alerts, gated-asset emails, event confirmations, password resets, owner reply alerts, digests | your company mail server or Resend; without one, no email goes out at all |
| `CRUSTDATA_API_KEY` | paid job index | only if you buy credits |
| `INSTANTLY_API_KEY`, `INSTANTLY_WEBHOOK_SECRET` | sending through Instantly | API v2 key (Instantly → Settings → Integrations → API keys) and a random secret |
| `REACHER_URL`, `REACHER_TOKEN` | mailbox verification | see step 7 |
| `DIGIPRISE_BASE_URL`, `DIGIPRISE_API_TOKEN`, `DIGIPRISE_WEBHOOK_SECRET` | Digiprise connection | from the Digiprise team, or set them in Settings → Digiprise connection (saved values win). `DIGIPRISE_URL` and `DIGIPRISE_TOKEN` are deprecated fallbacks |
| `SLACK_WEBHOOK_REPLIES` / `_PIPELINE` / `_CONFLICTS` / `_WATCHDOG` | Slack alerts | or paste them in the admin (step 8) |

Save; Render restarts the API. The API runs its own loop while awake (deliveries
every minute, the sender every 10 minutes, checks every 30). Render's free tier
sleeps after 15 idle minutes, and the Website repo's *Keep backend warm*
workflow actually fires every 30–45 minutes, so step 3b is needed.

## 3. Daily Radar job (admin, 10 minutes)

solix-backend on GitHub → **Settings → Secrets and variables → Actions**.

- **Secrets**: `MONGO_URL`, `DB_NAME` (same as Render), `GROQ_API_KEY` and/or
  `GEMINI_API_KEY` / `OPENROUTER_API_KEY`, `SMTP_HOST`, `SMTP_PORT`,
  `SMTP_USER`, `SMTP_PASSWORD` or `RESEND_API_KEY`, `EMAIL_FROM`, and
  `CRUSTDATA_API_KEY` if you have it.
- **Variable**: `SITE_URL` = `https://akshatsingh-solix.github.io/Website`
  (links in the digest emails).
- MongoDB Atlas → **Network Access** must allow `0.0.0.0/0`: GitHub runners
  have changing addresses.
- Test it: **Actions → Radar daily run → Run workflow** (steps `daily`). It then
  runs by itself at 05:00 UTC and emails each rep their digest.

## 3b. Keep the API awake and the sender running (admin, 5 minutes, free)

1. Sign up at **cron-job.org** (free).
2. Create a cron job:
   - URL `https://solix-backend-mf5w.onrender.com/api/ops/tick`, every 5 minutes.
   - Under *Advanced*: request method **POST**, header `X-Ops-Token` with the
     `OPS_TOKEN` value, timeout 30 seconds.
3. **Test run**: expect `200` with JSON counts (`401` means the token doesn't
   match Render's).

Each call wakes the API and delivers queued Slack/Digiprise/email, runs the
sender (within the send window and daily cap) and the health checks.
Merge #20 first.

## 4. People and roles (admin, 10 minutes)

Admin → **Settings**.

- **Team logins**: a login per rep (*Sales*), one for whoever signs the
  Legitimate Interest Assessments (*Compliance*), and *Leadership (read-only)*
  for viewers.
- **Sales people**: every rep's name and email, with names spelled exactly as in
  the Radar territory table (for example "Bo Deas"). This is how routed accounts
  turn into emails and digests. The confirmed Solix mailboxes are applied on first
  start; anyone still on a first.last guess is flagged "unconfirmed". When someone
  leaves, use **Hand over**: their accounts, leads, BDR links and territory move to
  an existing rep or a new hire in one step, and the owner history is kept.
- An account's owner also becomes the owner of its unowned website leads
  (logged on the lead). A lead already owned by someone else is never moved; it
  is flagged in Slack #conflicts (step 8).

## 5. Radar (sales ops, 20 minutes)

Admin → **Radar → Setup**.

1. **Import from the Leads Radar**: choose the original `radar.html` (or its
   JSON). Accounts, signals, deep dives, Owner, Status and Notes come across;
   importing again never duplicates.
2. **Territories**: check the named accounts, US states, region owners, country
   overrides and the California split (ZIP 93600) with sales leadership, then
   **Save**.
3. **Sources**: job boards (`Company, domain, ats, board`), domains to
   fingerprint, and the source switches. Leave *Crustdata* off unless the key is
   set. **Save sources**.
4. **Run → Collect, score, research** once to see it work, then let the daily
   job take over.
5. Approve or reject drafted deep dives in the **Review** view. An approved deep
   dive raises the account's score.

## 6. Compliance before any email (Compliance role or admin, 30 minutes)

Admin → **Outbound → Compliance**.

1. **Legitimate Interest Assessments**: write one for each region you will email
   (US, UK, EU): purpose, necessity, balancing test, safeguards. **Save LIA**,
   then **Sign**. Nobody in a region can be enrolled until its LIA is signed.
2. **Sending** panel:
   - Postal address (it goes in every email) and sender name.
   - Daily cap: start at 20–30 per warmed mailbox.
   - Send hours (UTC), and a minimum account score of 30.
   - Blocked countries: Germany and Poland (prior consent required).
   - Approval required: keep it on.
   - **Verified emails only**: keep it on if you run Reacher (step 7). Without
     it, use **Mark verified** on contacts you have confirmed, or switch this
     off. Sending pauses itself above 3% bounces either way.
3. Leave **Provider: Dry run** and click **Turn sending on**. For a week,
   approve enrollments and read the openers in **Approvals**. Nothing is emailed.

## 7. Mailbox verification (optional)

Reacher (free, MIT) checks the mailbox itself, but it needs outbound port 25,
which free hosts (Render, Fly, Railway, Oracle) block. Run it on a small VPS
where port 25 can be opened (Hetzner or OVH, about €4 a month), then set
`REACHER_URL` and `REACHER_TOKEN`. To stay free, skip it: every address is still
checked for a mail server, reps can **Mark verified**, and the bounce
auto-pause protects the domain.

## 8. Notifications (admin, 10 minutes)

Admin → **Outbound → Health → Integrations**.

- **Slack**: create incoming webhooks (api.slack.com/apps → *Create app* →
  *Incoming Webhooks* → *Add New Webhook*, one per channel) and paste them:
  - **replies**: classified outbound replies;
  - **pipeline**: inbound hand-offs from outbound, SQL/opportunity/won/lost,
    new strong Radar accounts;
  - **conflicts**: a lead owned by someone other than its account owner;
  - **watchdog**: stalled jobs, bounce pauses, settings and LIA changes.
- **Digiprise**: now in Settings → Digiprise connection (events URL). See step 9c.

## 9. Real sending (admin)

Use a **secondary domain** (for example `trysolix.com`) with SPF, DKIM and DMARC,
warmed for 2–3 weeks. Never cold-email from `solix.com`. Resend, SendGrid and
similar services forbid cold outreach in their terms, so use one of these:

**Instantly (recommended, already licensed)**
1. In Instantly, create a campaign whose steps are only variables:
   subject `{{subject_1}}`, body `{{body_1}}`, then `{{subject_2}}` / `{{body_2}}`
   and so on, one step per sequence touch (up to 4). `{{opener}}`,
   `{{rep_name}}` and `{{unsubscribe_url}}` are available too. Attach the warmed
   sending accounts and set the schedule.
2. Admin → **Outbound → Compliance → Sending**: Provider **Instantly**, paste the
   campaign ID as the default (or per sequence under **Sequences**), **Save**.
3. **Outbound → Health → Connect Instantly webhook**: replies, bounces,
   meetings and unsubscribes then flow back by themselves.
4. Activate the campaign in Instantly.

**SMTP (a Workspace or 365 mailbox on the secondary domain)**
Set the `SMTP_*` variables to that mailbox, then choose Provider **SMTP / Resend**.
Emails carry a one-click unsubscribe header and link. Log replies in
**Outbound → Replies** (or forward them there), since there is no webhook.

## 9b. Before the first live send: what the spec review added (Compliance and admin)

1. **Country rules** (Outbound > Compliance): have counsel confirm each row marked unconfirmed; tick it once done.
   Unknown countries are blocked until a contact's country is set.
2. **Retention** (Outbound > Compliance): check the "due now" counts, then switch the purge on.
3. **Privacy notice URL**: set `privacy_notice_url` if it isn't `<site>/privacy`; the first email links it.
4. **Deliverability** (Outbound > Deliverability & channels): sending domains with SPF, DKIM and DMARC; watch the
   per-domain table during warm-up.
5. **LinkedIn** (optional): `DRIPIFY_API_KEY` and `DRIPIFY_WEBHOOK_SECRET`; build and start a campaign in Dripify on
   a seat whose owner agrees; put its id on a LinkedIn sequence; point the campaign's reply webhook at
   `/api/outbound/webhooks/dripify` with the `X-Solix-Webhook-Secret` header.
6. **Seamless.AI** (optional): `SEAMLESS_API_KEY` (Public API licence); try a few contacts with the Seamless button
   and check the credits logged in `vendor_usage`.
7. **Dead-man's switch** (recommended): a free healthchecks.io check, its ping URL in `DEADMAN_URL`.
8. **AI assistants** (optional): Admin > AI tools > Connect an AI assistant. Start with read-only tokens.

## 9c. Digiprise: first connect (owner, about an hour plus review)

All in Settings → **Digiprise connection**. Health is at `GET /api/admin/crm/connection/health` and in the readiness checks.

1. **Connect.** Enter the API address (https) and token. Leave the mode **off**. Import the latest CSV exports first if
   MarkHub has none yet.
2. **Test.** Press **Test**. It reads one page of each object and Digiprise's owner, pipeline, stage and source lists,
   and fills the maps where they are empty. Check **Maps**: every owner ID needs an email, every stage ID a MarkHub stage.
3. **Shadow.** Set the mode to **shadow** and press **Sync now**. MarkHub reads everything and writes nothing.
4. **Review.** Open the reconciliation report (`GET /reconcile`): how many Digiprise records already exist in MarkHub
   by ID, how many it would claim by a confident match, how many are new, ambiguous, or only in MarkHub, and which fields
   differ. Fix maps or records and run shadow again until it looks right.
5. **Claim.** Press **Claim** (`POST /claim`). The Digiprise IDs go onto the matched MarkHub records, so the first pull
   updates them instead of adding copies.
6. **Pull.** Set the mode to **pull**. Pulls run every hour and from **Sync now**. Turn the webhook on and give its URL
   and secret to the Digiprise team. Watch health: no partial runs, lag under a day, nothing unmapped.
7. **Two-way.** Set the mode to **two_way** once Digiprise accepts writes. Queued pushes go out; watch the dead letters
   and conflicts for the first days.

To go back, set the mode to **off** (nothing is deleted). The owner-only purge in Settings is the only way to clear CRM data.

## 10. Every day

- **Reps**: Radar → pick your name → open new accounts → add contacts from the
  deep dive → **Check gate** → **Enroll**.
- **Approver**: Outbound → **Approvals** → read, approve or reject.
- **Everyone**: replies stop the sequence and create the lead (meeting = SQL).
  Watch **Overview** (bounce under 3%, reply rate, the Day-30 checklist) and
  **Health** (all green).

## Decisions to make

- Make **solix-backend private**: its Action logs are public (the workflow only
  prints counts). The daily job fits well inside the private-repo free minutes.
- ~~Retire the old `Website/backend/` copy of the API.~~ Done: the Website
  repo no longer carries an API copy; the site publishes
  `sol_knowledge.json` and this API pulls it via `SITE_KNOWLEDGE_URL`.
- Have sales leadership confirm the territory table.
- Export from HubSpot before retiring it.
