"""Data layer: fetches vehicle data from data.gov.il (CKAN datastore API).

Design:
- One shared aiohttp session (connection pooling), created lazily, closed on shutdown.
- Phase 1: all plate-keyed lookups run in parallel.
- Fallback (lazy): inactive / cancelled / heavy-equipment registries are queried only
  when none of the active registries returned a record.
- Phase 2: all model-keyed lookups (tozeret_cd + degem_cd + shnat_yitzur) and recall
  catalog lookups run in parallel, backed by an in-memory TTL cache.
- A failure in any secondary source never breaks the main answer: `_query` returns
  None on error and [] when there is simply no match.

All field names below were verified against the live API (Dec 2026).
"""

import asyncio
import json
import time
from collections import OrderedDict

import aiohttp

BASE_URL = "https://data.gov.il/api/3/action/datastore_search"

ENDPOINTS = {
    # plate-keyed (phase 1)
    "basic": "053cea08-09bc-40ec-8f7a-156f0677aff3",
    "history": "56063a99-8a3e-4ff4-912e-5966c0279bad",
    "disabled": "c8b9f9c8-4612-4068-934f-d4acd2e3c06e",
    "special_import": "03adc637-b6fe-402b-9937-7c3d3afc9140",
    "heavy": "cd3acc5c-03c3-4c89-9c54-d40f93c0d790",
    "motorcycle": "bf9df4e2-d90d-4c0a-a400-19e15af8e95f",
    "public": "cf29862d-ca25-4691-84f6-1be60dcb4a1e",
    "owners": "bb2355dc-9ec7-4f06-9c3f-3344672171da",
    "recalls_open": "36bf1404-0be4-49d2-82dc-2f1ead4a8b93",
    # plate-keyed fallbacks (lazy)
    "inactive": "f6efe89a-fb3d-43a4-bb61-9bf12a9b9099",
    "inactive_nocode": "6f6acd03-f351-4a8f-8ecf-df792f4f573a",
    "dead_cars": "851ecab1-0622-4dbe-a6c7-f950cf82abf9",
    "tzama": "58dc4654-16b1-42ed-8170-98fadec153ea",
    # model-keyed (phase 2)
    "models": "142afde2-6228-49f9-8a29-9b6c3a0cbe40",
    "model_count": "5e87a7a1-2f6f-41c1-8aec-7216d52a6cf6",
    "prices": "39f455bf-6db0-4926-859d-017f34eacbcb",
    "recall_catalog": "2c33523f-87aa-44ec-a736-edbb0a82975e",
}

# The plate column name differs between resources
PLATE_FIELD = {
    "disabled": "MISPAR RECHEV",
    "recalls_open": "MISPAR_RECHEV",
    "tzama": "mispar_tzama",
}

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=4)
DEALER = "סוחר"


class DataSourceError(Exception):
    """Raised when the primary registries could not be reached at all."""


# ---------------------------------------------------------------------------
# Small in-memory TTL + LRU cache
# ---------------------------------------------------------------------------
class TTLCache:
    def __init__(self, ttl: float, maxsize: int):
        self.ttl = ttl
        self.maxsize = maxsize
        self._data: "OrderedDict[object, tuple[float, object]]" = OrderedDict()

    def get(self, key, default=None):
        item = self._data.get(key)
        if item is None:
            return default
        expires, value = item
        if expires < time.monotonic():
            self._data.pop(key, None)
            return default
        self._data.move_to_end(key)
        return value

    def __contains__(self, key):
        return self.get(key, _MISSING) is not _MISSING

    def set(self, key, value):
        self._data[key] = (time.monotonic() + self.ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)


_MISSING = object()

# Model/price/count/recall-catalog data is shared between many vehicles and changes rarely
model_cache = TTLCache(ttl=12 * 3600, maxsize=5000)
# Recent full results, used by inline keyboard callbacks (avoids refetching)
result_cache = TTLCache(ttl=3600, maxsize=1000)


