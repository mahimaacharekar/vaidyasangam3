"""
main.py - NAMASTE <-> ICD-11 (TM2 + Biomedicine) FHIR terminology micro-service.
"""

import datetime
import json
import os
import uuid
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Query, status
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.terminology_builder import (
    load_namaste_csv,
    build_codesystem,
    build_conceptmap,
)
from app.security import (
    verify_abha_token,
    require_role,
    write_audit_entry,
    read_audit_log,
    issue_mock_abha_token,
)
import app.review as review_store
from app.ai_copilot import get_ranker
from app import safety


DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
CSV_PATH = os.path.join(DATA_DIR, "namaste_sample.csv")
BUNDLES_PATH = os.path.join(DATA_DIR, "encounters.jsonl")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


app = FastAPI(
    title="NAMASTE-ICD11 Terminology Micro-service",
    description=(
        "FHIR R4 terminology service bridging NAMASTE (Ayurveda/Siddha/Unani) "
        "and WHO ICD-11 (TM2 + Biomedicine) for dual-coded EMR problem lists."
    ),
    version="0.1.0",
)


# ---------------------------------------------------------------------------
# FRONTEND
# ---------------------------------------------------------------------------

if os.path.isdir(STATIC_DIR):
    app.mount(
        "/static",
        StaticFiles(directory=STATIC_DIR, html=True),
        name="static",
    )


@app.get("/", include_in_schema=False)
def serve_frontend():
    """Serve the VaidyaSangam frontend."""
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# ---------------------------------------------------------------------------
# Load & pre-build terminology artifacts at startup
# ---------------------------------------------------------------------------

_rows = load_namaste_csv(CSV_PATH)

_codesystem = build_codesystem(_rows)

_conceptmap_tm2 = build_conceptmap(_rows, "tm2")

_conceptmap_biomed = build_conceptmap(_rows, "biomed")


# Fast lookup index: NAMASTE code -> row
_by_namaste_code = {
    r["NAMC_CODE"]: r
    for r in _rows
}


# Reverse index: TM2/Biomed code -> row(s)
_by_tm2_code: dict = {}
_by_biomed_code: dict = {}

for r in _rows:
    _by_tm2_code.setdefault(
        r["ICD11_TM2_CODE"], []
    ).append(r)

    _by_biomed_code.setdefault(
        r["ICD11_BIOMED_CODE"], []
    ).append(r)


# ---------------------------------------------------------------------------
# Demo auth helper
# ---------------------------------------------------------------------------

@app.get("/auth/demo-token", tags=["auth"])
def demo_token(
    abha_id: str = "12-3456-7890-1234",
    role: str = "clinician",
):
    """Issue a mock ABHA-style bearer token for demo/testing purposes only."""

    token = issue_mock_abha_token(abha_id, role)

    return {
        "access_token": token,
        "token_type": "Bearer",
        "role": role,
    }


# ---------------------------------------------------------------------------
# 1. FHIR CodeSystem + ConceptMap resources
# ---------------------------------------------------------------------------

@app.get(
    "/fhir/CodeSystem/namaste",
    tags=["terminology"],
)
def get_codesystem():
    return _codesystem


@app.get(
    "/fhir/ConceptMap/namaste-to-icd11-tm2",
    tags=["terminology"],
)
def get_conceptmap_tm2():
    return _conceptmap_tm2


@app.get(
    "/fhir/ConceptMap/namaste-to-icd11-biomedicine",
    tags=["terminology"],
)
def get_conceptmap_biomed():
    return _conceptmap_biomed


# ---------------------------------------------------------------------------
# 2. Autocomplete / ValueSet expand
# ---------------------------------------------------------------------------

