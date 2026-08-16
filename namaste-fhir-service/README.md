# NAMASTE ↔ ICD-11 (TM2 + Biomedicine) Terminology Micro-service

A lightweight FHIR R4 terminology micro-service that bridges India's NAMASTE
(Ayurveda/Siddha/Unani) codes with WHO ICD-11 Traditional Medicine Module 2
(TM2) and Biomedicine, enabling dual-coded Problem List entries in an EMR.

## Quick start

```bash
pip install -r requirements.txt
cd app
python3 terminology_builder.py   # generates CodeSystem + ConceptMap JSON into ../data
python3 icd11_sync.py            # builds local ICD-11 cache (offline snapshot in this demo)
uvicorn main:app --reload --port 8811
```

Open http://127.0.0.1:8811/docs for interactive Swagger UI, or run the CLI
demo in another terminal:

```bash
python3 cli.py
```

## What's implemented, mapped to the problem statement

| Deliverable | File | Endpoint / mechanism |
|---|---|---|
| FHIR CodeSystem for NAMASTE, linked to WHO Ayurveda terms + ICD-11 | `app/terminology_builder.py` | `GET /fhir/CodeSystem/namaste` |
| ConceptMap (NAMASTE↔TM2, NAMASTE→Biomedicine) | `app/terminology_builder.py` | `GET /fhir/ConceptMap/namaste-to-icd11-tm2`, `.../namaste-to-icd11-biomedicine` |
| Autocomplete value-set lookup (dual coding) | `app/main.py` | `GET /ValueSet/$expand?filter=...` |
| Translate operation (NAMASTE ↔ TM2/Biomedicine) | `app/main.py` | `POST /ConceptMap/$translate` |
| Encounter Bundle upload (dual-coded Conditions) | `app/main.py` | `POST /fhir/Bundle` |
| WHO ICD-API sync | `app/icd11_sync.py` | offline cache in this sandbox; swap `USE_LIVE=True` + real WHO client credentials for production |
| OAuth 2.0 / ABHA auth + audit trail | `app/security.py` | Bearer token on every endpoint; `GET /auth/demo-token` issues a mock token for testing; `GET /audit` reads the trail |
| CLI search → dual code → Problem List entry | `cli.py` | interactive terminal demo |
| **Human review layer** (approve/reject before FHIR generation) | `app/review.py` | `POST /review/submit`, `GET /review?status=`, `POST /review/{id}/approve`, `POST /review/{id}/reject` |
| **Web UI** (search, submit, reviewer queue) | `app/static/index.html` | `GET /ui/` |
| **AI Clinical Copilot** (concept extraction, synonym detection, semantic search, ranked candidates + confidence + explainability) | `app/ai_copilot.py` | `POST /ai/extract-concepts` |
| **Interaction Safety Engine + Validation Engine** | `app/safety.py` | checks wired into `/review/{id}/approve`, `/fhir/Bundle`; standalone `GET /patient/{ref}/problem-list`, `POST /safety/validate` |

## AI Clinical Copilot flow (new)

Implements the **AI Clinical Copilot → Medical Knowledge Graph → Candidate Ranking →
Explainable AI** stage from the target architecture:

- `POST /ai/extract-concepts` `{"text": "burning sensation in stomach after meals"}`
  takes free-text clinical language (not the exact NAMASTE term) and returns the
  top-N ranked candidates, each already dual-coded (NAMASTE + TM2 + Biomedicine),
  with a `similarityScore`, a `confidence` label (`high`/`medium`/`low`), and
  `matchedKeywords` explaining *why* it was suggested.
- **Method**: TF-IDF + cosine similarity over a corpus of NAMASTE term + definition +
  a hand-curated synonym list per concept (`SYNONYMS` in `ai_copilot.py`) - this is
  what lets "excessive thirst and frequent urination" surface *Prameha* even though
  that word never appears in the query. It's intentionally lightweight (no external
  model calls, fully offline); the swap-in point for a real embedding model is
  isolated to `ConceptRanker.rank_candidates()`.
- Every AI suggestion still has to go through the **same human review queue** as a
  direct search match — the endpoint returns a `disclaimer` field and nothing is
  written to the patient record until a `reviewer` explicitly approves it.