# ---------------------------------------------------------------------------
# Shared HTTP session
# ---------------------------------------------------------------------------
_session: aiohttp.ClientSession | None = None


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        connector = aiohttp.TCPConnector(limit=40, ttl_dns_cache=300, keepalive_timeout=60)
        _session = aiohttp.ClientSession(connector=connector, timeout=REQUEST_TIMEOUT)
    return _session


async def close_session():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


async def _query(resource, filters, limit=1, sort=None, retries=1):
    """Query a datastore resource with exact-match filters.

    Returns a list of records ([] when nothing matched), or None on network/API error.
    """
    params = {
        "resource_id": ENDPOINTS[resource],
        "filters": json.dumps(filters, ensure_ascii=False),
        "limit": limit,
    }
    if sort:
        params["sort"] = sort
    session = _get_session()
    for attempt in range(retries + 1):
        try:
            async with session.get(BASE_URL, params=params) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    if data.get("success"):
                        return data.get("result", {}).get("records", [])
                    return None
                # 4xx (e.g. renamed field) won't fix itself; 5xx may be transient
                if response.status < 500:
                    print(f"[requestAPI] {resource}: HTTP {response.status}", flush=True)
                    return None
        except asyncio.TimeoutError:
            print(f"[requestAPI] {resource}: timeout", flush=True)
            return None  # don't double the wait on a slow upstream
        except (aiohttp.ClientError, ValueError) as e:
            print(f"[requestAPI] {resource}: {type(e).__name__}: {e}", flush=True)
        if attempt < retries:
            await asyncio.sleep(0.3)
    return None


async def _first(resource, car_number):
    records = await _query(resource, {PLATE_FIELD.get(resource, "mispar_rechev"): int(car_number)})
    if records is None:
        return None, True
    return (records[0] if records else None), False


def _first_or_none(records):
    return records[0] if records else None


# ---------------------------------------------------------------------------
# Model-keyed lookups (cached)
# ---------------------------------------------------------------------------
async def _cached(cache_key, coro_factory):
    hit = model_cache.get(cache_key, _MISSING)
    if hit is not _MISSING:
        return hit
    records = await coro_factory()
    if records is None:  # error — don't cache, try again next time
        return None
    value = _first_or_none(records)
    model_cache.set(cache_key, value)
    return value


async def _fetch_model(key, degem_nm, tozeret_cd):
    """Exact model lookup; falls back to degem_nm (+tozeret_cd) only if no exact match."""
    if key:
        exact = await _cached(("models",) + tuple(key.values()), lambda: _query("models", key))
        if exact:
            return exact
    if degem_nm:
        filters = {"degem_nm": degem_nm}
        if tozeret_cd:
            filters["tozeret_cd"] = tozeret_cd
        return await _cached(
            ("models_nm", degem_nm, tozeret_cd),
            lambda: _query("models", filters, sort="shnat_yitzur desc"),
        )
    return None