@app.get(
    "/ValueSet/$expand",
    tags=["terminology"],
)
def autocomplete(
    filter: str = Query(
        ...,
        min_length=1,
        description="Search text, e.g. partial NAMASTE term",
    ),
    auth=Depends(verify_abha_token),
):
    """
    Clinician-facing autocomplete.
    """

    q = filter.lower()

    matches = []

    for r in _rows:

        haystack = (
            f"{r['NAMC_TERM']} "
            f"{r['NAMC_TERM_DIACRITICAL']} "
            f"{r['SHORT_DEFINITION']}"
        ).lower()

        if q in haystack:

            matches.append(
                {
                    "namaste_code": r["NAMC_CODE"],
                    "namaste_term": r["NAMC_TERM"],
                    "system": r["SYSTEM"],
                    "who_ayurveda_code": r[
                        "WHO_AYURVEDA_TERM_CODE"
                    ],
                    "icd11_tm2": {
                        "code": r["ICD11_TM2_CODE"],
                        "display": r["ICD11_TM2_TITLE"],
                    },
                    "icd11_biomedicine": {
                        "code": r["ICD11_BIOMED_CODE"],
                        "display": r["ICD11_BIOMED_TITLE"],
                    },
                }
            )

    write_audit_entry(
        auth,
        action="search",
        resource_type="ValueSet",
        resource_id="namaste-autocomplete",
        detail=f"filter={filter}",
    )

    return {
        "resourceType": "ValueSet",
        "status": "active",
        "expansion": {
            "timestamp": (
                datetime.datetime.utcnow().isoformat()
                + "Z"
            ),
            "total": len(matches),
            "parameter": [
                {
                    "name": "filter",
                    "valueString": filter,
                }
            ],
            "contains": matches,
        },
    }


# ---------------------------------------------------------------------------
# 3. $translate operation
# ---------------------------------------------------------------------------

class TranslateRequest(BaseModel):
    system: str
    code: str
    target: str = "tm2"


@app.post(
    "/ConceptMap/$translate",
    tags=["terminology"],
)
def translate(
    req: TranslateRequest,
    auth=Depends(verify_abha_token),
):

    result = {
        "resourceType": "Parameters",
        "parameter": [],
    }

    if req.system == "namaste":

        row = _by_namaste_code.get(req.code)

        if not row:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Unknown NAMASTE code {req.code}",
            )

        if req.target == "biomedicine":

            target_code = row["ICD11_BIOMED_CODE"]
            target_display = row["ICD11_BIOMED_TITLE"]
            target_system = "icd11-biomedicine"

        else:

            target_code = row["ICD11_TM2_CODE"]
            target_display = row["ICD11_TM2_TITLE"]
            target_system = "icd11-tm2"

        matched = True

    elif req.system in ("tm2", "biomedicine"):

        index = (
            _by_tm2_code
            if req.system == "tm2"
            else _by_biomed_code
        )

        rows = index.get(req.code)

        if not rows:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Unknown {req.system} code {req.code}",
            )

        row = rows[0]

        target_code = row["NAMC_CODE"]
        target_display = row["NAMC_TERM"]
        target_system = "namaste"

        matched = True

    else:

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "system must be one of: namaste, tm2, biomedicine",
        )

    result["parameter"] = [
        {
            "name": "result",
            "valueBoolean": matched,
        },
        {
            "name": "match",
            "part": [
                {
                    "name": "equivalence",
                    "valueCode": "relatedto",
                },
                {
                    "name": "concept",
                    "valueCoding": {
                        "system": target_system,
                        "code": target_code,
                        "display": target_display,
                    },
                },
            ],
        },
    ]

    write_audit_entry(
        auth,
        action="translate",
        resource_type="ConceptMap",
        resource_id=f"{req.system}:{req.code}",
        detail=f"target={req.target}",
    )

    return result


# ---------------------------------------------------------------------------
# 4. Encounter Bundle upload
# ---------------------------------------------------------------------------

class BundleUploadResponse(BaseModel):
    bundleId: str
    conditionsAccepted: int
    warnings: list
    safetyWarnings: list = []


