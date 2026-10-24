from __future__ import annotations

from applypilot.discovery.ashby import AshbyAdapter
from applypilot.discovery.base import AdapterError, AtsAdapter, Http, JobRef, UnsupportedUrl
from applypilot.discovery.greenhouse import GreenhouseAdapter
from applypilot.discovery.lever import LeverAdapter


def adapter_for(ats: str, region: str = "global", http: Http | None = None) -> AtsAdapter:
    if ats == "greenhouse":
        return GreenhouseAdapter(http)
    if ats == "lever":
        return LeverAdapter(http, region="eu" if region == "eu" else "global")
    if ats == "ashby":
        return AshbyAdapter(http)
    raise AdapterError(f"no adapter for ATS {ats!r}")


def detect_adapter(url: str, http: Http | None = None) -> tuple[AtsAdapter, JobRef]:
    """Pick the adapter whose URL pattern matches. UnsupportedUrl if none does."""
    for ats in ("greenhouse", "lever", "ashby"):
        adapter = adapter_for(ats, http=http)
        if adapter.matches(url):
            ref = adapter.parse_url(url)
            return adapter_for(ats, ref.region, http), ref
    raise UnsupportedUrl(f"no supported ATS recognised in {url}")
