"""The territory atlas (radar_model, 3 Nov 2026): who covers each US state, country and named account, the seats nobody
holds yet, and the one-time move of a database saved before the atlas. Rep names are Solix's sales team as the
atlas gives them; companies are the atlas's own named accounts or invented ones."""
import asyncio

import pytest

import radar_model as rm

T = rm.DEFAULT_TERRITORIES


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# Every state on the atlas, as its tile map colors it.
ATLAS_STATES = {
    "Tracy Blackburn": "AL GA KY MS NJ OH TN",
    "Andy Hebert": "CT MA ME NH RI VT",
    "Bo Deas": "DC DE FL MD NC SC VA WV",
    "Brenda Goldstein": "AZ IL NM UT",
    "Hameed Hemmat": "AK HI ID MO MT NV OR WA WY",
    "Keith Lee": "CO IN TX",
    "Steve Morris": "AR IA KS LA MI MN ND NE OK SD WI",
}


@pytest.mark.parametrize("rep,states", ATLAS_STATES.items())
def test_every_state_goes_to_its_rep(rep, states):
    for st in states.split():
        r = rm.route("Invented Holdings", "United States", f"Somewhere, {st}", cfg=T)
        assert (r["rep"], r["basis"], r["territory"]) == (rep, "state", "USA"), st


def test_all_fifty_states_and_dc_are_covered():
    assert set(rm.US_STATES) - set(T["us_states"]) == {"CA"}  # California goes by the split
    for st in rm.US_STATES:
        if st in ("CA",):
            continue
        r = rm.route("Invented Holdings", "United States", f"Somewhere, {st}", cfg=T)
        assert r["basis"] in ("state", "interim"), st


def test_california_splits_north_and_south():
    assert rm.route("Invented", "United States", "San Jose, CA 95112", cfg=T)["rep"] == "Hameed Hemmat"
    assert rm.route("Invented", "United States", "Irvine, CA 92618", cfg=T)["rep"] == "Brenda Goldstein"
    assert rm.route("Invented", "United States", "Sacramento, CA", cfg=T)["rep"] == "Hameed Hemmat"
    assert rm.route("Invented", "United States", "San Diego, CA", cfg=T)["rep"] == "Brenda Goldstein"


def test_ny_and_pa_seat_is_covered_by_jason_as_interim():
    for loc in ("Albany, NY", "Pittsburgh, PA"):
        r = rm.route("Invented Holdings", "United States", loc, cfg=T)
        assert (r["rep"], r["basis"], r["seat"]) == ("Jason Russo", "interim", "New York / Pennsylvania")
    for name in ("Cencora", "New York Life Insurance", "U.S. Steel", "Teleflex Incorporated"):
        assert rm.route(name, "United States", "Somewhere, PA", cfg=T)["rep"] == "Jason Russo", name


@pytest.mark.parametrize("company,country,rep", [
    # Named strategic accounts, written as the companies write their names
    ("PepsiCo, Inc.", "United States", "Robert Hicks"), ("Colgate-Palmolive Company", "United States", "Robert Hicks"),
    ("Merck & Co., Inc.", "United States", "Robert Hicks"), ("MetLife", "United States", "Robert Hicks"),
    ("Bristol-Myers Squibb", "United States", "Robert Hicks"),
    ("Elevance Health", "United States", "Alan Schneider"), ("McDonald's Corporation", "United States", "Alan Schneider"),
    ("Ecolab Inc.", "United States", "Alan Schneider"), ("Medline Industries", "United States", "Alan Schneider"),
    # Punctuation that never matched before the atlas
    ("W. L. Gore & Associates", "United States", "Bo Deas"), ("J.B. Hunt Transport", "United States", "Steve Morris"),
    ("Citigroup", "United States", "Tracy Blackburn"),
    # Canada
    ("Enbridge", "Canada", "Bob Wright"), ("BCLDB", "Canada", "Bob Wright"), ("Western Financial Group", "Canada", "Bob Wright"),
    # Europe, by named account where a country is shared
    ("NHS England", "United Kingdom", "Mike Hamm"), ("Wärtsilä Oyj", "Finland", "Mike Hamm"), ("Swiss Re", "Switzerland", "Mike Hamm"),
    ("North Yorkshire Council", "United Kingdom", "Surbhi Maghan"), ("Barco NV", "Belgium", "Surbhi Maghan"),
    ("Aviva plc", "United Kingdom", "Ravi Summan"), ("Bertelsmann", "Germany", "Ravi Summan"),
    # MEA and APAC
    ("Bank ABC", "Bahrain", "Anil Kumar Ramiah"), ("Central Bank of Nigeria", "Nigeria", "Anil Kumar Ramiah"),
    ("CelcomDigi", "Malaysia", "Samit Mandal"), ("Insignia Financial", "Australia", "Keith Lee"),
])
def test_named_accounts(company, country, rep):
    r = rm.route(company, country, None, cfg=T)
    assert (r["rep"], r["basis"]) == (rep, "named")


