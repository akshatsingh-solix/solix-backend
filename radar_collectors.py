"""Radar collectors: each one turns a public source into normalised signals.

A signal dict carries `company` (name), optionally `domain` and `hq`, plus the
fields in radar_service.SIGNAL_FIELDS. Collectors never touch the database;
radar_run.py stores what they return. Every collector is optional and fails
soft: a source that is down costs that source's signals for the day, nothing
else.

Sources (all free unless noted):
  ATS boards   Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable and
               Personio public job-board APIs; Workday career sites' JSON search.
               Configured per target in Admin > Radar, and added automatically by
               the ATS X-ray (radar_sources.ats_xray) as new boards are found.
  Job market   TheirStack, JSearch, Jooble, Reed, USAJOBS (radar_sources),
               each paced to its free allowance. Crustdata (paid, capped) optional.
  DNS / certs  MX and SPF records (local resolver, then Google and Cloudflare
               DNS-over-HTTPS) plus certificate-transparency names (crt.sh, then
               Cert Spotter) that fingerprint a competitor's service; subdomains
               and CNAMEs from passive DNS (radar_sources.subdomains).
  News         Google News RSS, then Bing News and GDELT (radar_sources.news).
  Filings      SEC EDGAR full-text search for competitor products in filings.
  Tenders      EU TED notices; SAM.gov, UK Contracts Finder and USAspending awards
               to competitors (radar_sources.public_sector).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import urlparse

import httpx

import radar_model as rm

logger = logging.getLogger("solix.radar.collect")
UA = {"User-Agent": "SolixRadar/1.0 (+https://www.solix.com; sales-ops@solix.com)"}
WINDOW_DAYS = 60


def _since(days: int = WINDOW_DAYS) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _plain(text: Optional[str]) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _date(value) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc).date().isoformat()
    s = str(value)
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    m = re.match(r"Posted (\d+)\+? Days? Ago", s, re.I)
    if m:
        return (datetime.now(timezone.utc) - timedelta(days=int(m.group(1)))).date().isoformat()
    if re.match(r"Posted (Today|Yesterday)", s, re.I):
        return (datetime.now(timezone.utc) - timedelta(days=0 if "today" in s.lower() else 1)).date().isoformat()
    return None


def classify_posting(company: str, title: str, text: str, *, url: str, location: str = "", country: str = "", state: str = "", posted: Optional[str] = None,
                     source: str, source_ref: Optional[str] = None, domain: Optional[str] = None, matched_term: Optional[str] = None) -> List[dict]:
    """A posting becomes one competitor_job signal per competitor it names, else at most one problem_job.

    `matched_term` is the phrase a job-search API matched in the full posting when it only returns a snippet:
    if the snippet doesn't show a competitor, the API's phrase match stands as the evidence."""
    if rm.is_staffing(company) or rm.is_vendor(company, [domain] if domain else ()):
        return []  # recruiters and the competitors themselves aren't buyers
    body = f"{title}\n{text}"
    out = []
    base = {"company": company, "domain": domain, "title": title, "role_title": title, "role_strength": rm.role_strength(title), "evidence_url": url,
            "location": location, "country": country, "state": state, "posted_at": posted, "source": source}
    hits = rm.find_competitors(body)
    if not hits and matched_term:
        snippet = re.sub(r"\s+", " ", text or "")[:220]
        hits = [{**h, "sentence": f"Listed by {source} for \u201c{matched_term}\u201d. {snippet}".strip()} for h in rm.find_competitors(matched_term)]
    for hit in hits:
        out.append({**base, "type": "competitor_job", "competitor_key": hit["key"], "competitor_product": hit["product"], "evidence_text": hit["sentence"],
                    "source_ref": f"{source_ref or url}|{hit['key']}"})
    if not out:
        prob = rm.find_problem(body)
        if prob:
            out.append({**base, "type": "problem_job", "problem_term": prob["term"], "evidence_text": prob["sentence"], "source_ref": source_ref or url})
    return out


# --- ATS job boards ---------------------------------------------------------------------

async def greenhouse(client: httpx.AsyncClient, t: dict) -> List[dict]:
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{t['board']}/jobs", params={"content": "true"}, timeout=40)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        posted = _date(j.get("first_published") or j.get("updated_at"))
        if posted and posted < _since().date().isoformat():
            continue
        loc = (j.get("location") or {}).get("name") or ""
        out += classify_posting(t["company"], j.get("title") or "", _plain(j.get("content")), url=j.get("absolute_url"), location=loc, posted=posted,
                                source="greenhouse", source_ref=f"gh:{j.get('id')}", domain=t.get("domain"))
    return out


async def lever(client: httpx.AsyncClient, t: dict) -> List[dict]:
    host = "api.eu.lever.co" if t.get("region") == "eu" else "api.lever.co"
    r = await client.get(f"https://{host}/v0/postings/{t['board']}", params={"mode": "json"}, timeout=40)
    r.raise_for_status()
    out = []
    for j in r.json():
        posted = _date(j.get("createdAt"))
        if posted and posted < _since().date().isoformat():
            continue
        lists = "\n".join(f"{l.get('text', '')}\n{_plain(l.get('content'))}" for l in j.get("lists") or [])
        text = "\n".join([j.get("descriptionPlain") or "", lists, j.get("additionalPlain") or ""])
        cats = j.get("categories") or {}
        out += classify_posting(t["company"], j.get("text") or "", text, url=j.get("hostedUrl"), location=cats.get("location") or "", country=j.get("country") or "",
                                posted=posted, source="lever", source_ref=f"lever:{j.get('id')}", domain=t.get("domain"))
    return out


async def ashby(client: httpx.AsyncClient, t: dict) -> List[dict]:
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{t['board']}", timeout=40)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        posted = _date(j.get("publishedAt"))
        if posted and posted < _since().date().isoformat():
            continue
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        out += classify_posting(t["company"], j.get("title") or "", j.get("descriptionPlain") or _plain(j.get("descriptionHtml")), url=j.get("jobUrl"),
                                location=j.get("location") or "", country=addr.get("addressCountry") or "", state=addr.get("addressRegion") or "", posted=posted,
                                source="ashby", source_ref=f"ashby:{j.get('id')}", domain=t.get("domain"))
    return out


def _workday_parts(url: str) -> Optional[tuple]:
    p = urlparse(url if "://" in url else "https://" + url)
    if "myworkdayjobs.com" not in p.netloc:
        return None
    tenant = p.netloc.split(".")[0]
    segs = [s for s in p.path.split("/") if s and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", s)]
    if not segs:
        return None
    return p.netloc, tenant, segs[-1] if segs[0] in ("wday", "cxs") else segs[0]


async def workday(client: httpx.AsyncClient, t: dict) -> List[dict]:
    """Workday's career-site JSON: search each competitor term, then read matching postings."""
    parts = _workday_parts(t.get("workday_url") or t.get("board") or "")
    if not parts:
        return []
    host, tenant, site = parts
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    terms = sorted({c["terms"][0] for c in rm.COMPETITORS} | {"application retirement", "data archiving", "decommission"})
    paths: dict = {}
    for term in terms:
        try:
            r = await client.post(f"{api}/jobs", json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}, timeout=30)
            if r.status_code != 200:
                continue
            for p in r.json().get("jobPostings") or []:
                if p.get("externalPath"):
                    paths[p["externalPath"]] = p
        except httpx.HTTPError:
            continue
        await asyncio.sleep(0.3)
    out = []
    for path, p in list(paths.items())[:60]:
        try:
            d = (await client.get(f"{api}{path}", timeout=30)).json().get("jobPostingInfo") or {}
        except (httpx.HTTPError, ValueError):
            continue
        posted = _date(d.get("startDate") or p.get("postedOn"))
        if posted and posted < _since().date().isoformat():
            continue
        out += classify_posting(t["company"], d.get("title") or p.get("title") or "", _plain(d.get("jobDescription")), url=d.get("externalUrl") or f"https://{host}/{site}{path}",
                                location=d.get("location") or p.get("locationsText") or "", country=(d.get("country") or {}).get("descriptor") or "", posted=posted,
                                source="workday", source_ref=f"wd:{tenant}:{d.get('jobReqId') or path}", domain=t.get("domain"))
    return out


