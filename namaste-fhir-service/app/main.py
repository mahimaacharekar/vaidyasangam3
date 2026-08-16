"""
main.py - NAMASTE <-> ICD-11 (TM2 + Biomedicine) FHIR terminology micro-service.

Implements the deliverables from the problem statement:
  - FHIR CodeSystem for NAMASTE                    -> GET  /fhir/CodeSystem/namaste
  - Autocomplete value-set lookup (dual coding)     -> GET  /ValueSet/$expand
  - NAMASTE <-> TM2 / Biomedicine translate op      -> POST /ConceptMap/$translate
  - Encounter Bundle upload (dual-coded Conditions) -> POST /fhir/Bundle
  - ABHA OAuth2 security + audit trail              -> all write ops + /audit
"""

import datetime
import json
import os
import uuid
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Query, status
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from terminology_builder import load_namaste_csv, build_codesystem, build_conceptmap
from security import verify_abha_token, require_role, write_audit_entry, read_audit_log, issue_mock_abha_token
import review as review_store
from ai_copilot import get_ranker
import safety

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
CSV_PATH = os.path.join(DATA_DIR, "namaste_sample.csv")
BUNDLES_PATH = os.path.join(DATA_DIR, "encounters.jsonl")

app = FastAPI(
    title="NAMASTE-ICD11 Terminology Micro-service",
    description="FHIR R4 terminology service bridging NAMASTE (Ayurveda/Siddha/Unani) "
                "and WHO ICD-11 (TM2 + Biomedicine) for dual-coded EMR problem lists.",
    version="0.1.0",
)

_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/ui", StaticFiles(directory=_static_dir, html=True), name="ui")

# --- Load & pre-build terminology artifacts at startup ---------------------
_rows = load_namaste_csv(CSV_PATH)
_codesystem = build_codesystem(_rows)
_conceptmap_tm2 = build_conceptmap(_rows, "tm2")
_conceptmap_biomed = build_conceptmap(_rows, "biomed")

# Fast lookup index: NAMASTE code -> row
_by_namaste_code = {r["NAMC_CODE"]: r for r in _rows}
# Reverse index: TM2/Biomed code -> row(s)
_by_tm2_code: dict = {}
_by_biomed_code: dict = {}
for r in _rows:
    _by_tm2_code.setdefault(r["ICD11_TM2_CODE"], []).append(r)
    _by_biomed_code.setdefault(r["ICD11_BIOMED_CODE"], []).append(r)


# ---------------------------------------------------------------------------
# Demo auth helper (NOT part of the FHIR surface - just to obtain a token
# for testing, standing in for the real ABHA login/OTP flow).
# ---------------------------------------------------------------------------
@app.get("/auth/demo-token", tags=["auth"])
def demo_token(abha_id: str = "12-3456-7890-1234", role: str = "clinician"):
    """Issue a mock ABHA-style bearer token for demo/testing purposes only."""
    token = issue_mock_abha_token(abha_id, role)
    return {"access_token": token, "token_type": "Bearer", "role": role}


# ---------------------------------------------------------------------------
# 1. FHIR CodeSystem + ConceptMap resources
# ---------------------------------------------------------------------------
@app.get("/fhir/CodeSystem/namaste", tags=["terminology"])
def get_codesystem():
    return _codesystem


@app.get("/fhir/ConceptMap/namaste-to-icd11-tm2", tags=["terminology"])
def get_conceptmap_tm2():
    return _conceptmap_tm2


@app.get("/fhir/ConceptMap/namaste-to-icd11-biomedicine", tags=["terminology"])
def get_conceptmap_biomed():
    return _conceptmap_biomed