@app.post(
    "/fhir/Bundle",
    response_model=BundleUploadResponse,
    tags=["encounters"],
)
def upload_bundle(
    bundle: dict,
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=["clinician"],
    )

    if bundle.get("resourceType") != "Bundle":

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "resourceType must be 'Bundle'",
        )

    warnings = []
    accepted = 0
    namaste_codes_in_bundle = []

    bundle_id = (
        bundle.get("id")
        or str(uuid.uuid4())
    )

    for entry in bundle.get("entry", []):

        resource = entry.get("resource", {})

        if resource.get("resourceType") != "Condition":
            continue

        codings = resource.get(
            "code",
            {},
        ).get(
            "coding",
            [],
        )

        systems_present = {
            c.get("system")
            for c in codings
        }

        has_namaste = any(
            "namaste" in (s or "")
            for s in systems_present
        )

        has_icd11 = any(
            "id.who.int" in (s or "")
            for s in systems_present
        )

        if not (has_namaste and has_icd11):

            warnings.append(
                f"Condition {resource.get('id', '?')} "
                f"is not dual-coded "
                f"(NAMASTE present={has_namaste}, "
                f"ICD-11 present={has_icd11}) - "
                f"stored but flagged for coder review."
            )

        for c in codings:

            if "namaste" in (
                c.get("system") or ""
            ):

                namaste_codes_in_bundle.append(
                    c["code"]
                )

        accepted += 1

    # Interaction Safety Engine

    subject_ref = None

    for entry in bundle.get("entry", []):

        ref = (
            entry
            .get("resource", {})
            .get("subject", {})
            .get("reference")
        )

        if ref:
            subject_ref = ref
            break

    existing_codes = (
        review_store.get_patient_namaste_codes(
            subject_ref
        )
        if subject_ref
        else []
    )

    safety_warnings = safety.check_interactions(
        existing_codes
        + namaste_codes_in_bundle
    )

    record = {
        "bundleId": bundle_id,
        "receivedAt": (
            datetime.datetime.utcnow().isoformat()
            + "Z"
        ),
        "submittedBy": auth.get("sub"),
        "bundle": bundle,
        "warnings": warnings,
        "safetyWarnings": safety_warnings,
        "consentStatus": "granted",
    }

    os.makedirs(
        DATA_DIR,
        exist_ok=True,
    )

    with open(
        BUNDLES_PATH,
        "a",
    ) as f:

        f.write(
            json.dumps(record)
            + "\n"
        )

    write_audit_entry(
        auth,
        action="create",
        resource_type="Bundle",
        resource_id=bundle_id,
        detail=(
            f"{accepted} Condition(s), "
            f"{len(warnings)} warning(s), "
            f"{len(safety_warnings)} safety warning(s)"
        ),
    )

    return BundleUploadResponse(
        bundleId=bundle_id,
        conditionsAccepted=accepted,
        warnings=warnings,
        safetyWarnings=safety_warnings,
    )


# ---------------------------------------------------------------------------
# 5. AI Clinical Copilot
# ---------------------------------------------------------------------------

class ExtractConceptsRequest(BaseModel):
    text: str
    top_n: int = 3


@app.post(
    "/ai/extract-concepts",
    tags=["ai-copilot"],
)
def extract_concepts(
    req: ExtractConceptsRequest,
    auth=Depends(verify_abha_token),
):

    if not req.text.strip():

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "text must not be empty",
        )

    candidates = get_ranker().rank_candidates(
        req.text,
        top_n=req.top_n,
    )

    write_audit_entry(
        auth,
        action="ai-extract",
        resource_type="ConceptExtraction",
        resource_id="n/a",
        detail=(
            f"query={req.text[:80]!r}, "
            f"{len(candidates)} candidate(s)"
        ),
    )

    return {
        "query": req.text,
        "candidates": candidates,
        "disclaimer": (
            "AI-suggested mapping - requires clinician "
            "selection and reviewer approval before "
            "becoming part of the patient record."
        ),
    }


# ---------------------------------------------------------------------------
# 6. Human review queue
# ---------------------------------------------------------------------------

class ReviewSubmitRequest(BaseModel):
    candidate: dict
    notes: Optional[str] = ""
    patientRef: Optional[str] = None
    encounterRef: Optional[str] = None


@app.post(
    "/review/submit",
    tags=["review"],
)
def submit_for_review(
    req: ReviewSubmitRequest,
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=["clinician"],
    )

    required_keys = {
        "namaste_code",
        "namaste_term",
        "icd11_tm2",
        "icd11_biomedicine",
    }

    if not required_keys.issubset(
        req.candidate.keys()
    ):

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"candidate must include: "
            f"{sorted(required_keys)}",
        )

    record = review_store.submit_review(
        candidate=req.candidate,
        submitted_by=auth.get("sub"),
        notes=req.notes,
        patient_ref=req.patientRef,
        encounter_ref=req.encounterRef,
    )

    write_audit_entry(
        auth,
        action="submit-review",
        resource_type="ReviewItem",
        resource_id=record["id"],
        detail=req.candidate.get(
            "namaste_code",
            "",
        ),
    )

    return record


