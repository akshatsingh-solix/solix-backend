"""MarkHub CRM: the Digiprise data model and its clean-up rules, kept free of I/O like scoring.py and radar_model.py.

Digiprise is Solix's CRM. MarkHub keeps a working copy of its three core objects - deals, companies and contacts - so
EchoLocate, the Radar, Leads and the dashboards can see real pipeline and revenue. The same rules read every way the
data arrives:

* a CSV export from Digiprise (Settings > CRM > Import), today;
* the Digiprise API (pull) and its webhook (push), once the connection is switched on.

Each source field is found by name through `FIELDS` (the CSV header, the API property name, or a mapping an owner
saved), so the API handshake only needs the mapping confirmed, not new code.

Old records rarely carry every attribute. Nothing here invents a value: a missing amount is "not recorded" (None),
never $0; every record lists its `gaps`, gets a `quality` (complete / partial / sparse) and a `legacy` flag when it
predates `LEGACY_BEFORE`, and odd values (a close date in 2099, a won deal with no amount) become `warnings`.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

OBJECTS = ("deal", "company", "contact")
OBJECT_LABELS = {"deal": "Deals", "company": "Companies", "contact": "Contacts"}
LEGACY_BEFORE = "2020-01-01"
STALLED_DAYS = 120  # an open deal this long in one stage is stalled (Settings > CRM > stalled_days)
LARGE_AMOUNT = 25_000_000  # a single deal above this is flagged for a check
EMPTY = {"", "--", "-", "n/a", "na", "null", "none", "nan", "undefined", "(no value)", "."}

# --- Field map -----------------------------------------------------------------------------------------------------
# key: MarkHub field. type: how the value is read. aliases: the names Digiprise uses (CSV headers seen in the
# 16 Dec 2026 exports, plus the property names its API is expected to send). Matching ignores case and punctuation.
# critical: counted in a record's completeness (what a reader needs to trust the number).

F = lambda key, label, type_="text", *aliases, critical=False: {"key": key, "label": label, "type": type_, "aliases": list(aliases), "critical": critical}

FIELDS: Dict[str, List[dict]] = {
    "deal": [
        F("external_id", "Digiprise deal ID", "text", "Deal ID", "Record ID", "hs_object_id", "dealId", "deal_id", "id"),
        F("name", "Deal name", "text", "Deal Name", "dealname", "opportunityName", critical=True),
        F("stage_raw", "Stage", "text", "Deal Stage", "dealstage", "stage", critical=True),
        F("pipeline", "Pipeline", "text", "Pipeline", "pipelineName"),
        F("pipeline_id", "Digiprise pipeline ID", "text", "pipelineId", "Pipeline ID"),
        F("stage_id", "Digiprise stage ID", "text", "stageId", "dealStageId", "Stage ID"),
        F("amount_raw", "Amount", "money", "Total Amount", "Amount", "amount", critical=True),
        F("amount_company_currency", "Amount in company currency", "money", "Amount in company currency", "amount_in_home_currency"),
        F("currency", "Currency", "text", "Currency Code", "deal_currency_code"),
        F("arr", "Annual recurring revenue", "money", "AnnualRecurringRevenue", "Annual Recurring Revenue", "hs_arr"),
        F("license_amount", "Licence amount", "money", "LicenseAmount", "License Amount"),
        F("service_amount", "Services amount", "money", "ServiceAmount", "Service Amount"),
        F("support_amount", "Support amount", "money", "SupportAmount", "Support Amount"),
        F("partner_amount", "Partner amount", "money", "Partner Amount"),
        F("total_contract_value", "Total contract value", "money", "Total contract value", "tcv"),
        F("forecast_amount", "Forecast amount", "money", "Forecast amount"),
        F("weighted_amount_raw", "Weighted amount", "money", "Weighted amount", "Weighted amount in company currency"),
        F("probability_raw", "Probability (%)", "number", "Deal probability", "hs_deal_stage_probability", "probability"),
        F("forecast_category", "Forecast category", "text", "Forecast category", "hs_manual_forecast_category"),
        F("close_date", "Close date", "date", "Close Date", "closedate", critical=True),
        F("created_date", "Created", "date", "CreatedDate", "Create Date", "createdate", "created_at", critical=True),
        F("last_modified", "Last modified", "date", "LastModifiedDate", "Last Modified Date", "hs_lastmodifieddate", "updated_at", "modifiedDate"),
        F("last_activity", "Last activity", "date", "LastActivityDate", "Last Activity Date", "notes_last_updated"),
        F("entered_stage_date", "In current stage since", "date", "Date entered current stage", "hs_date_entered_current_stage"),
        F("won_date", "Won on", "date", 'Date entered "Closed Won (S)"', "hs_closed_won_date"),
        F("lost_date", "Lost on", "date", 'Date entered "Closed Lost (S)"'),
        F("no_opp_date", "Closed (no opportunity) on", "date", 'Date entered "Closed No Opp (S)"'),
        F("qualified_date", "Qualified on", "date", 'Date entered "Qualified (S)"'),
        F("owner_assigned_date", "Owner assigned", "date", "Owner assigned date"),
        F("last_meeting", "Last meeting", "date", "Last meeting date", "Date Of Last Meeting Booked"),
        F("last_contacted", "Last contacted", "date", "Last Contacted"),
        F("days_to_close_raw", "Days to close", "number", "Days to close", "days_to_close"),
        F("time_in_stage_raw", "Time in current stage", "text", "Time in current stage"),
        F("owner_raw", "Deal owner", "text", "Deal Owner", "hubspot_owner_id", "owner", "owner_name", "opportunityOwner", critical=True),
        F("owner_user_id", "Digiprise owner ID", "text", "ownerId", "ownerUserId", "Owner User Id", "Deal owner ID"),
        F("account_owner_raw", "Account owner", "text", "Account Owner"),
        F("closing_rep", "Closing rep", "text", "ClosingRep"),
        F("created_by", "Created by", "text", "CreatedBy", "Created By"),
        F("company_name", "Company", "text", "Associated Company", "company", "company_name", "associatedcompanyname", critical=True),
        F("company_external_id", "Digiprise company ID", "text", "Associated Company ID", "associatedcompanyid", "company_id", "companyId", "accountId",
          "Associated Company IDs"),
        F("contact_external_ids_raw", "Digiprise contact IDs", "text", "Associated Contact IDs", "Associated Contact ID", "associatedcontactids",
          "contactIds", "contact_ids", "contactId"),
        F("contact_names_raw", "Contacts", "text", "contact", "Contact", "Associated Contact", "contacts"),
        F("contact_emails_raw", "Contact emails", "text", "Contact Email", "contact_email", "contact_emails"),
        F("contact_count", "Number of contacts", "number", "Number of Associated Contacts", "num_associated_contacts"),
        F("products_raw", "Products", "text", "Product(s)", "Products", "product", critical=True),
        F("line_items", "Line items", "number", "Number of Associated Line Items"),
        F("deal_type_raw", "Deal type", "text", "DealType", "Deal Type", "dealtype", critical=True),
        F("region_raw", "Region", "text", "Deal Region", "Region", "region", critical=True),
        F("country_raw", "Country", "text", "Country/Region", "Country", "country"),
        F("state", "State / region", "text", "State/Region", "state"),
        F("postal_code", "Postal code", "text", "Postal Code"),
        F("territory_raw", "Sales territory", "text", "Sales Territory", "territory", "territory_owner"),
        F("team", "Sales team", "text", "HubSpot Team", "Team", "hubspot_team_id"),
        F("source_raw", "Deal source", "text", "PrimaryDealSource", "Primary Deal Source", "deal_source", "sourceName"),
        F("lead_source_id", "Digiprise lead source ID", "text", "leadSourceId", "sourceId"),
        F("secondary_source", "Secondary source (marketing)", "text", "Secondary Deal Source (Marketing)"),
        F("marketing_influenced", "Marketing influenced", "text", "Marketing Influenced Deal"),
        F("heard_about", "How they heard about Solix", "text", "How did they hear about Solix?"),
        F("original_traffic_source", "Original traffic source", "text", "Original Traffic Source"),
        F("mql_sql", "MQL / SQL", "text", "MqlSql"),
        F("license_type", "Licence type", "text", "License Type"),
        F("deployment", "Deployment", "text", "Deployment"),
        F("deployment_type", "Deployment type", "text", "Deployment Type", "Deployment preference"),
        F("term_months", "Term (months)", "number", "Term (Months)"),
        F("health", "Pipeline health", "text", "Pipeline Health Status"),
        F("deal_score", "Deal score", "number", "Deal Score"),
        F("priority", "Priority", "text", "Priority"),
        F("next_step", "Next step", "longtext", "Next step", "hs_next_step"),
        F("notes", "Notes", "longtext", "Notes"),
        F("notes_digiprise", "Notes from Digiprise", "longtext", "Notes From DigiPrise"),
        F("loss_reason", "Loss reason", "text", "Loss Reason", "closed_lost_reason"),
        F("no_opp_reason", "No-opportunity reason", "text", "No Opp Reason"),
        F("competition", "Competition", "text", "Competition", "Competing"),
        F("partner", "Partner", "text", "Partner", "Solix Partner"),
        F("partner_type", "Partner type", "text", "Partner Type", "Partner Involvement"),
        F("lead_from_partner", "Lead from partner", "text", "Lead From Partner"),
        F("budget", "Budget", "text", "Budget", "Budget Confirmed", "Bdr Budget"),
        F("bdr_name", "BDR", "text", "Bdr Name"),
        F("presales", "Presales", "text", "Primary Presales Resource", "Presales Rep"),
        F("use_case", "Business use case", "longtext", "Business Use Case"),
        F("source_systems", "Source systems in scope", "longtext", "What source systems are included in this project?", "Names of applications/sources"),
        F("decision_makers", "Decision makers", "longtext", "Who will be involved in making the decision?"),
        F("start_by", "Needs to start by", "text", "When do they need to start implementing a solution?"),
        F("meddic_metrics", "MEDDIC: metrics", "longtext", "Meddic Metrics"),
        F("meddic_buyer", "MEDDIC: economic buyer", "longtext", "Meddic Economic Buyer"),
        F("meddic_criteria", "MEDDIC: decision criteria", "longtext", "Meddic Decision Criteria", "Decision Criteria"),
        F("meddic_process", "MEDDIC: decision process", "longtext", "Meddic Decision Process"),
        F("meddic_pain", "MEDDIC: pain", "longtext", "Meddic Identify Pain", "Need"),
        F("meddic_champion", "MEDDIC: champion", "longtext", "Meddic Champion"),
        F("meddic_details", "MEDDIC: details", "longtext", "Meddic Details"),
        F("contract_status", "Contract status", "text", "Contract Status"),
        F("next_renewal", "Next renewal", "date", "Next Renewal"),
        F("record_source", "Record source", "text", "RecordSource", "Record source"),
    ],
    "company": [
        F("external_id", "Digiprise company ID", "text", "Company ID", "Record ID", "hs_object_id", "companyId", "id"),
        F("name", "Company name", "text", "Company name", "Company Name", "name", critical=True),
        F("domain_raw", "Domain", "text", "Company domain name", "Domain", "domain", "domainName", critical=True),
        F("website", "Website", "text", "Website URL", "website"),
        F("owner_raw", "Company owner", "text", "Company owner", "hubspot_owner_id", "owner", critical=True),
        F("owner_user_id", "Digiprise owner ID", "text", "Owner User Id", "ownerUserId", "ownerId"),
        F("lifecycle_stage", "Lifecycle stage", "text", "Lifecycle Stage", "lifecyclestage"),
        F("type", "Type", "text", "Type", "type"),
        F("lead_status", "Lead status", "text", "Lead Status", "hs_lead_status"),
        F("industry", "Industry", "text", "Industry", "industry", critical=True),
        F("country_raw", "Country", "text", "Country/Region", "Country", "country", critical=True),
        F("city", "City", "text", "City", "city"),
        F("postal_code", "Postal code", "text", "Postal Code", "zip"),
        F("time_zone", "Time zone", "text", "Time Zone"),
        F("phone", "Phone", "text", "Phone Number", "phone", "phoneNumber"),
        F("employees", "Employees", "number", "Employees", "numberofemployees", critical=True),
        F("revenue_musd", "Annual revenue ($M)", "number", "Annual Revenue", "annualrevenue", critical=True),
        F("total_revenue", "Total revenue", "money", "Total Revenue", "total_revenue"),
        F("closed_won_amount", "Closed-won amount", "money", "closedwonamount"),
        F("deal_count_source", "Deals (in Digiprise)", "number", "associateddeals", "num_associated_deals"),
        F("open_deals_source", "Open deals (in Digiprise)", "number", "open_deals"),
        F("contact_count_source", "Contacts (in Digiprise)", "number", "associatedcontacts", "num_associated_contacts"),
        F("buying_role_contacts", "Contacts with a buying role", "number", "buyingrolecontacts"),
        F("created_date", "Created", "date", "Create Date", "createdate"),
        F("last_modified", "Last modified", "date", "lastmodifieddate", "hs_lastmodifieddate"),
        F("last_activity", "Last activity", "date", "Last Activity Date", "notes_last_updated"),
        F("last_meeting", "Last meeting", "date", "lastmeetingdate"),
        F("next_activity", "Next activity", "date", "Next Activity Date"),
        F("next_renewal", "Next renewal", "date", "Next Renewal Date"),
        F("last_website_visit", "Last website visit", "date", "Last Website Visit"),
        F("linkedin", "LinkedIn", "text", "LinkedIn Page", "linkedin_company_page"),
        F("description", "Description", "longtext", "Description", "description"),
        F("named_account", "Named account", "text", "Is Named Account?"),
        F("health_status", "Health", "text", "Health Status"),
        F("health_notes", "Health notes", "longtext", "Health Notes"),
        F("license_type", "Licence type", "text", "License Type"),
        F("solixcom_traffic", "solix.com traffic", "text", "Solixcom Traffic"),
        F("territory_raw", "Sales territory", "text", "SalesTerritory", "territoryowner"),
        F("record_source", "Record source", "text", "recordsource"),
    ],
    "contact": [
        F("external_id", "Digiprise contact ID", "text", "Contact ID", "Record ID", "hs_object_id", "vid", "id"),
        F("name", "Name", "text", "Name", "name", critical=True),
        F("first_name", "First name", "text", "FIRST_NAME", "First Name", "firstname"),
        F("middle_name", "Middle name", "text", "MIDDLE_NAME"),
        F("last_name", "Last name", "text", "Last Name", "lastname"),
        F("email_raw", "Email", "text", "Email", "email", "Email (Normalized)", critical=True),
        F("phone", "Phone", "text", "Phone Number", "phone", "phone1"),
        F("mobile", "Mobile", "text", "Mobile Phone Number", "mobilephone"),
        F("title", "Job title", "text", "Job title", "Job Title", "jobtitle", critical=True),
        F("company_name", "Company", "text", "Company name", "Company (raw)", "company", critical=True),
        F("company_external_id", "Digiprise company ID", "text", "Associated Company ID", "associatedcompanyid", "companyId", "company_id"),
        F("company_domain_raw", "Company domain", "text", "company_domain"),
        F("email_domain_raw", "Email domain", "text", "hs_email_domain"),
        F("owner_raw", "Contact owner", "text", "Contact owner", "hubspot_owner_id", "owner", "contactOwner", critical=True),
        F("owner_user_id", "Digiprise owner ID", "text", "ownerUserId", "Owner User Id", "ownerId"),
        F("status_id", "Digiprise contact status ID", "text", "contactStatusId"),
        F("source_id", "Digiprise contact source ID", "text", "contactSourceId"),
        F("company_owner_raw", "Company owner", "text", "company_owner"),
        F("lifecycle_stage", "Lifecycle stage", "text", "Lifecycle Stage", "lifecyclestage"),
        F("lead_status", "Lead status", "text", "Lead Status", "hs_lead_status"),
        F("mql_status", "MQL status", "text", "MQL Status"),
        F("mql_source", "MQL source", "text", "MQL Source"),
        F("customer_status", "Customer status", "text", "customerstatus"),
        F("country_raw", "Country", "text", "Country", "country", "company_hq_country", critical=True),
        F("state", "State", "text", "state", "company_hq_state"),
        F("city", "City", "text", "City", "city"),
        F("zip", "Postal code", "text", "zip"),
        F("region_raw", "Region", "text", "Region"),
        F("linkedin", "LinkedIn", "text", "Linked URL", "linkedin_url", "hs_linkedin_url"),
        F("company_linkedin", "Company LinkedIn", "text", "company_linkedin_url"),
        F("industry", "Industry", "text", "industry"),
        F("company_revenue", "Company revenue", "text", "revenue_company", "Company Revenue"),
        F("company_hq", "Company HQ", "text", "company_hq"),
        F("record_source", "Record source", "text", "Record source", "Data Source"),
        F("lead_source", "Lead source", "text", "LEAD_SOURCE", "Latest Traffic Source"),
        F("created_date", "Created", "date", "Create Date", "createdate"),
        F("last_modified", "Last modified", "date", "lastmodifieddate", "Last Modified Date", "hs_lastmodifieddate", "modifiedDate"),
        F("last_activity", "Last activity", "date", "Last Activity Date", "notes_last_updated"),
        F("last_engagement", "Last engagement", "date", "Last Engagement Date"),
        F("last_email", "Last email sent", "date", "hs_email_last_send_date", "lastemaildate"),
        F("last_meeting", "Last meeting", "date", "lastmeetingdate"),
        F("lead_score", "Lead score", "number", "Combined Lead Score", "lead_score"),
        F("fit_score", "Fit score", "number", "Fit score"),
        F("engagement_score", "Engagement score", "number", "Engagement score"),
        F("deal_count_source", "Deals (in Digiprise)", "number", "associateddeals"),
        F("company_open_opportunities", "Open opportunities at company", "number", "company_open_opportunities"),
        F("intent_triggers", "Intent triggers", "text", "All Intent Triggers"),
        F("intent_sources", "Intent sources", "text", "All Intent Sources"),
        F("in_sequence", "In a sequence", "text", "Currently in Sequence"),
        F("bounce_reason", "Hard bounce reason", "text", "Email hard bounce reason"),
        F("deleted_flag", "Deleted in Digiprise", "text", "IS_DELETED"),
        F("active_flag", "Active", "text", "Active"),
        F("message", "Last message", "longtext", "Chat_Message"),
    ],
}

FIELD_INDEX: Dict[str, Dict[str, dict]] = {obj: {f["key"]: f for f in fields} for obj, fields in FIELDS.items()}


def norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower().replace("﻿", ""))


def build_mapping(obj: str, headers: Iterable[str], overrides: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """source header -> MarkHub field. Saved overrides win; then the first alias that matches each field.
    An override's value "" means "ignore this column"."""
    overrides = {norm_header(k): v for k, v in (overrides or {}).items()}
    taken: Dict[str, str] = {}
    out: Dict[str, str] = {}
    headers = list(headers)
    for h in headers:
        o = overrides.get(norm_header(h))
        if o is not None:
            if o and o in FIELD_INDEX[obj] and o not in taken:
                out[h], taken[o] = o, h
            elif o == "":
                out[h] = ""
    by_norm = {norm_header(h): h for h in headers if h not in out}
    for f in FIELDS[obj]:
        if f["key"] in taken:
            continue
        for a in f["aliases"]:
            h = by_norm.get(norm_header(a))
            if h is not None and h not in out:
                out[h], taken[f["key"]] = f["key"], h
                break
    return out


