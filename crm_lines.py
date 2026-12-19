"""MarkHub CRM: products, deal lines, pipelines and weighted value (build spec §3, §4), kept free of I/O like crm_model.py.

Products and product lines
  * The catalogue (`crm_products`) holds every product a deal can carry, each in a product line (a family such as
    Archiving or Services). It is seeded from `crm_model.PRODUCT_FAMILIES` and from every product value seen in imported
    deals, and admins edit it.
  * A deal holds `lines`: one per product, each with its own value. The deal's amount is the sum of its lines' USD values.

Product inference (`infer`)
  Imported deals name their products in one free-text field, often several at once ("A; B / C"), and split their money by
  licence, services and support. `infer` reads the products field with every separator, matches each part to the
  catalogue (exact 0.95, alias 0.9, fuzzy 0.75), scans the deal's name, notes and extra columns (0.6), and proposes lines
  whose values come from the licence / services / support split, else the list-price ratio, else an even split.
  Inferred lines are never "confirmed": a person accepts them in the Needs product lines queue.

Weighted value (`weigh`)
  line weighted = USD value x min(open cap, stage % (or the product line's override for that stage) x rep factor).
  Won is 100 %, lost and no-opportunity 0 %. A deal without lines is weighed as one line of its whole amount.
"""
from __future__ import annotations

import difflib
import re
import uuid
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

import crm_model as cm

RULE_VERSION = "w1"
FAMILIES = ["Archiving", "Application retirement", "Enterprise AI", "Data management", "Services", "Emagia", "Add-ons", "Other"]
KINDS = ("license", "service", "support")
GENERIC_SERVICES = "Services"
GENERIC_SUPPORT = "Support"

# --- Catalogue --------------------------------------------------------------------------------------------------------

_WORDS = {"oebs": "OEBS", "sap": "SAP", "eai": "EAI", "cdp": "CDP", "ps": "PS", "ai": "AI", "dataask": "DataAsk", "datasense": "DataSense"}
_ALIASES = {
    "test data management": ["tdm"], "enterprise ai": ["eai", "solix eai"], "common data platform": ["cdp"], "application retirement": ["app retirement"],
    "professional services": ["ps services"], "add on entitlements": ["add ons", "addons"], "eai pharma": ["eai - pharma"],
    "enterprise archiving": ["archiving", "database archiving"], "data lake": ["enterprise data lake"],
}


def _title(key: str) -> str:
    return " ".join(_WORDS.get(w, w.capitalize()) for w in key.split())


def kind_of(family: Optional[str]) -> str:
    return "service" if family == "Services" else "license"


def default_catalogue() -> List[dict]:
    """The products MarkHub knows before any import: every name in PRODUCT_FAMILIES, plus Support."""
    out = []
    for fam, keys in cm.PRODUCT_FAMILIES.items():
        for k in keys:
            if k == "database archiving":  # kept as an alias of Enterprise archiving
                continue
            out.append({"name": _title(k), "family": fam, "aliases": _ALIASES.get(k, []), "unit": "each", "kind": kind_of(fam), "active": True,
                        "origin": "seed"})
    out.append({"name": GENERIC_SUPPORT, "family": "Services", "aliases": ["maintenance", "annual support", "support and maintenance"], "unit": "year",
                "kind": "support", "active": True, "origin": "seed"})
    return out


def norm(s: Optional[str]) -> str:
    """Product text for matching: case, punctuation and the 'Solix' brand off ('Solix EAI - Pharma' -> 'eai pharma')."""
    k = cm.name_key(s)
    return re.sub(r"^solix\s+", "", k).strip()


def _keys(p: dict) -> Tuple[set, set]:
    names = {norm(p.get("name")), norm(re.sub(r"\(.*?\)", "", p.get("name") or ""))}
    aliases = {norm(a) for a in p.get("aliases") or []} | {norm(re.sub(r"\(.*?\)", "", a)) for a in p.get("aliases") or []}
    return {n for n in names if n}, {a for a in aliases if a} - names


def token_set_ratio(a: str, b: str) -> float:
    """0..1, the token-set ratio of fuzzywuzzy (word order and repeated words do not matter)."""
    t1, t2 = set(a.split()), set(b.split())
    if not t1 or not t2:
        return 0.0
    inter = " ".join(sorted(t1 & t2))
    s1 = (inter + " " + " ".join(sorted(t1 - t2))).strip()
    s2 = (inter + " " + " ".join(sorted(t2 - t1))).strip()
    r = lambda x, y: difflib.SequenceMatcher(None, x, y).ratio()
    return max(r(inter, s1) if inter else 0.0, r(inter, s2) if inter else 0.0, r(s1, s2))