@pytest.mark.parametrize("country,rep,basis", [
    ("Sweden", "Mike Hamm", "country"), ("France", "Mike Hamm", "country"), ("Switzerland", "Mike Hamm", "country"),
    ("Netherlands", "Surbhi Maghan", "country"), ("Spain", "Surbhi Maghan", "country"), ("Portugal", "Surbhi Maghan", "country"),
    ("United Kingdom", "Matt Long", "country"), ("Germany", "Matt Long", "country"),  # shared countries: the VP triages
    ("Indonesia", "Wisnu Pranajaya", "country"), ("India", "Samit Mandal", "country"), ("Singapore", "Samit Mandal", "country"),
    ("Australia", "Samit Mandal", "interim"), ("New Zealand", "Samit Mandal", "interim"), ("South Korea", "Samit Mandal", "interim"),
    ("Japan", "Samit Mandal", "interim"),
    ("Turkey", "Anil Kumar Ramiah", "needs_routing"),  # routing decision pending
    ("United Arab Emirates", "Anil Kumar Ramiah", "country"), ("Canada", "Bob Wright", "country"), ("Brazil", "Jason Russo", "country"),
])
def test_countries(country, rep, basis):
    r = rm.route("Invented Holdings", country, None, cfg=T)
    assert (r["rep"], r["basis"]) == (rep, basis)


def test_longest_named_match_wins():
    named = [{"match": "citi", "rep": "A"}, {"match": "citigroup", "rep": "B"}, {"match": "bank", "rep": "C"}, {"match": "bank abc", "rep": "D"}]
    assert rm.named_match("Citigroup Inc", named)["rep"] == "B"
    assert rm.named_match("Bank ABC", named)["rep"] == "D"
    assert rm.named_match("Citizens Bank", named)["rep"] == "C"  # 'citi' never matches inside 'citizens'


def test_roster_is_consistent():
    names = [p["name"] for p in rm.ROSTER]
    assert len(names) == len(set(names))
    owners = {p["name"] for p in rm.ROSTER if p["role"] in rm.OWNER_ROLES}
    routed = set(T["us_states"].values()) | set(T["territory_owners"].values()) | set(T["countries"].values()) | {n["rep"] for n in T["named_accounts"]}
    assert routed <= owners, routed - owners  # every routed rep is on the roster as an account owner
    assert not ({"Matt Tobin", "Akshay Kumar", "Anil Kumar"} & (routed | set(names)))
    for p in rm.ROSTER:
        for other in [p.get("bdr"), *(p.get("supports") or [])]:
            assert other is None or other in names
    assert {s["covered_by"] for s in rm.OPEN_SEATS} <= owners
    assert next(p for p in rm.ROSTER if p["name"] == "Bill Enyart")["role"] == "overlay"  # works alongside, owns no accounts


def test_apply_atlas_to_a_table_saved_before_it():
    old = {
        "territory_owners": {"USA": "Jason Russo", "MEA": "Anil Kumar", "APAC": "Akshay Kumar", "Unrouted": "Jason Russo"},
        "us_states": {"NY": "Matt Tobin", "PA": "Matt Tobin", "TX": "Keith Lee", "GU": "Someone Custom"},
        "countries": {"India": "Akshay Kumar", "Poland": "Custom Rep"},
        "named_accounts": [{"match": "pepsico", "rep": "Someone Else"}, {"match": "invented widgets", "rep": "Matt Tobin"}, {"match": "kept corp", "rep": "Keith Lee"}],
        "rep_territory": {"Anil Kumar": "MEA", "Matt Tobin": "USA"},
        "rep_emails": {"Anil Kumar": "anil.k@solix.com", "Matt Tobin": "matt.tobin@solix.com"},
    }
    new = rm.apply_atlas(old)
    assert new["territory_owners"]["MEA"] == "Anil Kumar Ramiah" and new["territory_owners"]["APAC"] == "Samit Mandal"
    assert new["us_states"]["NY"] == new["us_states"]["PA"] == "Jason Russo"
    assert new["us_states"]["GU"] == "Someone Custom"  # additions a person made are kept
    assert new["countries"]["Poland"] == "Custom Rep" and new["countries"]["India"] == "Samit Mandal" and new["countries"]["Indonesia"] == "Wisnu Pranajaya"
    named = {n["match"]: n["rep"] for n in new["named_accounts"]}
    assert named["pepsico"] == "Robert Hicks"  # the atlas owner replaces the old one
    assert named["invented widgets"] == "Jason Russo" and named["kept corp"] == "Keith Lee"
    assert "Matt Tobin" not in new["rep_territory"] and "Matt Tobin" not in new["rep_emails"]
    assert new["rep_emails"]["Anil Kumar Ramiah"] == "anil.k@solix.com"  # renamed, same mailbox
    assert new["roster"] and new["open_seats"] and new["atlas_as_of"] == rm.ATLAS_AS_OF
    assert rm.apply_atlas(new) == new  # applying twice changes nothing


