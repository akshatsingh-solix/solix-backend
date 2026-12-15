# MarkHub × www.solix.com: test and go-live runbook

December 2026. The short, do-this-in-order version of [solixcom-integration.md](solixcom-integration.md).
Consent comes from the site's existing **CookieYes** banner: MarkHub tracks only visitors who accept **Analytics**.

## 1. Go / no-go gates

Nothing on the live site changes until every gate for that step is green.

| # | Gate | Owner | Needed before |
|---|---|---|---|
| G1 | ~~Merge pull requests #54 and #55~~ Done 14 Dec 2026: sandbox handling, consent hardening and 13-month retention are live on Render. | MarkHub owner | Done |
| G2 | Intake key shared with the website manager through the password manager, never by email. It is already set on Render: dashboard.render.com › solix-backend-mf5w › Environment › `WP_INTAKE_SECRET` (eye icon to reveal). | MarkHub owner | Sandbox test |
| G3 | Solix email domains and office/VPN IP ranges added in MarkHub › Settings › Internal traffic (admin login) | MarkHub owner | Sandbox test |
| G4 | Hosting upgraded: a paid Render instance (no sleep, more CPU) and a paid MongoDB Atlas tier, or the move to Solix's AWS. The free database (512 MB) fills within weeks of live tracking, and then form copies fail too. | MarkHub owner / DevOps | Publishing the tracking tag |
| G5 | Privacy policy names MarkHub (text in §5.3) | Legal | Publishing the tracking tag |
| G6 | CookieYes Analytics category text and storage declarations updated (§5.1, §5.2) | Marketing ops | Publishing the tracking tag |
| G7 | Pre-consent trackers fixed on the site (§5.5) | Website manager / marketing ops | Site-wide compliance (independent of MarkHub, but needed for "compliant at all points") |

The form plugin (production, steps B1–B4) can go live after G2–G3: it sends a copy of what the visitor submitted,
uses no cookies and is light on the server. The tracking tag (B5–B7) waits for G4–G6.

## 2. Phase A: sandbox (http://100.59.114.135/solix.com/)

The plugin detects the sandbox by itself (Settings › MarkHub shows **Environment: sandbox**). Everything it and the
tag send is stored as test traffic: visible only under MarkHub's header switch **Internal › Only**, never counted,
alerted on, or sent to the Radar or outbound.

1. Back up the sandbox. Upload `markhub-connector-1.4.0.zip` (Plugins › Add New › Upload), activate it.
2. Settings › MarkHub: **MarkHub API address** `https://solix-backend-mf5w.onrender.com` (with `-mf5w`; the address
   without it is not MarkHub), **Intake key** from the password manager, **Save**. Or, instead, in `wp-config.php` (the
   WordPress root folder, next to `wp-admin`; reached by SFTP or the hosting file manager), above "That's all, stop
   editing!": `define('MARKHUB_API_URL', 'https://solix-backend-mf5w.onrender.com');` and
   `define('MARKHUB_INTAKE_KEY', '<from the password manager>');`. `wp-config.php` wins and greys out the fields.
3. Settings › MarkHub › **Test connection** → "Connected". If not: the sandbox needs outbound HTTPS to
   `solix-backend-mf5w.onrender.com`; the first try can take a minute.
4. Check `templates/ajax-contact-us.php`, `ajax-form-process.php` and `ajax-form-process-ecs-finance.php` in the child
   theme each load `wp-load.php`. If one doesn't, add after its successful save:
   `do_action('markhub_capture', '<form name>', $_POST['<wrapper key>']);` (names and keys: plugin readme).
5. Tick **Forward submissions** and Save. Submit each of the 9 forms once with a test address.
   - Expected: the page behaves as before; the plugin log shows `sent`, or `queued (deferred)` then `sent (queued)`
     about a minute later (Apache with mod_php); MarkHub › Inbox with Internal › Only shows each one, reason
     "Sandbox or test site", with a product line.
   - A form the site rejects (bad email, failed captcha) must **not** appear in the log.
   - If copies stay `queued` for more than a few minutes, wp-cron isn't running on the sandbox: the settings page's
     **Send N queued now** button sends them, and a server cron calling `wp-cron.php` every 5 minutes fixes it.
