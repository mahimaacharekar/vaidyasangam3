"""
icd11_sync.py
-------------
Deliverable (b): "Fetching TM2, Biomedicine updates from the WHO ICD-API
and merging into your service."

WHO's ICD-11 API (icd.who.int) requires:
  1. OAuth2 client_credentials grant against icdaccessmanagement.who.int
     to get a bearer token (needs a registered WHO API client id/secret).
  2. Calls to https://id.who.int/icd/release/11/2024-01/mms/... with
     Accept-Language and API-Version headers.

This sandbox has no outbound access to who.int, so `fetch_entity_live()`
is written against the real API contract but not invoked; `sync()` falls
back to a cached local snapshot (data/icd11_cache.json) which is what a
demo/offline environment would use. Swap ICD_CLIENT_ID/SECRET and flip
USE_LIVE=True to hit the real API once network + credentials are available.
"""

import json
import os
import time
import requests

TOKEN_URL = "https://icdaccessmanagement.who.int/connect/token"
API_BASE = "https://id.who.int/icd/release/11/2024-01/mms"
ICD_CLIENT_ID = os.environ.get("ICD_CLIENT_ID", "")
ICD_CLIENT_SECRET = os.environ.get("ICD_CLIENT_SECRET", "")
USE_LIVE = False  # flip once credentials + network egress to who.int are available

_CACHE_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "icd11_cache.json")


def get_access_token() -> str:
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": ICD_CLIENT_ID,
            "client_secret": ICD_CLIENT_SECRET,
            "scope": "icdapi_access",
            "grant_type": "client_credentials",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def fetch_entity_live(icd_code: str) -> dict:
    """Fetch a single ICD-11 entity (TM2 or Biomedicine) by code from the live API."""
    token = get_access_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Accept-Language": "en",
        "API-Version": "v2",
    }
    resp = requests.get(f"{API_BASE}/search", params={"q": icd_code}, headers=headers, timeout=10)
    resp.raise_for_status()
    return resp.json()


def load_cache() -> dict:
    if os.path.exists(_CACHE_PATH):
        with open(_CACHE_PATH) as f:
            return json.load(f)
    return {}


def save_cache(data: dict):
    with open(_CACHE_PATH, "w") as f:
        json.dump(data, f, indent=2)


def sync(namaste_rows: list) -> dict:
    """
    Merge step: for every ICD-11 code referenced in the NAMASTE mapping table,
    ensure we have a locally cached {code: {title, chapter, uri, lastSynced}} entry.
    In live mode this calls fetch_entity_live(); offline it fabricates a
    cache entry directly from the CSV's own title columns so the rest of the
    pipeline (autocomplete/translate) has something consistent to read.
    """
    cache = load_cache()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ")

    for row in namaste_rows:
        for code_col, title_col, chapter in [
            ("ICD11_TM2_CODE", "ICD11_TM2_TITLE", "26-TM2"),
            ("ICD11_BIOMED_CODE", "ICD11_BIOMED_TITLE", "biomedicine"),
        ]:
            code = row.get(code_col)
            if not code or code in cache:
                continue
            if USE_LIVE:
                entity = fetch_entity_live(code)
                title = entity.get("title", {}).get("@value", row.get(title_col))
            else:
                title = row.get(title_col)
            cache[code] = {
                "title": title,
                "chapter": chapter,
                "uri": f"http://id.who.int/icd/release/11/mms/{code}",
                "lastSynced": now,
            }
    save_cache(cache)
    return cache


if __name__ == "__main__":
    from terminology_builder import load_namaste_csv
    rows = load_namaste_csv(os.path.join(os.path.dirname(__file__), "..", "data", "namaste_sample.csv"))
    cache = sync(rows)
    print(f"Synced {len(cache)} ICD-11 entities into local cache ({_CACHE_PATH}).")
