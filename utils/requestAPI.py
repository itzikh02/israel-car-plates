import asyncio
import aiohttp

ENDPOINTS = {
    "basic": "053cea08-09bc-40ec-8f7a-156f0677aff3",
    "history": "56063a99-8a3e-4ff4-912e-5966c0279bad",
    "disabled": "c8b9f9c8-4612-4068-934f-d4acd2e3c06e",
    "models": "142afde2-6228-49f9-8a29-9b6c3a0cbe40",
    "special_import": "03adc637-b6fe-402b-9937-7c3d3afc9140",
    "dead_cars": "851ecab1-0622-4dbe-a6c7-f950cf82abf9",
    "motorcycle": "bf9df4e2-d90d-4c0a-a400-19e15af8e95f",
    "public": "cf29862d-ca25-4691-84f6-1be60dcb4a1e",
    "heavy": "cd3acc5c-03c3-4c89-9c54-d40f93c0d790"
}

BASE_URL = "https://data.gov.il/api/3/action/datastore_search"

import json

async def fetch(session, resource_id, car_number, limit=1, field="mispar_rechev"):
    """Fetch a record by exact plate number using filters (avoids false positives from full-text search).
    `field` is the plate column name, which differs between resources (e.g. disabled uses "MISPAR RECHEV")."""
    params = {
        "resource_id": resource_id,
        "filters": json.dumps({field: int(car_number)}),
        "limit": limit,
    }
    try:
        async with session.get(BASE_URL, params=params, timeout=10) as response:
            if response.status == 200:
                data = await response.json()
                records = data.get("result", {}).get("records", [])
                return records[0] if records else None
            return None
    except Exception as e:
        print(f"Error fetching {resource_id}: {e}")
        return None

async def fetch_by_text(session, resource_id, query, limit=1):
    """Fetch a record using full-text search (used for models lookup by degem_nm)."""
    url = f"{BASE_URL}?resource_id={resource_id}&q={query}&limit={limit}"
    try:
        async with session.get(url, timeout=10) as response:
            if response.status == 200:
                data = await response.json()
                records = data.get("result", {}).get("records", [])
                return records[0] if records else None
            return None
    except Exception as e:
        print(f"Error fetching {resource_id}: {e}")
        return None

async def getData(car_number):
    async with aiohttp.ClientSession() as session:
        # Launch all initial requests that only depend on car_number
        tasks = {
            "basic": fetch(session, ENDPOINTS["basic"], car_number),
            "history": fetch(session, ENDPOINTS["history"], car_number),
            "disabled": fetch(session, ENDPOINTS["disabled"], car_number, field="MISPAR RECHEV"),
            "special": fetch(session, ENDPOINTS["special_import"], car_number),
            "heavy": fetch(session, ENDPOINTS["heavy"], car_number),
            "motorcycle": fetch(session, ENDPOINTS["motorcycle"], car_number),
            "public": fetch(session, ENDPOINTS["public"], car_number),
        }
        
        # Wait for all of them together
        results = await asyncio.gather(*tasks.values())
        res_dict = dict(zip(tasks.keys(), results))

        # Determine which basic info to use:
        # Priority: basic (private cars) > special_import > heavy > motorcycle > public
        # Track vehicle_type so the bot can render the correct template
        if res_dict["basic"] or res_dict["special"]:
            basic_res = res_dict["basic"] or res_dict["special"]
            vehicle_type = "private"
        elif res_dict["heavy"]:
            basic_res = res_dict["heavy"]
            vehicle_type = "heavy"
        elif res_dict["motorcycle"]:
            basic_res = res_dict["motorcycle"]
            vehicle_type = "motorcycle"
        elif res_dict["public"]:
            basic_res = res_dict["public"]
            vehicle_type = "public"
        else:
            basic_res = None
            vehicle_type = "private"
        is_dead = False

        if not basic_res:
            # Last resort: check the cancelled/dead cars registry
            basic_res = await fetch(session, ENDPOINTS["dead_cars"], car_number)
            if basic_res:
                is_dead = True
            else:
                return None

        # Only the 'models' request stays sequential because it depends on basic_res
        degem_nm = basic_res.get("degem_nm")
        model_res = None
        if degem_nm:
            model_res = await fetch_by_text(session, ENDPOINTS["models"], degem_nm)

        return {
            "basic": basic_res,
            "model": model_res,
            "vehicle_type": vehicle_type,
            "special_import": res_dict["special"] if not res_dict["basic"] else None,
            "heavy": res_dict["heavy"],
            "motorcycle": res_dict["motorcycle"],
            "public": res_dict["public"],
            "kilometers": res_dict["history"].get('kilometer_test_aharon') if res_dict["history"] else None,
            "is_disabled": 1 if res_dict["disabled"] else 0,
            "disabled": res_dict["disabled"],
            "is_dead": is_dead
        }