def detect_object(headers: Iterable[str]) -> Tuple[Optional[str], Dict[str, int]]:
    """Which object a file holds, from its headers: the one with the most recognised *distinctive* columns."""
    hs = {norm_header(h) for h in headers}
    tells = {
        "deal": ["dealname", "dealstage", "totalamount", "closedate", "dealowner", "pipeline", "dealprobability", "producs", "products"],
        "company": ["companyname", "companydomainname", "companyowner", "employees", "annualrevenue", "associatedcontacts", "openDeals".lower()],
        "contact": ["contactid", "email", "jobtitle", "contactowner", "firstname", "mqlstatus", "leadstatus"],
    }
    score = {o: sum(1 for t in ts if t in hs) for o, ts in tells.items()}
    best = max(score, key=score.get)
    return (best if score[best] >= 2 else None), score


# --- Value readers -------------------------------------------------------------------------------------------------

def blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip().lower() in EMPTY)


def text(v, limit: int = 300) -> Optional[str]:
    if blank(v):
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s[:limit] or None


def longtext(v, limit: int = 4000) -> Optional[str]:
    if blank(v):
        return None
    s = str(v).replace("\r\n", "\n").strip()
    return s[:limit] or None


def money(v) -> Optional[float]:
    """'$300,000' -> 300000.0; '(1,200)' -> -1200.0; '' -> None (not recorded, never 0)."""
    if isinstance(v, (int, float)):
        return float(v)
    if blank(v):
        return None
    s = str(v).strip()
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-")
    s = re.sub(r"[^0-9.]", "", s)
    if not s or s.count(".") > 1:
        return None
    try:
        n = float(s)
    except ValueError:
        return None
    return -n if neg else n