class Catalogue:
    """Products by id, with exact, alias and fuzzy lookup."""

    def __init__(self, products: Iterable[dict]):
        self.products = [p for p in products if p.get("active", True)]
        self.by_id = {p["id"]: p for p in products if p.get("id")}
        self.exact: Dict[str, dict] = {}
        self.alias: Dict[str, dict] = {}
        for p in self.products:
            names, aliases = _keys(p)
            for n in names:
                self.exact.setdefault(n, p)
            for a in aliases:
                self.alias.setdefault(a, p)
        self.by_name = {norm(p["name"]): p for p in self.products}

    def find(self, name: str) -> Optional[dict]:
        return self.by_name.get(norm(name))

    def match(self, token: str) -> Optional[Tuple[dict, float, str]]:
        """(product, confidence, how) for one product name as typed, or None."""
        k = norm(token)
        if not k:
            return None
        k2 = norm(re.sub(r"\(.*?\)", "", token))
        for key in dict.fromkeys((k, k2)):
            if key in self.exact:
                return self.exact[key], 0.95, "exact"
        for key in dict.fromkeys((k, k2)):
            if key in self.alias:
                return self.alias[key], 0.9, "alias"
        best: List[Tuple[float, float, dict]] = []
        for p in self.products:
            names, aliases = _keys(p)
            score, plain = 0.0, 0.0
            for n in names | aliases:
                # token-set ratio >= 0.85, and the two texts alike as a whole (so "Quantum Widget Suite" is not "Widget")
                pr = difflib.SequenceMatcher(None, k2 or k, n).ratio()
                ts = token_set_ratio(k2 or k, n)
                if pr >= 0.6 and (ts, pr) > (score, plain):
                    score, plain = ts, pr
            if score >= 0.85:
                best.append((score, plain, p))
        if not best:
            return None
        best.sort(key=lambda x: (-x[0], -x[1], x[2]["name"]))
        if len(best) > 1 and best[0][0] - best[1][0] < 0.02 and best[0][1] - best[1][1] < 0.1:
            return None  # "archiving" alone fits several products about equally: not a match
        return best[0][2], 0.75, "fuzzy"

    def keywords(self, short_words: bool = False) -> List[Tuple[re.Pattern, dict]]:
        """Patterns that find a product named in free text (deal name, notes). Short one-word names are left out of notes
        (they appear there for other reasons) but count in a deal's name (`short_words`); acronyms are kept."""
        out = []
        for p in self.products:
            if p.get("kind") == "support" or norm(p["name"]) in ("other", "services"):
                continue
            names, aliases = _keys(p)
            for n in sorted(names | aliases, key=len, reverse=True):
                acronym = n in aliases and len(n) >= 3 and " " not in n and len(n) <= 5
                if " " in n or acronym or len(n) >= (6 if short_words else 8):
                    out.append((re.compile(r"(?<![\w])" + re.escape(n).replace(r"\ ", r"[\s\-_/]+") + r"(?![\w])"), p))
        return out


# --- Parsing the products field -----------------------------------------------------------------------------------------

_SPLIT_STRONG = re.compile(r"[;|\n]")
_SPLIT_ALL = re.compile(r"\s*(?:[,/|+&;\n]|\band\b)\s*", re.I)


def product_tokens(raw) -> List[str]:
    """Every product named in a products field: 'A; B / C and D' -> [A, B, C, D]. A part that names a product as a whole
    (an exact catalogue name such as 'Enterprise Data Lake+') is kept whole by `infer`, see `segments`."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        raw = "\n".join(str(x) for x in raw)
    out = []
    for seg in _SPLIT_STRONG.split(str(raw)):
        for t in _SPLIT_ALL.split(seg):
            t = cm.text(t, 120)
            if t and cm.name_key(t) and not cm.blank(t):
                out.append(t)
    return list(dict.fromkeys(out))


def segments(raw) -> List[List[str]]:
    """The products field cut on its strong separators (; | newline), each part with its finer split."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        raw = "\n".join(str(x) for x in raw)
    out = []
    for seg in _SPLIT_STRONG.split(str(raw)):
        s = cm.text(seg, 200)
        if s and cm.name_key(s) and not cm.blank(s):
            out.append([s] + [t for t in (cm.text(x, 120) for x in _SPLIT_ALL.split(s)) if t and cm.name_key(t) and not cm.blank(t)])
    return out


# --- Lines ----------------------------------------------------------------------------------------------------------------

DEFAULT_FX = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "JPY": 0.0067, "INR": 0.012, "AUD": 0.66, "CAD": 0.73, "SGD": 0.74, "CHF": 1.13, "AED": 0.2723,
              "SAR": 0.2667, "MYR": 0.22, "CNY": 0.14, "HKD": 0.128, "NZD": 0.6, "ZAR": 0.055, "BRL": 0.18, "MXN": 0.055, "SEK": 0.095, "NOK": 0.093,
              "DKK": 0.145, "PLN": 0.25, "KRW": 0.00073, "THB": 0.029, "IDR": 0.000063, "PHP": 0.017}


