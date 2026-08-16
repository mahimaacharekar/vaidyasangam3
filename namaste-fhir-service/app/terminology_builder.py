"""
terminology_builder.py
-----------------------
Ingests the NAMASTE CSV export and produces two FHIR R4 resources:

  1. CodeSystem   - the NAMASTE vocabulary itself (Ayurveda/Siddha/Unani terms),
                     with designations for WHO's standardised Ayurveda terms.
  2. ConceptMap   - NAMASTE <-> ICD-11 TM2, and NAMASTE -> ICD-11 Biomedicine.

This mirrors deliverable (a) from the problem statement:
"Ingesting the NAMASTE CSV export and generating FHIR CodeSystem + ConceptMap."

In production, this would run as a batch/cron job whenever the Ministry of
Ayush publishes a new NAMASTE release, bumping the CodeSystem.version.
"""

import csv
import datetime
from typing import List, Dict

NAMASTE_SYSTEM_URI = "https://ayush.gov.in/fhir/CodeSystem/namaste"
WHO_AYURVEDA_SYSTEM_URI = "https://terminology.who.int/CodeSystem/ayurveda-standardised"
ICD11_TM2_SYSTEM_URI = "http://id.who.int/icd/release/11/mms"  # WHO's canonical ICD-11 URI (TM2 chapter)
ICD11_BIOMED_SYSTEM_URI = "http://id.who.int/icd/release/11/mms"

CODESYSTEM_VERSION = "2026.1"  # bump on every NAMASTE release ingest


def load_namaste_csv(path: str) -> List[Dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def build_codesystem(rows: List[Dict]) -> Dict:
    """Builds a FHIR CodeSystem resource from NAMASTE rows."""
    concepts = []
    for row in rows:
        concept = {
            "code": row["NAMC_CODE"],
            "display": row["NAMC_TERM"],
            "definition": row.get("SHORT_DEFINITION", ""),
            "designation": [
                {
                    "language": "sa" if row["SYSTEM"] == "Ayurveda" else (
                        "ta" if row["SYSTEM"] == "Siddha" else "ur"
                    ),
                    "use": {
                        "system": "http://terminology.hl7.org/CodeSystem/designation-usage",
                        "code": "display",
                    },
                    "value": row["NAMC_TERM_DIACRITICAL"],
                },
                {
                    "language": "en",
                    "use": {
                        "system": "http://terminology.hl7.org/CodeSystem/designation-usage",
                        "code": "alias",
                    },
                    "value": row["WHO_AYURVEDA_TERM_CODE"],
                },
            ],
            "property": [
                {"code": "system", "valueString": row["SYSTEM"]},
                {"code": "who-ayurveda-code", "valueCode": row["WHO_AYURVEDA_TERM_CODE"]},
            ],
        }
        concepts.append(concept)

    return {
        "resourceType": "CodeSystem",
        "id": "namaste",
        "url": NAMASTE_SYSTEM_URI,
        "version": CODESYSTEM_VERSION,
        "name": "NAMASTE",
        "title": "National AYUSH Morbidity & Standardized Terminologies Electronic (NAMASTE)",
        "status": "active",
        "experimental": False,
        "date": datetime.date.today().isoformat(),
        "publisher": "Ministry of Ayush, Government of India",
        "caseSensitive": True,
        "content": "complete",
        "count": len(concepts),
        "property": [
            {"code": "system", "type": "string", "description": "Ayurveda | Siddha | Unani"},
            {"code": "who-ayurveda-code", "type": "code",
             "description": "Linked WHO Standardised Ayurveda Terminology code"},
        ],
        "concept": concepts,
    }


def build_conceptmap(rows: List[Dict], target: str = "tm2") -> Dict:
    """
    Builds a FHIR ConceptMap: NAMASTE -> ICD-11.
    target='tm2'    -> maps to ICD-11 Chapter 26 (Traditional Medicine Module 2)
    target='biomed' -> maps to ICD-11 Biomedicine chapters
    """
    if target == "tm2":
        target_uri = ICD11_TM2_SYSTEM_URI
        code_col, title_col = "ICD11_TM2_CODE", "ICD11_TM2_TITLE"
        map_id = "namaste-to-icd11-tm2"
    else:
        target_uri = ICD11_BIOMED_SYSTEM_URI
        code_col, title_col = "ICD11_BIOMED_CODE", "ICD11_BIOMED_TITLE"
        map_id = "namaste-to-icd11-biomedicine"

    elements = []
    for row in rows:
        elements.append({
            "code": row["NAMC_CODE"],
            "display": row["NAMC_TERM"],
            "target": [{
                "code": row[code_col],
                "display": row[title_col],
                # 'relatedto' is used rather than 'equivalent' because traditional-medicine
                # disorder concepts and biomedical/TM2 concepts are rarely a 1:1 clinical match -
                # this is a WHO-recommended caution for TM2 dual coding.
                "equivalence": "relatedto",
                "comment": "Dual-coded per WHO ICD-11 TM2 double-coding guidance",
            }],
        })

    return {
        "resourceType": "ConceptMap",
        "id": map_id,
        "url": f"https://ayush.gov.in/fhir/ConceptMap/{map_id}",
        "version": CODESYSTEM_VERSION,
        "name": map_id.replace("-", "_"),
        "status": "active",
        "date": datetime.date.today().isoformat(),
        "publisher": "Ministry of Ayush, Government of India",
        "sourceUri": NAMASTE_SYSTEM_URI,
        "targetUri": target_uri,
        "group": [{
            "source": NAMASTE_SYSTEM_URI,
            "target": target_uri,
            "element": elements,
        }],
    }


if __name__ == "__main__":
    import json
    rows = load_namaste_csv("data/namaste_sample.csv")
    cs = build_codesystem(rows)
    cm_tm2 = build_conceptmap(rows, "tm2")
    cm_biomed = build_conceptmap(rows, "biomed")
    with open("data/CodeSystem_namaste.json", "w") as f:
        json.dump(cs, f, indent=2)
    with open("data/ConceptMap_namaste_tm2.json", "w") as f:
        json.dump(cm_tm2, f, indent=2)
    with open("data/ConceptMap_namaste_biomed.json", "w") as f:
        json.dump(cm_biomed, f, indent=2)
    print(f"Built CodeSystem with {cs['count']} concepts, 2 ConceptMaps.")