async def smartrecruiters(client: httpx.AsyncClient, t: dict) -> List[dict]:
    api = f"https://api.smartrecruiters.com/v1/companies/{t['board']}/postings"
    r = await client.get(api, params={"limit": 100}, timeout=40)
    r.raise_for_status()
    out = []
    for p in (r.json().get("content") or [])[:60]:
        posted = _date(p.get("releasedDate"))
        if posted and posted < _since().date().isoformat():
            continue
        try:
            d = (await client.get(f"{api}/{p['id']}", timeout=30)).json()
        except (httpx.HTTPError, ValueError, KeyError):
            continue
        secs = ((d.get("jobAd") or {}).get("sections") or {})
        text = "\n".join(_plain((secs.get(k) or {}).get("text")) for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
        loc = p.get("location") or {}
        import radar_sources
        cc = (loc.get("country") or "").upper()
        out += classify_posting(t["company"], p.get("name") or "", text, url=d.get("postingUrl") or f"https://jobs.smartrecruiters.com/{t['board']}/{p['id']}",
                                location=", ".join(x for x in (loc.get("city"), loc.get("region")) if x), country=radar_sources.ISO2_COUNTRY.get(cc, cc),
                                state=loc.get("region") or "", posted=posted, source="smartrecruiters", source_ref=f"sr:{p['id']}", domain=t.get("domain"))
    return out


async def recruitee(client: httpx.AsyncClient, t: dict) -> List[dict]:
    r = await client.get(f"https://{t['board']}.recruitee.com/api/offers/", timeout=40)
    r.raise_for_status()
    out = []
    for j in r.json().get("offers") or []:
        posted = _date(j.get("published_at") or j.get("created_at"))
        if posted and posted < _since().date().isoformat():
            continue
        out += classify_posting(t["company"], j.get("title") or "", _plain(f"{j.get('description') or ''}\n{j.get('requirements') or ''}"), url=j.get("careers_url"),
                                location=j.get("location") or "", country=j.get("country") or "", state=j.get("state_name") or j.get("state_code") or "", posted=posted,
                                source="recruitee", source_ref=f"rec:{j.get('id')}", domain=t.get("domain"))
    return out


async def workable(client: httpx.AsyncClient, t: dict) -> List[dict]:
    r = await client.get(f"https://apply.workable.com/api/v1/widget/accounts/{t['board']}", params={"details": "true"}, timeout=40)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs") or []:
        posted = _date(j.get("published_on") or j.get("created_at"))
        if posted and posted < _since().date().isoformat():
            continue
        out += classify_posting(t["company"], j.get("title") or "", _plain(j.get("description")), url=j.get("url") or j.get("application_url"),
                                location=", ".join(x for x in (j.get("city"), j.get("state")) if x), country=j.get("country") or "", state=j.get("state") or "", posted=posted,
                                source="workable", source_ref=f"wk:{j.get('shortcode')}", domain=t.get("domain"))
    return out


async def personio(client: httpx.AsyncClient, t: dict) -> List[dict]:
    from defusedxml import ElementTree as ET
    r = await client.get(f"https://{t['board']}.jobs.personio.de/xml", timeout=40)
    r.raise_for_status()
    out = []
    for p in ET.fromstring(r.content).iter("position"):
        posted = _date(p.findtext("createdAt"))
        if posted and posted < _since().date().isoformat():
            continue
        text = "\n".join(f"{d.findtext('name') or ''}\n{_plain(d.findtext('value'))}" for d in p.iter("jobDescription"))
        pid = p.findtext("id")
        out += classify_posting(t["company"], p.findtext("name") or "", text, url=f"https://{t['board']}.jobs.personio.de/job/{pid}", location=p.findtext("office") or "",
                                posted=posted, source="personio", source_ref=f"pers:{t['board']}:{pid}", domain=t.get("domain"))
    return out


ATS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday, "smartrecruiters": smartrecruiters, "recruitee": recruitee, "workable": workable,
       "personio": personio}


