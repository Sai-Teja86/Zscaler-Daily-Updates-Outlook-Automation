"""
Location matching for Zscaler Trust posts.

classify(title)        -> Scope   (what location a post is about)
matches(scope, policy) -> (bool, reason)

Rules (fail open: a missed notice is worse than one extra email):
- No location found in the title            -> global, goes to everyone on that cloud.
- Data center / city found                  -> goes to policies covering that city, its country or its region.
                                               Unknown country but known region: goes to that region.
- Only a region keyword (APAC/EMEA/...)     -> goes to policies covering that region.
- Only a country name                       -> goes to policies covering that country.
- Policy with no filters                    -> receives everything.
Titles only are scanned. Bodies over-match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# base city -> (country, region). Keyed by base city so new DCs ("Mumbai VIII") resolve without changes.
CITIES: dict[str, tuple[str, str]] = {
    # Americas
    "Atlanta": ("United States", "Americas"), "Boston": ("United States", "Americas"),
    "Chicago": ("United States", "Americas"), "Dallas": ("United States", "Americas"),
    "Denver": ("United States", "Americas"), "Honolulu": ("United States", "Americas"),
    "Los Angeles": ("United States", "Americas"), "Miami": ("United States", "Americas"),
    "New York": ("United States", "Americas"), "Washington": ("United States", "Americas"), "San Francisco": ("United States", "Americas"),
    "Seattle": ("United States", "Americas"), "Washington DC": ("United States", "Americas"),
    "Ashburn": ("United States", "Americas"), "Phoenix": ("United States", "Americas"),
    "San Jose": ("United States", "Americas"), "Houston": ("United States", "Americas"),
    "Montreal": ("Canada", "Americas"), "Toronto": ("Canada", "Americas"), "Vancouver": ("Canada", "Americas"),
    "Mexico City": ("Mexico", "Americas"), "Nuevo Laredo": ("Mexico", "Americas"),
    "Bogota": ("Colombia", "Americas"), "Buenos Aires": ("Argentina", "Americas"),
    "Rio de Janeiro": ("Brazil", "Americas"), "Sao Paulo": ("Brazil", "Americas"),
    "Brasilia": ("Brazil", "Americas"), "Santiago": ("Chile", "Americas"), "Lima": ("Peru", "Americas"),
    "Quito": ("Ecuador", "Americas"), "Panama City": ("Panama", "Americas"),
    # APAC
    "Chennai": ("India", "APAC"), "Hyderabad": ("India", "APAC"), "Kolkata": ("India", "APAC"),
    "Mumbai": ("India", "APAC"), "New Delhi": ("India", "APAC"), "Delhi": ("India", "APAC"),
    "Bangalore": ("India", "APAC"), "Bengaluru": ("India", "APAC"), "Pune": ("India", "APAC"),
    "Auckland": ("New Zealand", "APAC"), "Wellington": ("New Zealand", "APAC"),
    "Beijing": ("China", "APAC"), "Shanghai": ("China", "APAC"), "Guangzhou": ("China", "APAC"),
    "Shenzhen": ("China", "APAC"), "Hong Kong": ("Hong Kong", "APAC"),
    "Canberra": ("Australia", "APAC"), "Melbourne": ("Australia", "APAC"), "Perth": ("Australia", "APAC"),
    "Sydney": ("Australia", "APAC"), "Brisbane": ("Australia", "APAC"), "Adelaide": ("Australia", "APAC"),
    "Jakarta": ("Indonesia", "APAC"), "Kuala Lumpur": ("Malaysia", "APAC"),
    "Osaka": ("Japan", "APAC"), "Tokyo": ("Japan", "APAC"), "Seoul": ("South Korea", "APAC"),
    "Singapore": ("Singapore", "APAC"), "Taipei": ("Taiwan", "APAC"), "Manila": ("Philippines", "APAC"),
    "Bangkok": ("Thailand", "APAC"), "Hanoi": ("Vietnam", "APAC"), "Ho Chi Minh": ("Vietnam", "APAC"),
    # EMEA
    "Amsterdam": ("Netherlands", "EMEA"), "Brussels": ("Belgium", "EMEA"), "Capetown": ("South Africa", "EMEA"),
    "Cape Town": ("South Africa", "EMEA"), "Johannesburg": ("South Africa", "EMEA"),
    "Copenhagen": ("Denmark", "EMEA"), "Dubai": ("United Arab Emirates", "EMEA"),
    "Abu Dhabi": ("United Arab Emirates", "EMEA"), "Dusseldorf": ("Germany", "EMEA"),
    "Frankfurt": ("Germany", "EMEA"), "Munich": ("Germany", "EMEA"), "Berlin": ("Germany", "EMEA"),
    "Helsinki": ("Finland", "EMEA"), "Kingdom of Saudi Arabia": ("Saudi Arabia", "EMEA"),
    "Riyadh": ("Saudi Arabia", "EMEA"), "Jeddah": ("Saudi Arabia", "EMEA"),
    "Lagos": ("Nigeria", "EMEA"), "Lisbon": ("Portugal", "EMEA"), "London": ("United Kingdom", "EMEA"),
    "Manchester": ("United Kingdom", "EMEA"), "Madrid": ("Spain", "EMEA"),
    "Marseille": ("France", "EMEA"), "Paris": ("France", "EMEA"), "Rouen": ("France", "EMEA"),
    "Milan": ("Italy", "EMEA"), "Oslo": ("Norway", "EMEA"), "Stockholm": ("Sweden", "EMEA"),
    "Tel Aviv": ("Israel", "EMEA"), "Vienna": ("Austria", "EMEA"), "Warsaw": ("Poland", "EMEA"),
    "Zurich": ("Switzerland", "EMEA"), "Dublin": ("Ireland", "EMEA"), "Nairobi": ("Kenya", "EMEA"),
    "Cairo": ("Egypt", "EMEA"), "Istanbul": ("Turkey", "EMEA"), "Doha": ("Qatar", "EMEA"),
}

# Airport / DC codes that appear in titles: "BOM7", "FRA6", "SIN4 & SIN5", "(YTO3)".
ALIASES: dict[str, str] = {
    "BOM": "Mumbai", "MAA": "Chennai", "DEL": "New Delhi", "HYD": "Hyderabad", "CCU": "Kolkata", "BLR": "Bangalore",
    "SIN": "Singapore", "HKG": "Hong Kong", "NRT": "Tokyo", "TYO": "Tokyo", "OSA": "Osaka", "KIX": "Osaka",
    "ICN": "Seoul", "SEL": "Seoul", "SYD": "Sydney", "MEL": "Melbourne", "PER": "Perth", "CBR": "Canberra",
    "AKL": "Auckland", "PEK": "Beijing", "BJS": "Beijing", "SHA": "Shanghai", "PVG": "Shanghai", "KUL": "Kuala Lumpur",
    "CGK": "Jakarta", "TPE": "Taipei", "FRA": "Frankfurt", "DUS": "Dusseldorf", "MUC": "Munich", "AMS": "Amsterdam",
    "LON": "London", "LHR": "London", "MAN": "Manchester", "CDG": "Paris", "PAR": "Paris", "MRS": "Marseille",
    "MAD": "Madrid", "MIL": "Milan", "ZRH": "Zurich", "VIE": "Vienna", "WAW": "Warsaw", "ARN": "Stockholm",
    "STO": "Stockholm", "OSL": "Oslo", "HEL": "Helsinki", "CPH": "Copenhagen", "DXB": "Dubai", "JNB": "Johannesburg",
    "CPT": "Capetown", "LOS": "Lagos", "TLV": "Tel Aviv", "LIS": "Lisbon", "BRU": "Brussels",
    "YTO": "Toronto", "YYZ": "Toronto", "YMQ": "Montreal", "YVR": "Vancouver", "NYC": "New York", "JFK": "New York",
    "LAX": "Los Angeles", "SFO": "San Francisco", "ORD": "Chicago", "CHI": "Chicago", "DFW": "Dallas",
    "DAL": "Dallas", "ATL": "Atlanta", "BOS": "Boston", "MIA": "Miami", "SEA": "Seattle", "DEN": "Denver",
    "HNL": "Honolulu", "WAS": "Washington DC", "IAD": "Ashburn", "MEX": "Mexico City", "GRU": "Sao Paulo",
    "SAO": "Sao Paulo", "GIG": "Rio de Janeiro", "SCL": "Santiago", "BOG": "Bogota", "EZE": "Buenos Aires",
    "BSB": "Brasilia",
}

# Countries that can appear in titles without a data center.
EXTRA_COUNTRIES = {
    "Philippines": "APAC", "Vietnam": "APAC", "Thailand": "APAC", "Pakistan": "APAC", "Bangladesh": "APAC",
    "Sri Lanka": "APAC", "Egypt": "EMEA", "Turkey": "EMEA", "Kenya": "EMEA", "Qatar": "EMEA",
    "Peru": "Americas", "Ecuador": "Americas", "Panama": "Americas", "Costa Rica": "Americas",
}
COUNTRY_REGION: dict[str, str] = {c: r for c, r in CITIES.values()} | EXTRA_COUNTRIES

REGION_WORDS = [
    (re.compile(r"\bAPAC\b|\bAsia[ -]Pacific\b", re.I), "APAC"),
    (re.compile(r"\bEMEA\b", re.I), "EMEA"),
    (re.compile(r"\bAmericas\b|\bAMER\b|\bLATAM\b", re.I), "Americas"),
]
REGIONS = ["Americas", "APAC", "EMEA"]

_NUM = r"(?:[IVX]{1,4}|\d{1,2})"
_CITY_NAMES = sorted(CITIES, key=len, reverse=True)  # longest first: "Washington DC" before "Washington"
_CITY_RE = re.compile(r"\b(?i:(" + "|".join(re.escape(c) for c in _CITY_NAMES) + r"))(?:\s+(" + _NUM + r"))?\b")
_AIRPORT_RE = re.compile(r"\b([A-Z]{3})(\d{1,2})\b")
_COUNTRY_RE = re.compile(r"\b(" + "|".join(re.escape(c) for c in sorted(COUNTRY_REGION, key=len, reverse=True)) + r")\b")
_DC_WORD = re.compile(r"([A-Z][\w.&' -]{2,40}?)\s+(?:" + _NUM + r"\s+)?(?:\(\w+\)\s+)?(?:Data ?center|DC)\b")

_CANON = {c.lower(): c for c in CITIES}
_GENERIC = {"Reminder", "Notification", "Upcoming", "New", "Scheduled", "Maintenance", "Urgent", "Critical",
            "Business", "Continuity", "Network", "Extended", "Additions", "Addition", "Zscaler", "Service"}


@dataclass(frozen=True)
class Loc:
    city: str            # base city, e.g. "Mumbai"
    name: str            # as found, e.g. "Mumbai VII"
    country: str | None  # None when the city is not in CITIES
    region: str | None

    def label(self) -> str:
        return self.name


@dataclass
class Scope:
    kind: str                                       # global | dc | region | country
    locs: list[Loc] = field(default_factory=list)
    regions: set[str] = field(default_factory=set)
    countries: set[str] = field(default_factory=set)
    unmapped: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class Policy:
    regions: list[str] = field(default_factory=list)      # Americas / APAC / EMEA
    countries: list[str] = field(default_factory=list)    # India, ...
    locations: list[str] = field(default_factory=list)    # "Mumbai" (all Mumbai DCs) or "Mumbai VII" (one DC)
    include_regional: bool = True                         # country/location customers also get region-wide posts

    def is_open(self) -> bool:
        return not (self.regions or self.countries or self.locations)

    def implied_regions(self) -> set[str]:
        out = {r for r in self.regions}
        out |= {COUNTRY_REGION[c] for c in self.countries if c in COUNTRY_REGION}
        for l in self.locations:
            base = _base_city(l)
            if base in CITIES:
                out.add(CITIES[base][1])
        return out


def _base_city(name: str) -> str | None:
    n = re.sub(r"\s+" + _NUM + r"$", "", name.strip())
    return _CANON.get(n.lower())


def learn_dcs(dcs: list[tuple[str, str]]) -> None:
    """Add data centers from trust.zscaler.com's dc_map (name, region) that the table does not know."""
    global _CITY_RE
    changed = False
    for name, region in dcs:
        base = re.sub(r"\s+" + _NUM + r"$", "", name.strip())
        if base.lower() not in _CANON:
            CITIES[base] = ("", region)  # country unknown, region known
            _CANON[base.lower()] = base
            changed = True
    if changed:
        names = sorted(CITIES, key=len, reverse=True)
        _CITY_RE = re.compile(r"\b(?i:(" + "|".join(re.escape(c) for c in names) + r"))(?:\s+(" + _NUM + r"))?\b")


