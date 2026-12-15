# MarkHub on www.solix.com

Test and go-live steps, consent checks and the compliance pack: [docs/solixcom-go-live-runbook.md](../docs/solixcom-go-live-runbook.md). The full specification is [docs/solixcom-integration.md](../docs/solixcom-integration.md). It covers the audit of
the live site, every change on both sides, hosting on AWS, the rollout and the off switches.

| Folder or file | What it is |
|---|---|
| `wordpress/markhub-connector/` | The WordPress plugin. Zip the folder, then upload it under Plugins › Add New (install notes in its `readme.txt`). It copies form submissions to MarkHub without changing what the site does with them, and (1.4, optional) loads the tracking tag on every page instead of GTM. Safe on a sandbox: copies from any host but www.solix.com are stored as test traffic. |
| `solixcom/markhub-tag.js` | The tracking tag, served at `/api/markhub.js` and loaded with one GTM Custom HTML tag or by the plugin's "Load the MarkHub tracking tag" switch. It follows the site's CookieYes banner. |
| `solixcom/cms-handover/` | **Start here for the web team:** step-by-step install, the Jessica theme change, the content-tagging guide, and the webhook spec and email for nextlevel.ai. |
| `solixcom/site-map.json`, `site-map.csv` | The page and asset map (3,233 URLs → type, stage, products, product line, industry, gating, PDF). Rebuild with `python -m site_map build`. |
| `solixcom/site-map-overrides.csv` | Marketing's corrections (create it). The columns are `path`, `products`, `industry`, `type` and `stage`. These win over the generated map. |