async def detect_board(client: httpx.AsyncClient, company: str, domain: Optional[str]) -> Optional[dict]:
    """Guess a public ATS board from the company's domain stem (e.g. acme.com -> greenhouse 'acme')."""
    stem = (rm.domain_of(domain) or "").split(".")[0] if domain else re.sub(r"[^a-z0-9]", "", rm.company_key(company))
    if not stem:
        return None
    probes = [("greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{stem}/jobs"), ("lever", f"https://api.lever.co/v0/postings/{stem}?mode=json&limit=1"),
              ("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{stem}"), ("smartrecruiters", f"https://api.smartrecruiters.com/v1/companies/{stem}/postings?limit=1"),
              ("recruitee", f"https://{stem}.recruitee.com/api/offers/"), ("workable", f"https://apply.workable.com/api/v1/widget/accounts/{stem}")]
    for ats, url in probes:
        try:
            r = await client.get(url, timeout=15)
            body = r.text.strip()
            empty = body in ("[]", "") or '"totalFound":0' in body.replace(" ", "") or '"offers":[]' in body.replace(" ", "") or '"jobs":[]' in body.replace(" ", "")
            if r.status_code == 200 and not empty:
                return {"company": company, "domain": domain, "ats": ats, "board": stem}
        except httpx.HTTPError:
            continue
    return None