def _head(title: str) -> str:
    """Title without the trailing ' - zscaler.net, zscalertwo.net' cloud list."""
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        if all("." in c or c.strip().startswith("ztb") for c in tail.split(",")):
            return head
    return title


def classify(title: str) -> Scope:
    head = _head(title)
    locs: dict[str, Loc] = {}
    for m in _CITY_RE.finditer(head):
        base = _CANON[m.group(1).lower()]
        num = m.group(2)
        name = f"{base} {num}" if num else base
        country, region = CITIES[base]
        locs[name] = Loc(base, name, country or None, region)
    # "Shanghai Datacenter (Shanghai VI)": keep only the numbered DC
    for n in [n for n, l in locs.items() if n == l.city and any(o.city == l.city and o is not l and o.name != l.city for o in locs.values())]:
        del locs[n]
    for m in _AIRPORT_RE.finditer(head):
        base = ALIASES.get(m.group(1))
        if base:
            country, region = CITIES[base]
            # airport form adds the city; keep the numbered DC name if the title already had it
            if not any(l.city == base for l in locs.values()):
                locs[base] = Loc(base, f"{base} ({m.group(0)})", country or None, region)
    regions = {r for rx, r in REGION_WORDS if rx.search(head)}
    countries = {m.group(1) for m in _COUNTRY_RE.finditer(head)}

    if locs:
        return Scope("dc", list(locs.values()), regions, countries,
                     reason="DC " + ", ".join(l.label() for l in locs.values()))
    unmapped = [m.group(1).strip() for m in _DC_WORD.finditer(head)]
    unmapped = [u for u in unmapped if not _CITY_RE.search(u) and len(u.split()) <= 3
                and not set(u.split()) & _GENERIC and u.lower() not in ("china premium access",)]
    if unmapped:
        return Scope("global", unmapped=unmapped, reason=f"unmapped location {unmapped[0]!r}: sent to all")
    if regions:
        return Scope("region", regions=regions, countries=countries, reason="region " + ", ".join(sorted(regions)))
    if countries:
        return Scope("country", regions={COUNTRY_REGION[c] for c in countries}, countries=countries,
                     reason="country " + ", ".join(sorted(countries)))
    return Scope("global", reason="global: no location in title")


