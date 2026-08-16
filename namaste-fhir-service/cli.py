#!/usr/bin/env python3
"""
cli.py - Deliverable (c): "A simple web or CLI interface to search NAMASTE
terms, see mapped TM2 codes, and construct a FHIR ProblemList entry."

Usage:
    python3 cli.py
    (requires the service running: uvicorn main:app --port 8811, run from app/)
"""

import requests
import uuid
import json
import sys

BASE = "http://127.0.0.1:8811"


def get_token():
    r = requests.get(f"{BASE}/auth/demo-token", params={"abha_id": "91-1234-5678-9012", "role": "clinician"})
    r.raise_for_status()
    return r.json()["access_token"]


def search(token, term):
    r = requests.get(f"{BASE}/ValueSet/$expand", params={"filter": term},
                      headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    return r.json()["expansion"]["contains"]


def build_problem_list_entry(match):
    """Constructs a dual-coded FHIR Condition (Problem List item)."""
    return {
        "resourceType": "Condition",
        "id": str(uuid.uuid4()),
        "clinicalStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                                        "code": "active"}]},
        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-category",
                                   "code": "problem-list-item"}]}],
        "code": {
            "coding": [
                {
                    "system": "https://ayush.gov.in/fhir/CodeSystem/namaste",
                    "code": match["namaste_code"],
                    "display": match["namaste_term"],
                },
                {
                    "system": "http://id.who.int/icd/release/11/mms",
                    "code": match["icd11_tm2"]["code"],
                    "display": match["icd11_tm2"]["display"],
                },
                {
                    "system": "http://id.who.int/icd/release/11/mms",
                    "code": match["icd11_biomedicine"]["code"],
                    "display": match["icd11_biomedicine"]["display"],
                },
            ],
            "text": match["namaste_term"],
        },
    }


def main():
    print("NAMASTE <-> ICD-11 (TM2 + Biomedicine) search CLI")
    print("Ensure the service is running at", BASE)
    token = get_token()

    while True:
        term = input("\nSearch NAMASTE term (or 'quit'): ").strip()
        if term.lower() in ("quit", "exit", ""):
            break
        matches = search(token, term)
        if not matches:
            print("  No matches.")
            continue
        for i, m in enumerate(matches):
            print(f"  [{i}] {m['namaste_term']} ({m['system']}, {m['namaste_code']})"
                  f"  -> TM2: {m['icd11_tm2']['code']} {m['icd11_tm2']['display']}"
                  f"  | Biomed: {m['icd11_biomedicine']['code']} {m['icd11_biomedicine']['display']}")
        choice = input("  Pick index to add to Problem List (or Enter to skip): ").strip()
        if choice.isdigit() and int(choice) < len(matches):
            entry = build_problem_list_entry(matches[int(choice)])
            print("\n  Dual-coded Problem List entry (FHIR Condition):")
            print(json.dumps(entry, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
