"""
Semptify Free API Pack — v2.0
=============================

Real implementations of free, no-API-key-required public data lookups.

All methods are async and return structured dicts with a "status" field:
  - "ok"           — successful lookup, data populated
  - "no_results"   — query succeeded but no records found
  - "error"        — upstream error (timeout, parse failure, etc.)
  - "unavailable"  — optional dependency not installed

Data sources:
  - PropertyLookup    — county parcel lookups (Dakota, Ramsey, Hennepin)
  - LandlordLookup    — MN SOS business search + HUD eGIS (PHA codes,
                        HUD multifamily property records)
  - CourtScraper      — MN court eviction search + CourtListener federal
  - Violations        — city inspections + EPA ECHO + MPCA WIMN
  - Inspections       — HUD inspection scores + local inspection records
  - Statutes          — MN Revisor of Statutes (504B, 504C, 580, etc.)

api.data.gov integration:
  If DATA_GOV_API_KEY env var is set, EPA ECHO, FEMA, Census, USDA, and
  200+ federal datasets are unlocked. Without the key, the pack falls back
  to the free no-key endpoints (HUD eGIS, CourtListener, MN Revisor).

CourtListener integration:
  CourtListener REST v4 requires authentication on all endpoints (v4.3+).
  Set COURTLISTENER_API_TOKEN to a free account token to enable live
  federal-case search; without it, lookups return a manual-search link.

All HTTP calls use httpx with a 10s timeout and a Semptify user-agent.
HTML responses are parsed with BeautifulSoup4.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from app.core.config import get_settings
from app.core.utc import utc_now

logger = logging.getLogger(__name__)


def _data_gov_key() -> str | None:
    """Return the api.data.gov key from settings/env, or None if not set."""
    key = get_settings().data_gov_api_key
    if key:
        return key
    return os.environ.get("DATA_GOV_API_KEY")


def _courtlistener_token() -> str | None:
    """Return the CourtListener API token from settings/env, or None if not set."""
    key = getattr(get_settings(), "courtlistener_api_token", "")
    if key:
        return key
    return os.environ.get("COURTLISTENER_API_TOKEN")


# =============================================================================
# Shared HTTP helpers
# =============================================================================

_USER_AGENT = "Mozilla/5.0 (compatible; Semptify/5.0; +https://semptify.org) Free-API-Pack/2.0"
_DEFAULT_TIMEOUT = 10.0
_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/json,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _ok(**fields) -> dict[str, Any]:
    """Build a success response."""
    out: dict[str, Any] = {"status": "ok", "retrieved_at": utc_now().isoformat()}
    out.update(fields)
    return out


def _no_results(query: str, message: str = "No records found") -> dict[str, Any]:
    return {
        "status": "no_results",
        "query": query,
        "message": message,
        "retrieved_at": utc_now().isoformat(),
    }


def _error(query: str, message: str, source: str | None = None) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "status": "error",
        "query": query,
        "message": message,
        "retrieved_at": utc_now().isoformat(),
    }
    if source:
        resp["source"] = source
    return resp


async def _fetch_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> str | None:
    """Fetch URL and return text, or None on failure. Logs warnings."""
    try:
        resp = await client.request(method, url, headers=_HEADERS, data=data, params=params, follow_redirects=True)
        if resp.status_code >= 400:
            logger.warning("FreeAPI: %s %s -> HTTP %s", method, url, resp.status_code)
            return None
        return resp.text
    except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError) as exc:
        logger.warning("FreeAPI: %s %s -> %s: %s", method, url, type(exc).__name__, exc)
        return None
    except Exception as exc:
        logger.warning("FreeAPI: %s %s -> unexpected %s: %s", method, url, type(exc).__name__, exc)
        return None


async def _fetch_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any | None:
    """Fetch URL and return parsed JSON, or None on failure.

    Some upstream APIs (EPA FRS) return JSON with invalid escape sequences.
    We try strict parsing first, then fall back to a tolerant repair pass.
    """
    merged = {**_HEADERS, "Accept": "application/json"}
    if headers:
        merged.update(headers)
    try:
        resp = await client.get(url, headers=merged, params=params, follow_redirects=True)
        if resp.status_code >= 400:
            logger.warning("FreeAPI: GET %s -> HTTP %s", url, resp.status_code)
            return None
        try:
            return resp.json()
        except ValueError:
            text = resp.text
            repaired = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", text)
            try:
                import json as _json

                return _json.loads(repaired)
            except ValueError as exc:
                logger.warning("FreeAPI: GET %s -> JSON repair failed: %s", url, exc)
                return None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError) as exc:
        logger.warning("FreeAPI: GET %s -> %s: %s", url, type(exc).__name__, exc)
        return None
    except Exception as exc:
        logger.warning("FreeAPI: GET %s -> unexpected %s: %s", url, type(exc).__name__, exc)
        return None


# =============================================================================
# Property Lookup — County parcel lookups (Dakota, Ramsey, Hennepin)
# =============================================================================

_COUNTY_PARCEL_URLS = {
    "dakota": "http://gis2.co.dakota.mn.us/arcgis/rest/services/DCGIS_OL_PropertyInformation/MapServer/0/query",
    "ramsey": "https://maps.co.ramsey.mn.us/arcgis/rest/services/PropertyTax/MapServer/0/query",
    "hennepin": "https://gis.hennepin.us/arcgis/rest/services/HennepinData/Maps/PropertyTax/MapServer/0/query",
}

# Counties where the GIS endpoint is blocked by Cloudflare/WAF and requires
# manual browser lookup. We return a graceful fallback with a deep-link instead
# of an error.
_BLOCKED_COUNTIES = {"ramsey"}


class PropertyLookup:
    """Unified interface for county parcel lookups (Dakota, Ramsey, Hennepin)."""

    async def lookup_parcel(self, county: str, parcel_id: str) -> dict[str, Any]:
        """Lookup parcel information by county and parcel ID."""
        county_lower = (county or "").strip().lower()
        if county_lower not in _COUNTY_PARCEL_URLS:
            return _error(
                f"{county}/{parcel_id}",
                f"County '{county}' not supported. Supported: Dakota, Ramsey, Hennepin.",
                source="property_lookup",
            )
        if county_lower in _BLOCKED_COUNTIES:
            portal_map = {
                "ramsey": "https://maps.co.ramsey.mn.us/property/",
            }
            return _ok(
                county=county.title(),
                parcel_id=parcel_id,
                source=f"{county.title()} County GIS (manual lookup)",
                source_url=portal_map.get(county_lower, ""),
                parcel={},
                note=f"{county.title()} County GIS blocks automated access. Click the source_url to search in your browser.",
            )
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            url = _COUNTY_PARCEL_URLS[county_lower]
            params = {
                "where": f"PIN = '{parcel_id}'",
                "outFields": "*",
                "f": "json",
                "returnGeometry": "false",
            }
            extra_headers = {}
            if county_lower == "ramsey":
                extra_headers["Referer"] = "https://maps.co.ramsey.mn.us/"
            data = await _fetch_json(client, url, params=params, headers=extra_headers)
            if data is None:
                return _error(
                    f"{county}/{parcel_id}",
                    f"{county.title()} county parcel lookup failed.",
                    source=f"{county_lower}_gis",
                )
            features = data.get("features", []) if isinstance(data, dict) else []
            if not features:
                return _no_results(f"{county}/{parcel_id}", "No parcel found with that PIN.")
            attrs = features[0].get("attributes", {}) if features else {}
            return _ok(
                county=county.title(),
                parcel_id=parcel_id,
                source=f"{county.title()} County ArcGIS",
                source_url=url,
                parcel=attrs,
            )

    async def lookup_address(self, county: str, address: str) -> dict[str, Any]:
        """Lookup property information by county and address."""
        county_lower = (county or "").strip().lower()
        if county_lower not in ("dakota", "ramsey", "hennepin"):
            return _error(
                f"{county}/{address}",
                f"County '{county}' not supported. Supported: Dakota, Ramsey, Hennepin.",
                source="property_lookup",
            )
        if county_lower in _BLOCKED_COUNTIES:
            portal_map = {
                "ramsey": "https://maps.co.ramsey.mn.us/property/",
            }
            return _ok(
                county=county.title(),
                address=address,
                source=f"{county.title()} County GIS (manual lookup)",
                source_url=portal_map.get(county_lower, ""),
                results=[],
                note=f"{county.title()} County GIS blocks automated access. Click the source_url to search in your browser.",
            )
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            url = _COUNTY_PARCEL_URLS[county_lower]
            safe_addr = address.replace("'", "''")
            params = {
                "where": f"ADDRESS LIKE '%{safe_addr}%'",
                "outFields": "*",
                "f": "json",
                "returnGeometry": "false",
            }
            extra_headers = {}
            if county_lower == "ramsey":
                extra_headers["Referer"] = "https://maps.co.ramsey.mn.us/"
            data = await _fetch_json(client, url, params=params, headers=extra_headers)
            if data is None:
                return _error(
                    f"{county}/{address}", f"{county.title()} address search failed.", source=f"{county_lower}_gis"
                )
            features = data.get("features", []) if isinstance(data, dict) else []
            if not features:
                return _no_results(f"{county}/{address}", "No parcels match that address.")
            attrs = [f.get("attributes", {}) for f in features[:10]]
            return _ok(
                county=county.title(),
                address=address,
                source=f"{county.title()} County ArcGIS",
                source_url=url,
                results=attrs,
            )


    async def lookup_by_owner(self, county: str, owner_name: str) -> dict[str, Any]:
        """Find every parcel owned by a person or entity in a county.

        Dakota County: queries the Tax Parcels layer (71) which carries
        FULLNAME (owner of record), OWN_ADD_L1-3 (owner mailing address),
        values, and building characteristics. Returns up to 50 parcels
        plus a total count. Other counties fall back to a manual-lookup
        note until their tax layers are verified for owner fields.
        """
        county_lower = (county or "").strip().lower()
        if not owner_name or not owner_name.strip():
            return _error(owner_name or "", "Owner name required.", source="property_lookup")
        safe = owner_name.strip().replace("'", "''").upper()

        if county_lower == "dakota":
            base = "http://gis2.co.dakota.mn.us/arcgis/rest/services/DCGIS_OL_PropertyInformation/MapServer"
            fields = (
                "TAXPIN,SITEADDRESS,FULLNAME,JOINT_OWNER,OWN_ADD_L1,OWN_ADD_L2,"
                "OWN_ADD_L3,TOTALVAL,TOTAL_TAX,YEAR_BUILT,BEDS,BATH,MUNICIPALITY,P_CITY_ST_ZIP"
            )
            where = f"(UPPER(FULLNAME) LIKE '%{safe}%' OR UPPER(JOINT_OWNER) LIKE '%{safe}%')"
            async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
                count_data = await _fetch_json(
                    client, f"{base}/71/query",
                    params={"where": where, "returnCountOnly": "true", "f": "json"},
                )
                total = (count_data or {}).get("count") if isinstance(count_data, dict) else None
                data = await _fetch_json(
                    client, f"{base}/71/query",
                    params={
                        "where": where, "outFields": fields, "f": "json",
                        "returnGeometry": "false", "resultRecordCount": 50,
                        "orderByFields": "TOTALVAL DESC",
                    },
                )
            if data is None:
                return _error(
                    f"{county}/{owner_name}", "Dakota owner search failed.", source="dakota_gis"
                )
            features = data.get("features", []) if isinstance(data, dict) else []
            if not features:
                return _no_results(
                    f"{county}/{owner_name}", f"No parcels owned by '{owner_name}' in {county.title()}."
                )
            parcels = [f.get("attributes", {}) for f in features]
            return _ok(
                county=county.title(),
                owner_name=owner_name,
                source="Dakota County Tax Parcels (ArcGIS)",
                source_url=f"{base}/71",
                total_parcels=total if isinstance(total, int) else len(parcels),
                parcels=parcels,
            )

        portal_map = {
            "ramsey": "https://maps.co.ramsey.mn.us/property/",
            "hennepin": "https://www.hennepin.us/property",
        }
        return _ok(
            county=county.title() if county else "",
            owner_name=owner_name,
            source="County tax records (manual lookup)",
            source_url=portal_map.get(county_lower, ""),
            parcels=[],
            note=(
                f"Owner-name parcel search is automated for Dakota County only so far. "
                f"Search '{owner_name}' at the source_url in your browser for {county.title() or 'this county'}."
            ),
        )


class LandlordLookup:
    """MN Secretary of State business search + HUD property lookup."""

    async def lookup_business(self, name: str) -> dict[str, Any]:
        """Search for business entity in MN Secretary of State records.

        The MN SOS portal is a JavaScript-rendered SPA that does not return
        usable HTML to httpx. We provide a deep-link to the portal for manual
        lookup instead of returning an error.
        """
        if not name or not name.strip():
            return _error(name or "", "Business name required.", source="mn_sos")
        portal_url = "https://mblsportal.sos.mn.gov/Business/Search"
        search_url = f"{portal_url}?SearchType=Contains&SearchValue={quote_plus(name)}&SearchCriteria=Name"
        return _ok(
            query=name,
            source="Minnesota Secretary of State (manual lookup)",
            source_url=search_url,
            results=[],
            note="MN SOS portal requires JavaScript. Click the source_url to search in your browser.",
        )

    async def lookup_owner(self, property_id: str) -> dict[str, Any]:
        """Lookup a housing authority or HUD multifamily property record.

        Uses HUD's public eGIS ArcGIS services (no key required). Tries the
        Public Housing Authorities layer by PARTICIPANT_CODE first (e.g.
        "MN001"), then the Multifamily Properties layer by PROPERTY_ID.
        """
        if not property_id or not property_id.strip():
            return _error(property_id or "", "Property ID required.", source="hud")
        safe_id = property_id.strip().replace("'", "''").upper()
        pha_url = "https://egis.hud.gov/arcgis/rest/services/gotit/PublicHousing/MapServer/0/query"
        mf_url = "https://egis.hud.gov/arcgis/rest/services/gotit/MultifamilyProperties/MapServer/0/query"
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            data = await _fetch_json(
                client,
                pha_url,
                params={
                    "where": f"UPPER(PARTICIPANT_CODE) = '{safe_id}'",
                    "outFields": (
                        "PARTICIPANT_CODE,FORMAL_PARTICIPANT_NAME,STD_ADDR,STD_CITY,"
                        "STD_ST,STD_ZIP5,TOTAL_UNITS,ACC_UNITS,SECTION8_UNITS_CNT,"
                        "HA_PHN_NUM,HA_EMAIL_ADDR_TEXT"
                    ),
                    "f": "json",
                    "returnGeometry": "false",
                },
            )
            features = data.get("features", []) if isinstance(data, dict) else []
            if features:
                return _ok(
                    property_id=property_id,
                    source="HUD Public Housing Authorities (eGIS)",
                    source_url=pha_url,
                    owner=features[0].get("attributes", {}),
                )
            data = await _fetch_json(
                client,
                mf_url,
                params={
                    "where": f"PROPERTY_ID = '{safe_id}'",
                    "outFields": (
                        "PROPERTY_ID,PROPERTY_NAME_TEXT,PROJECT_MANAGER_NAME_TEXT,"
                        "MGMT_AGENT_ORG_NAME,MGMT_CONTACT_FULL_NAME,"
                        "MGMT_CONTACT_MAIN_PHN_NBR,TOTAL_UNIT_COUNT,"
                        "TOTAL_ASSISTED_UNIT_COUNT,STD_ADDR,STD_CITY,STD_ST,STD_ZIP5"
                    ),
                    "f": "json",
                    "returnGeometry": "false",
                },
            )
            features = data.get("features", []) if isinstance(data, dict) else []
            if features:
                return _ok(
                    property_id=property_id,
                    source="HUD Multifamily Properties (eGIS)",
                    source_url=mf_url,
                    owner=features[0].get("attributes", {}),
                )
            return _ok(
                property_id=property_id,
                source="County Records (manual lookup required)",
                source_url="https://www.hennepin.us/property",
                note="HUD lookup did not return data. This may be a private property — check county records.",
                owner=None,
            )


class CourtScraper:
    """MN Court Records (public) + CourtListener federal docket API."""

    async def search_evictions(self, name: str) -> dict[str, Any]:
        """Search for eviction cases by party name in MN courts.

        The MN Courts MCRO portal is protected by a Volterra WAF that blocks
        automated POST requests. We provide a deep-link to the portal for
        manual lookup instead of returning an error.
        """
        if not name or not name.strip():
            return _error(name or "", "Party name required.", source="mn_courts")
        portal_url = "https://publicaccess.courts.state.mn.us/CaseSearch"
        return _ok(
            query=name,
            case_type="eviction",
            source="Minnesota Judicial Branch — MCRO (manual lookup)",
            source_url=portal_url,
            cases=[],
            note="MN Courts MCRO portal blocks automated access. Click the source_url to search in your browser.",
        )

    async def fetch_federal_cases(self, query: str) -> dict[str, Any]:
        """Search federal court cases via CourtListener API (Free Law Project).

        CourtListener REST v4 requires authentication on all endpoints.
        Set COURTLISTENER_API_TOKEN to a free account token to enable live
        search; without it we return a manual-search link like other
        JS/walled sources in this pack.
        """
        if not query or not query.strip():
            return _error(query or "", "Search query required.", source="courtlistener")
        token = _courtlistener_token()
        if not token:
            return _ok(
                query=query,
                source="CourtListener (manual lookup)",
                source_url=f"https://www.courtlistener.com/?q={quote_plus(query)}&type=r",
                cases=[],
                note=(
                    "CourtListener API requires a free account token "
                    "(set COURTLISTENER_API_TOKEN). Click the source_url to search in your browser."
                ),
            )
        url = "https://www.courtlistener.com/api/rest/v4/search/"
        params = {"q": query, "type": "r", "order_by": "score desc"}
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            data = await _fetch_json(
                client, url, params=params, headers={"Authorization": f"Token {token}"}
            )
            if data is None:
                return _error(
                    query,
                    "CourtListener search failed. Check COURTLISTENER_API_TOKEN is valid.",
                    source="courtlistener",
                )
            results = data.get("results", []) if isinstance(data, dict) else []
            if not results:
                return _no_results(query, "No federal cases found for that query.")
            trimmed = []
            for r in results[:10]:
                trimmed.append(
                    {
                        "case_name": r.get("caseName") or r.get("case_name", ""),
                        "case_number": r.get("docketNumber") or r.get("docket_number", ""),
                        "court": r.get("court") or "",
                        "date_filed": r.get("dateFiled") or r.get("date_filed", ""),
                        "citation": r.get("citation", []),
                        "snippet": (r.get("snippet") or "")[:300],
                    }
                )
            return _ok(
                query=query,
                source="CourtListener (Free Law Project)",
                source_url=f"https://www.courtlistener.com/?q={quote_plus(query)}&type=r",
                count=data.get("count", len(trimmed)) if isinstance(data, dict) else len(trimmed),
                cases=trimmed,
            )


class Violations:
    """City inspections, MPCA violations, EPA ECHO."""

    async def city_inspections(self, city: str, address: str) -> dict[str, Any]:
        """Lookup city inspection records for an address."""
        if not city or not address:
            return _error(f"{city}/{address}", "City and address required.", source="city_inspections")
        city_lower = (city or "").strip().lower()
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            if city_lower in ("minneapolis", "mpls"):
                # City of Minneapolis open data — CaseViolations FeatureServer
                # (housing/fire code enforcement case violations, by address)
                url = (
                    "https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
                    "CaseViolations/FeatureServer/0/query"
                )
                portal_url = (
                    "https://www.minneapolismn.gov/government/government-data/"
                    "datasource/regulatory-services-violations-dashboard/"
                )
                safe_addr = address.replace("'", "''").upper()
                params = {
                    "where": f"UPPER(Display) LIKE '%{safe_addr}%'",
                    "outFields": (
                        "Display,Violation_Case_Number,Case_Group_Desc,Violation_Code,"
                        "Violation_Code_Description,Status_Violation,Processed_Date,Resolved_Date"
                    ),
                    "f": "json",
                    "resultRecordCount": 20,
                    "returnGeometry": "false",
                    "orderByFields": "Processed_Date DESC",
                }
                data = await _fetch_json(client, url, params=params)
                if data is None:
                    return _ok(
                        city="Minneapolis",
                        address=address,
                        source="Minneapolis Regulatory Services Violations (manual lookup)",
                        source_url=portal_url,
                        inspections=[],
                        note="API returned no data. Visit the portal link for manual lookup.",
                    )
                inspections = (
                    [f.get("attributes", {}) for f in data.get("features", [])]
                    if isinstance(data, dict)
                    else []
                )
                if not inspections:
                    return _no_results(f"{city}/{address}", "No inspection records for that address.")
                return _ok(
                    city="Minneapolis",
                    address=address,
                    source="Minneapolis CaseViolations (open data)",
                    source_url=portal_url,
                    inspections=inspections[:20],
                )
            if city_lower in ("st paul", "saint paul", "stpaul"):
                url = "https://www.stpaul.gov/api/v1/inspections"
                params = {"address": address, "limit": 20}
                data = await _fetch_json(client, url, params=params)
                if data is None:
                    return _ok(
                        city="St. Paul",
                        address=address,
                        source="St. Paul Inspections Portal",
                        source_url=f"https://www.stpaul.gov/departments/safety-inspections?address={quote_plus(address)}",
                        inspections=[],
                        note="API returned no data. Visit the portal link for manual lookup.",
                    )
                inspections = (
                    data.get("results", []) if isinstance(data, dict) else data if isinstance(data, list) else []
                )
                if not inspections:
                    return _no_results(f"{city}/{address}", "No inspection records for that address.")
                return _ok(
                    city="St. Paul",
                    address=address,
                    source="St. Paul Inspections Portal",
                    source_url=f"https://www.stpaul.gov/departments/safety-inspections?address={quote_plus(address)}",
                    inspections=inspections[:20],
                )
            return _ok(
                city=city,
                address=address,
                source="City inspection portal (manual lookup required)",
                source_url=None,
                inspections=[],
                note=f"Automated lookup not available for {city}. Contact the city's inspection department directly.",
            )

    async def environmental_violations(self, facility: str) -> dict[str, Any]:
        """Lookup environmental violations via EPA FRS or MPCA.

        Uses EPA FRS (Facility Registry Service) public API. If
        DATA_GOV_API_KEY is set, uses the api.data.gov enhanced endpoint
        with higher rate limits.
        """
        if not facility or not facility.strip():
            return _error(facility or "", "Facility name or ID required.", source="epa_frs")
        key = _data_gov_key()
        # EPA FRS facility search — free, no key required
        url = "https://ofmpub.epa.gov/frs_public2/frs_rest_services.get_facilities"
        params = {
            "facility_name": facility,
            "state_abbr": "MN",
            "output": "JSON",
            "program_output": "yes",
        }
        if key:
            params["api_key"] = key
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            data = await _fetch_json(client, url, params=params)
            if data is None:
                return _error(facility, "EPA FRS search failed.", source="epa_frs")
            facilities = data.get("Results", {}).get("FRSFacility", []) if isinstance(data, dict) else []
            if not facilities:
                return await self._mpca_lookup(client, facility)
            trimmed = []
            for f in facilities[:10]:
                pf = f.get("ProgramFacilities", [])
                if isinstance(pf, dict):
                    programs = pf.get("ProgramFacility", [])
                elif isinstance(pf, list):
                    programs = pf
                else:
                    programs = []
                trimmed.append(
                    {
                        "name": f.get("FacilityName", ""),
                        "registry_id": f.get("RegistryId", ""),
                        "city": f.get("CityName", ""),
                        "state": f.get("StateAbbr", ""),
                        "zip": f.get("ZipCode", ""),
                        "county": f.get("CountyName", ""),
                        "programs": [p.get("PgmSysAcrnm", "") for p in programs] if isinstance(programs, list) else [],
                    }
                )
            return _ok(
                query=facility,
                source="EPA FRS (Facility Registry Service)",
                source_url=f"https://echo.epa.gov/facility-search?search_value={quote_plus(facility)}",
                facilities=trimmed,
                used_api_data_gov=bool(key),
            )

    async def _mpca_lookup(self, client: httpx.AsyncClient, facility: str) -> dict[str, Any]:
        """Fallback MPCA lookup when EPA ECHO returns no results.

        Uses MPCA's public "What's in My Neighborhood" (WIMN) ArcGIS map
        service — a searchable inventory of contaminated sites and
        permitted/registered facilities, no key required.
        """
        url = "https://pca-gis02.pca.state.mn.us/arcgis/rest/services/WIMN/wimn_tempo/MapServer/1/query"
        safe_name = facility.replace("'", "''").upper()
        params = {
            "where": f"UPPER(name) LIKE '%{safe_name}%'",
            "outFields": (
                "name,site_id,site_url,activity_list,program_name_list,"
                "address_street,city,county,address_zip"
            ),
            "f": "json",
            "resultRecordCount": 10,
            "returnGeometry": "false",
        }
        data = await _fetch_json(client, url, params=params)
        results = (
            [f.get("attributes", {}) for f in data.get("features", [])]
            if isinstance(data, dict)
            else []
        )
        if not results:
            return _no_results(facility, "No environmental violations found in EPA ECHO or MPCA.")
        return _ok(
            query=facility,
            source="MPCA What's in My Neighborhood (WIMN)",
            source_url="https://webapp.pca.state.mn.us/wimn/",
            facilities=results[:10],
        )


class Inspections:
    """HUD REAC scores + local inspection endpoints."""

    async def hud_reac(self, property_id: str) -> dict[str, Any]:
        """Lookup HUD physical inspection (REAC/NSPIRE) scores for a property.

        HUD does not publish a free, no-key REST endpoint for inspection
        scores — the data ships as downloadable datasets on HUD User. We
        return the dataset page for manual lookup like other walled
        sources in this pack.
        """
        if not property_id or not property_id.strip():
            return _error(property_id or "", "Property ID required.", source="hud_reac")
        return _ok(
            property_id=property_id,
            source="HUD Physical Inspection Scores (manual lookup)",
            source_url="https://www.huduser.gov/portal/datasets/pis_public.html",
            scores=[],
            note="HUD inspection scores are published as downloadable datasets, not a lookup API. Visit the link to search.",
        )

    async def local_inspections(self, city: str, address: str) -> dict[str, Any]:
        """Lookup local inspection records for an address.

        Delegates to Violations.city_inspections() — same data source.
        """
        return await Violations().city_inspections(city, address)


class Statutes:
    """MN Revisor of Statutes API (504B, 504C, 580, etc.)."""

    _cache: dict[str, tuple] = {}
    _CACHE_TTL = 86400.0  # 24 hours

    def _cache_get(self, section: str) -> dict[str, Any] | None:
        entry = self._cache.get(section)
        if not entry:
            return None
        text, fetched_at = entry
        age = (utc_now().timestamp() - fetched_at) if isinstance(fetched_at, float) else 999999
        if age > self._CACHE_TTL:
            return None
        return {
            "section": section,
            "text": text,
            "source": "Minnesota Revisor of Statutes (cached)",
            "source_url": f"https://www.revisor.mn.gov/statutes/cite/{section}",
            "cached": True,
        }

    def _cache_put(self, section: str, text: str) -> None:
        self._cache[section] = (text, utc_now().timestamp())

    async def get_statute(self, section: str) -> dict[str, Any]:
        """Retrieve statute text from MN Revisor by section number."""
        if not section or not section.strip():
            return _error(section or "", "Statute section required.", source="mn_revisor")
        section = section.strip()
        if not re.match(r"^\d+[A-Z]?(\.\d+[\w.]*)?$", section, re.IGNORECASE):
            return _error(
                section,
                f"Invalid statute section format: '{section}'. Use format like '504B.321' or '504B'.",
                source="mn_revisor",
            )
        cached = self._cache_get(section)
        if cached:
            return _ok(**cached)
        url = f"https://www.revisor.mn.gov/statutes/cite/{section}"
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            html = await _fetch_text(client, url)
            if html is None:
                return _error(section, "MN Revisor lookup failed.", source="mn_revisor")
            soup = BeautifulSoup(html, "lxml")
            statute_div = (
                soup.find("div", class_="section")
                or soup.find("div", id="statuteText")
                or soup.find("div", class_="statute")
            )
            if not statute_div:
                if "No statutes found" in html or "Page Not Found" in html:
                    return _no_results(section, f"Statute {section} not found in MN Revisor.")
                return _error(section, "Could not parse statute text from MN Revisor page.", source="mn_revisor")
            text = statute_div.get_text(separator="\n", strip=True)
            title_tag = soup.find("h1") or soup.find("title")
            title = title_tag.get_text(strip=True) if title_tag else f"Minn. Stat. § {section}"
            self._cache_put(section, text)
            return _ok(
                section=section,
                title=title,
                text=text,
                source="Minnesota Revisor of Statutes",
                source_url=url,
                cached=False,
            )


class LihtcLookup:
    """HUD LIHTC property lookup via HUD eGIS ArcGIS (no key required).

    Live query against the national Low-Income Housing Tax Credit
    Properties layer — project name, owner/sponsor (COMPANY), address,
    unit counts, and HUD ID. Full LIHTCPUB database remains a deep link.
    """

    _QUERY_URL = (
        "https://egis.hud.gov/arcgis/rest/services/gotit/"
        "LIHTCProperties/MapServer/0/query"
    )
    _FIELDS = (
        "PROJECT,COMPANY,CONTACT,STD_ADDR,STD_CITY,STD_ST,STD_ZIP5,"
        "LI_UNITS,N_UNITS,HUD_ID,METRO"
    )
    _MAX = 100

    @staticmethod
    def _esc(term: str) -> str:
        return term.strip().replace("'", "''").upper()

    async def search(
        self,
        name: str | None = None,
        address: str | None = None,
        city: str | None = None,
        state: str = "MN",
        hud_id: str | None = None,
    ) -> dict[str, Any]:
        """Search LIHTC properties by project/owner name, address, or HUD ID."""
        if not any([name, address, hud_id]):
            return _error(
                "", "Provide a name, address, or HUD ID.", source="hud_lihtc"
            )
        clauses: list[str] = []
        if hud_id:
            clauses.append(f"UPPER(HUD_ID) = '{self._esc(hud_id)}'")
        if name:
            n = self._esc(name)
            clauses.append(
                f"(UPPER(PROJECT) LIKE '%{n}%' OR UPPER(COMPANY) LIKE '%{n}%')"
            )
        if address:
            a = self._esc(address)
            clauses.append(f"UPPER(STD_ADDR) LIKE '%{a}%'")
        if city:
            clauses.append(f"UPPER(STD_CITY) = '{self._esc(city)}'")
        if state:
            clauses.append(f"UPPER(STD_ST) = '{self._esc(state)}'")
        where = " AND ".join(f"({c})" for c in clauses) if clauses else "1=1"
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            data = await _fetch_json(
                client,
                self._QUERY_URL,
                params={
                    "where": where,
                    "outFields": self._FIELDS,
                    "f": "json",
                    "returnGeometry": "false",
                    "resultRecordCount": self._MAX,
                    "orderByFields": "PROJECT",
                },
            )
        if not isinstance(data, dict):
            return _error(name or address or "", "HUD LIHTC lookup failed.", source="hud_lihtc")
        if data.get("error"):
            return _error(
                name or address or "",
                f"HUD LIHTC query error: {data['error'].get('message', data['error'])}",
                source="hud_lihtc",
            )
        features = data.get("features", [])
        if not features:
            return _no_results(
                name or address or hud_id or "",
                "No LIHTC properties matched. Subsidized properties trigger extra federal eviction notice rules — check HUD USER for the full database.",
            )
        return _ok(
            query={"name": name, "address": address, "city": city, "state": state, "hud_id": hud_id},
            source="HUD LIHTC Properties (eGIS)",
            source_url="https://egis.hud.gov/arcgis/rest/services/gotit/LIHTCProperties/MapServer",
            database_url="https://www.huduser.gov/portal/datasets/lihtc.html",
            properties=[f.get("attributes", {}) for f in features],
            total=len(features),
            note="LIHTC status means federal income-targeting rules apply (e.g. extended notice periods). Verify current compliance status in HUD's LIHTCPUB database.",
        )


class DossierLookup:
    """Composite landlord dossier — fans one query out to every free source.

    Input is an owner/entity name, a street address, or both. When an
    address is given, parcels resolve owner names first, then each owner
    name fans out to the owner-parcel search (all parcels that owner holds).
    Court and business lookups run against the best available name.
    MCRO/SOS stay deep-links (their portals block automation); everything
    else returns live data.
    """

    _MCRO_CASE_SEARCH = "https://publicaccess.courts.state.mn.us/CaseSearch"
    _SOS_SEARCH = "https://mblsportal.sos.mn.gov/Business/Search"
    _LIHTC_SEARCH = "https://www.huduser.gov/portal/datasets/lihtc.html"

    def _deep_links(self, name: str, county: str, address: str) -> dict[str, str]:
        links = {
            "mcro_cases": self._MCRO_CASE_SEARCH,
            "mn_sos_business": (
                f"{self._SOS_SEARCH}?SearchType=Contains&SearchValue={quote_plus(name)}&SearchCriteria=Name"
                if name else self._SOS_SEARCH
            ),
            "hud_lihtc_database": self._LIHTC_SEARCH,
        }
        if county:
            links["county_gis_portal"] = {
                "dakota": "https://www.co.dakota.mn.us/GIS",
                "hennepin": "https://www.hennepin.us/residents/property-tax-and-records",
                "ramsey": "https://maps.co.ramsey.mn.us/property/",
            }.get(county.lower(), "")
        if address:
            links["google_maps"] = f"https://www.google.com/maps/search/{quote_plus(address)}"
        return links

    async def dossier(
        self,
        name: str | None = None,
        address: str | None = None,
        county: str | None = None,
        city: str | None = None,
        property_id: str | None = None,
        state: str = "MN",
    ) -> dict[str, Any]:
        if not any([name, address, property_id]):
            return _error(
                "", "Provide a name, address, or property ID.", source="dossier"
            )

        prop = PropertyLookup()
        landlord = LandlordLookup()
        courts = CourtScraper()
        violations = Violations()
        lihtc = LihtcLookup()

        # Phase 1: resolve identity from address -> parcels -> owner names
        parcel_results: list[dict[str, Any]] = []
        owner_names: list[str] = []
        if address and county:
            addr_res = await prop.lookup_address(county, address)
            parcel_results.append(addr_res)
            for r in (addr_res.get("results") or []):
                for key in ("OWNER_NAME", "FULLNAME", "TAXPAYER_NAME", "OWNER"):
                    v = r.get(key)
                    if v and v not in owner_names:
                        owner_names.append(v)

        # Phase 2: owner-name parcel search for each discovered owner (cap 3)
        owner_parcels: list[dict[str, Any]] = []
        search_names = [n for n in owner_names[:3]]
        if name:
            search_names.insert(0, name)
        for n in dict.fromkeys(search_names):
            if county:
                res = await prop.lookup_by_owner(county, n)
                owner_parcels.append(res)

        # Best name for downstream lookups
        primary = name or (owner_names[0] if owner_names else "")

        # Phase 3: parallel fan-out on the remaining sources
        import asyncio

        tasks = {
            "business": landlord.lookup_business(primary),
            "evictions": courts.search_evictions(primary),
            "lihtc": lihtc.search(
                name=primary or None,
                address=address or None,
                city=city or None,
                state=state,
            ),
        }
        if property_id:
            tasks["hud_property"] = landlord.lookup_owner(property_id)
        if city and address:
            tasks["violations"] = violations.city_inspections(city, address)
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        named = dict(zip(tasks.keys(), results))
        for k, v in named.items():
            if isinstance(v, Exception):
                named[k] = _error(primary or "", f"{k} lookup failed: {v}", source=k)

        all_parcels = []
        total_parcels = 0
        for op in owner_parcels:
            for p in op.get("parcels") or []:
                all_parcels.append(p)
            tp = op.get("total_parcels")
            if isinstance(tp, int):
                total_parcels += tp

        return _ok(
            query={"name": name, "address": address, "county": county, "city": city, "property_id": property_id, "state": state},
            dossier={
                "owners": owner_names,
                "parcels_by_address": parcel_results,
                "parcels_by_owner": owner_parcels,
                "all_parcels": all_parcels[:100],
                "total_parcels": total_parcels or len(all_parcels),
                "business_entity": named.get("business"),
                "hud_property": named.get("hud_property"),
                "lihtc": named.get("lihtc"),
                "court_evictions": named.get("evictions"),
                "violations": named.get("violations"),
            },
            deep_links=self._deep_links(primary, county or "", address or ""),
        )


class APIRegistry:
    """
    Central access point for all free API modules.
    One object to rule them all.
    """

    def __init__(self):
        self.property = PropertyLookup()
        self.landlord = LandlordLookup()
        self.courts = CourtScraper()
        self.violations = Violations()
        self.inspections = Inspections()
        self.statutes = Statutes()
        self.lihtc = LihtcLookup()
        self.dossier = DossierLookup()


# Global registry instance
api = APIRegistry()