# ---------------------------------------------------------------------------
# 2. Autocomplete / ValueSet expand - dual coding search
# ---------------------------------------------------------------------------
@app.get("/ValueSet/$expand", tags=["terminology"])
def autocomplete(
    filter: str = Query(..., min_length=1, description="Search text, e.g. partial NAMASTE term"),
    auth=Depends(verify_abha_token),
):
    """
    Clinician-facing autocomplete: type a partial term, get back matching
    NAMASTE concepts *with* their mapped ICD-11 TM2 and Biomedicine codes
    inline, so the UI can offer dual coding in a single pick.
    """
    q = filter.lower()
    matches = []
    for r in _rows:
        haystack = f"{r['NAMC_TERM']} {r['NAMC_TERM_DIACRITICAL']} {r['SHORT_DEFINITION']}".lower()
        if q in haystack:
            matches.append({
                "namaste_code": r["NAMC_CODE"],
                "namaste_term": r["NAMC_TERM"],
                "system": r["SYSTEM"],
                "who_ayurveda_code": r["WHO_AYURVEDA_TERM_CODE"],
                "icd11_tm2": {"code": r["ICD11_TM2_CODE"], "display": r["ICD11_TM2_TITLE"]},
                "icd11_biomedicine": {"code": r["ICD11_BIOMED_CODE"], "display": r["ICD11_BIOMED_TITLE"]},
            })

    write_audit_entry(auth, action="search", resource_type="ValueSet",
                       resource_id="namaste-autocomplete", detail=f"filter={filter}")

    return {
        "resourceType": "ValueSet",
        "status": "active",
        "expansion": {
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
            "total": len(matches),
            "parameter": [{"name": "filter", "valueString": filter}],
            "contains": matches,
        },
    }


# ---------------------------------------------------------------------------
# 3. $translate operation - NAMASTE <-> TM2 / Biomedicine
# ---------------------------------------------------------------------------
class TranslateRequest(BaseModel):
    system: str          # "namaste" | "tm2" | "biomedicine"
    code: str
    target: str = "tm2"  # only used when system == "namaste": "tm2" | "biomedicine"


@app.post("/ConceptMap/$translate", tags=["terminology"])
def translate(req: TranslateRequest, auth=Depends(verify_abha_token)):
    result = {"resourceType": "Parameters", "parameter": []}

    if req.system == "namaste":
        row = _by_namaste_code.get(req.code)
        if not row:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown NAMASTE code {req.code}")
        if req.target == "biomedicine":
            target_code, target_display, target_system = (
                row["ICD11_BIOMED_CODE"], row["ICD11_BIOMED_TITLE"], "icd11-biomedicine")
        else:
            target_code, target_display, target_system = (
                row["ICD11_TM2_CODE"], row["ICD11_TM2_TITLE"], "icd11-tm2")
        matched = True
    elif req.system in ("tm2", "biomedicine"):
        index = _by_tm2_code if req.system == "tm2" else _by_biomed_code
        rows = index.get(req.code)
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown {req.system} code {req.code}")
        row = rows[0]
        target_code, target_display, target_system = row["NAMC_CODE"], row["NAMC_TERM"], "namaste"
        matched = True
    else:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "system must be one of: namaste, tm2, biomedicine")

    result["parameter"] = [
        {"name": "result", "valueBoolean": matched},
        {"name": "match", "part": [
            {"name": "equivalence", "valueCode": "relatedto"},
            {"name": "concept", "valueCoding": {
                "system": target_system, "code": target_code, "display": target_display,
            }},
        ]},
    ]

    write_audit_entry(auth, action="translate", resource_type="ConceptMap",
                       resource_id=f"{req.system}:{req.code}", detail=f"target={req.target}")
    return result


# ---------------------------------------------------------------------------
# 4. Encounter Bundle upload - dual-coded Problem List entries
# ---------------------------------------------------------------------------
class BundleUploadResponse(BaseModel):
    bundleId: str
    conditionsAccepted: int
    warnings: list
    safetyWarnings: list = []


