"""
review.py
---------
Deliverable: Human review layer sitting between the AI/clinician-suggested
dual code and the final FHIR resource.

Flow (matches the architecture diagram):
    clinician searches -> picks a candidate -> submit_review() [status=pending]
    reviewer opens queue -> list_pending()
    reviewer approves -> approve_review() -> builds dual-coded FHIR Condition,
                          appends to the encounter store, status=approved
    reviewer rejects/modifies -> reject_review() -> status=rejected, reason logged

Storage: a single JSON file (data/reviews.json), fine for prototype scale.
Swap for a real table (Postgres) for production; the function signatures
below would stay the same.
"""

import json
import os
import uuid
import datetime
from app import safety

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
REVIEWS_PATH = os.path.join(DATA_DIR, "reviews.json")
ENCOUNTERS_PATH = os.path.join(DATA_DIR, "encounters.jsonl")


def _load() -> dict:
    if not os.path.exists(REVIEWS_PATH):
        return {}
    with open(REVIEWS_PATH) as f:
        return json.load(f)


def _save(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(REVIEWS_PATH, "w") as f:
        json.dump(d, f, indent=2)


def submit_review(candidate: dict, submitted_by: str, notes: str = "",
                   patient_ref: str = None, encounter_ref: str = None) -> dict:
    """candidate = one item from the /ValueSet/$expand result (dual-coded match)."""
    reviews = _load()
    review_id = str(uuid.uuid4())
    record = {
        "id": review_id,
        "status": "pending",  # pending | approved | rejected
        "candidate": candidate,
        "submittedBy": submitted_by,
        "notes": notes,
        "patientRef": patient_ref,
        "encounterRef": encounter_ref,
        "submittedAt": datetime.datetime.utcnow().isoformat() + "Z",
        "reviewedBy": None,
        "reviewedAt": None,
        "reviewReason": None,
        "generatedCondition": None,
    }
    reviews[review_id] = record
    _save(reviews)
    return record


def list_reviews(status: str = None) -> list:
    reviews = _load()
    items = list(reviews.values())
    if status:
        items = [r for r in items if r["status"] == status]
    return sorted(items, key=lambda r: r["submittedAt"], reverse=True)


def get_review(review_id: str) -> dict:
    reviews = _load()
    if review_id not in reviews:
        raise KeyError(review_id)
    return reviews[review_id]


def _build_condition(candidate: dict, patient_ref: str = None) -> dict:
    """Dual-coded FHIR Condition (Problem List item) from an approved candidate."""
    condition = {
        "resourceType": "Condition",
        "id": str(uuid.uuid4()),
        "clinicalStatus": {"coding": [{
            "system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
            "code": "active"}]},
        "category": [{"coding": [{
            "system": "http://terminology.hl7.org/CodeSystem/condition-category",
            "code": "problem-list-item"}]}],
        "code": {
            "coding": [
                {"system": "https://ayush.gov.in/fhir/CodeSystem/namaste",
                 "code": candidate["namaste_code"], "display": candidate["namaste_term"]},
                {"system": "http://id.who.int/icd/release/11/mms",
                 "code": candidate["icd11_tm2"]["code"], "display": candidate["icd11_tm2"]["display"]},
                {"system": "http://id.who.int/icd/release/11/mms",
                 "code": candidate["icd11_biomedicine"]["code"], "display": candidate["icd11_biomedicine"]["display"]},
            ],
            "text": candidate["namaste_term"],
        },
    }
    if patient_ref:
        condition["subject"] = {"reference": patient_ref}
    return condition


def get_patient_namaste_codes(patient_ref: str) -> list:
    """Reads the encounter store for all approved Conditions belonging to this
    patient and returns their NAMASTE codes - used by the Interaction Safety
    Engine to check a newly-approved condition against everything already on
    the patient's Problem List."""
    if not os.path.exists(ENCOUNTERS_PATH) or not patient_ref:
        return []
    codes = []
    with open(ENCOUNTERS_PATH) as f:
        for line in f:
            record = json.loads(line)
            for entry in record.get("bundle", {}).get("entry", []):
                resource = entry.get("resource", {})
                if resource.get("resourceType") != "Condition":
                    continue
                if resource.get("subject", {}).get("reference") != patient_ref:
                    continue
                for coding in resource.get("code", {}).get("coding", []):
                    if "namaste" in (coding.get("system") or ""):
                        codes.append(coding["code"])
    return codes


def get_patient_problem_list(patient_ref: str) -> list:
    """Full Condition resources (not just codes) for a patient's approved Problem List."""
    if not os.path.exists(ENCOUNTERS_PATH) or not patient_ref:
        return []
    conditions = []
    with open(ENCOUNTERS_PATH) as f:
        for line in f:
            record = json.loads(line)
            for entry in record.get("bundle", {}).get("entry", []):
                resource = entry.get("resource", {})
                if resource.get("resourceType") != "Condition":
                    continue
                if resource.get("subject", {}).get("reference") == patient_ref:
                    conditions.append(resource)
    return conditions


def approve_review(review_id: str, reviewer: str) -> dict:
    reviews = _load()
    if review_id not in reviews:
        raise KeyError(review_id)
    record = reviews[review_id]
    if record["status"] != "pending":
        raise ValueError(f"Review {review_id} is already {record['status']}")

    condition = _build_condition(record["candidate"], record.get("patientRef"))

    # Interaction Safety Engine: check the newly-approved code against
    # everything already on this patient's approved Problem List.
    existing_codes = get_patient_namaste_codes(record.get("patientRef"))
    new_code = record["candidate"]["namaste_code"]
    safety_warnings = safety.check_interactions(existing_codes + [new_code])

    record["status"] = "approved"
    record["reviewedBy"] = reviewer
    record["reviewedAt"] = datetime.datetime.utcnow().isoformat() + "Z"
    record["generatedCondition"] = condition
    record["safetyWarnings"] = safety_warnings
    reviews[review_id] = record
    _save(reviews)

    # Persist the approved, dual-coded Condition as a minimal FHIR Bundle
    # so it lands in the same encounter store as direct /fhir/Bundle uploads.
    bundle_record = {
        "bundleId": str(uuid.uuid4()),
        "receivedAt": datetime.datetime.utcnow().isoformat() + "Z",
        "submittedBy": reviewer,
        "source": "human-review-approval",
        "reviewId": review_id,
        "bundle": {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": [{"resource": condition}],
        },
        "warnings": [],
        "consentStatus": "granted",
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(ENCOUNTERS_PATH, "a") as f:
        f.write(json.dumps(bundle_record) + "\n")

    return record


def reject_review(review_id: str, reviewer: str, reason: str) -> dict:
    reviews = _load()
    if review_id not in reviews:
        raise KeyError(review_id)
    record = reviews[review_id]
    if record["status"] != "pending":
        raise ValueError(f"Review {review_id} is already {record['status']}")

    record["status"] = "rejected"
    record["reviewedBy"] = reviewer
    record["reviewedAt"] = datetime.datetime.utcnow().isoformat() + "Z"
    record["reviewReason"] = reason
    reviews[review_id] = record
    _save(reviews)
    return record