def test_migration_moves_a_live_database_once(isolated_app):
    client, db = isolated_app
    import radar_service as rs

    async def setup():
        await db.settings.delete_many({"key": {"$in": ["territories", "team", "migrations"]}})
        await db.settings.insert_one({"key": "migrations", "sales_team_radar_v1": {"at": "earlier"}})
        await db.settings.insert_one({"key": "territories", "territory_owners": {"MEA": "Anil Kumar", "USA": "Jason Russo"},
                                      "us_states": {"NY": "Matt Tobin", "PA": "Matt Tobin"}, "countries": {}})
        await db.settings.insert_one({"key": "team", "members": [
            {"name": "Jason Russo", "email": "jason.russo@solix.com"}, {"name": "Anil Kumar", "email": "anil.kumar@solix.com"},
            {"name": "Matt Tobin", "email": "matt.tobin@solix.com"}, {"name": "Custom Person", "email": "custom@solix.com"}]})
        await db.companies.insert_many([
            {"id": "t1", "name": "Invented Paper Co", "owner": "matt.tobin@solix.com", "owner_name": "Matt Tobin", "owner_basis": "manual"},
            {"id": "t2", "name": "Invented Gulf Bank", "owner": "anil.kumar@solix.com", "owner_name": "Anil Kumar", "owner_basis": "manual"},
        ])
        await db.leads.insert_one({"id": "l1", "email": "pat@invented.example", "owner": "matt.tobin@solix.com"})
    run(setup())
    summary = run(rs.ensure_territory_atlas())
    assert summary and summary["handed_over"]["Matt Tobin"]["to"] == "Jason Russo"
    terr = run(rs.territories())
    assert terr["territory_owners"]["MEA"] == "Anil Kumar Ramiah" and terr["us_states"]["NY"] == "Jason Russo"
    assert terr["roster"] and terr["atlas_as_of"] == rm.ATLAS_AS_OF
    team = {m["name"]: m["email"] for m in run(rs.sales_team())}
    assert "Matt Tobin" not in team and team["Anil Kumar Ramiah"] == "anil.kumar@solix.com" and team["Custom Person"] == "custom@solix.com"
    assert team["Mike Hamm"] == "mike.hamm@solix.com" and team["Wisnu Pranajaya"] == "wisnu.pranajaya@solix.com" and "Bill Enyart" in team
    assert team["Miranda Fernandez"] == "miranda.fernandez@solix.com"  # BDRs are assignable (auto-assign on hand-off)
    t1 = run(db.companies.find_one({"id": "t1"}))
    assert (t1["owner"], t1["owner_name"]) == ("jason.russo@solix.com", "Jason Russo")
    assert run(db.companies.find_one({"id": "t2"}))["owner_name"] == "Anil Kumar Ramiah"
    assert run(db.leads.find_one({"id": "l1"}))["owner"] == "jason.russo@solix.com"
    record = run(db.settings.find_one({"key": "migrations"}))[f"territory_atlas_{rm.ATLAS_AS_OF}"]
    assert record["previous_territories"]["us_states"]["NY"] == "Matt Tobin"  # what was replaced is kept
    assert run(rs.ensure_territory_atlas()) is None  # once per database

    # Settings saved afterwards win, and a client that doesn't send the roster leaves it alone.
    body = {k: v for k, v in terr.items() if k not in ("roster", "open_seats", "atlas_as_of")}
    body["us_states"] = {**body["us_states"], "NY": "Keith Lee"}
    r = client.put("/api/admin/radar/territories", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["us_states"]["NY"] == "Keith Lee" and r.json()["roster"] == terr["roster"]
    preview = client.get("/api/admin/radar/routing/preview", params={"company": "Invented", "country": "United States", "location": "Albany, NY"}).json()
    assert (preview["rep"], preview["basis"]) == ("Keith Lee", "state")  # no longer interim once someone holds the seat
    atlas = client.get("/api/admin/radar/atlas").json()
    assert atlas["as_of"] == rm.ATLAS_AS_OF and atlas["regions"]