# --- Crustdata (paid, capped) --------------------------------------------------------------

async def crustdata(client: httpx.AsyncClient, settings: dict, budget: dict) -> List[dict]:
    """Competitor-named postings across the indexed job market. Each result costs 0.03 credits."""
    key = os.environ.get("CRUSTDATA_API_KEY")
    if not key:
        return []
    headers = {"Authorization": f"Bearer {key}", "x-api-version": "2025-11-01", "Content-Type": "application/json"}
    since = _since().date().isoformat()
    countries = settings.get("countries") or ["United States", "Canada", "United Kingdom"]
    fields = ["crustdata_job_id", "job_details.title", "job_details.url", "company.basic_info.name", "company.basic_info.primary_domain", "company.headcount.total",
              "location.raw", "location.country", "location.state", "content.description", "metadata.date_added"]
    out = []
    for comp in rm.COMPETITORS:
        for term in comp["terms"][:2]:
            if budget["credits"] >= budget["cap"]:
                return out
            body = {"filters": {"op": "and", "conditions": [
                {"field": "content.description", "type": "[.]", "value": term},
                {"field": "metadata.date_added", "type": "=>", "value": since},
                {"field": "location.country", "type": "in", "value": countries},
                {"field": "company.headcount.total", "type": "=>", "value": int(settings.get("min_employees") or 0)},
            ]}, "fields": fields, "sorts": [{"field": "metadata.date_added", "order": "desc"}], "limit": 50}
            try:
                r = await client.post("https://api.crustdata.com/job/search", json=body, headers=headers, timeout=60)
            except httpx.HTTPError as e:
                logger.warning("crustdata request failed: %s", e)
                continue
            if r.status_code == 429:
                await asyncio.sleep(3)
                continue
            if r.status_code >= 400:
                logger.warning("crustdata %s for %s", r.status_code, term)
                continue
            jobs = r.json().get("job_listings") or []
            budget["credits"] = round(budget["credits"] + 0.03 * len(jobs), 2)
            for j in jobs:
                c = j.get("company") or {}
                bi = c.get("basic_info") or {}
                loc = j.get("location") or {}
                jd = j.get("job_details") or {}
                out += classify_posting(bi.get("name") or "", jd.get("title") or "", (j.get("content") or {}).get("description") or "", url=jd.get("url"),
                                        location=loc.get("raw") or "", country=loc.get("country") or "", state=loc.get("state") or "",
                                        posted=_date((j.get("metadata") or {}).get("date_added")), source="crustdata", source_ref=f"cd:{j.get('crustdata_job_id')}",
                                        domain=bi.get("primary_domain"))
            await asyncio.sleep(2.1)  # 30 requests per minute
    return out


# --- DNS and certificate fingerprints -----------------------------------------------------------

_HOST_TOKEN = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?)*")


def _fp_match(pattern: str, hosts: List[str]) -> bool:
    """A fingerprint matches whole DNS names, never a substring: "mimecast.com" matches mimecast.com and any host under
    it; a product name ("documentum", "d2") matches a whole label, and a long one also a label it starts
    ("documentum-prod", "delphix01"). So "ad2.example.com" or "seooptim.example" never read as a competitor."""
    p = pattern.lower().strip(".")
    if "." in p:
        return any(h == p or h.endswith("." + p) for h in hosts)
    for h in hosts:
        for label in h.split("."):
            if label == p or (len(p) >= 5 and len(label) > len(p) and label.startswith(p) and label[len(p)] in "-0123456789"):
                return True
    return False


