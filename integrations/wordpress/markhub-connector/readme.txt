=== MarkHub Connector ===
Version: 1.4.0
Requires at least: 6.0
Requires PHP: 7.4

Copies www.solix.com form submissions to MarkHub (lead scoring and product-line mapping). The site's own handling
of the forms, its emails and the Digiprise hand-off do not change. MarkHub only receives a copy.

== Install (sandbox first, then production) ==

1. Take a backup of the site (files and database).
2. Plugins > Add New > Upload Plugin, choose markhub-connector-1.4.0.zip, Install, Activate.
   While "Forward submissions" is off, the plugin does nothing.
3. Add to wp-config.php, above the line "That's all, stop editing!":

     define('MARKHUB_API_URL', 'https://solix-backend-mf5w.onrender.com');
     define('MARKHUB_INTAKE_KEY', '<the intake key from the password manager>');

4. Settings > MarkHub > Test connection. It should say "Connected" (the first try can take up to a minute).
5. Check that each theme form handler loads WordPress: wp-content/themes/vantage-child/templates/ajax-contact-us.php,
   ajax-form-process.php and ajax-form-process-ecs-finance.php should require wp-load.php near the top. If one doesn't,
   add one line after its successful save, with the matching form name, for example:

     do_action('markhub_capture', 'contact-sales', $_POST['contact_us']);

   Form names: request-demo, gated-download, contact-sales, contact-question, ecs-demo, cdp-trial, ecs-trial,
   partner, newsletter.
6. Tick "Forward submissions" and submit each form once. Settings > MarkHub > Recent forwards should show "sent"
   (or "queued (deferred)" followed a minute or so later by "sent (queued)" on servers that run PHP as an Apache module).

== Visitor journeys (tracking tag) ==

MarkHub records each visitor's journey on www.solix.com (pages, reading time, PDF downloads, demo/trial/contact
clicks, site searches, pricing interest, forms sent) through a small tag, /api/markhub.js. It can be loaded in
either of two ways; use one:

  a. Google Tag Manager: a Custom HTML tag on All Pages with
     <script src="https://solix-backend-mf5w.onrender.com/api/markhub.js" async></script>
  b. This plugin: Settings > MarkHub > tick "Load the MarkHub tracking tag" and Save
     (or define('MARKHUB_LOAD_TAG', true); in wp-config.php).

Either way the tag tracks nothing until the visitor accepts Analytics in the CookieYes banner, and it adds the
hidden markhub_visitor_id field that links a form to the visitor's journey. With (b) the tag is excluded from
WP Rocket's "delay JavaScript". MarkHub > Dashboard > Tracking by site shows when www.solix.com last sent a beacon.

== Content tagging ==

The plugin prints each page's WordPress post type and the names of its categories, tags and other taxonomy terms
(window.markhubPage; no personal data). MarkHub uses them to type and map pages published since its page map was last
rebuilt. Give new content meaningful categories/tags (product and industry names) so it is tagged correctly at once.

== Sandbox and staging ==

The plugin can be installed on a sandbox or staging copy, including one at an IP address or in a sub-folder
(for example http://100.59.114.135/solix.com/). On any address other than www.solix.com it reports itself as
"sandbox" (shown on Settings > MarkHub), and MarkHub stores those submissions as test traffic: visible under the
Internal "Only" view, never counted as leads, never alerted on or sent anywhere. Nothing needs to change when the
same plugin is then installed on www.solix.com, where it reports "production".

To force a value, add to wp-config.php: define('MARKHUB_ENVIRONMENT', 'sandbox'); (or 'staging', 'production').

The sandbox server must be able to make outbound HTTPS requests to the MarkHub API address.

Note: if the sandbox's own form handlers still send to the live Digiprise or send the usual emails, sandbox tests
will create those records too. That is the site's own behaviour, not the plugin's.

== Off switches ==

Untick "Forward submissions" (form copies) or "Load the MarkHub tracking tag" (journeys), or deactivate the plugin. Queued copies are kept for a week and retried every five
minutes. The site and Digiprise are unaffected either way.