def new_line_id() -> str:
    return uuid.uuid4().hex[:12]


def line_value(qty, unit_price, discount_pct, flat) -> Optional[float]:
    """qty x unit price x (1 - discount %), or the flat value when qty or unit price is blank."""
    if qty is not None and unit_price is not None:
        return round(float(qty) * float(unit_price) * (1 - float(discount_pct or 0) / 100), 2)
    return round(float(flat), 2) if flat is not None else None


def build_line(inp: dict, product: Optional[dict], fx: Dict[str, float], now: str, base: Optional[dict] = None) -> dict:
    """A line from what a person typed (`inp`) over an existing line (`base`). Raises ValueError with a plain message."""
    line = dict(base or {})
    line.setdefault("id", new_line_id())
    for k in ("qty", "unit_price", "discount_pct", "value", "currency", "term_months", "family"):
        if k in inp:
            line[k] = inp[k]
    if product:
        line["product_id"], line["product"] = product["id"], product["name"]
        if not inp.get("family") and (not base or base.get("product_id") != product["id"]):
            line["family"] = product.get("family") or "Other"
        if product.get("kind"):
            line["kind"] = product["kind"]
    if not line.get("product"):
        raise ValueError("Pick a product for every line")
    for k in ("qty", "unit_price", "value"):
        if line.get(k) is not None and float(line[k]) < 0:
            raise ValueError("Values cannot be negative")
    d = line.get("discount_pct")
    if d is not None and not 0 <= float(d) <= 100:
        raise ValueError("Discount must be between 0 and 100")
    cur = (line.get("currency") or "USD").upper()
    if cur not in fx:
        raise ValueError(f"No exchange rate for {cur}: add it in Settings > CRM")
    v = line_value(line.get("qty"), line.get("unit_price"), line.get("discount_pct"), line.get("value"))
    line["value"] = v
    line["currency"] = cur
    line["fx_rate"] = float(fx[cur])
    line["fx_at"] = now
    line["value_usd"] = round(v * float(fx[cur]), 2) if v is not None else None
    line["family"] = line.get("family") or "Other"
    return {k: val for k, val in line.items() if val is not None and val != ""}


def line_ok(line: dict) -> bool:
    return bool(line.get("product")) and (line.get("value_usd") or 0) > 0


def lines_ok(lines: Optional[List[dict]]) -> bool:
    return bool(lines) and all(line_ok(x) for x in lines)


def lines_total(lines: List[dict]) -> float:
    return round(sum(x.get("value_usd") or 0 for x in lines), 2)


def max_discount(lines: Optional[List[dict]]) -> float:
    return max((float(x.get("discount_pct") or 0) for x in lines or []), default=0.0)


def apply_lines(deal: dict) -> dict:
    """The fields a deal's lines decide: amount (sum of USD values), amount_source, the product lines and products."""
    lines = deal.get("lines") or []
    if lines:
        deal["amount"] = lines_total(lines)
        deal["amount_source"] = "lines"
        deal["product_families"] = sorted({x.get("family") or "Other" for x in lines})
        deal["line_products"] = list(dict.fromkeys(x["product"] for x in lines if x.get("product")))
    else:
        deal["amount_source"] = "legacy"
        deal.pop("line_products", None)
    return deal


# --- Inference ---------------------------------------------------------------------------------------------------------

TEXT_FIELDS = ("notes", "notes_digiprise", "next_step", "use_case", "source_systems", "meddic_pain", "meddic_criteria", "meddic_details")
CONF = {"exact": 0.95, "alias": 0.9, "fuzzy": 0.75, "text": 0.6, "split": 0.9}


def _even(total: float, n: int, weights: Optional[List[float]] = None) -> List[float]:
    """total split into n parts (by weights when given), rounded to cents, adding up exactly."""
    if n <= 0:
        return []
    weights = weights if weights and all(w and w > 0 for w in weights) and len(weights) == n else [1.0] * n
    s = sum(weights)
    parts = [round(total * w / s, 2) for w in weights]
    parts[-1] = round(total - sum(parts[:-1]), 2)
    return parts