- Try it in the web UI: the top panel at `/ui/` ("AI Clinical Copilot — describe in
  your own words") lets you type free text and submit a ranked candidate straight
  into the review queue.

## Interaction Safety + Validation Engine (new)

Implements the **Interaction Safety Engine** and **Validation Engine** stage
from the target architecture:

- **Interaction Safety Engine** (`safety.check_interactions`): a rule-based
  pairwise check across a set of NAMASTE codes. It runs automatically in two
  places:
  - Every time a reviewer **approves** a review item, it's checked against
    everything already on that patient's approved Problem List
    (`GET /patient/{patientRef}/problem-list` also exposes this live).
  - Every `POST /fhir/Bundle` upload checks all NAMASTE codes in the bundle
    together, plus the patient's existing approved conditions if a `subject`
    reference is present.
  - Example: approving *Prameha* (diabetes) and *Grahani* (malabsorption) for
    the same patient raises a `moderate` severity warning about oral
    hypoglycemic absorption - tested and confirmed working end-to-end.
- **Validation Engine** (`safety.validate_conditions`, exposed at
  `POST /safety/validate`): flags duplicate NAMASTE codes, conditions missing
  a TM2 or Biomedicine coding (not fully dual-coded), and low-confidence
  AI-suggested mappings that haven't been verified.
- Both are intentionally rule-based/deterministic for the prototype - the
  interaction rule table (`INTERACTION_RULES` in `safety.py`) is the
  integration point for a real drug/condition interaction database later.
- **In the UI**: the new "Problem List & Interaction Safety" panel at `/ui/`
  lets you load a patient's approved conditions and see any interaction
  warnings surfaced inline; approving an item that raises a warning also
  shows a toast notification immediately.

## Human review flow (new)

This implements the **HUMAN REVIEW → APPROVE/REJECT → Deterministic Mapping → FHIR Generator** stage
from the target architecture:

1. A `clinician` searches a NAMASTE term (`/ValueSet/$expand`) and submits a candidate
   dual-coded match for review (`POST /review/submit`) → status `pending`.
2. A `reviewer` opens the queue (`GET /review?status=pending`) and either:
   - **Approves** (`POST /review/{id}/approve`) → the service deterministically builds a
     dual-coded FHIR `Condition` (NAMASTE + TM2 + Biomedicine codings) and appends it to
     the encounter store as a minimal `Bundle`, same place `/fhir/Bundle` uploads land.
   - **Rejects** (`POST /review/{id}/reject` with a `reason`) → status `rejected`, no FHIR
     resource is generated, reason is retained for audit.
3. Every submit/approve/reject action is written to the audit trail (`GET /audit`).

Role enforcement (ISO 22600-style): only `clinician` can submit; only `reviewer` can
approve/reject; `auditor`, `clinician`, and `reviewer` can all read the audit log.

### Try the web UI

```bash
cd app
uvicorn main:app --reload --port 8811
```
Then open **http://127.0.0.1:8811/ui/** in a browser:
1. Enter an ABHA ID, pick role `clinician`, click **Get token**.
2. Search a term (e.g. `kasa`, `prameha`, `nazla`), click **Submit for review**.
3. Switch role to `reviewer`, click **Get token** again, then **Approve** or **Reject**
   the pending item from the queue panel.
4. Click **View generated FHIR Condition** on an approved item to see the dual-coded
   resource that was produced.

## Notes on scope / what's mocked for the prototype

- **NAMASTE CSV**: `data/namaste_sample.csv` is an 8-row illustrative sample
  (Ayurveda/Siddha/Unani terms with NAMASTE, WHO-Ayurveda, TM2 and
  Biomedicine columns). The real Ministry of Ayush export has ~4,500 rows —
  the ingestion code (`terminology_builder.py`) is written to scale to that
  directly; nothing here is size-limited.
- **WHO ICD-11 API**: this sandbox has no outbound access to `who.int`, so
  `icd11_sync.py` runs in offline mode, seeding its cache from the CSV's own
  title columns. `fetch_entity_live()` is written against WHO's real OAuth2
  client-credentials + REST contract — flip `USE_LIVE=True` and supply
  `ICD_CLIENT_ID`/`ICD_CLIENT_SECRET` once you have WHO API credentials.
- **ABHA OAuth2**: `security.py` mints/verifies its own signed JWT instead of
  calling the real ABDM Gateway, so the auth flow (bearer token → role check
  → audit entry) can be demoed end-to-end without live ABHA credentials. In
  production, swap `verify_abha_token` to validate against ABDM's published
  JWKS.
- **Equivalence**: mappings use FHIR's `relatedto` equivalence rather than
  `equivalent`, reflecting WHO's own guidance that TM2 pattern/disorder
  concepts are rarely a clean 1:1 match to biomedical concepts — a human
  coder should still review flagged Bundle uploads (see `warnings` in the
  Bundle upload response).

## Compliance mapping (India's 2016 EHR Standards)

- **FHIR R4**: all resources (`CodeSystem`, `ConceptMap`, `Bundle`,
  `Condition`, `Parameters`, `ValueSet`) follow FHIR R4 shapes.
- **ISO 22600 access control**: `security.require_role()` enforces
  role-based permissions (e.g., only `clinician` role can upload Bundles).
- **ABHA-linked OAuth 2.0**: every endpoint except `/` and `/auth/demo-token`
  requires a valid bearer token.
- **Audit trail**: `security.write_audit_entry()` logs every search,
  translate, and create action with actor ABHA ID, role, timestamp, and
  consent status, readable via `GET /audit`.
- **Versioning**: `CodeSystem.version` / `ConceptMap.version` are bumped on
  every NAMASTE release ingest (`CODESYSTEM_VERSION` in
  `terminology_builder.py`).

## Directory layout

```
namaste-fhir-service/
├── app/
│   ├── main.py                 # FastAPI app, all REST/FHIR endpoints
│   ├── terminology_builder.py  # CSV -> CodeSystem + ConceptMap
│   ├── icd11_sync.py           # WHO ICD-API sync (offline-cached in this demo)
│   ├── security.py             # ABHA OAuth2 mock + audit trail
│   ├── review.py               # human review queue: submit/approve/reject
│   ├── ai_copilot.py           # AI concept extraction + candidate ranking
│   ├── safety.py               # Interaction Safety Engine + Validation Engine
│   └── static/index.html       # web UI (AI copilot, search, review queue, problem list & safety)
├── cli.py                      # search -> dual code -> Problem List demo
├── data/                       # sample CSV + generated FHIR JSON + audit log
├── requirements.txt
└── README.md
```