def number(v) -> Optional[float]:
    if isinstance(v, (int, float)):
        return float(v)
    if blank(v):
        return None
    s = re.sub(r"[,\s%$]", "", str(v))
    try:
        return float(s)
    except ValueError:
        return None


_DATE_FORMATS = ("%b %d, %Y", "%b %d, %Y %I:%M %p", "%B %d, %Y", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y", "%m/%d/%Y %H:%M",
                 "%d/%m/%Y", "%d-%b-%Y", "%Y/%m/%d", "%d %b %Y")


def parse_date(v) -> Optional[str]:
    """Any date Digiprise writes ('Oct 30, 2026', 'Dec 14, 2026 5:03 PM', ISO, epoch ms) -> 'YYYY-MM-DD'."""
    if blank(v):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d{12,13}", v.strip())):
        try:
            return datetime.utcfromtimestamp(int(v) / 1000).date().isoformat()
        except (ValueError, OSError, OverflowError):
            return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    iso = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))).isoformat()
        except ValueError:
            return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_datetime(v) -> Optional[str]:
    """A Digiprise change time, to the second, in UTC: 'YYYY-MM-DDTHH:MM:SS'. A value without a time stays a date
    ('YYYY-MM-DD'), so the caller can tell the two apart (the sync compares edits to the second)."""
    if blank(v):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d{12,13}", v.strip())):
        try:
            return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        except (ValueError, OSError, OverflowError):
            return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
    if m:
        hms = m.group(2) if len(m.group(2)) == 8 else m.group(2) + ":00"
        tz = m.group(4) or "Z"
        tz = "+00:00" if tz == "Z" else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
        try:
            dt = datetime.fromisoformat(f"{m.group(1)}T{hms}{tz}")
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for fmt in ("%b %d, %Y %I:%M %p", "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return parse_date(v)


def duration_days(v) -> Optional[float]:
    """'189:16:45' (days:hours:minutes) -> 189.7."""
    if blank(v):
        return None
    m = re.fullmatch(r"\s*(\d+):(\d+):(\d+)\s*", str(v))
    if m:
        return round(int(m.group(1)) + int(m.group(2)) / 24 + int(m.group(3)) / 1440, 1)
    return number(v)


def _fold(s: Optional[str]) -> str:
    """NFKC, lower case, accents off Latin letters only (so 'Müller' == 'muller' while Japanese kana keep their marks)."""
    t = unicodedata.normalize("NFKC", s or "")
    out = []
    for ch in unicodedata.normalize("NFD", t):
        if unicodedata.combining(ch) and out and out[-1].isascii():
            continue
        out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out)).lower()


def name_key(s: Optional[str]) -> str:
    """Lower case, punctuation to spaces, letters of every script kept ('山田 太郎' stays '山田 太郎', not '')."""
    t = _fold(s)
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]|_", " ", t)).strip()


# Legal forms, stripped only at the end of a name ("Acme Holdings Inc." -> "acme holdings"). Generic words such as
# group, holdings or company are part of the name: "Apex Group" and "Apex" are different companies.
_LEGAL_END = {"inc", "incorporated", "llc", "l l c", "ltd", "limited", "corp", "corporation", "co", "plc", "gmbh", "ag", "sa", "s a", "bv", "b v",
              "nv", "n v", "pvt", "private", "pty", "lp", "llp", "srl", "s r l", "spa", "s p a", "sas", "sarl", "kk", "k k", "oy", "ab", "as", "a s",
              "aps", "bhd", "sdn", "tbk", "pte", "sl", "s l", "sro", "kft", "zrt", "doo", "ltda", "s de rl", "de cv", "sa de cv", "kgaa", "kg",
              "株式会社", "有限会社", "合同会社", "(株)", "㈱"}
_LEGAL_START = {"株式会社", "有限会社", "合同会社", "㈱"}