@app.get(
    "/review",
    tags=["review"],
)
def list_review_queue(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
    ),
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=[
            "clinician",
            "reviewer",
            "auditor",
        ],
    )

    return {
        "items": review_store.list_reviews(
            status=status_filter
        )
    }


@app.post(
    "/review/{review_id}/approve",
    tags=["review"],
)
def approve(
    review_id: str,
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=["reviewer"],
    )

    try:

        record = review_store.approve_review(
            review_id,
            reviewer=auth.get("sub"),
        )

    except KeyError:

        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Review item not found",
        )

    except ValueError as e:

        raise HTTPException(
            status.HTTP_409_CONFLICT,
            str(e),
        )

    write_audit_entry(
        auth,
        action="approve",
        resource_type="ReviewItem",
        resource_id=review_id,
        detail=(
            f"generated Condition "
            f"{record['generatedCondition']['id']}"
        ),
    )

    return record


class RejectRequest(BaseModel):
    reason: str


@app.post(
    "/review/{review_id}/reject",
    tags=["review"],
)
def reject(
    review_id: str,
    req: RejectRequest,
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=["reviewer"],
    )

    try:

        record = review_store.reject_review(
            review_id,
            reviewer=auth.get("sub"),
            reason=req.reason,
        )

    except KeyError:

        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Review item not found",
        )

    except ValueError as e:

        raise HTTPException(
            status.HTTP_409_CONFLICT,
            str(e),
        )

    write_audit_entry(
        auth,
        action="reject",
        resource_type="ReviewItem",
        resource_id=review_id,
        detail=req.reason,
        consent_status="granted",
    )

    return record


# ---------------------------------------------------------------------------
# 7. Patient Problem List + Interaction Safety Engine
# ---------------------------------------------------------------------------

@app.get(
    "/patient/{patient_ref:path}/problem-list",
    tags=["safety"],
)
def get_problem_list(
    patient_ref: str,
    auth=Depends(verify_abha_token),
):

    conditions = (
        review_store.get_patient_problem_list(
            patient_ref
        )
    )

    codes = [
        coding["code"]
        for c in conditions
        for coding in c.get(
            "code",
            {},
        ).get(
            "coding",
            [],
        )
        if "namaste" in (
            coding.get("system") or ""
        )
    ]

    warnings = safety.check_interactions(
        codes
    )

    write_audit_entry(
        auth,
        action="read",
        resource_type="ProblemList",
        resource_id=patient_ref,
        detail=(
            f"{len(conditions)} condition(s)"
        ),
    )

    return {
        "patientRef": patient_ref,
        "conditions": conditions,
        "safetyWarnings": warnings,
    }


class ValidateRequest(BaseModel):
    conditions: list


@app.post(
    "/safety/validate",
    tags=["safety"],
)
def validate(
    req: ValidateRequest,
    auth=Depends(verify_abha_token),
):

    return safety.validate_conditions(
        req.conditions
    )


# ---------------------------------------------------------------------------
# 8. Audit trail
# ---------------------------------------------------------------------------

@app.get(
    "/audit",
    tags=["compliance"],
)
def get_audit_log(
    limit: int = 50,
    auth=Depends(verify_abha_token),
):

    require_role(
        auth,
        allowed_roles=[
            "auditor",
            "clinician",
            "reviewer",
        ],
    )

    return {
        "entries": read_audit_log(limit)
    }


# ---------------------------------------------------------------------------
# API information
# ---------------------------------------------------------------------------

@app.get(
    "/api-info",
    tags=["meta"],
)
def api_info():

    return {
        "service": (
            "NAMASTE-ICD11 "
            "Terminology Micro-service"
        ),
        "codesystem_version": _codesystem[
            "version"
        ],
        "namaste_concepts": _codesystem[
            "count"
        ],
        "frontend": "/",
        "swagger_docs": "/docs",
        "endpoints": [
            "/auth/demo-token",
            "/fhir/CodeSystem/namaste",
            "/fhir/ConceptMap/namaste-to-icd11-tm2",
            "/fhir/ConceptMap/namaste-to-icd11-biomedicine",
            "/ValueSet/$expand?filter=",
            "/ConceptMap/$translate",
            "/ai/extract-concepts",
            "/fhir/Bundle",
            "/review/submit",
            "/review?status=pending",
            "/review/{id}/approve",
            "/review/{id}/reject",
            "/patient/{patient_ref}/problem-list",
            "/safety/validate",
            "/audit",
        ],
    }