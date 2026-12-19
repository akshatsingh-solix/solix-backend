# Solix backend

FastAPI + MongoDB API for the [Solix Technologies site](https://github.com/akshatsingh-solix/Website).
This repository is the whole backend and deploys on its own; the Website
repository holds every screen (the public site **and** the `/admin`
dashboard) and deploys separately to GitHub Pages, which only serves static
files. Neither repository needs the other's code: they meet over HTTPS.

## How the website and this API connect

| Direction | Setting | Where it is set |
| --- | --- | --- |
| Website → API | `BACKEND_URL` (this service's public URL, no trailing slash) | Website repo: Settings → Secrets and variables → Actions → **Variables**. The site build turns it into `REACT_APP_BACKEND_URL`. |
| API accepts the website | `CORS_ORIGINS` (the site's origin, e.g. `https://akshatsingh-solix.github.io`) | This service's environment (`render.yaml`) |
| API links back to the site | `SITE_URL` (e.g. `https://akshatsingh-solix.github.io/Website`) | This service's environment |
| Sol learns the site | `SITE_KNOWLEDGE_URL` (`<SITE_URL>/sol_knowledge.json`, which every website deploy publishes) | This service's environment |
| Publishing rebuilds the site (optional) | `GITHUB_DEPLOY_TOKEN` | This service's environment |

All of it is plain HTTPS, so either side can move to another host by
changing these values; nothing is copied between the repositories by hand.

## What works without extra setup

Once deployed with a database and the four required secrets below, everything
works except two optional Emergent-platform integrations:

- **AI concierge chat (Sol)** — needs one free AI key such as
  `GROQ_API_KEY` (see "Sol" below). Without one, `/api/chat/stream` returns a
  clean 503 and the widget answers with its built-in scripted concierge.
- **Outbound lead email alerts** (`EMERGENT_EMAIL_KEY`) — without it, leads
  still save to MongoDB and show up in the admin dashboard; only the email
  ping to your sales inbox is skipped.

Everything else — lead capture forms, the admin dashboard (`/admin`, login
`ADMIN_EMAIL`/`ADMIN_PASSWORD`), newsroom, press-release PDF downloads — works
fully with just MongoDB configured.

## Lead intelligence, content publishing and caching

- **Intent scoring**: consent-gated behaviour tracking (`POST /api/track`)
  scores each product; every form, trial sign-up and chat booking becomes one
  lead per email, tagged to the product line with the most intent and
  promoted to MQL on a hand-raise or score threshold. Model and tuning:
  [`docs/lead-intent-methodology.md`](docs/lead-intent-methodology.md).
- **Admin** (`/admin`): leadership dashboard, filterable leads with saved
  views, bulk updates, CSV/Excel export, lead timelines, and staff roles
  (admin, sales, content editor, read-only leadership).
- **Content publishing**: blogs, white papers, datasheets, case studies,
  webinars and marketing material with drafts, scheduling, versions, file
  uploads (stored in MongoDB) and gated downloads. Published items reach the
  site within about a minute. Optional `GITHUB_DEPLOY_TOKEN` also triggers a
  static rebuild so the content is baked into the site's pages.
- **Caching**: gzip, ETag/304 and `Cache-Control` on public content, a short
  in-process cache for published content and reports, and a 180-day TTL on
  raw events.
- **Load and memory** ([`perf.py`](perf.py)): sized for one process on 512 MB and a tenth of a CPU. JSON responses
  are encoded once by the C encoder (about 9x less CPU on large lists, same output); exports and generated files run
  `HEAVY_CONCURRENCY` (2) at a time; long background jobs pause while people are waiting for pages; database and
  worker threads are capped; uvloop and httptools serve HTTP. Ops > Health shows memory and how long requests wait.

## Radar and EchoLocate

- **Radar** (Admin → Radar): companies with a live competitive signal
  (competitor job postings, problem postings, DNS/certificate fingerprints,
  filings, tenders, news, website intent), scored, routed to the right rep,
  researched with cited deep dives, and tracked per viewer. It imports the
  original Leads Radar (`radar.html`) and exports its JSON and workbook layout.
- **EchoLocate** (Admin → Outbound): verified contacts, a compliance gate
  (suppression, Germany/Poland, LIA, exclusions, confidence), signal-grounded
  sequences with A/B variants and human approval, sending via SMTP or Instantly,
  reply classification, lead writeback, Slack/Digiprise pushes, bounce
  auto-pause, a watchdog and weekly learning.
- **Free data sources with failover** (Admin → Radar → Setup → Data sources): every
  Radar function (web search, page reading, news, job postings, company size and HQ,
  people, email finding and verification, website-visitor companies, DNS history,
  tenders and public spend) walks a chain of four to ten mostly free providers. A
  provider that is rate limited or out of credits rests and the next one answers;
  each is paced to its free allowance, counted in MongoDB. Accounts are segmented
  enterprise / mid-market / small business. Sign-up list:
  [`docs/radar-free-sources.md`](docs/radar-free-sources.md); step-by-step go-live:
  [`docs/radar-sources-go-live.md`](docs/radar-sources-go-live.md).
- **AI tools and MCP** (Admin → AI tools): one tool registry for Sol, connected assistants and the admin, with a
  sub-millisecond semantic router (only the tools a request needs are loaded), least-privilege scoping,
  read-only by default, and a dry run plus single-use confirmation before any change. MarkHub is an MCP
  server at `/api/mcp`. Method and measured accuracy: [`docs/ai-tools-mcp.md`](docs/ai-tools-mcp.md).
- **Internal traffic** (Admin → Settings → Internal traffic, and the Hidden / Included / Only switch in the
  admin header): Solix's own people, recognised by email domain, an address list, MarkHub users and the team,
  office/VPN IP ranges, the visitor network lookup and browsers that sign in to MarkHub, are flagged on every
  visitor, event, lead, form, chat and event registration, and left out of every metric, alert, Radar signal
  and outbound hand-off by default. Method: [`docs/internal-traffic.md`](docs/internal-traffic.md).
- **CRM** (Admin → CRM): Digiprise deals, companies and contacts, linked to Radar, EchoLocate and leads;
  deal and revenue movement by product and rep, comparisons and reports. Guide: [`docs/crm.md`](docs/crm.md).
- **Core controls** (Settings, owner only): integrations, the Digiprise connection, CRM data, access, AI tools,
  live sending and bulk data stay with the owner (`OWNER_EMAILS`) unless delegated. See [`docs/access-control.md`](docs/access-control.md).
- **Storage** (Settings → Storage, owner only): keeps the database under 55% of its plan by clearing old logs,
  caches and raw events; large imports are checked first. See [`docs/storage.md`](docs/storage.md).
- Daily job: `.github/workflows/radar-daily.yml` (needs the `MONGO_URL` and
  `DB_NAME` secrets). Full method: [`docs/radar-echolocate.md`](docs/radar-echolocate.md).

## Sol, the AI concierge

Sol answers visitors in the site's chat widget. Full guide (control panel,
security layer, learning, local model, testing): [`docs/sol-ai.md`](docs/sol-ai.md).

- **Open conversation.** Sol answers general questions (concepts, regulations,
  architecture, competitors, small talk) from the model's own knowledge and
  reasoning, and uses site content as the authority for Solix-specific facts
  (products, outcomes, pricing, customers), which it never invents.
  Comparison questions ("how is it better", "vs X") always bring in the
  differentiators. Temperature, answer length and the rest are set in
  Admin → Conversations → Control.
- **Grounded answers.** `sol_knowledge.json` holds every product, solution,
  industry, article, press release, job, partner programme and service page
  of the site (~150 sections, each with its URL), generated in the Website
  repo by `frontend/scripts/sol-knowledge.js` and published with every site
  deploy. With `SITE_KNOWLEDGE_URL` set, the API pulls the live copy every
  few hours; the file committed here is only the fallback for when the site
  cannot be reached. All published CMS content (including imported pages and
  lead magnets: gated items contribute summary, topics and form path) and
  admin-approved learned answers are merged in at startup, on every publish,
  and every 10 minutes. Each question
  is matched with BM25 keyword search in-process, and the best sections go
  into the prompt, so Sol quotes the site and links the page it drew on.
- **Tools.** `search_site`, `create_demo_request` and
  `request_expert_contact`; bookings and questions become scored leads with
  `source: chat` and trigger the sales alert.
- **Lead capture.** Every visitor message is scanned for an email, phone,
  name, company and job title (`chat_leads.py`), before any model runs, so
  capture never depends on the model and still works when no AI provider is
  up. The model adds what it understands from context via the
  `save_visitor_details` tool. Each conversation keeps one `chat` submission
  in the form inbox; once it has an email it becomes a scored lead (tag
  `chat`, linked to the visitor's browsing) and sales gets one "Chat lead"
  alert. Work-email domains fill in the company. Demo bookings need only an
  email and reuse details shared earlier. Sol is prompted to earn at least
  one contact detail per conversation without holding answers back.
- **Context.** The visitor's current page, the recent conversation (trimmed
  to a token budget) and their site language.
- **Failover.** Providers and models are tried in order; one that is rate
  limited, down or returns an empty reply is skipped and rested for a minute.
  If all fail, the widget falls back to its scripted concierge.
- **Limits.** Each request stays under `SOL_INPUT_TOKEN_BUDGET` (default
  5000) input tokens and the admin's answer-length cap, so it fits Groq's
  free 8K tokens-per-minute cap. Visitors are rate-limited per session
  (20 per 5 min), per IP (60 per hour) and per day (set in Control), and at
  most `SOL_MAX_CONCURRENT_STREAMS` (default 80) answers stream at once.
- **Protection.** Coding requests, jailbreaks, key/model probes, hacking and
  free-LLM use are refused before any model is called (`sol_guard.py`), and
  every reply is scrubbed of code blocks and anything key-shaped.
- **Admin → Conversations** (admin and sales roles): every conversation with
  the visitor profile, the model that answered, latency and guard events;
  tabs for Control, Knowledge (gaps, learned answers, admin-only web
  research) and Quality. `GET /api/chat/status` says only whether AI is on.

Set at least one key (Groq alone is enough):

| Provider | Env var | Default models (override with) |
|---|---|---|
| Groq | `GROQ_API_KEY` | `openai/gpt-oss-120b,openai/gpt-oss-20b` (`SOL_GROQ_MODELS`) |
| Google Gemini | `GEMINI_API_KEY` | `gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite` (`SOL_GEMINI_MODELS`) |
| Mistral | `MISTRAL_API_KEY` | `mistral-small-latest` (`SOL_MISTRAL_MODELS`) |
| OpenRouter | `OPENROUTER_API_KEY` | `CHAT_MODELS` (or `SOL_OPENROUTER_MODELS`) |
| OpenAI (paid) | `OPENAI_API_KEY` | `OPENAI_MODEL` (default `gpt-4o-mini`) |
| Your own local model (Ollama, llama.cpp, vLLM) | `SOL_LOCAL_BASE_URL`, `SOL_LOCAL_API_KEY` (optional) | `qwen2.5:7b-instruct` (`SOL_LOCAL_MODELS`) |
| Any OpenAI-compatible server | `SOL_CUSTOM_BASE_URL`, `SOL_CUSTOM_API_KEY`, `SOL_CUSTOM_MODELS` | — |

`SOL_PROVIDER_ORDER` (default `gemini,groq,mistral,openrouter,openai,custom,local`)
sets the order among the providers that have keys until an admin saves an
order in Admin → Conversations → Control, which then wins. With Groq only, free
limits (per model: 30 requests/min, 1,000/day, 8K tokens/min, 200K
tokens/day) cover roughly 100+ visitor messages a day. Free tiers may use
prompts to improve their models; switch to a paid key (same variables)
before handling sensitive customer data.

## Deploy (Render, free tier)

1. **Database**: create a free cluster at https://www.mongodb.com/cloud/atlas,
   add a database user, allow network access from anywhere (0.0.0.0/0), and
   copy the connection string.
2. In the [Render dashboard](https://dashboard.render.com), **New > Blueprint**,
   point it at this repo — `render.yaml` defines the service.
3. When prompted, fill in the secrets Render marks as required:
   - `MONGO_URL` — the Atlas connection string from step 1
   - `ADMIN_EMAIL` / `ADMIN_PASSWORD` — your admin login for `/admin`
   - (`JWT_SECRET` is generated for you; `DB_NAME` and `CORS_ORIGINS` default
     to sensible values — edit `render.yaml` if you need different ones)
4. Deploy. Render gives you a URL like `https://solix-backend.onrender.com`.
5. In the **Website** repo, add that URL as a repository variable named
   `BACKEND_URL` (Settings → Secrets and variables → Actions → Variables),
   then re-run the "Deploy frontend to GitHub Pages" workflow so the frontend
   build picks it up.

Any other Python host (Railway, Fly.io, a VM) works too — the `Dockerfile`
here builds and runs the same service; just set the same environment
variables (see `.env.example`).

## Local development

```bash
cp .env.example .env   # fill in MONGO_URL, JWT_SECRET, ADMIN_EMAIL, ADMIN_PASSWORD
pip install -r requirements.txt
uvicorn server:app --reload
```

## Content management, migration and gated asset emails

- **Built-in content**: Admin > Content > "Manage built-in content" takes the
  website's original articles, resources and press releases under CMS
  management (`POST /api/admin/content/import-builtin`). They keep their
  original dates; editing one replaces the built-in copy on the site, and
  unpublishing or archiving it hides it (`/api/content` lists these slugs as
  `withdrawn`).
- **Website migration** (`migrate.py`, Admin > Migrate): imports from a
  WordPress site (REST API), a sitemap, an RSS/Atom feed, a list of URLs or a
  CSV/JSON export. Preview first, then run as a background job with progress,
  a log and cancel. Original publish dates and source URLs are kept, types are
  detected from URLs and categories, and images and linked PDFs can be copied
  into the file store. `GET /api/admin/migrations/redirects?format=csv|nginx|apache`
  gives the 301 map for the old web server. Only public http(s) addresses are
  fetched.
- **Gated asset emails** (`delivery.py`): every download-form submission with a
  `resource_slug` emails the visitor a signed download link (and the file as
  an attachment when the transport allows and it is small enough). Built-in
  articles get a link that reopens the full article. Settings, a delivery log,
  resend and a test send live in Admin > Settings. Needs an email transport
  (SMTP, Resend or Emergent) plus `PUBLIC_API_URL` and `SITE_URL`; see
  `.env.example`.
- **Site settings** (`site_settings.py`): the announcement bar and the
  SOLIXEmpower promo, editable in Admin > Website (`GET /api/site`).