def company_key(name: Optional[str]) -> str:
    """'The Raley's Companies, Inc.' -> "raleys companies": NFKC, punctuation off, a leading 'the' and legal forms at the
    end stripped. Never empty when the name has any letter: a name made only of legal words keeps them, and Japanese
    names are kept as written."""
    raw = _fold((name or "").replace("'", "").replace("’", ""))
    raw = raw.replace("&", " and ")
    for lead in _LEGAL_START:  # 株式会社日立製作所 -> 日立製作所
        if raw.startswith(lead) and len(raw) > len(lead):
            raw = raw[len(lead):]
        if raw.endswith(lead) and len(raw) > len(lead):
            raw = raw[: -len(lead)]
    base = name_key(raw)
    if not base:
        return ""
    words = base.split(" ")
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    changed = True
    while changed and len(words) > 1:
        changed = False
        for n in (3, 2, 1):  # "sa de cv", "s a", "inc"
            if len(words) > n and " ".join(words[-n:]) in _LEGAL_END:
                words = words[:-n]
                changed = True
                break
    return " ".join(words) or base


# Second-level labels under which a country registry sells names (example.co.uk, ato.gov.au, docomo.ne.jp, scb.co.th).
_SLD = {"co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go", "gob", "gouv", "mil", "nic", "ltd", "plc", "sch", "govt", "info", "biz",
        "int", "res", "gen", "firm", "ind", "lg", "ed", "gr", "ad", "nhs", "police", "mod", "law", "med", "web", "nom", "per", "tm", "asso",
        "edu", "gv", "go", "re", "in"}
# Public suffixes that are not "<sld>.<cc>" (from the Public Suffix List).
_SUFFIXES = {"co.uk", "com.au", "gov.au", "net.au", "org.au", "edu.au", "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp", "ad.jp", "ed.jp", "gr.jp",
             "lg.jp", "co.th", "go.th", "ac.th", "in.th", "or.th", "com.vn", "gov.vn", "edu.vn", "com.cn", "gov.cn", "edu.cn", "net.cn", "org.cn",
             "com.hk", "gov.hk", "com.tw", "gov.tw", "co.kr", "go.kr", "or.kr", "ac.kr", "co.in", "gov.in", "nic.in", "org.in", "ac.in", "net.in",
             "res.in", "com.br", "gov.br", "com.mx", "gob.mx", "co.za", "gov.za", "com.sa", "gov.sa", "com.sg", "gov.sg", "edu.sg", "co.nz",
             "govt.nz", "com.my", "gov.my", "co.id", "go.id", "com.tr", "gov.tr", "com.ng", "gov.ng", "co.zw", "org.zw", "com.ph", "gov.ph",
             "com.pk", "gov.pk", "com.eg", "gov.eg", "com.ar", "gob.ar", "com.co", "gov.co", "gob.pe", "com.pe", "co.il", "gov.il", "ac.il",
             "com.qa", "gov.qa", "gov.ae", "co.ae", "com.kw", "gov.kw", "com.bh", "gov.bh", "com.om", "gov.om", "co.ke", "go.ke", "gov.lk",
             "com.bd", "gov.bd", "ac.uk", "gov.uk", "org.uk", "nhs.uk", "police.uk", "ltd.uk", "plc.uk", "me.uk", "net.uk", "sch.uk", "gv.at",
             "co.at", "or.at", "gouv.fr", "asso.fr", "com.es", "gob.es", "org.es", "com.pl", "gov.pl", "com.ua", "gov.ua", "com.ru", "co.it",
             "gov.it", "edu.it", "com.gr", "gov.gr", "com.pt", "gov.pt", "com.cy", "gov.cy", "com.mt", "gov.mt", "co.uz", "com.kz", "gov.kz"}


# How older imports keyed records (ASCII only, legal words stripped anywhere). Used only to find records stored that way.
_LEGACY_LEGAL = re.compile(r"\b(inc|incorporated|llc|l l c|ltd|limited|corp|corporation|co|plc|gmbh|ag|sa|s a|bv|b v|nv|pvt|private|pty|lp|llp|"
                           r"the|company|holdings?|group)\b")


def _legacy_name_key(s: Optional[str]) -> str:
    t = unicodedata.normalize("NFKD", s or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


def legacy_company_key(name: Optional[str]) -> str:
    k = _legacy_name_key((name or "").replace("&", " and ").replace("'", ""))
    k = re.sub(r"\band\b", " ", k)
    return re.sub(r"\s+", " ", _LEGACY_LEGAL.sub(" ", k)).strip()


def legacy_contact_key(name: Optional[str], company_name: Optional[str]) -> Optional[str]:
    nk = _legacy_name_key(name)
    return f"np:{fingerprint(nk, legacy_company_key(company_name))}" if nk else None


def registrable(host: str) -> str:
    """The registrable domain of a host name, public-suffix aware ('a.b.ato.gov.au' -> 'ato.gov.au')."""
    parts = host.split(".")
    if len(parts) >= 3:
        last2 = ".".join(parts[-2:])
        if last2 in _SUFFIXES or (len(parts[-1]) == 2 and parts[-2] in _SLD):
            return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def domain_of(value: Optional[str]) -> Optional[str]:
    if blank(value):
        return None
    v = str(value).strip().lower()
    v = v.split("@")[-1]
    v = re.sub(r"^[a-z]+://", "", v).split("/")[0].split(":")[0].split("?")[0]
    v = re.sub(r"^www\d?\.", "", v).strip(".")
    if not v or "." not in v or " " in v:
        return None
    reg = registrable(v)
    if reg in _SUFFIXES:  # a bare public suffix ("gov.au") is not anybody's domain
        return None
    return reg


# Free mail, worldwide: an address here says nothing about the person's company. scoring.FREE_EMAIL_DOMAINS plus
# regional providers; admins add more in Settings (crm `free_mail_extra`).
FREE_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in", "yahoo.co.jp", "yahoo.fr", "yahoo.de", "yahoo.es", "yahoo.it",
    "yahoo.com.au", "yahoo.com.sg", "yahoo.com.br", "yahoo.ca", "ymail.com", "rocketmail.com", "hotmail.com", "hotmail.co.uk", "hotmail.fr",
    "hotmail.de", "hotmail.it", "outlook.com", "outlook.jp", "live.com", "live.co.uk", "live.jp", "msn.com", "aol.com", "icloud.com", "me.com",
    "mac.com", "proton.me", "protonmail.com", "pm.me", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "yandex.com", "yandex.ru", "mail.ru",
    "zoho.com", "rediffmail.com", "qq.com", "163.com", "126.com", "sina.com", "sina.cn", "sohu.com", "yeah.net", "aliyun.com", "foxmail.com",
    "free.fr", "orange.fr", "laposte.net", "wanadoo.fr", "sfr.fr", "libero.it", "virgilio.it", "tiscali.it", "t-online.de", "freenet.de",
    "docomo.ne.jp", "ezweb.ne.jp", "au.com", "softbank.ne.jp", "i.softbank.jp", "nifty.com", "biglobe.ne.jp", "ocn.ne.jp", "naver.com",
    "hanmail.net", "daum.net", "nate.com", "kakao.com", "seznam.cz", "wp.pl", "o2.pl", "interia.pl", "onet.pl", "bol.com.br", "uol.com.br",
    "terra.com.br", "btinternet.com", "sky.com", "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "cox.net",
    "shaw.ca", "rogers.com", "bigpond.com", "optusnet.com.au", "xtra.co.nz", "tutanota.com", "hey.com", "fastmail.com", "inbox.com",
}


def is_free_mail(domain: Optional[str], extra: Iterable[str] = ()) -> bool:
    if not domain:
        return False
    d = domain.lower()
    return d in FREE_MAIL or d in set(extra or ())


def email(v) -> Optional[str]:
    if blank(v):
        return None
    s = str(v).strip().lower()
    return s if re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}", s) else None


COUNTRY_FIX = {"usa": "United States", "us": "United States", "u s": "United States", "united states of america": "United States",
               "america": "United States", "uk": "United Kingdom", "united kingdom uk": "United Kingdom", "great britain": "United Kingdom",
               "england": "United Kingdom", "uae": "United Arab Emirates", "ksa": "Saudi Arabia", "czech republic": "Czechia",
               "republic of korea": "South Korea", "korea republic of": "South Korea"}
# Rollup values that are a region, not a country.
NOT_COUNTRIES = {"americas", "emea", "europe", "apac", "apj", "row", "rest of world", "global", "latam", "mea"}