@app.post("/fhir/Bundle", response_model=BundleUploadResponse, tags=["encounters"])
def upload_bundle(bundle: dict, auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["clinician"])

    if bundle.get("resourceType") != "Bundle":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "resourceType must be 'Bundle'")

    warnings = []
    accepted = 0
    namaste_codes_in_bundle = []
    bundle_id = bundle.get("id") or str(uuid.uuid4())

    for entry in bundle.get("entry", []):
        resource = entry.get("resource", {})
        if resource.get("resourceType") != "Condition":
            continue
        codings = resource.get("code", {}).get("coding", [])
        systems_present = {c.get("system") for c in codings}
        has_namaste = any("namaste" in (s or "") for s in systems_present)
        has_icd11 = any("id.who.int" in (s or "") for s in systems_present)

        if not (has_namaste and has_icd11):
            warnings.append(
                f"Condition {resource.get('id', '?')} is not dual-coded "
                f"(NAMASTE present={has_namaste}, ICD-11 present={has_icd11}) - "
                f"stored but flagged for coder review."
            )
        for c in codings:
            if "namaste" in (c.get("system") or ""):
                namaste_codes_in_bundle.append(c["code"])
        accepted += 1

    # Interaction Safety Engine: check every NAMASTE code in this bundle,
    # plus anything already on the patient's approved Problem List if a
    # subject reference is present.
    subject_ref = None
    for entry in bundle.get("entry", []):
        ref = entry.get("resource", {}).get("subject", {}).get("reference")
        if ref:
            subject_ref = ref
            break
    existing_codes = review_store.get_patient_namaste_codes(subject_ref) if subject_ref else []
    safety_warnings = safety.check_interactions(existing_codes + namaste_codes_in_bundle)

    record = {
        "bundleId": bundle_id,
        "receivedAt": datetime.datetime.utcnow().isoformat() + "Z",
        "submittedBy": auth.get("sub"),
        "bundle": bundle,
        "warnings": warnings,
        "safetyWarnings": safety_warnings,
        "consentStatus": "granted",  # in production: check ABDM consent artefact for this patient
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(BUNDLES_PATH, "a") as f:
        f.write(json.dumps(record) + "\n")

    write_audit_entry(auth, action="create", resource_type="Bundle", resource_id=bundle_id,
                       detail=f"{accepted} Condition(s), {len(warnings)} warning(s), "
                              f"{len(safety_warnings)} safety warning(s)")

    return BundleUploadResponse(bundleId=bundle_id, conditionsAccepted=accepted,
                                 warnings=warnings, safetyWarnings=safety_warnings)


# ---------------------------------------------------------------------------
# 5. AI Clinical Copilot - free-text concept extraction + ranked candidates
# ---------------------------------------------------------------------------
class ExtractConceptsRequest(BaseModel):
    text: str
    top_n: int = 3


@app.post("/ai/extract-concepts", tags=["ai-copilot"])
def extract_concepts(req: ExtractConceptsRequest, auth=Depends(verify_abha_token)):
    """
    Deliverable: AI Clinical Copilot -> Medical Knowledge Graph -> Candidate
    Ranking. Takes free-text clinical description (not necessarily an exact
    NAMASTE term) and returns the top-N dual-coded NAMASTE/TM2/Biomedicine
    candidates, ranked by semantic similarity, each with a confidence label
    and the matched keywords that explain *why* it was suggested.
    """
    if not req.text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "text must not be empty")
    candidates = get_ranker().rank_candidates(req.text, top_n=req.top_n)

    write_audit_entry(auth, action="ai-extract", resource_type="ConceptExtraction",
                       resource_id="n/a", detail=f"query={req.text[:80]!r}, {len(candidates)} candidate(s)")

    return {
        "query": req.text,
        "candidates": candidates,
        "disclaimer": "AI-suggested mapping - requires clinician selection and reviewer approval "
                       "before becoming part of the patient record.",
    }


# ---------------------------------------------------------------------------
# 6. Human review queue - APPROVE / REJECT layer before FHIR generation
# ---------------------------------------------------------------------------
class ReviewSubmitRequest(BaseModel):
    candidate: dict            # one item from /ValueSet/$expand's "contains" list
    notes: Optional[str] = ""
    patientRef: Optional[str] = None
    encounterRef: Optional[str] = None


@app.post("/review/submit", tags=["review"])
def submit_for_review(req: ReviewSubmitRequest, auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["clinician"])
    required_keys = {"namaste_code", "namaste_term", "icd11_tm2", "icd11_biomedicine"}
    if not required_keys.issubset(req.candidate.keys()):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                             f"candidate must include: {sorted(required_keys)}")
    record = review_store.submit_review(
        candidate=req.candidate, submitted_by=auth.get("sub"), notes=req.notes,
        patient_ref=req.patientRef, encounter_ref=req.encounterRef,
    )
    write_audit_entry(auth, action="submit-review", resource_type="ReviewItem",
                       resource_id=record["id"], detail=req.candidate.get("namaste_code", ""))
    return record