6. Tracking: in GTM, add the Custom HTML tag (B5) in a workspace and use **Preview** pointed at the sandbox URL. Don't
   publish. If CookieYes doesn't load on the sandbox (it's licensed per domain), the tag shows its own small consent
   banner after 10 seconds, on test addresses only. Accept, browse a product page, submit a demo form; the MarkHub
   lead (Internal › Only) shows the visit and the product.
7. Consent checks (§4) in the sandbox.

If the sandbox's own handlers still send to the live Digiprise or send the usual emails, those fire during tests:
that's the site's existing behaviour.

## 3. Phase B: production (www.solix.com)

| Step | What | Check |
|---|---|---|
| B1 | Full WordPress backup. Install the same ZIP, forwarding **off**, same address and key (settings page or `wp-config.php`). | Settings › MarkHub: Environment **production**, Test connection "Connected" |
| B2 | Same handler check as A4 on the live theme. | |
| B3 | Open `https://www.solix.com/?solix_internal=1` once in each browser used for testing. | |
| B4 | Tick Forward submissions. Submit each form once with an internal address. | Digiprise and the usual emails got each one exactly once; log says `sent`; MarkHub shows them as internal (Internal › Only) |
| B5 | *(after G4–G6)* Load the tag, one way only: Settings › MarkHub › tick **Load the MarkHub tracking tag** (plugin 1.4), or GTM: Custom HTML tag, trigger **All Pages**, no consent trigger (the tag checks CookieYes itself): `<script src="https://solix-backend-mf5w.onrender.com/api/markhub.js" async></script>`, Preview first, then publish as a named version. | §4 checks on the live site; MarkHub › Dashboard › **Tracking by site** shows www.solix.com as *Receiving* |
| B6 | Private window: accept Analytics, read `/products/application-retirement-solution/` for a minute, submit the demo form with an internal address. | The lead (Internal › Only) shows the visit and Application Retirement |
| B7 | Week 1: daily plugin log and MarkHub Inbox; weekly lead count MarkHub vs Digiprise (minus internal tests). | Counts match |
| B8 | Theme: add the `onAnalyticsEvent` line to `js/ai-widget-init.js` (`integrations/solixcom/cms-handover/ai-widget-init.markhub.patch.js`), clear WP Rocket's cache. | Open Jessica with cookies accepted: the visitor's timeline shows *Started a conversation with Jessica* |
| B9 | Set `JESSICA_INTAKE_SECRET` on MarkHub, share it with nextlevel.ai by password manager, send them `cms-handover/jessica-webhook-spec.md`. | Their `{}` test POST answers 422; Dashboard › Tracking by site › Jessica shows conversations |

Off switches (each about a minute, no effect on visitors or Digiprise): untick Forward submissions or deactivate the
plugin; pause the GTM tag or revert the GTM version; remove `WP_INTAKE_SECRET` on Render (the plugin queues copies
for a week).

## 4. Consent checks (browser developer tools)

Open a private window, DevTools › Application (Storage) and Network (filter `track`).

| Situation | Expected |
|---|---|
| First visit, banner not answered | No `markhub_*` keys in Local or Session Storage; no `/api/track` requests |
| Reject all | Same: nothing stored, nothing sent, on this and later pages |
| Accept Analytics | `markhub_vid` (value `<id>.<date>`) in Local Storage; `markhub_session`, `markhub_touch` in Session Storage; `/api/track` requests while browsing; forms gain a hidden `markhub_visitor_id` |
| Withdraw (CookieYes "Consent preferences", untick Analytics) | All three keys removed, hidden field removed, no more `/api/track` |
| `?solix_internal=1` | Only `markhub_internal` is stored (staff set it on purpose; it identifies no one) |

All of these were checked in an automated browser against a CookieYes stand-in on 14 Dec 2026, plus a Global Privacy
Control browser and identifier renewal after 13 months.

## 5. Compliance pack

### 5.1 CookieYes: Analytics category description (proposed, for legal review)