def country(v) -> Optional[str]:
    s = text(v, 80)
    if not s:
        return None
    k = name_key(s)
    if k in NOT_COUNTRIES:
        return None
    return COUNTRY_FIX.get(k) or " ".join(w if w.isupper() and len(w) <= 3 else w.capitalize() for w in s.split())


# --- Regions -------------------------------------------------------------------------------------------------------

REGIONS = ["North America", "Europe", "Middle East & Africa", "Asia Pacific", "Latin America", "Rest of World (Pharma)", "Not recorded"]
REGION_FIX = {
    "north america": "North America", "east us": "North America", "west us": "North America", "canada": "North America", "us": "North America",
    "usa": "North America", "na": "North America", "nam": "North America", "nam west": "North America", "nam east": "North America",
    "americas": "North America", "united states": "North America",
    "europe": "Europe", "emea": "Europe", "uk": "Europe", "europe uk": "Europe", "europe and uk": "Europe",
    "middle east": "Middle East & Africa", "middle east africa": "Middle East & Africa", "middle east and africa": "Middle East & Africa",
    "mea": "Middle East & Africa", "africa": "Middle East & Africa",
    "asia pacific": "Asia Pacific", "apj": "Asia Pacific", "apac": "Asia Pacific", "australia": "Asia Pacific", "oceania": "Asia Pacific",
    "south central asia": "Asia Pacific", "south and central asia": "Asia Pacific", "india": "Asia Pacific",
    "latin america": "Latin America", "latam": "Latin America",
    "row pharma": "Rest of World (Pharma)", "row": "Rest of World (Pharma)", "rest of world": "Rest of World (Pharma)",
}
_COUNTRY_REGION = {
    "North America": {"United States", "Canada", "Puerto Rico", "Bermuda"},
    "Latin America": {"Mexico", "Brazil", "Argentina", "Chile", "Colombia", "Peru", "Costa Rica", "Panama", "Uruguay", "Ecuador", "Venezuela",
                      "Bolivia", "Paraguay", "Guatemala", "Honduras", "El Salvador", "Nicaragua", "Dominican Republic", "Jamaica", "Trinidad And Tobago",
                      "Bahamas", "Barbados", "Cuba"},
    "Middle East & Africa": {"United Arab Emirates", "Saudi Arabia", "Bahrain", "Qatar", "Kuwait", "Oman", "Israel", "Egypt", "Nigeria", "South Africa",
                             "Kenya", "Ethiopia", "Turkey", "Jordan", "Morocco", "Ghana", "Zimbabwe", "Lebanon", "Iraq", "Iran", "Algeria", "Tunisia",
                             "Libya", "Tanzania", "Uganda", "Rwanda", "Zambia", "Botswana", "Namibia", "Mozambique", "Angola", "Senegal",
                             "Ivory Coast", "Cameroon", "Mauritius", "Palestine", "Yemen", "Syria", "Sudan"},
    "Asia Pacific": {"India", "Australia", "New Zealand", "Singapore", "Malaysia", "Indonesia", "Thailand", "Philippines", "Japan", "China",
                     "Hong Kong", "South Korea", "Taiwan", "Vietnam", "Sri Lanka", "Bangladesh", "Pakistan", "Nepal", "Cambodia", "Myanmar",
                     "Brunei", "Macau", "Mongolia", "Fiji", "Papua New Guinea"},
    "Europe": {"United Kingdom", "Ireland", "Germany", "France", "Netherlands", "Belgium", "Luxembourg", "Switzerland", "Austria", "Italy", "Spain",
               "Portugal", "Denmark", "Sweden", "Norway", "Finland", "Iceland", "Poland", "Czechia", "Slovakia", "Hungary", "Romania", "Bulgaria",
               "Greece", "Croatia", "Slovenia", "Serbia", "Bosnia And Herzegovina", "Montenegro", "North Macedonia", "Albania", "Estonia", "Latvia",
               "Lithuania", "Ukraine", "Belarus", "Moldova", "Russia", "Cyprus", "Malta", "Monaco", "Liechtenstein", "Andorra", "San Marino",
               "Gibraltar", "Jersey", "Guernsey", "Isle Of Man", "Georgia", "Armenia", "Azerbaijan", "Kazakhstan", "Uzbekistan"},
}


def region(raw: Optional[str], country_name: Optional[str] = None) -> str:
    """The sales region: the deal's own region text first, else its country. A country not in any list is "Not recorded"
    (it used to fall into Europe, which put unknown countries' revenue in the wrong region)."""
    k = name_key(raw)
    if k in REGION_FIX:
        return REGION_FIX[k]
    if country_name:
        for r, cs in _COUNTRY_REGION.items():
            if country_name in cs:
                return r
    return "Not recorded"


# --- Stages --------------------------------------------------------------------------------------------------------
# order: how far along a deal is (so a move can be called forward or back). group: open / won / lost / no_opp.
# probability: used only when the deal carries none of its own.

STAGES: List[dict] = [
    {"key": "not_initiated", "label": "Not initiated", "group": "open", "order": 1, "probability": 0.05, "phase": "Early", "raw": ["not initiated"]},
    {"key": "appointment", "label": "Appointment scheduled", "group": "open", "order": 2, "probability": 0.1, "phase": "Early", "raw": ["appointment scheduled"]},
    {"key": "qualified", "label": "Qualified", "group": "open", "order": 3, "probability": 0.2, "phase": "Early", "raw": ["qualified", "moved to sales pipeline"]},
    {"key": "presentation", "label": "Presentation / demo", "group": "open", "order": 4, "probability": 0.3, "phase": "Evaluation",
     "raw": ["presentation scheduled", "demo session completed", "enablement session completed", "value defined"]},
    {"key": "technical_evaluation", "label": "Technical evaluation", "group": "open", "order": 5, "probability": 0.5, "phase": "Evaluation",
     "raw": ["technical evaluation", "decision maker bought in"]},
    {"key": "poc", "label": "Proof of concept", "group": "open", "order": 5.5, "probability": 0.5, "phase": "Evaluation", "raw": ["poc", "proof of concept"]},
    {"key": "pricing", "label": "Pricing negotiation", "group": "open", "order": 6, "probability": 0.75, "phase": "Negotiation",
     "raw": ["pricing negotiation", "pricing negotiations", "internal planning completed"]},
    {"key": "contract", "label": "Contract / agreement", "group": "open", "order": 7, "probability": 0.9, "phase": "Negotiation",
     "raw": ["contract agreement", "contract", "project plan created"]},
    {"key": "stalled", "label": "Stalled / at risk", "group": "open", "order": 2.5, "probability": 0.1, "phase": "Stalled", "raw": ["stalled at risk", "stalled"]},
    {"key": "won", "label": "Closed won", "group": "won", "order": 10, "probability": 1.0, "phase": "Won", "raw": ["closed won", "won"]},
    {"key": "lost", "label": "Closed lost", "group": "lost", "order": 0, "probability": 0.0, "phase": "Lost", "raw": ["closed lost", "lost"]},
    {"key": "no_opp", "label": "Closed – no opportunity", "group": "no_opp", "order": 0, "probability": 0.0, "phase": "No opportunity",
     "raw": ["closed no opp", "closed no opportunity", "no opp"]},
    {"key": "unknown", "label": "Stage not recorded", "group": "review", "order": 0.5, "probability": 0.05, "phase": "Early", "raw": []},
]
STAGE_BY_KEY = {s["key"]: s for s in STAGES}
_STAGE_RAW = {r: s for s in STAGES for r in s["raw"]}
STAGE_GROUP_LABELS = {"open": "Open", "won": "Won", "lost": "Lost", "no_opp": "Closed – no opportunity", "review": "Needs review"}


def stage_of(raw: Optional[str]) -> dict:
    k = name_key(re.sub(r"\(.*?\)", "", raw or ""))
    if not k:
        return STAGE_BY_KEY["unknown"]
    if k in _STAGE_RAW:
        return _STAGE_RAW[k]
    if "won" in k:
        return STAGE_BY_KEY["won"]
    if "lost" in k:
        return STAGE_BY_KEY["lost"]
    if "no opp" in k:
        return STAGE_BY_KEY["no_opp"]
    # An open stage Digiprise added later: kept, early in the funnel, under its own name.
    return {"key": "other:" + k.replace(" ", "_"), "label": text(raw, 60), "group": "open", "order": 3, "probability": 0.2, "phase": "Early", "raw": [k]}


