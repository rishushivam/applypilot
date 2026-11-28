from __future__ import annotations

from importlib import import_module

from applypilot.discovery.base import AdapterError, AtsAdapter, Http, JobRef, UnsupportedUrl

# ats name -> (module, class). Imported on first use, so an unused adapter costs nothing.
ADAPTERS: dict[str, tuple[str, str]] = {
    "greenhouse": ("greenhouse", "GreenhouseAdapter"),
    "lever": ("lever", "LeverAdapter"),
    "ashby": ("ashby", "AshbyAdapter"),
    "workable": ("workable", "WorkableAdapter"),
    "smartrecruiters": ("smartrecruiters", "SmartRecruitersAdapter"),
    "recruitee": ("recruitee", "RecruiteeAdapter"),
    "breezy": ("breezy", "BreezyAdapter"),
    "pinpoint": ("pinpoint", "PinpointAdapter"),
    "bamboohr": ("bamboohr", "BambooHrAdapter"),
    "teamtailor": ("teamtailor", "TeamtailorAdapter"),
    "freshteam": ("freshteam", "FreshteamAdapter"),
    "manatal": ("manatal", "ManatalAdapter"),
    "rippling": ("rippling", "RipplingAdapter"),
    "workday": ("workday", "WorkdayAdapter"),
    "oracle": ("oracle", "OracleAdapter"),
    "zohorecruit": ("zohorecruit", "ZohoRecruitAdapter"),
    "jobvite": ("jobvite", "JobviteAdapter"),
    "trakstar": ("trakstar", "TrakstarAdapter"),
}
# the three whose application form Fill this can read and fill; every other one is opened on the
# company page (or filled with the browser extension)
FILLABLE = ("greenhouse", "lever", "ashby")
# the platforms whose company board is a plain name you can guess from the company name; the rest
# (Workday, Oracle) need the tenant and site from a job link
GUESSABLE = (
    "greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "breezy",
    "pinpoint", "bamboohr", "teamtailor", "freshteam", "manatal", "rippling", "jobvite",
    "trakstar", "zohorecruit",
)  # fmt: skip


def adapter_for(ats: str, region: str = "global", http: Http | None = None) -> AtsAdapter:
    target = ADAPTERS.get(ats)
    if target is None:
        raise AdapterError(f"no adapter for ATS {ats!r}")
    cls = getattr(import_module(f"applypilot.discovery.{target[0]}"), target[1])
    if ats == "lever":
        return cls(http, region="eu" if region == "eu" else "global")  # type: ignore[no-any-return]
    return cls(http)  # type: ignore[no-any-return]


def detect_adapter(url: str, http: Http | None = None) -> tuple[AtsAdapter, JobRef]:
    """Pick the adapter whose URL pattern matches. UnsupportedUrl if none does."""
    for ats in ADAPTERS:
        adapter = adapter_for(ats, http=http)
        if adapter.matches(url):
            ref = adapter.parse_url(url)
            return adapter_for(ats, ref.region, http), ref
    raise UnsupportedUrl(f"no supported ATS recognised in {url}")