def infer(deal: dict, cat: Catalogue, pipeline: Optional[dict] = None) -> dict:
    """Proposed product lines for a deal, with the evidence for each. Returns {matches, lines, auto, flags, unknown}:
    `auto` is True when the lines may be applied without review (one product named exactly in the products field, money
    that adds up); flags say what a person should check."""
    matches: Dict[str, dict] = {}
    unknown: List[str] = []
    flags: List[str] = []

    def add(p: dict, conf: float, via: str, ev: str):
        m = matches.get(p["id"])
        if not m:
            matches[p["id"]] = {"product_id": p["id"], "product": p["name"], "family": p.get("family") or "Other", "kind": p.get("kind") or kind_of(p.get("family")),
                                "confidence": conf, "via": via, "evidence": [ev], "list_price": p.get("list_price")}
        else:
            m["confidence"] = max(m["confidence"], conf)
            if ev not in m["evidence"]:
                m["evidence"].append(ev)

    raw = deal.get("products_raw")
    if raw is None:
        raw = deal.get("products")
    for seg in segments(raw):
        whole = cat.match(seg[0])
        if whole and whole[2] in ("exact", "alias"):
            add(whole[0], CONF[whole[2]], whole[2], f"Products field: {seg[0]}")
            continue
        parts = seg[1:] if len(seg) > 2 else seg[:1]
        for t in parts:
            m = cat.match(t)
            if m:
                add(m[0], CONF[m[2]], m[2], f"Products field: {t}")
            else:
                unknown.append(t)
    from_field = bool(matches)
    hints: List[dict] = []
    texts = [("Deal name", deal.get("name"))] + [(f, deal.get(f)) for f in TEXT_FIELDS]
    extra = deal.get("extra") or {}
    kw, kw_name = cat.keywords(), cat.keywords(short_words=True)
    for label, txt in texts:
        if not txt:
            continue
        low = cm.name_key(txt) if label != "Deal name" else norm(txt)
        for rx, p in (kw_name if label == "Deal name" else kw):
            if rx.search(low):
                ev = f"{label.replace('_', ' ').capitalize() if label != 'Deal name' else label} mentions {p['name']}"
                if from_field:
                    if p["id"] in matches:
                        add(p, matches[p["id"]]["confidence"], matches[p["id"]]["via"], ev)
                    else:
                        hints.append({"product_id": p["id"], "product": p["name"], "evidence": ev})
                else:
                    add(p, CONF["text"], "text", ev)
    for col, val in extra.items():  # per-product amount columns ("Archiving License Amount": "$10,000")
        v = cm.money(val)
        if not v or v <= 0:
            continue
        low = cm.name_key(col)
        for rx, p in kw:
            if rx.search(low):
                if p["id"] in matches:
                    add(p, matches[p["id"]]["confidence"], matches[p["id"]]["via"], f"Column {col}")
                elif not from_field:
                    add(p, CONF["text"], "text", f"Column {col} has a value")
    if not matches and pipeline and pipeline.get("implied_family"):
        flags.append(f"{pipeline.get('name')} pipeline suggests {pipeline['implied_family']}")
    ms = sorted(matches.values(), key=lambda m: (-m["confidence"], m["product"]))
    lines, line_flags, guessed = propose_lines(deal, ms, cat)
    flags += line_flags
    if unknown:
        flags.append("Some product names are not in the catalogue: " + ", ".join(dict.fromkeys(unknown))[:200])
    products_named = [m for m in ms if m.get("kind") != "support"]
    # Applied without review: every product named in the products field with confidence >= 0.9, every value taken
    # from the deal itself (its amount, or its own licence / services / support split) rather than shared out by a guess.
    auto = bool(lines) and from_field and not guessed and not line_flags and not unknown and all((x.get("confidence") or 0) >= 0.9 for x in lines)
    return {"matches": ms, "lines": lines, "auto": auto, "flags": flags, "unknown": list(dict.fromkeys(unknown)), "hints": hints[:10],
            "multi": len(products_named) > 1, "split_guessed": guessed}