async def _fetch_recall_details(recall_id):
    return await _cached(("recall", recall_id), lambda: _query("recall_catalog", {"RECALL_ID": recall_id}))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _model_key(rec):
    """Build the exact model key, or None if any part is missing."""
    try:
        key = {
            "tozeret_cd": int(rec["tozeret_cd"]),
            "degem_cd": int(rec["degem_cd"]),
            "shnat_yitzur": int(rec["shnat_yitzur"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    return key


def summarize_owners(records):
    """Sort ownership records chronologically and count hands (dealers excluded)."""
    if not records:
        return None
    records = sorted(records, key=lambda r: (r.get("baalut_dt") or 0))
    timeline, hand = [], 0
    for r in records:
        kind = (r.get("baalut") or "").strip()
        is_dealer = kind == DEALER
        if not is_dealer:
            hand += 1
        timeline.append({"date": r.get("baalut_dt"), "type": kind, "hand": None if is_dealer else hand})
    return {"hands": hand, "timeline": timeline}


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
async def getData(car_number):
    """Fetch all available data for a plate.

    Returns a dict, or None when the plate wasn't found anywhere.
    Raises DataSourceError when the primary registries are unreachable.
    """
    car_number = int(car_number)

    # ---- Phase 1: everything keyed by plate number, in parallel ----
    phase1 = {
        "basic": _first("basic", car_number),
        "history": _first("history", car_number),
        "disabled": _first("disabled", car_number),
        "special": _first("special_import", car_number),
        "heavy": _first("heavy", car_number),
        "motorcycle": _first("motorcycle", car_number),
        "public": _first("public", car_number),
        "owners": _query("owners", {"mispar_rechev": car_number}, limit=100, sort="baalut_dt asc"),
        "recalls": _query("recalls_open", {"MISPAR_RECHEV": car_number}, limit=20),
    }
    results = dict(zip(phase1.keys(), await asyncio.gather(*phase1.values())))

    res, errors = {}, {}
    for name in ("basic", "history", "disabled", "special", "heavy", "motorcycle", "public"):
        res[name], errors[name] = results[name]
    owners_raw, recalls_raw = results["owners"], results["recalls"]

    # Priority: basic (private) > special import > heavy > motorcycle > public
    status = "active"
    if res["basic"] or res["special"]:
        basic_res, vehicle_type = res["basic"] or res["special"], "private"
    elif res["heavy"]:
        basic_res, vehicle_type = res["heavy"], "heavy"
    elif res["motorcycle"]:
        basic_res, vehicle_type = res["motorcycle"], "motorcycle"
    elif res["public"]:
        basic_res, vehicle_type = res["public"], "public"
    else:
        basic_res, vehicle_type = None, "private"

    # ---- Lazy fallback: only if no active registry returned a record ----
    if not basic_res:
        primary_failed = all(errors[n] for n in ("basic", "heavy", "motorcycle", "public"))
        # One parallel round-trip; priority is applied afterwards
        fb = await asyncio.gather(
            _first("inactive", car_number),
            _first("inactive_nocode", car_number),
            _first("dead_cars", car_number),
            _first("tzama", car_number),
        )
        (inactive, e1), (inactive_nc, e2), (dead, e3), (tzama, e4) = fb
        if inactive or inactive_nc:
            basic_res = inactive or inactive_nc
            status = "inactive"
            if inactive_nc and not inactive:
                vehicle_type = "heavy"  # no model code — render with the generic template
        elif dead:
            basic_res, status = dead, "dead"
        elif tzama:
            basic_res, vehicle_type = tzama, "tzama"
        elif primary_failed and e1 and e2 and e3 and e4:
            raise DataSourceError("data.gov.il unreachable")
        else:
            return None

    # ---- Phase 2: model-keyed + recall catalog, in parallel (cached) ----
    key = _model_key(basic_res) if vehicle_type != "tzama" else None
    recalls = recalls_raw or []
    recall_ids = list(dict.fromkeys(r.get("RECALL_ID") for r in recalls if r.get("RECALL_ID")))

    async def none():
        return None

    phase2 = [
        _fetch_model(key, basic_res.get("degem_nm"), basic_res.get("tozeret_cd")) if vehicle_type != "tzama" else none(),
        _cached(("count",) + tuple(key.values()), lambda: _query("model_count", key)) if key else none(),
        _cached(("price",) + tuple(key.values()), lambda: _query("prices", key)) if key else none(),
        *[_fetch_recall_details(rid) for rid in recall_ids],
    ]
    model_res, count_res, price_res, *recall_details = await asyncio.gather(*phase2)
    details_by_id = dict(zip(recall_ids, recall_details))
    recalls_full = [{**r, "details": details_by_id.get(r.get("RECALL_ID"))} for r in recalls]

    history = res["history"] or {}
    return {
        "plate": car_number,
        "basic": basic_res,
        "model": model_res,
        "vehicle_type": vehicle_type,
        "status": status,  # active | inactive | dead
        "special_import": res["special"] if not res["basic"] else None,
        "heavy": res["heavy"],
        "motorcycle": res["motorcycle"],
        "public": res["public"],
        "history": res["history"],
        "kilometers": history.get("kilometer_test_aharon"),
        "is_disabled": 1 if res["disabled"] else 0,
        "disabled": res["disabled"],
        "is_dead": status == "dead",
        "owners": summarize_owners(owners_raw),
        "recalls": recalls_full,
        "model_count": count_res,
        "price": price_res,
    }