def matches(scope: Scope, policy: Policy) -> tuple[bool, str]:
    if policy.is_open():
        return True, "policy covers all locations"
    if scope.kind == "global":
        return True, scope.reason
    p_regions = {r.lower() for r in policy.regions}
    p_countries = {c.lower() for c in policy.countries}
    p_locs = {l.lower() for l in policy.locations}
    implied = {r.lower() for r in policy.implied_regions()}

    if scope.kind == "dc":
        for l in scope.locs:
            if l.name.lower() in p_locs or l.city.lower() in p_locs:
                return True, f"DC {l.name}: location match"
            if l.country and l.country.lower() in p_countries:
                return True, f"DC {l.name}: country {l.country}"
            if l.region and l.region.lower() in p_regions:
                return True, f"DC {l.name}: region {l.region}"
            if not l.country and l.region and l.region.lower() in implied:  # fail open
                return True, f"DC {l.name}: country unknown, region {l.region}"
        return False, "no DC in policy: " + ", ".join(l.label() for l in scope.locs)

    if scope.kind == "region":
        hit = {r.lower() for r in scope.regions} & (p_regions | (implied if policy.include_regional else set()))
        if hit:
            return True, f"region-wide {', '.join(sorted(scope.regions))}"
        return False, f"region {', '.join(sorted(scope.regions))} not in policy"

    # country
    if {c.lower() for c in scope.countries} & p_countries:
        return True, f"country {', '.join(sorted(scope.countries))}"
    if policy.include_regional and {r.lower() for r in scope.regions} & implied:
        return True, f"country {', '.join(sorted(scope.countries))}: same region"
    return False, f"country {', '.join(sorted(scope.countries))} not in policy"