def propose_lines(deal: dict, ms: List[dict], cat: Catalogue) -> Tuple[List[dict], List[str], bool]:
    """Values for the matched products. The licence / services / support split from Digiprise comes first: service
    products share the services amount, licence products the licence amount (list-price ratio, else evenly) and the
    support amount becomes a Support line in the main licence product's line. Without that split, the whole amount is
    shared the same way. All values are USD. Returns (lines, flags, guessed): guessed is True when one amount was shared
    between several products (by list price or evenly)."""
    flags: List[str] = []
    amount = deal.get("amount")
    if not ms:
        return [], (["No product named"] if (amount or 0) > 0 else ["No product named and no amount"]), False
    if amount is None or amount <= 0:
        lines = [_inferred(m, None) for m in ms]
        return lines, ["No amount recorded: add a value per product"], False
    scale = amount / deal["total_amount"] if deal.get("total_amount") else 1.0
    parts = {k: (deal.get(f) or 0) * scale for k, f in (("license", "license_amount"), ("service", "service_amount"), ("support", "support_amount"))}
    lic = [m for m in ms if m["kind"] == "license"]
    svc = [m for m in ms if m["kind"] == "service"]
    sup = [m for m in ms if m["kind"] == "support"]
    lines: List[dict] = []
    guessed = False
    if any(v > 0 for v in parts.values()):
        guessed = len(lic) > 1 and parts["license"] > 0 or len(svc) > 1 and parts["service"] > 0
        if lic:
            for m, v in zip(lic, _even(parts["license"], len(lic), [m.get("list_price") for m in lic])):
                lines.append(_inferred(m, v, "Licence amount" if len(lic) == 1 else "Licence amount, split"))
        elif parts["license"] > 0:
            flags.append("Licence amount but no licence product")
        if parts["service"] > 0:
            if svc:
                for m, v in zip(svc, _even(parts["service"], len(svc), [m.get("list_price") for m in svc])):
                    lines.append(_inferred(m, v, "Services amount" if len(svc) == 1 else "Services amount, split"))
            else:
                g = cat.find(GENERIC_SERVICES)
                if g:
                    lines.append(_inferred({"product_id": g["id"], "product": g["name"], "family": g.get("family") or "Services", "kind": "service",
                                            "confidence": CONF["split"], "evidence": ["Services amount recorded on the deal"], "via": "split"}, parts["service"]))
        elif svc and not lic:
            for m, v in zip(svc, _even(parts["license"], len(svc))):  # services named alone, money recorded as licence
                lines.append(_inferred(m, v, "Amount"))
        if parts["support"] > 0:
            # Support belongs to the main licence product's line (the largest licence line), else the first product's.
            main = next((x["family"] for x in sorted(lines, key=lambda x: -(x.get("value_usd") or 0)) if x.get("kind") == "license"),
                        lic[0]["family"] if lic else ms[0]["family"])
            g = sup[0] if sup else None
            if not g and cat.find(GENERIC_SUPPORT):
                p = cat.find(GENERIC_SUPPORT)
                g = {"product_id": p["id"], "product": p["name"], "kind": "support", "confidence": CONF["split"],
                     "evidence": ["Support amount recorded on the deal"], "via": "split"}
            if g:
                lines.append(_inferred({**g, "family": main}, parts["support"], "Support amount"))
        elif sup:
            flags.append("Support named but no support amount")
    else:
        guessed = len(ms) > 1
        for m, v in zip(ms, _even(amount, len(ms), [m.get("list_price") for m in ms])):
            lines.append(_inferred(m, v, "Amount" if len(ms) == 1 else ("Amount, split by list price" if all(x.get("list_price") for x in ms)
                                                                         else "Amount, split evenly")))
    total = lines_total(lines)
    if abs(total - amount) > max(1.0, amount * 0.005):
        flags.append(f"Lines add up to {total:,.0f}, the deal says {amount:,.0f}")
    return lines, flags, guessed


def _inferred(m: dict, value: Optional[float], how: Optional[str] = None) -> dict:
    line = {"id": new_line_id(), "product_id": m["product_id"], "product": m["product"], "family": m.get("family") or "Other", "kind": m.get("kind"),
            "value": round(value, 2) if value is not None else None, "currency": "USD", "fx_rate": 1.0,
            "value_usd": round(value, 2) if value is not None else None, "confirmed": False, "source": "inferred",
            "confidence": round(m.get("confidence") or 0, 2), "evidence": (m.get("evidence") or [])[:4] + ([how] if how else [])}
    return {k: v for k, v in line.items() if v is not None}


# --- Pipelines --------------------------------------------------------------------------------------------------------------

def _forecast_default(st: dict) -> str:
    if st["group"] == "won" or st["key"] == "contract":
        return "commit"
    if st["group"] in ("lost", "no_opp"):
        return "omitted"
    if st["key"] == "pricing":
        return "best_case"
    return "pipeline"


def default_stages() -> List[dict]:
    """Today's stages (crm_model.STAGES), without "stalled" (a flag on the deal now) and "stage not recorded"."""
    return [{"key": s["key"], "label": s["label"], "order": s["order"], "group": s["group"], "pct": s["probability"],
             "forecast_category_default": _forecast_default(s), "digiprise_names": list(s["raw"])}
            for s in sorted(cm.STAGES, key=lambda x: (x["group"] != "open", x["order"])) if s["key"] not in ("stalled", "unknown")]


def default_pipelines() -> List[dict]:
    base = {"require_lines_from": "qualified", "open_cap": 0.95, "rep_factor_mode": "manual", "active": True}
    return [
        {"key": "commercial", "name": "Commercial", "digiprise_id": "7", "aliases": ["s", "commercial", "sales", "sales pipeline", "default"], **base},
        {"key": "vvp", "name": "VVP", "digiprise_id": "8", "aliases": ["vvp"], **base},
        {"key": "partner_pursuits", "name": "Partner pursuits", "aliases": ["partner pursuits", "partner pursuit"], **base},
    ]


