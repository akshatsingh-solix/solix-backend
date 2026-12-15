# How MarkHub tags solix.com content (page type, buying stage, products, tags)

For: the web team and content editors. Nothing here needs code beyond the plugin (README, Step 1 and 3).

Every page view, download and Jessica conversation in MarkHub carries:

| Tag | Example | Comes from |
|---|---|---|
| **Content type** | Answer page, Product page, White paper, Datasheet, Webinar | The page address (table below), then the WordPress post type. |
| **Buying stage** | Awareness, Consideration, Decision | The content type (table below). A lead shows the furthest stage they have read. |
| **Products** | SAP Archiving, Enterprise AI, Common Data Platform | The page's product address, title, and its WordPress categories and tags. |
| **Industry** | Banking, Healthcare, Public sector | The same sources. |
| **WordPress terms** | categories, tags, other taxonomies | Sent as they are by the plugin (`window.markhubPage`), kept on each page view. |

MarkHub checks, in order:

1. **The reviewed page map** (`integrations/solixcom/site-map.json`, about 3,200 pages built from the site's own
   WordPress API, plus corrections from `site-map-overrides.csv`).
2. **For a page not in the map** (new since the last rebuild, or one of the ~27,000 answer pages), it classifies the
   page on the spot from its address, title, post type and categories/tags. No manual step is needed for new pages.

## Content types and the address patterns that set them

| Address starts with / contains | Content type | Stage |
|---|---|---|
| `/products/answers/`, `/products/<product>/answers/`, `/<topic>-answers/` | Answer page | Awareness |
| `/products/request-demo`, `/company/contact-sales`, `/company/contact-us`, `/resources/lg/request-a-demo` | Contact / demo | Decision |
| `free-trial`, `/trial/`, `get-started` | Free trial | Decision |
| `/resources/datasheets/` (also under `/resources/lg/`) | Datasheet | Decision |
| `/resources/documentation/` | Documentation | Decision |
| `/resources/case-studies/` | Case study | Consideration |
| `/resources/white-papers/` | White paper | Consideration |
| `/resources/ebooks/` | eBook | Consideration |
| `/resources/webinars/`, `/resources/on-demand-webinars/` | Webinar | Consideration |
| `/resources/upcoming-webinars/` | Upcoming webinar | Consideration |
| `/resources/analyst...`, `/resources/reports/` | Analyst report | Consideration |
| `/resources/videos/` | Video | Consideration |
| `/resources/infographics/` | Infographic | Awareness |
| `/resources/podcasts/` | Podcast | Awareness |
| other `/resources/` | Resource | Consideration |
| `/products/` | Product page | Consideration |
| `/solutions/` | Solution page | Consideration |
| `/industries/` | Industry page | Consideration |
| `/services/`, `/training/` | Services | Consideration |
| `/kb/` | Knowledge base | Awareness |
| `/article/`, `/articles/` | Article | Awareness |
| `/glossary/` | Glossary | Awareness |
| `/leadership-lessons/` | Leadership lesson | Awareness |
| `press-release`, `/news/`, `/newsroom/`, `in-the-news` | Press / news | Awareness |
| `/event/`, `/events/`, `empower` | Event | Consideration |
| `/company/...careers`, `/company/...jobs` | Careers | (not scored) |
| `/company/`, `/about/`, `/partners/` | Company | Awareness |
| `privacy`, `terms`, `cookie`, `legal` | Legal | (not scored) |
| anything else | Page | Awareness |

When the address only says "page" or "product", the WordPress post type decides: post type `answer` → Answer page,
`kb` → Knowledge base, `glossary` → Glossary, `leadership-lessons` → Leadership lesson, `post` → Press / news,
`attachment` → Resource.

A PDF at `/documents/<kind>/<name>.pdf` is tagged like its resource page `/resources/<kind>/<name>/` (a datasheet
PDF counts as a datasheet download).

## What editors can do to keep tags right

* **Publish under the usual address.** A white paper under `/resources/white-papers/` is tagged correctly without
  anything else. A new section with a new address pattern: tell the MarkHub owner, it is a one-line rule.
* **Use the product names in categories and tags.** "SAP Archiving", "Enterprise AI", "Common Data Platform",
  "Data Lake" and so on. These are read on every view, so an answer page tagged "SAP" and "S/4HANA" is credited to
  SAP Archiving even if its title is generic.
* **Use industry names in tags** where the content is industry-specific ("Banking", "Healthcare", "Pharma").
* **Keep a PDF's file name the same as its resource page's slug** (`/documents/datasheets/data-ask.pdf` for
  `/resources/datasheets/data-ask/`), so the download is tagged like the page.

## Corrections

If MarkHub shows a page with the wrong type, product or industry, add a row to
`integrations/solixcom/site-map-overrides.csv` in the MarkHub repository (or send it to the MarkHub owner):

```
path,products,industry,type,stage
/resources/lg/solix-cdp-overview/,common-data-platform,,datasheet,decision
```

`products` takes product keys separated by `;`. Leave a column empty to keep MarkHub's own value. Corrections win over
everything else and survive every rebuild.

## Keeping the map fresh

The map is rebuilt from the live site with one command on the MarkHub side (monthly is enough; new pages are already
handled on the spot in between):

```bash
python -m site_map build
```

The rebuild reads `https://www.solix.com/wp-json/` (pages, posts, resources and their categories and tags). If a
firewall or Wordfence protects `/wp-json/`, allow MarkHub's server to read it.

## Where to see it

* MarkHub › Dashboard › **Tracking by site**: "Content read in this period, by type".
* A lead's drawer: "Content read" (counts by type), "Buying stage" (the furthest stage read) and a type chip on each
  page view in the timeline.