def _fingerprint(value: str) -> Optional[str]:
    hosts = _HOST_TOKEN.findall((value or "").lower())
    for fp in rm.DNS_FINGERPRINTS:
        if any(_fp_match(p, hosts) for p in fp["patterns"]):
            return fp["key"]
    return None


CRTSH_MAX_BYTES = 8 * 1024 * 1024  # a large company's full certificate list runs to tens of MB


async def _capped_get(client: httpx.AsyncClient, url: str, *, max_bytes: int = CRTSH_MAX_BYTES, **kw) -> Optional[bytes]:
    """The body of a 200 response, or None when it fails or is larger than `max_bytes` (then the caller falls back to a
    smaller source). Reading is streamed, so an oversized answer is dropped without ever being held in memory whole."""
    async with client.stream("GET", url, **kw) as r:
        if r.status_code != 200:
            return None
        chunks, size = [], 0
        async for chunk in r.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                return None
            chunks.append(chunk)
    return b"".join(chunks)


def _cert_names(body: bytes, domain: str) -> List[str]:
    """Certificate names under `domain` from crt.sh's JSON. Runs in a worker thread: parsing megabytes of JSON on the
    event loop of a 0.1-CPU instance held it past Render's 5-second health check and the API was restarted."""
    rows = json.loads(body)[:2000]
    names = {n.strip().lower() for row in rows for n in (row.get("name_value") or "").split("\n")}
    return sorted(n for n in names if n.endswith(domain))


async def dns_records(client: httpx.AsyncClient, domain: str, use_crtsh: bool = True) -> Dict[str, List[str]]:
    """Current MX and TXT records (and certificate names from crt.sh) by type. A type whose lookup failed is
    left out, so a failed lookup never reads as "records removed" when compared with the last scan."""
    import dns.asyncresolver
    import dns.exception
    import dns.resolver
    import providers as pv
    resolver = dns.asyncresolver.Resolver()
    resolver.lifetime = 8
    out: Dict[str, List[str]] = {}
    for rtype in ("MX", "TXT"):
        try:
            out[rtype] = sorted({ans.to_text().strip('"') for ans in await resolver.resolve(domain, rtype)})
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            out[rtype] = []
        except (dns.exception.DNSException, OSError):
            if pv.keyless_on():  # the local resolver failed: ask public DNS-over-HTTPS instead
                got = await doh(client, domain, rtype)
                if got is not None:
                    out[rtype] = got
    if use_crtsh and await pv.enabled("crtsh"):  # switched off in Data sources, or keyless sources off (tests): no call
        try:
            body = await _capped_get(client, "https://crt.sh/", params={"q": f"%.{domain}", "output": "json", "exclude": "expired"}, timeout=25)
            if body and body[:1] == b"[":
                out["CERT"] = await asyncio.to_thread(_cert_names, body, domain)
        except (httpx.HTTPError, ValueError):
            pass
        if "CERT" not in out and pv.keyless_on():  # crt.sh is often overloaded: Cert Spotter is the same public logs
            try:
                import radar_sources
                out["CERT"] = (await radar_sources._sub_certspotter(client, domain))["hosts"]
            except (httpx.HTTPError, ValueError):
                pass
    return out


DOH = ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query")


async def doh(client: httpx.AsyncClient, domain: str, rtype: str) -> Optional[List[str]]:
    """Records from public DNS-over-HTTPS resolvers (Google, then Cloudflare); None when both fail."""
    for url in DOH:
        try:
            r = await client.get(url, params={"name": domain, "type": rtype}, headers={"Accept": "application/dns-json"}, timeout=10)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError):
            continue
        if data.get("Status") == 3:  # NXDOMAIN
            return []
        want = {"MX": 15, "TXT": 16}[rtype]
        return sorted({str(a.get("data") or "").strip('"').split(" ", 1)[-1].rstrip(".") if rtype == "MX" else str(a.get("data") or "").strip('"')
                       for a in data.get("Answer") or [] if a.get("type") == want})
    return None