# Pipelines Solix does not run separately: their deals belong to another one. Japan (Digiprise pipeline 9) is Commercial.
RETIRED_PIPELINES = {"japan": "commercial"}
RETIRED_DIGIPRISE_IDS = {"9": "commercial"}
RETIRED_NAMES = {"japan": "commercial", "jp": "commercial", "solix japan": "commercial"}


def pipeline_key_of(deal: dict, pipelines: List[dict]) -> Optional[str]:
    """Which pipeline a deal is in: its Digiprise pipeline ID, else its pipeline name; blank means Commercial. None for a
    name no pipeline knows (the caller adds an inactive pipeline for an admin to map)."""
    pid = cm.text(deal.get("pipeline_id"), 40)
    if pid in RETIRED_DIGIPRISE_IDS:
        return RETIRED_DIGIPRISE_IDS[pid]
    if deal.get("pipeline_key") in RETIRED_PIPELINES:
        return RETIRED_PIPELINES[deal["pipeline_key"]]
    if cm.name_key(deal.get("pipeline")) in RETIRED_NAMES:
        return RETIRED_NAMES[cm.name_key(deal.get("pipeline"))]
    if pid:
        for p in pipelines:
            if p.get("digiprise_id") and str(p["digiprise_id"]) == pid:
                return p["key"]
    k = cm.name_key(deal.get("pipeline"))
    if not k:
        return "commercial"
    for p in pipelines:
        if k == p["key"].replace("_", " ") or k == cm.name_key(p.get("name")) or k in {cm.name_key(a) for a in p.get("aliases") or []}:
            return p["key"]
    return None


def new_pipeline_for(raw: str, template: dict) -> dict:
    """An inactive pipeline for a pipeline name nobody mapped yet, with Commercial's stages until an admin edits it."""
    k = re.sub(r"[^a-z0-9]+", "_", cm.name_key(raw)).strip("_")[:40] or "unnamed"
    return {"key": f"p_{k}", "name": cm.text(raw, 80), "aliases": [cm.name_key(raw)], "stages": [dict(s) for s in template.get("stages") or default_stages()],
            "require_lines_from": template.get("require_lines_from", "qualified"), "open_cap": template.get("open_cap", 0.95),
            "rep_factor_mode": template.get("rep_factor_mode", "manual"), "active": False, "unmapped": True}


def stage_in(pipeline: Optional[dict], key: Optional[str]) -> Optional[dict]:
    for s in (pipeline or {}).get("stages") or []:
        if s["key"] == key:
            return s
    return None


def stage_rank(pipeline: Optional[dict], key: Optional[str]) -> float:
    s = stage_in(pipeline, key) or cm.STAGE_BY_KEY.get(key or "") or {}
    return float(s.get("order") or 0)


def needs_lines_at(pipeline: Optional[dict], stage_key: Optional[str]) -> bool:
    """True when a deal at this stage must have product lines: at or beyond the pipeline's `require_lines_from`, except
    lost and no-opportunity."""
    st = stage_in(pipeline, stage_key) or cm.STAGE_BY_KEY.get(stage_key or "") or {}
    if st.get("group") not in ("open", "won"):
        return False
    req = (pipeline or {}).get("require_lines_from") or "qualified"
    return stage_rank(pipeline, stage_key) >= stage_rank(pipeline, req)


def forecast_default(pipeline: Optional[dict], stage_key: Optional[str]) -> Optional[str]:
    st = stage_in(pipeline, stage_key)
    if st:
        return st.get("forecast_category_default")
    base = cm.STAGE_BY_KEY.get(stage_key or "")
    return _forecast_default(base) if base else ("pipeline" if (stage_key or "").startswith("other:") else None)


# --- Weighting ---------------------------------------------------------------------------------------------------------------

def default_weighting() -> dict:
    return {"family_overrides": {}, "rep_factors": {}, "learned": {}, "rule_version": RULE_VERSION}


def stage_pct(pipeline: Optional[dict], stage_key: str, family: Optional[str], wcfg: dict) -> Tuple[float, bool]:
    """(pct, from an override): the product line's override for this stage if set, else the pipeline's stage %."""
    if family and pipeline:
        ov = (((wcfg.get("family_overrides") or {}).get(pipeline["key"]) or {}).get(family) or {}).get(stage_key)
        if ov is not None:
            return float(ov), True
    st = stage_in(pipeline, stage_key)
    if st and st.get("pct") is not None:
        return float(st["pct"]), False
    base = cm.STAGE_BY_KEY.get(stage_key) or {}
    if base:
        return float(base.get("probability") or 0), False
    return 0.2, False  # an open stage Digiprise added later (crm_model.stage_of)