@app.get("/review", tags=["review"])
def list_review_queue(status_filter: Optional[str] = Query(None, alias="status"),
                       auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["clinician", "reviewer", "auditor"])
    return {"items": review_store.list_reviews(status=status_filter)}


@app.post("/review/{review_id}/approve", tags=["review"])
def approve(review_id: str, auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["reviewer"])
    try:
        record = review_store.approve_review(review_id, reviewer=auth.get("sub"))
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review item not found")
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))

    write_audit_entry(auth, action="approve", resource_type="ReviewItem",
                       resource_id=review_id,
                       detail=f"generated Condition {record['generatedCondition']['id']}")
    return record


class RejectRequest(BaseModel):
    reason: str


@app.post("/review/{review_id}/reject", tags=["review"])
def reject(review_id: str, req: RejectRequest, auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["reviewer"])
    try:
        record = review_store.reject_review(review_id, reviewer=auth.get("sub"), reason=req.reason)
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review item not found")
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))

    write_audit_entry(auth, action="reject", resource_type="ReviewItem",
                       resource_id=review_id, detail=req.reason, consent_status="granted")
    return record


# ---------------------------------------------------------------------------
# 7. Patient Problem List + Interaction Safety Engine
# ---------------------------------------------------------------------------
@app.get("/patient/{patient_ref:path}/problem-list", tags=["safety"])
def get_problem_list(patient_ref: str, auth=Depends(verify_abha_token)):
    """
    Returns everything approved onto this patient's Problem List so far,
    plus a live Interaction Safety Engine check across all of it.
    """
    conditions = review_store.get_patient_problem_list(patient_ref)
    codes = [
        coding["code"]
        for c in conditions
        for coding in c.get("code", {}).get("coding", [])
        if "namaste" in (coding.get("system") or "")
    ]
    warnings = safety.check_interactions(codes)

    write_audit_entry(auth, action="read", resource_type="ProblemList",
                       resource_id=patient_ref, detail=f"{len(conditions)} condition(s)")

    return {"patientRef": patient_ref, "conditions": conditions, "safetyWarnings": warnings}


class ValidateRequest(BaseModel):
    conditions: list  # list of candidate dicts (namaste_code, icd11_tm2, icd11_biomedicine, confidence)


@app.post("/safety/validate", tags=["safety"])
def validate(req: ValidateRequest, auth=Depends(verify_abha_token)):
    """Validation Engine: duplicates, missing dual-coding, low-confidence/ambiguous mappings."""
    return safety.validate_conditions(req.conditions)


# ---------------------------------------------------------------------------
# 8. Audit trail read-back (auditor role only)
# ---------------------------------------------------------------------------
@app.get("/audit", tags=["compliance"])
def get_audit_log(limit: int = 50, auth=Depends(verify_abha_token)):
    require_role(auth, allowed_roles=["auditor", "clinician", "reviewer"])
    return {"entries": read_audit_log(limit)}


@app.get("/", tags=["meta"])
def root():
    return {
        "service": "NAMASTE-ICD11 Terminology Micro-service",
        "codesystem_version": _codesystem["version"],
        "namaste_concepts": _codesystem["count"],
        "endpoints": [
            "/auth/demo-token",
            "/fhir/CodeSystem/namaste",
            "/fhir/ConceptMap/namaste-to-icd11-tm2",
            "/fhir/ConceptMap/namaste-to-icd11-biomedicine",
            "/ValueSet/$expand?filter=",
            "/ConceptMap/$translate  (POST)",
            "/ai/extract-concepts  (POST)",
            "/fhir/Bundle  (POST)",
            "/review/submit  (POST)",
            "/review?status=pending  (GET)",
            "/review/{id}/approve  (POST)",
            "/review/{id}/reject  (POST)",
            "/patient/{patient_ref}/problem-list",
            "/safety/validate  (POST)",
            "/audit",
            "/ui  (web interface)",
        ],
    }