def dns_signals_from(company: str, domain: str, records: Dict[str, List[str]], previous: Optional[Dict[str, List[str]]] = None) -> List[dict]:
    """Competitor fingerprints in a scan. Against the previous scan (the Leads Radar's mechanism) a fingerprint is
    "added" when it appeared since then and "removed" when it disappeared; otherwise, or on a first scan, "present"."""
    out = []

    def signal(rtype: str, value: str, action: str) -> Optional[dict]:
        key = _fingerprint(value if rtype not in ("CERT", "SUB") else value.split("." + domain)[0] + ".")
        if not key:
            return None
        comp = rm.COMPETITOR_BY_KEY[key]
        verb = {"present": "points to", "added": "now points to", "removed": "no longer points to"}[action]
        if rtype in ("SUB", "PDNS"):  # passive DNS: a host named for the product, or a CNAME into the vendor's service
            return {"company": company, "domain": domain, "type": "cert" if rtype == "SUB" else "dns", "source": "passive_dns", "source_ref": f"{domain}|{rtype}|{value}",
                    "record_type": rtype, "record_value": value[:300], "competitor_key": key, "competitor_product": comp["product"], "action": "present",
                    "title": f"Host {value[:80]} " + ("is named for " if rtype == "SUB" else "is an alias into ") + comp["vendor"], "evidence_text": f"{rtype} {value[:200]}",
                    "evidence_url": f"https://crt.sh/?q={value}" if rtype == "SUB" else f"https://dns.google/query?name={value}&type=CNAME"}
        return {"company": company, "domain": domain, "type": "cert" if rtype == "CERT" else "dns", "source": "crtsh" if rtype == "CERT" else "dns",
                "source_ref": f"{domain}|{rtype}|{value}" + ("" if action == "present" else f"|{action}"), "record_type": rtype, "record_value": value[:300],
                "competitor_key": key, "competitor_product": comp["product"], "action": action,
                "title": f"{rtype} record {verb} {comp['vendor']}" + (" (new since the last scan)" if action == "added" else ""),
                "evidence_text": f"{rtype} {value[:200]}",
                "evidence_url": f"https://crt.sh/?q={value}" if rtype == "CERT" else f"https://dns.google/query?name={domain}&type={rtype}"}
    for rtype, values in records.items():
        before = set(previous[rtype]) if previous and rtype in previous else None
        for value in values:
            sig = signal(rtype, value, "present" if before is None or value in before else "added")
            if sig:
                out.append(sig)
        for value in sorted((before or set()) - set(values)):
            sig = signal(rtype, value, "removed")
            if sig:
                out.append(sig)
    return out


async def dns_signals(client: httpx.AsyncClient, company: str, domain: str, use_crtsh: bool = True) -> List[dict]:
    return dns_signals_from(company, domain, await dns_records(client, domain, use_crtsh))


# --- News, filings, tenders ---------------------------------------------------------------------

_EVENT_WORDS = re.compile(r"\b(acqui\w+|merger|divest\w*|spin-?off|moderni[sz]\w+|migrat\w+|decommission\w*|retir\w+|archiv\w+|cloud|consolidat\w+|transformation|cio|cto|fine[ds]?|recordkeeping)\b", re.I)


async def news_signals(client: httpx.AsyncClient, company: str, domain: Optional[str] = None) -> List[dict]:
    import radar_sources
    q = f'"{company}" (archiving OR decommission OR "legacy systems" OR migration OR acquisition OR modernization OR recordkeeping)'
    try:
        items = await radar_sources.news(client, q, days=WINDOW_DAYS, bulk=True)
    except Exception as e:  # noqa: BLE001 - RSS feeds fail in many small ways
        logger.warning("news failed for %s: %s", company, e)
        return []
    out = []
    for it in items[:15]:
        title = it.get("title") or ""
        if not (_EVENT_WORDS.search(title) or rm.find_competitors(title)):
            continue
        comps = rm.find_competitors(title)
        out.append({"company": company, "domain": domain, "type": "news", "source": "google_news", "source_ref": it.get("url"), "evidence_url": it.get("url"),
                    "title": title[:300], "evidence_text": f"{it.get('source') or 'News'}: {title}"[:400], "posted_at": (it.get("at") or "")[:10],
                    "competitor_key": comps[0]["key"] if comps else None, "competitor_product": comps[0]["product"] if comps else None})
    return out