> Analytics cookies help us understand how our website is used. They include Solix's own analytics (MarkHub), which
> records the pages you view and the content you read or download, so we can learn which of our solutions interest
> you and, if you later contact us, respond to your request in context. With your consent, MarkHub may also identify
> the organisation whose network you browse from, using IP-lookup providers; your IP address itself is not stored.
> If your browser sends a Global Privacy Control signal, we never look up your organisation.

### 5.2 CookieYes: storage to declare under Analytics

| Name | Type | Duration | Purpose | Provider |
|---|---|---|---|---|
| `markhub_vid` | Local storage | 13 months, then renewed | Anonymous visitor identifier | Solix (MarkHub), first party |
| `markhub_session` | Session storage | Browser session (30 min idle) | Groups one visit's pages | Solix (MarkHub), first party |
| `markhub_touch` | Session storage | Browser session | Landing page, referring site, campaign (UTM) | Solix (MarkHub), first party |

`markhub_internal` (local storage, staff only, set deliberately via a link) can be listed under Necessary or left
out: it's only ever set by Solix staff.

### 5.3 Privacy policy: MarkHub paragraph (draft for legal)

> **Website analytics and lead management (MarkHub).** If you accept analytics cookies, Solix's own analytics system,
> MarkHub, records the pages you visit and the content you engage with on www.solix.com, linked to an anonymous
> identifier stored in your browser. We use this to understand interest in our products and to improve our website.
> If you submit a form, we receive a copy of your submission in MarkHub, and, if you accepted analytics cookies, link
> it to your earlier visits, so we can respond to your enquiry in context and prioritise follow-up. With your consent,
> we may identify the organisation whose network you use, through IP-lookup providers; we do not store your IP
> address. We do not make decisions with legal or similarly significant effects about you on this basis.
> *Legal basis:* consent for analytics (you can withdraw it at any time via "Consent preferences"); our legitimate
> interest in managing enquiries for form submissions. *Retention:* browsing events 180 days; anonymous profiles 13
> months after your last visit; enquiry records as long as needed for the relationship or until you ask us to delete
> them. *Processors:* our hosting and database providers [Render, MongoDB Atlas; regions to confirm] and IP-lookup
> providers [ipapi.is, IPinfo, Ipregistry]. *Your rights:* access, rectification, erasure, objection and portability
> at [privacy contact].

### 5.4 Record of processing (summary for the register)

| | Analytics and interest scoring | Form copies and lead scoring |
|---|---|---|
| Data | Pages, events, UTM, referrer site, anonymous id, organisation (from IP, not stored) | Name, email, company, phone, job title, message, form, page |
| Lawful basis | Consent (ePrivacy Art. 5(3); GDPR Art. 6(1)(a)) | Legitimate interest (GDPR Art. 6(1)(f)): document it in a short LIA |
| Retention | Events 180 days; anonymous profiles 13 months after last visit | Until no longer needed, or on erasure |
| Rights | Withdraw in CookieYes; erasure in Admin › Compliance (cascades to browsing, keeps a hash) | Same |
| Transfers | Confirm hosting regions; SCCs / DPF with US providers | Same |
| Not done | No automated decisions with legal effect; no sale of data; no MarkHub emails to solix.com leads | |

### 5.5 Pre-consent trackers on solix.com (fix independently of MarkHub)

Checked 14 Dec 2026: these are hard-coded in the page and started by WP Rocket's "delay JavaScript" on the first
click or scroll, which can be the click on **Reject**, so they run without consent:
Google Ads gtag (AW-766123600), Yandex Metrika, Microsoft Clarity, LinkedIn Insight, Salesloft Scout, GetSiteControl
and leadsy.ai (B2B visitor identification, the most sensitive). CookieYes loads through GTM, so it can't block them.

Fix: remove them from the theme and add each as a GTM tag with **Additional consent checks** for the matching
CookieYes category (Analytics: Clarity, Yandex; Advertisement: Google Ads, LinkedIn, leadsy.ai, Salesloft; Functional:
GetSiteControl), or load CookieYes directly in `<head>` (excluded from WP Rocket's delay) and use its script blocking.
Then repeat the §4 checks for those tools' cookies. Expect their numbers to fall to consenting visitors.