# --- Products ------------------------------------------------------------------------------------------------------

PRODUCT_FAMILIES = {
    "Archiving": ["enterprise archiving", "active archiving", "oebs active archiving", "sap active archiving", "email archiving", "file archiving",
                  "database archiving", "oebs data access pack", "oebs modules"],
    "Application retirement": ["application retirement", "application retirement on demand"],
    "Enterprise AI": ["enterprise ai", "eai pharma", "dataask", "datasense"],
    "Data management": ["masking", "test data management", "data lake", "cdp other", "cdp data discovery", "connectors", "federated governance",
                        "enterprise content services", "common data platform", "data governance"],
    "Services": ["services", "training", "cdp ps services", "managed services", "solix academy", "professional services"],
    "Emagia": ["emagia"],
    "Add-ons": ["add on entitlements"],
}
_FAMILY = {p: fam for fam, ps in PRODUCT_FAMILIES.items() for p in ps}


def products(raw: Optional[str]) -> List[str]:
    if blank(raw):
        return []
    out = []
    for part in re.split(r"[;|\n]", str(raw)):
        p = text(part, 80)
        if p and name_key(p) not in EMPTY:
            p = re.sub(r"\(Kowledgebase\)", "(Knowledgebase)", p)
            out.append(p)
    return list(dict.fromkeys(out))


# Words that place a product nobody listed above in its line ("SAP Data Access Pack", "AI Agent Studio", "Lakehouse").
_FAMILY_WORDS = [
    (r"\b(archiv\w*|data access pack|modules)\b", "Archiving"),
    (r"\bretire\w*\b", "Application retirement"),
    (r"\b(eai|ai|genai|agents?)\b", "Enterprise AI"),
    (r"\b(services?|training|academy|consulting)\b", "Services"),
    (r"\b(cdp|masking|lakehouse|lake|privacy|governance|discovery|tdm|test data|connectors?)\b", "Data management"),
    (r"\b(add on|entitlements?)\b", "Add-ons"),
]


def product_family(product: str) -> str:
    k = name_key(re.sub(r"\(.*?\)", "", product))
    for cand in dict.fromkeys((k, re.sub(r"^solix\s+", "", k))):  # "Solix Academy" is listed with its brand
        if cand in _FAMILY:
            return _FAMILY[cand]
    k = re.sub(r"^solix\s+", "", k)
    for key, fam in sorted(_FAMILY.items(), key=lambda kv: -len(kv[0])):  # longest name first: "oebs active archiving" before "active archiving"
        if k.startswith(key) or f" {key}" in f" {k}":
            return fam
    for rx, fam in _FAMILY_WORDS:
        if re.search(rx, k):
            return fam
    return "Other"


# --- Forecast category ---------------------------------------------------------------------------------------------
# Digiprise writes "Committed", "Probable", "Upside", "Pipeline", "Not forecasted" and the closed outcomes; MarkHub
# forecasts in four buckets.

FORECAST_CATEGORIES = {"commit": "Commit", "best_case": "Best case", "pipeline": "Pipeline", "omitted": "Omitted"}
_FORECAST_FIX = {"committed": "commit", "commit": "commit", "closed won": "commit", "won": "commit", "probable": "best_case",
                 "upside": "best_case", "best case": "best_case", "bestcase": "best_case", "pipeline": "pipeline",
                 "not forecasted": "omitted", "omitted": "omitted", "omit": "omitted", "closed lost": "omitted", "closed no opp": "omitted",
                 "closed no opportunity": "omitted", "lost": "omitted"}


def forecast_category(raw: Optional[str]) -> Optional[str]:
    """'Committed' -> 'commit'; 'Upside' -> 'best_case'; blank or unknown -> None (the stage's default applies)."""
    k = name_key(re.sub(r"\(.*?\)", "", raw or "")).replace("_", " ")
    if not k:
        return None
    return k.replace(" ", "_") if k.replace(" ", "_") in FORECAST_CATEGORIES else _FORECAST_FIX.get(k)


# --- Deal type and source ------------------------------------------------------------------------------------------

DEAL_TYPES = ["New business", "Upsell / cross-sell", "Renewal", "Services", "Other", "Not recorded"]


def deal_type(raw: Optional[str]) -> str:
    k = name_key(raw)
    if not k:
        return "Not recorded"
    if "renew" in k:
        return "Renewal"
    if "upsell" in k or "cross sell" in k or "new opp" in k:
        return "Upsell / cross-sell"
    if "net new" in k or k in ("new business", "newbusiness", "direct"):
        return "New business"
    if "services" in k or k in ("ps billing", "css services"):
        return "Services"
    return "Other"


# Digiprise's own DealType values (and the old spellings of them). Anything else was typed by hand ("20 TB storage",
# "Joint with <partner>", "Direct"): it still gets the nearest type, and the deal is flagged so someone checks it.
_DEAL_TYPES_KNOWN = {"net new prospect", "net new customer", "existing customer services only", "existing customer upsell cross sell",
                     "existing customer renewal", "new business", "upsell", "cross sell", "upsell cross sell", "renewal", "services"}


def deal_type_needs_check(raw: Optional[str]) -> bool:
    k = name_key(raw)
    return bool(k) and k not in _DEAL_TYPES_KNOWN


def deal_source(raw: Optional[str]) -> str:
    k = name_key(raw)
    if not k:
        return "Not recorded"
    if k.startswith("partner"):
        return "Partner"
    for label in ("Sales", "Marketing", "Organic", "Renewal", "BDR"):
        if k == label.lower():
            return label
    if "jessica" in k or "web" in k or "form" in k:
        return "Marketing"
    return "Other"


# --- Owners --------------------------------------------------------------------------------------------------------
# Digiprise owner names, as typed over the years, to the name MarkHub's sales team uses (radar_model.ROSTER). An owner
# can add more in Settings > CRM > Matching. Deactivated users keep their deals under their own name, marked former.

OWNER_ALIASES = {
    "stephen deas iv": "Bo Deas", "stephen deas": "Bo Deas", "steven morris": "Steve Morris", "steve morris": "Steve Morris",
    "matthew tobin": "Matt Tobin", "matt tobin": "Matt Tobin", "anil kumar": "Anil Kumar Ramiah", "wisnu pranjaya": "Wisnu Pranajaya",
    "annsophie p": "Ann-Sophie Pauli", "matt long": "Matt Long", "samit mandal": "Samit Mandal", "hameed hemmat": "Hameed Hemmat",
    "keith lee": "Keith Lee", "alan schneider": "Alan Schneider", "russ puryear": "Russ Puryear",
}


def is_user_id(v) -> bool:
    """A Digiprise user ID ('1042', 'U-77', 'PREP'): one token. A person's name or email in an ID column
    ('Pat Rep', 'Pat Rep (Deactivated User)', 'pat@example.com') is not one."""
    return bool(re.fullmatch(r"[A-Za-z0-9_\-:.]{1,64}", str(v or "").strip()))


def owner_name(raw: Optional[str], aliases: Optional[Dict[str, str]] = None) -> Tuple[Optional[str], bool]:
    """'hameed hemmat' -> ('Hameed Hemmat', active); 'Ray Makela (Deactivated User)' -> ('Ray Makela', False)."""
    s = text(raw, 120)
    if not s or s.lower() in ("unassigned", "no owner"):
        return None, True
    deactivated = bool(re.search(r"deactivated", s, re.I))
    s = re.sub(r"\(?\s*deactivated user\s*\)?", "", s, flags=re.I).strip(" -")
    k = name_key(s)
    al = {**OWNER_ALIASES, **{name_key(a): b for a, b in (aliases or {}).items()}}
    if k in al:
        return al[k], not deactivated
    if s.islower() or s.isupper():
        s = " ".join(w.upper() if re.fullmatch(r"[ivx]+", w.lower()) and len(w) <= 3 else w.capitalize() for w in s.split())
    return s, not deactivated


# --- Records -------------------------------------------------------------------------------------------------------

def _read(field: dict, v):
    t = field["type"]
    if t == "money":
        return money(v)
    if t == "number":
        return number(v)
    if t == "date":
        return parse_date(v)
    if t == "longtext":
        return longtext(v)
    return text(v)