def rep_factor(pipeline: Optional[dict], owner: Optional[str], family: Optional[str], wcfg: dict) -> float:
    mode = (pipeline or {}).get("rep_factor_mode") or "manual"
    if mode == "off" or not owner:
        return 1.0
    k = cm.name_key(owner)
    if mode == "learned":
        f = ((wcfg.get("learned") or {}).get("factors") or {}).get(k)
        return float(f) if f else 1.0
    per = {cm.name_key(o): v for o, v in (wcfg.get("rep_factors") or {}).items()}.get(k) or {}
    if isinstance(per, (int, float)):
        return float(per)
    f = per.get(family) if family else None
    if f is None:
        f = per.get("*")
    return float(f) if f is not None else 1.0


def weigh(deal: dict, pipeline: Optional[dict], wcfg: dict) -> dict:
    """Sets weighted_amount, probability and the explainable `weighting` breakdown on the deal (and returns it)."""
    g = deal.get("stage_group")
    stage = deal.get("stage") or ""
    cap = float((pipeline or {}).get("open_cap") or 0.95)
    lines = deal.get("lines") or []
    pseudo = not lines
    if pseudo:
        fams = deal.get("product_families") or []
        lines = [{"id": None, "family": fams[0] if len(fams) == 1 else None, "value_usd": deal.get("amount")}]
    out, total = [], 0.0
    for x in lines:
        v = x.get("value_usd")
        if g == "won":
            pct, ov, rf, eff = 1.0, False, 1.0, 1.0
        elif g != "open":
            pct, ov, rf, eff = 0.0, False, 1.0, 0.0
        else:
            pct, ov = stage_pct(pipeline, stage, x.get("family"), wcfg)
            rf = rep_factor(pipeline, deal.get("owner"), x.get("family"), wcfg)
            eff = min(cap, pct * rf)
        w = round((v or 0) * eff, 2) if v is not None else None
        total += w or 0
        row = {"line_id": x.get("id"), "family": x.get("family"), "pct": round(pct, 4), "rep_factor": round(rf, 4), "weighted": w}
        if ov:
            row["override"] = True
        if g == "open" and pct * rf > cap:
            row["capped"] = True
        out.append({k: v2 for k, v2 in row.items() if v2 is not None})
    amount = deal.get("amount")
    deal["weighted_amount"] = round(total, 2) if amount is not None or not pseudo else None
    if g == "won":
        deal["probability"] = 1.0
    elif g != "open":
        deal["probability"] = 0.0
    elif amount:
        deal["probability"] = round(total / amount, 4)
    else:
        deal["probability"] = round(min(cap, stage_pct(pipeline, stage, None, wcfg)[0] * rep_factor(pipeline, deal.get("owner"), None, wcfg)), 4)
    deal["weighting"] = {"lines": out, "rule_version": RULE_VERSION, "pipeline": (pipeline or {}).get("key"), "stage": stage}
    return deal


def learned_factors(deals: Iterable[dict], today: str, months: int = 24) -> dict:
    """Rep factor from closed deals of the last 24 months: 1 + (rep win rate / team win rate - 1) x n / (n + 20), clamped
    to 0.75..1.25. n is the rep's number of closed (won or lost) deals; few deals pull the factor towards 1."""
    since = (date.fromisoformat(today) - timedelta(days=round(months * 30.44))).isoformat()
    per: Dict[str, List[int]] = {}
    won = lost = 0
    for d in deals:
        g = d.get("stage_group")
        if g not in ("won", "lost") or not d.get("owner") or (d.get("closed_on") or "") < since:
            continue
        r = per.setdefault(cm.name_key(d["owner"]), [0, 0])
        r[0 if g == "won" else 1] += 1
        won += g == "won"
        lost += g == "lost"
    team = won / (won + lost) if won + lost else 0
    factors, detail = {}, {}
    for k, (w, l) in per.items():
        n = w + l
        rate = w / n if n else 0
        f = 1 + ((rate / team - 1) if team else 0) * n / (n + 20)
        f = round(min(1.25, max(0.75, f)), 4)
        factors[k] = f
        detail[k] = {"won": w, "lost": l, "win_rate": round(rate, 4), "factor": f}
    return {"factors": factors, "detail": detail, "team_win_rate": round(team, 4), "computed_for": today}


# --- Weighted movement (the waterfall) --------------------------------------------------------------------------------------

WATERFALL = [("start", "Start"), ("new", "New"), ("advanced", "Stage moves"), ("value_up", "Value up"), ("value_down", "Value down"),
             ("slipped", "Slipped"), ("won", "Won"), ("lost", "Lost"), ("end", "End")]
