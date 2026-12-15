# MarkHub on www.solix.com: hand-over for the web (CMS) team

This folder is everything the solix.com WordPress team needs. MarkHub is Solix's own lead and visitor-journey system.
After these steps, MarkHub receives:

1. **Every lead form** on solix.com (contact sales, request a demo, free trial, gated downloads, partner, newsletter),
   copied by the WordPress plugin after WordPress accepts the form.
2. **The visitor journey**: pages read, searches, downloads, demo and pricing clicks and form steps, from visitors who
   accept **Analytics** cookies in CookieYes.
3. **The type of every page and its tags**: answer page, product page, white paper, datasheet, webinar and so on,
   plus the post's categories and tags, so a lead shows what kind of content the person read.
4. **Jessica conversations**: when a chat starts, and (once nextlevel.ai sends them) the leads and summaries Jessica
   collects.

Nothing here changes how the site looks or what visitors see. Each step can be undone on its own (see "Off switches").

## What is in this folder

| File | Who it is for | What it is |
|---|---|---|
| `README.md` | Web team | This page: the steps, in order, and the checks. |
| `../../wordpress/markhub-connector-1.4.0.zip` | Web team | The WordPress plugin "MarkHub Connector" 1.4.0. |
| `ai-widget-init.markhub.patch.js` | Web team | The change to the theme's `js/ai-widget-init.js` that passes Jessica's events to MarkHub. |
| `content-tagging-guide.md` | Web team and content editors | How page types and tags are picked up, and how to keep them right. |
| `jessica-webhook-spec.md` | nextlevel.ai | What nextlevel.ai sends to MarkHub for each Jessica conversation. |
| `email-to-nextlevel.md` | Marketing | A ready-to-send email to nextlevel.ai, with the spec attached. |

## Values you will be given separately

Ask the MarkHub owner for these. Never put them in a ticket, chat or email: share them through the password manager.

| Name | Used where | Notes |
|---|---|---|
| `MARKHUB_API_URL` | `wp-config.php` | The MarkHub address. Today `https://solix-backend-mf5w.onrender.com`; later a Solix address such as `https://markhub-api.solix.com`. No trailing slash. |
| `MARKHUB_INTAKE_KEY` | `wp-config.php` | Equals `WP_INTAKE_SECRET` on MarkHub. |
| Jessica key | nextlevel.ai only | Equals `JESSICA_INTAKE_SECRET` on MarkHub. The web team does not need it. |

## Steps for the web team

Do them on staging first if you have one. MarkHub marks traffic from staging, sandbox, IP-address and localhost hosts
as test data, so testing there does not affect the real numbers.

### Step 1. Install the plugin (about 10 minutes)

1. WordPress admin › Plugins › Add New › Upload Plugin › choose `markhub-connector-1.4.0.zip` › Install › Activate.
   (If an older MarkHub Connector is installed, WordPress offers to replace it: accept.)
2. Add to `wp-config.php`, above the line `/* That's all, stop editing! */`:

   ```php
   define('MARKHUB_API_URL', 'https://solix-backend-mf5w.onrender.com');
   define('MARKHUB_INTAKE_KEY', '<the key you were given>');
   ```

3. Settings › MarkHub › **Test connection**. Expected: "Connected: MarkHub accepted the key."
4. Leave **Forward submissions** off until Step 5.

### Step 2. Check the AJAX form handlers (about 15 minutes)

The theme's AJAX forms post to `wp-content/themes/vantage-child/templates/ajax-*.php`. The plugin can only see a
form if its handler loads WordPress. For each `ajax-*.php`:

* If it contains `require ... wp-load.php` (or `wp-blog-header.php`), nothing to do.
* If not, add one line right after the form is saved successfully, naming the form and passing its fields:

  ```php
  do_action('markhub_capture', 'contact-sales', $_POST['contact_us']);
  ```

### Step 3. Load the tracking tag (5 minutes, choose ONE way)

