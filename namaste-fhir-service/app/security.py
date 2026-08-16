"""
security.py
------------
- ABHA-linked OAuth2 bearer token validation (mocked issuer/verifier for the
  prototype - swap for real ABHA Gateway JWKS validation in production).
- ISO 22600-style coarse role check (clinician vs auditor vs patient).
- Audit trail: every read/write is logged with actor, timestamp, resource,
  action and consent status, satisfying the 2016 EHR Standards requirement
  for "robust audit trails for consent and versioning".
"""

import datetime
import json
import os
import uuid
from jose import jwt, JWTError
from fastapi import Header, HTTPException, status

MOCK_SECRET = "demo-only-not-for-production"  # in prod: fetch ABHA Gateway public JWKS
ALGORITHM = "HS256"

_AUDIT_LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "audit_log.jsonl")


def issue_mock_abha_token(abha_id: str, role: str = "clinician") -> str:
    """Helper only used by /auth/demo-token to simulate what ABHA's gateway
    would hand back after a real ABHA number + OTP login."""
    payload = {
        "sub": abha_id,
        "role": role,  # clinician | auditor | patient
        "iss": "https://abha.abdm.gov.in",  # real issuer in production
        "iat": datetime.datetime.utcnow().timestamp(),
        "exp": (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).timestamp(),
    }
    return jwt.encode(payload, MOCK_SECRET, algorithm=ALGORITHM)


def verify_abha_token(authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing ABHA bearer token")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, MOCK_SECRET, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired ABHA token")
    return payload


def require_role(payload: dict, allowed_roles: list):
    """ISO 22600-style role-based access control check."""
    if payload.get("role") not in allowed_roles:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Role '{payload.get('role')}' not permitted for this operation "
            f"(requires one of {allowed_roles})",
        )


def write_audit_entry(actor: dict, action: str, resource_type: str,
                       resource_id: str, consent_status: str = "granted",
                       detail: str = ""):
    entry = {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "actor_abha_id": actor.get("sub"),
        "actor_role": actor.get("role"),
        "action": action,               # read | create | update | translate | search
        "resourceType": resource_type,
        "resourceId": resource_id,
        "consentStatus": consent_status,  # granted | denied | not-required
        "detail": detail,
    }
    os.makedirs(os.path.dirname(_AUDIT_LOG_PATH), exist_ok=True)
    with open(_AUDIT_LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def read_audit_log(limit: int = 100):
    if not os.path.exists(_AUDIT_LOG_PATH):
        return []
    with open(_AUDIT_LOG_PATH) as f:
        lines = f.readlines()[-limit:]
    return [json.loads(l) for l in lines]