async def edgar_signals(client: httpx.AsyncClient, days: int = WINDOW_DAYS) -> List[dict]:
    """10-K/10-Q/8-K filings that name a competitor product (SEC full-text search, free)."""
    start = _since(days).date().isoformat()
    end = datetime.now(timezone.utc).date().isoformat()
    out = []
    for comp in rm.COMPETITORS:
        term = comp["terms"][0]
        try:
            r = await client.get("https://efts.sec.gov/LATEST/search-index", params={"q": f'"{term}"', "dateRange": "custom", "startdt": start, "enddt": end,
                                                                                  "forms": "10-K,10-Q,8-K,20-F,S-1"}, headers=UA, timeout=30)
            if r.status_code != 200:
                continue
            hits = (r.json().get("hits") or {}).get("hits") or []
        except (httpx.HTTPError, ValueError):
            continue
        for h in hits[:25]:
            src = h.get("_source") or {}
            names = src.get("display_names") or []
            if not names:
                continue
            name = re.sub(r"\s*\(.*$", "", names[0]).strip().title()
            if comp["vendor"].lower() in name.lower():
                continue  # the competitor's own filings
            adsh, _, filename = (h.get("_id") or "").partition(":")
            cik = (src.get("ciks") or [""])[0].lstrip("0")
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{filename}" if cik and adsh else "https://efts.sec.gov/LATEST/search-index"
            out.append({"company": name, "type": "filing", "source": "sec_edgar", "source_ref": f"{h.get('_id')}|{comp['key']}", "evidence_url": url,
                        "title": f"{src.get('form')} filed {src.get('file_date')} mentions {term}", "evidence_text": f"{src.get('form')} mentions {term}",
                        "posted_at": src.get("file_date"), "competitor_key": comp["key"], "competitor_product": comp["product"], "country": "United States"})
        await asyncio.sleep(0.2)  # SEC asks for at most 10 requests a second
    return out


TED_QUERY = '(FT~"application retirement" OR FT~"data archiving" OR FT~"archiving solution" OR FT~"legacy decommissioning" OR FT~"records management system" OR FT~"electronic archive")'
ISO3 = {"GBR": "United Kingdom", "IRL": "Ireland", "FRA": "France", "DEU": "Germany", "NLD": "Netherlands", "BEL": "Belgium", "LUX": "Luxembourg", "ESP": "Spain", "PRT": "Portugal",
        "ITA": "Italy", "AUT": "Austria", "CHE": "Switzerland", "SWE": "Sweden", "DNK": "Denmark", "FIN": "Finland", "NOR": "Norway", "POL": "Poland", "CZE": "Czechia",
        "HUN": "Hungary", "ROU": "Romania", "BGR": "Bulgaria", "GRC": "Greece", "HRV": "Croatia", "SVN": "Slovenia", "SVK": "Slovakia", "LTU": "Lithuania", "LVA": "Latvia", "EST": "Estonia"}


def _lang(v) -> str:
    if isinstance(v, dict):
        for k in ("eng", "ENG", "en"):
            if v.get(k):
                x = v[k]
                return x[0] if isinstance(x, list) else x
        x = next(iter(v.values()), "")
        return x[0] if isinstance(x, list) and x else (x if isinstance(x, str) else "")
    if isinstance(v, list):
        return v[0] if v else ""
    return v or ""


async def ted_tenders(client: httpx.AsyncClient, settings: dict, days: int = 14) -> List[dict]:
    since = _since(days).strftime("%Y%m%d")
    q = f"{TED_QUERY} AND PD>={since}"
    if settings.get("tender_countries"):
        q += " AND buyer-country IN (" + " ".join(settings["tender_countries"]) + ")"
    try:
        r = await client.post("https://api.ted.europa.eu/v3/notices/search", json={"query": q, "fields": ["publication-number", "notice-title", "buyer-name", "buyer-country",
                                                                                                            "publication-date", "links"], "limit": 100, "page": 1}, timeout=40)
        r.raise_for_status()
        notices = r.json().get("notices") or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("TED search failed: %s", e)
        return []
    out = []
    for n in notices:
        buyer = _lang(n.get("buyer-name"))
        if not buyer:
            continue
        num = n.get("publication-number")
        country = _lang(n.get("buyer-country"))
        title = _lang(n.get("notice-title")) or f"Tender {num}"
        out.append({"company": buyer, "type": "tender", "source": "ted", "source_ref": num, "evidence_url": f"https://ted.europa.eu/en/notice/-/detail/{num}",
                    "title": title[:300], "evidence_text": title[:400], "posted_at": str(n.get("publication-date") or "")[:10], "country": ISO3.get(country, country),
                    "buyer": buyer, "public_sector": True})
    return out