* **Plugin (recommended):** Settings › MarkHub › tick **Load the MarkHub tracking tag** › Save. It is already
  excluded from WP Rocket's "Delay JavaScript". Or add `define('MARKHUB_LOAD_TAG', true);` to `wp-config.php`.
* **Or GTM:** a Custom HTML tag on All Pages:
  `<script src="https://solix-backend-mf5w.onrender.com/api/markhub.js" async></script>`

Do not do both. No consent trigger is needed: the tag waits for CookieYes Analytics consent by itself and sends
nothing before it.

The same plugin also writes `window.markhubPage` into every page's `<head>`, telling the tag the post type, template,
categories and tags. That is all the content tagging needs from WordPress (see `content-tagging-guide.md`).

### Step 4. Connect Jessica's events (10 minutes)

Open `wp-content/themes/vantage-child/js/ai-widget-init.js`. In `loadAiAgentsWidget()`, the widget config has a
`callbacks: { onClose: ..., onSwitch: ... }` block. Add **one** callback to it, after `onSwitch`:

```js
onAnalyticsEvent: (ev) => {
    if (window.markhub && typeof window.markhub.jessicaEvent === "function") window.markhub.jessicaEvent(ev);
},
```

`ai-widget-init.markhub.patch.js` shows the block before and after. Do not change anything else in the file. In
particular, do not change `before({ cf: ... })`: the header search uses it.

Then clear the WP Rocket cache (and any CDN cache) so the new file is served.

What this gives MarkHub: when the chat is opened, started and closed, and the chat's own user and session id. Those
ids are what link nextlevel.ai's lead (step 6) to the visitor's browsing. Without this step MarkHub still notices
a chat start (the tag checks every few seconds), just less precisely.

### Step 5. Test, then switch forwarding on

Use a browser where you accept all cookies, on staging first if possible.

| Check | Expected |
|---|---|
| View source on any page | `window.markhubPage=` near the top of `<head>`, and (Step 3, plugin way) a `markhub.js` script. |
| Browser DevTools › Network, filter `api/track` | Nothing before you accept cookies. After accepting, one request per page or click. |
| Settings › MarkHub › Test connection | "Connected: MarkHub accepted the key." |
| Settings › MarkHub › tick **Forward submissions** › submit a contact form with a `+test` email | The form works as before. MarkHub › Form inbox shows it within a minute. |
| Open Jessica and send a message | MarkHub › Dashboard › Tracking by site › www.solix.com shows new events; the visitor's timeline shows "Started a conversation with Jessica". |

### Step 6. Jessica leads (nextlevel.ai, no code on our side)

What a visitor types to Jessica stays on nextlevel.ai's servers, so neither WordPress nor the tag can read it.
nextlevel.ai sends each conversation to MarkHub instead. Marketing sends `email-to-nextlevel.md` with
`jessica-webhook-spec.md` attached; the MarkHub owner shares the Jessica key through the password manager. When
nextlevel.ai is live, Dashboard › Tracking by site › Jessica shows conversations and leads.

Related, and worth raising at the same time: the widget still loads from `uat-cdn.nextlevel.ai` and
`uat-api.nextlevel.ai` (nextlevel.ai's test servers). Ask nextlevel.ai for the production addresses.

## Off switches

| To stop | Do |
|---|---|
| Form copies | Settings › MarkHub › untick Forward submissions (or deactivate the plugin). Forms keep working. |
| The tracking tag | Untick Load the MarkHub tracking tag (or remove the GTM tag). |
| Page tagging (`window.markhubPage`) | `add_filter('markhub_connector_page_context', '__return_false');` in the theme's `functions.php`. |
| Jessica events | Remove the `onAnalyticsEvent` lines from `ai-widget-init.js`. |
| Jessica leads | Ask the MarkHub owner to change `JESSICA_INTAKE_SECRET`: nextlevel.ai's requests are then refused. |

## Who to contact

MarkHub questions: the MarkHub owner at Solix marketing. Full technical background (for developers):
`docs/solixcom-integration.md` and `docs/solixcom-go-live-runbook.md` in the MarkHub repository.