def read_row(obj: str, row: dict, mapping: Dict[str, str], keep_extra: int = 40) -> Tuple[dict, dict]:
    """(MarkHub fields, other non-empty source columns) for one source row."""
    out: dict = {}
    extra: dict = {}
    idx = FIELD_INDEX[obj]
    for h, v in row.items():
        if h is None:
            continue
        key = mapping.get(h)
        if key:
            if key in out and out[key] is not None:
                continue
            out[key] = _read(idx[key], v)
        elif key is None and not blank(v) and len(extra) < keep_extra:
            extra[re.sub(r"[.$]", "_", str(h).strip())[:80]] = str(v).strip()[:500]
    return out, extra


def contact_names(raw: Optional[str]) -> List[str]:
    """'Jane Buyer, Raj Kumar; Ann / Bo' -> four names. Junk ('.', '-') is dropped."""
    if blank(raw):
        return []
    out = [n for n in (text(p, 80) for p in re.split(r"[;,/\n]", str(raw)))
           if n and name_key(n) and not blank(n) and any(ch.isalpha() for ch in n)]  # '― ―' or '...' is not a name
    return list(dict.fromkeys(out))


def id_list(raw) -> List[str]:
    """Digiprise ID columns: '101;102', '[101, 102]', 101 -> ['101', '102']."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[;,|\s\[\]]+", str(raw))
    out = []
    for p in parts:
        p = p.strip().strip("'\"")
        if p and not blank(p):
            p = p[:-2] if re.fullmatch(r"\d+\.0", p) else p
            out.append(p)
    return list(dict.fromkeys(out))


def fingerprint(*parts) -> str:
    return hashlib.sha1("|".join(str(p or "") for p in parts).encode()).hexdigest()[:20]


def deal_match_key(d: dict) -> str:
    """Deal exports carry no ID: the deal's name and created date find it again across exports. The company is left out
    on purpose (a re-spelled company must not split a deal); when several deals share name and date, amount, account,
    owner and close date choose between them (crm_links.resolve). An API deal is matched once and keeps its ID."""
    return fingerprint(name_key(d.get("name")), d.get("created_date"))


def fingerprints(obj: str, n: dict) -> List[str]:
    """Fuzzy keys used only to find candidates for a record, never as its identity."""
    out = []
    if obj == "deal":
        if n.get("name"):
            out.append("dn:" + deal_match_key(n))
    elif obj == "company":
        if n.get("domain"):
            out.append("dom:" + n["domain"])
        if n.get("key"):
            out.append("name:" + n["key"])
    else:
        if n.get("email"):
            out.append("email:" + n["email"])
        nk = name_key(n.get("name"))
        if nk:
            out.append("np:" + fingerprint(nk, n.get("company_key") or "", re.sub(r"\D", "", n.get("phone") or "")[-8:]))
    return out


def _quality(rec: dict, obj: str) -> Tuple[List[str], str]:
    gaps = [f["label"] for f in FIELDS[obj] if f["critical"] and rec.get(f["key"]) in (None, "", [])]
    crit = sum(1 for f in FIELDS[obj] if f["critical"])
    share = 1 - len(gaps) / max(crit, 1)
    return gaps, ("complete" if not gaps else "partial" if share >= 0.6 else "sparse")


def normalise_deal(raw: dict, *, today: Optional[str] = None, aliases: Optional[Dict[str, str]] = None, legacy_before: Optional[str] = None,
                   stalled_days: Optional[int] = None) -> dict:
    """One Digiprise deal, cleaned: stage, money, dates, owner, products, region, type, plus its gaps and warnings.
    `legacy_before` and `stalled_days` come from Settings > CRM (defaults: LEGACY_BEFORE, STALLED_DAYS)."""
    today = today or date.today().isoformat()
    legacy_before = legacy_before or LEGACY_BEFORE
    stalled_days = int(stalled_days or STALLED_DAYS)
    d = dict(raw)
    st = stage_of(d.get("stage_raw"))
    d.update({"stage": st["key"], "stage_label": st["label"], "stage_group": st["group"], "stage_order": st["order"], "phase": st["phase"]})
    d["owner"], d["owner_active"] = owner_name(d.get("owner_raw"), aliases)
    d["account_owner"], _ = owner_name(d.get("account_owner_raw"), aliases)
    cur = (text(d.get("currency"), 8) or "").upper() or None
    amount, warnings = d.get("amount_raw"), []
    if cur and cur != "USD":
        if d.get("amount_company_currency") is not None:
            amount = d["amount_company_currency"]
        else:
            warnings.append(f"Amount is in {cur} and has no USD value: shown as recorded")
    if cur and cur != "USD" and d.get("amount_raw") is not None and amount != d.get("amount_raw"):
        d["total_amount"] = d["amount_raw"]  # Total Amount in the deal's currency (product lines split it)
    d["currency"] = cur or "USD"
    d["currency_assumed"] = cur is None
    d["amount"] = amount
    prob = d.get("probability_raw")
    d["probability"] = round(prob / 100, 3) if prob is not None and prob > 1 else (prob if prob is not None else st["probability"])
    if st["group"] == "won":
        d["probability"] = 1.0
    elif st["group"] in ("lost", "no_opp"):
        d["probability"] = 0.0
    d["weighted_amount"] = round(amount * d["probability"], 2) if amount is not None else None
    d["products"] = products(d.get("products_raw"))
    d["product_families"] = sorted({product_family(p) for p in d["products"]}) or []
    d["forecast_category"] = forecast_category(d.get("forecast_category"))
    d["deal_type"] = deal_type(d.get("deal_type_raw"))
    d["deal_type_check"] = deal_type_needs_check(d.get("deal_type_raw")) or None
    # The lead source lives in its own field: `source` on a stored record is how it reached MarkHub (csv, api, webhook, markhub).
    d["lead_source"] = deal_source(d.get("source_raw"))
    d["country"] = country(d.get("country_raw"))
    d["region"] = region(d.get("region_raw"), d["country"])
    d["sub_region"] = text(d.get("region_raw"), 60)
    d["territory"] = text(d.get("territory_raw"), 60)
    d["contact_names"] = contact_names(d.get("contact_names_raw"))
    d["contact_external_ids"] = id_list(d.get("contact_external_ids_raw"))
    d["company_external_id"] = (id_list(d.get("company_external_id")) or [None])[0]
    d["contact_emails"] = [e for e in (email(p) for p in re.split(r"[;,\s]", d.get("contact_emails_raw") or "")) if e]
    # Days in the current stage, from the date the deal entered it. Digiprise's own "time in current stage" counter
    # is unreliable in old exports (values past 13,000 days), so it is only used when no entry date exists.
    if d.get("entered_stage_date") and st["group"] == "open":
        d["days_in_stage"] = max(0, (date.fromisoformat(today) - date.fromisoformat(d["entered_stage_date"])).days)
    else:
        raw_days = duration_days(d.get("time_in_stage_raw"))
        age = (date.fromisoformat(today) - date.fromisoformat(d["created_date"])).days if d.get("created_date") else None
        d["days_in_stage"] = raw_days if raw_days is not None and (age is None or raw_days <= age + 1) and st["group"] == "open" else None
    d["company_key"] = company_key(d.get("company_name"))
    # When the deal closed: its close date first. The "date entered won/lost" fields are not safe on their own: Digiprise
    # stamped the migration day (27 Mar 2025) on deals that closed years earlier. A close date in the future on a
    # closed deal falls back to the stage date, else today.
    closed_on = None
    if st["group"] in ("won", "lost", "no_opp"):
        stage_day = d.get({"won": "won_date", "lost": "lost_date", "no_opp": "no_opp_date"}[st["group"]]) or d.get("entered_stage_date")
        closed_on = d.get("close_date") if st["group"] != "no_opp" else (d.get("close_date") or stage_day)
        if st["group"] == "no_opp" and stage_day and d.get("close_date") and stage_day < d["close_date"]:
            closed_on = stage_day
        if not closed_on or closed_on > today:
            if closed_on:
                warnings.append("Closed deal has a close date in the future")
            closed_on = stage_day if stage_day and stage_day <= today else today
    d["closed_on"] = closed_on
    if d.get("days_to_close_raw") is not None and st["group"] == "won":
        d["days_to_close"] = d["days_to_close_raw"]
    elif closed_on and d.get("created_date"):
        d["days_to_close"] = max(0, (date.fromisoformat(closed_on) - date.fromisoformat(d["created_date"])).days)
    else:
        d["days_to_close"] = None
    gaps, quality = _quality(d, "deal")
    if d["deal_type"] == "Not recorded" and "Deal type" not in gaps:
        gaps.append("Deal type")
    if d["region"] == "Not recorded" and "Region" not in gaps:
        gaps.append("Region")
    d["gaps"], d["quality"] = gaps, quality
    d["legacy"] = bool(d.get("created_date") and d["created_date"] < legacy_before)
    cd = d.get("close_date")
    if cd and cd > "2035-12-31":
        warnings.append(f"Close date {cd} looks like a placeholder")
    if d["deal_type_check"]:
        warnings.append(f"Deal type \u201c{text(d.get('deal_type_raw'), 60)}\u201d is not one of Digiprise's types: shown as {d['deal_type']}, please check")
    if st["group"] == "won" and amount in (None, 0):
        warnings.append("Won with no amount recorded")
    if st["group"] == "open" and cd and cd < today:
        warnings.append("Close date has passed but the deal is still open")
        d["overdue"] = True
    else:
        d["overdue"] = False
    if st["group"] == "open" and d["days_in_stage"] and d["days_in_stage"] > stalled_days:
        warnings.append(f"In {st['label']} for {int(d['days_in_stage'])} days")
    if d["owner"] and not d["owner_active"]:
        warnings.append(f"Owner {d['owner']} is no longer active")
    if not d.get("created_date"):
        warnings.append("No created date: shown in totals, left out of trends")
    if st["group"] == "review":
        warnings.append("No stage: left out of pipeline and won totals until a stage is set")
    if amount and amount >= LARGE_AMOUNT:
        warnings.append("Unusually large amount: please check")
    d["warnings"] = warnings
    d["stalled"] = st["key"] == "stalled" or bool(st["group"] == "open" and d["days_in_stage"] and d["days_in_stage"] > stalled_days)
    for k in ("amount_raw", "probability_raw", "contact_names_raw", "contact_emails_raw", "time_in_stage_raw", "days_to_close_raw", "products_raw",
              "contact_external_ids_raw"):
        d.pop(k, None)
    return d


def normalise_company(raw: dict, *, aliases: Optional[Dict[str, str]] = None, legacy_before: Optional[str] = None, **_) -> dict:
    c = dict(raw)
    c["domain"] = domain_of(c.pop("domain_raw", None)) or domain_of(c.get("website"))
    c["key"] = company_key(c.get("name"))
    c["owner"], c["owner_active"] = owner_name(c.pop("owner_raw", None), aliases)
    c["country"] = country(c.pop("country_raw", None))
    c["region"] = region(None, c["country"]) if c["country"] else "Not recorded"
    c["territory"] = text(c.pop("territory_raw", None), 60)
    if c.get("revenue_musd") is not None and c["revenue_musd"] > 100000:  # a full dollar figure in the $M column
        c["revenue_musd"] = round(c["revenue_musd"] / 1e6, 2)
    lc = name_key(c.get("lifecycle_stage"))
    c["is_customer_source"] = lc == "customer" or name_key(c.get("type")) == "customer"
    c["gaps"], c["quality"] = _quality({**c, "domain_raw": c.get("domain"), "owner_raw": c.get("owner"), "country_raw": c.get("country")}, "company")
    c["legacy"] = bool(c.get("created_date") and c["created_date"] < (legacy_before or LEGACY_BEFORE))
    return c


def normalise_contact(raw: dict, *, aliases: Optional[Dict[str, str]] = None, legacy_before: Optional[str] = None, **_) -> dict:
    c = dict(raw)
    c["email"] = email(c.pop("email_raw", None))
    c["email_domain"] = domain_of(c["email"]) if c["email"] else None
    alt = domain_of(c.pop("email_domain_raw", None))
    if not c["email_domain"] and alt:  # the export's own email-domain column, for a contact whose email is missing or unreadable
        c["email_domain"] = alt
    c["company_domain"] = domain_of(c.pop("company_domain_raw", None))
    c["company_key"] = company_key(c.get("company_name"))
    if c.get("company_name") and name_key(c["company_name"]) in ("n a", ""):
        c["company_name"] = None
    c["owner"], c["owner_active"] = owner_name(c.pop("owner_raw", None), aliases)
    c["company_owner"], _ = owner_name(c.pop("company_owner_raw", None), aliases)
    c["country"] = country(c.pop("country_raw", None))
    c["region"] = region(c.pop("region_raw", None), c["country"])
    if not c.get("name"):
        c["name"] = " ".join(p for p in (c.get("first_name"), c.get("last_name")) if p) or None
    c["deleted"] = name_key(c.pop("deleted_flag", None)) in ("true", "yes", "1")
    c["inactive"] = name_key(c.pop("active_flag", None)) in ("false", "no", "0", "inactive")
    c["gaps"], c["quality"] = _quality({**c, "email_raw": c.get("email"), "owner_raw": c.get("owner"), "country_raw": c.get("country")}, "contact")
    c["legacy"] = bool(c.get("created_date") and c["created_date"] < (legacy_before or LEGACY_BEFORE))
    return c


NORMALISERS = {"deal": normalise_deal, "company": normalise_company, "contact": normalise_contact}

# Fields whose change between two syncs is a "movement" worth recording on the deal's timeline. Probability is not one:
# it follows the stage and the weighting rule (crm_lines.weigh), and those changes are recorded themselves.
TRACKED = {"stage": "Stage", "amount": "Amount", "close_date": "Close date", "owner": "Owner",
           "products": "Products", "deal_type": "Deal type", "forecast_category": "Forecast category", "name": "Deal name"}


def diff_deal(old: dict, new: dict) -> List[dict]:
    """The movements between two versions of a deal, each with a kind the movement report groups by."""
    out = []
    for f in TRACKED:
        a, b = old.get(f), new.get(f)
        if a == b or (a in (None, [], "") and b in (None, [], "")):
            continue
        if f in ("probability", "forecast_category") and old.get("stage") != new.get("stage"):
            continue  # follows the stage: the stage move already says it
        ev = {"field": f, "from": a, "to": b}
        if f == "stage":
            og, ng = old.get("stage_group"), new.get("stage_group")
            if ng == "won":
                ev["kind"] = "won"
            elif ng == "lost":
                ev["kind"] = "lost"
            elif ng == "no_opp":
                ev["kind"] = "no_opp"
            elif og in ("won", "lost", "no_opp") and ng == "open":
                ev["kind"] = "reopened"
            else:
                ev["kind"] = "advanced" if (new.get("stage_order") or 0) > (old.get("stage_order") or 0) else "moved_back"
            ev["from_label"], ev["to_label"] = old.get("stage_label"), new.get("stage_label")
        elif f == "amount":
            if a is None or b is None:
                ev["kind"] = "amount_set" if a is None else "amount_cleared"
            else:
                ev["kind"] = "amount_up" if b > a else "amount_down"
                ev["delta"] = round(b - a, 2)
        elif f == "close_date":
            if a and b:
                ev["kind"] = "pushed_out" if b > a else "pulled_in"
                ev["days"] = (date.fromisoformat(b) - date.fromisoformat(a)).days
            else:
                ev["kind"] = "close_date_set"
        elif f == "owner":
            ev["kind"] = "owner_changed"
        else:
            ev["kind"] = f + "_changed"
        out.append(ev)
    return out


MOVEMENT_LABELS = {
    "created": "New deal", "won": "Won", "lost": "Lost", "no_opp": "Closed – no opportunity", "reopened": "Reopened", "advanced": "Moved forward",
    "moved_back": "Moved back", "amount_up": "Amount up", "amount_down": "Amount down", "amount_set": "Amount added", "amount_cleared": "Amount removed",
    "pushed_out": "Close date pushed out", "pulled_in": "Close date pulled in", "close_date_set": "Close date set", "owner_changed": "Owner changed",
    "removed": "No longer in Digiprise", "probability_changed": "Probability changed", "products_changed": "Products changed",
    "deal_type_changed": "Deal type changed", "forecast_category_changed": "Forecast category changed", "name_changed": "Renamed",
    "note": "Note added", "stage_entered": "Moved to a new stage", "restored": "Back in Digiprise",
    "lines_changed": "Product lines changed", "reweighted": "Weighting changed", "forecast_changed": "Forecast category changed",
    "approval_requested": "Approval requested", "approval_approved": "Discount approved", "approval_rejected": "Discount rejected",
    "contacts_changed": "People changed",
}


def quarter_of(d: Optional[str]) -> Optional[str]:
    if not d:
        return None
    return f"{d[:4]}-Q{(int(d[5:7]) - 1) // 3 + 1}"