_BUCKET = {"created": "new", "won": "won", "lost": "lost", "no_opp": "lost", "advanced": "advanced", "moved_back": "advanced", "reopened": "advanced",
           "stage_entered": "advanced", "pushed_out": "slipped", "pulled_in": "slipped", "close_date_set": "slipped"}
_KIND_ORDER = {"created": 0}


def _group(stage: Optional[str]) -> Optional[str]:
    if not stage:
        return None
    s = cm.STAGE_BY_KEY.get(stage)
    if s:
        return "open" if s["group"] == "review" else s["group"]
    return "open" if str(stage).startswith("other:") else None


def _cents(v) -> int:
    return int(round((v or 0) * 100))


def weighted_waterfall(deals: List[dict], events: List[dict], start: str, end: str) -> dict:
    """Weighted pipeline due by `end` (open deals whose close date is on or before the period's end), from the day before
    `start` to `end`, explained step by step: new, stage moves, value up, value down, slipped (close date moved), won,
    lost. Each deal's state is rolled back from today through its events, so start + steps = end exactly (in cents)."""
    by_deal: Dict[str, List[dict]] = {}
    for e in events:
        by_deal.setdefault(e["deal_id"], []).append(e)
    sums = {k: 0 for k, _ in WATERFALL}
    counts = {k: 0 for k, _ in WATERFALL}
    day_before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()

    def contrib(s: dict) -> int:
        return s["w"] if s["exists"] and s["open"] and s["close"] and s["close"] <= end else 0

    for d in deals:
        state = {"exists": True, "open": d.get("stage_group") == "open", "w": _cents(d.get("weighted_amount")), "close": d.get("close_date")}
        evs = sorted(by_deal.get(d["id"], []), key=lambda e: (e.get("at") or "", _KIND_ORDER.get(e.get("kind"), 1), e.get("detected_at") or ""))
        # One change can write several events (stage and amount from one import): they are one step, named by the most
        # telling of them (created > won / lost > stage move > close date > value).
        groups: List[List[dict]] = []
        for e in evs:
            if groups and e.get("kind") != "created" and groups[-1][0].get("kind") != "created" and (e.get("at"), e.get("detected_at")) == \
                    (groups[-1][0].get("at"), groups[-1][0].get("detected_at")):
                groups[-1].append(e)
            else:
                groups.append([e])
        transitions = []  # (bucket, before, after) for changes in the period, newest first
        for grp in reversed(groups):
            at = grp[0].get("at") or ""
            if at <= day_before:
                break
            after, before = dict(state), dict(state)
            for e in reversed(grp):
                k = e.get("kind")
                if k == "created":
                    before["exists"] = False
                if e.get("field") == "stage":
                    g = _group(e.get("from"))
                    if g:
                        before["open"] = g == "open"
                    elif k in ("won", "lost", "no_opp"):
                        before["open"] = True
                if e.get("field") == "close_date":
                    before["close"] = e.get("from")
                if "weighted_before" in e:
                    before["w"] = _cents(e.get("weighted_before"))
                elif k in ("won", "lost", "no_opp"):  # events recorded before weighting existed: estimated from the stage it left
                    base = cm.STAGE_BY_KEY.get(e.get("from") or "") or {}
                    amt = e.get("amount_before", d.get("amount"))
                    before["w"] = _cents((amt or 0) * (base.get("probability") if base.get("group") == "open" else 0.5))
            kinds = [e.get("kind") for e in grp]
            bucket = next((_BUCKET[k] for pri in ("new", "won", "lost", "advanced", "slipped") for k in kinds if _BUCKET.get(k) == pri), None)
            if at <= end:
                transitions.append((bucket, before, after))
            state = before
        start_c = contrib(state)
        sums["start"] += start_c
        cur = start_c
        for bucket, before, after in reversed(transitions):
            delta = contrib(after) - contrib(before)
            if not delta:
                continue
            b = bucket or ("value_up" if delta > 0 else "value_down")
            sums[b] += delta
            counts[b] += 1
            cur += delta
        sums["end"] += cur
        if start_c:
            counts["start"] += 1
        if cur:
            counts["end"] += 1
    steps = [{"key": k, "label": lbl, "amount": round(sums[k] / 100, 2), "count": counts[k]} for k, lbl in WATERFALL]
    check = sums["start"] + sum(sums[k] for k, _ in WATERFALL[1:-1]) == sums["end"]
    return {"steps": steps, "reconciles": check, "start": round(sums["start"] / 100, 2), "end": round(sums["end"] / 100, 2),
            "period": {"start": start, "end": end}, "scope": "Open deals expected to close by the end of the period, weighted"}
