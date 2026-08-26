"""
safety.py
---------
Deliverable: "Interaction Safety Engine" + "Validation Engine" from the
architecture diagram, sitting between candidate ranking and human review.

Interaction Safety Engine
  - Rule-based check: given a set of NAMASTE codes (e.g. everything on a
    patient's Problem List, or everything in one encounter Bundle), flags
    pairs that are clinically noteworthy when co-occurring (traditional +
    modern medicine management overlap, duplicate therapy risk, etc.)

Validation Engine
  - duplicates: same NAMASTE code appearing more than once
  - missing_info: a condition missing its TM2 or Biomedicine coding
  - ambiguous: a low-confidence AI-suggested mapping being used as-is

Both are deliberately rule-based/deterministic for the prototype - the real
system would back the interaction rules with a proper drug/condition
interaction database (e.g. a curated Ayush-Biomedicine interaction dataset),
but the function signatures here are the integration point for that swap.
"""

from itertools import combinations
from typing import List, Dict

# code_a, code_b are NAMASTE codes. Order-independent (checked both ways).
INTERACTION_RULES = [
    {
        "codes": {"AAA-4.2", "AAA-2.3"},  # Prameha (diabetes) + Grahani (malabsorption)
        "severity": "moderate",
        "message": "Prameha (metabolic/diabetes) management co-occurring with Grahani "
                    "(malabsorption): oral hypoglycemic absorption may be affected. "
                    "Review dosing and monitor blood glucose more closely.",
    },
    {
        "codes": {"AAA-4.2", "AAA-1.1"},  # Prameha (diabetes) + Amlapitta (GERD/hyperacidity)
        "severity": "low",
        "message": "Prameha (metabolic/diabetes) with Amlapitta (hyperacidity): check "
                    "sugar content of antacid/OTC syrups used for the latter.",
    },
    {
        "codes": {"SID-1.4", "UNA-2.5"},  # Vatha Suronitham (gout) + Waja-ul-Mafasil (arthritic joint pain)
        "severity": "moderate",
        "message": "Two overlapping joint-pain conditions (gout-type and arthritic-type): "
                    "risk of duplicate NSAID/analgesic therapy if treated independently. "
                    "Reconcile the combined pain-management plan.",
    },
    {
        "codes": {"SID-2.9", "AAA-3.7"},  # Iraippu (asthma) + Kasa (cough)
        "severity": "low",
        "message": "Asthma-type and cough-type respiratory conditions co-occurring: "
                    "confirm bronchodilator and cough-suppressant regimens don't conflict.",
    },
]


def check_interactions(namaste_codes: List[str]) -> List[Dict]:
    """Pairwise-checks a set of NAMASTE codes against the interaction rule table."""
    warnings = []
    codes = set(namaste_codes)
    for a, b in combinations(sorted(codes), 2):
        pair = {a, b}
        for rule in INTERACTION_RULES:
            if rule["codes"] == pair:
                warnings.append({
                    "codes": sorted(pair),
                    "severity": rule["severity"],
                    "message": rule["message"],
                })
    return warnings


def validate_conditions(conditions: List[Dict]) -> Dict:
    """
    conditions: list of dicts each with at least 'namaste_code' and optionally
    'icd11_tm2', 'icd11_biomedicine', 'confidence' (if AI-sourced).
    """
    issues = {"duplicates": [], "missingInfo": [], "ambiguous": []}

    seen = {}
    for c in conditions:
        code = c.get("namaste_code")
        seen[code] = seen.get(code, 0) + 1

        if not c.get("icd11_tm2", {}).get("code") or not c.get("icd11_biomedicine", {}).get("code"):
            issues["missingInfo"].append({
                "namaste_code": code,
                "detail": "Missing TM2 or Biomedicine coding - not fully dual-coded.",
            })

        if c.get("confidence") == "low":
            issues["ambiguous"].append({
                "namaste_code": code,
                "detail": "AI-suggested mapping had low confidence - recommend clinician "
                          "verify with a direct NAMASTE term search before approval.",
            })

    for code, count in seen.items():
        if count > 1:
            issues["duplicates"].append({"namaste_code": code, "count": count})

    issues["hasIssues"] = bool(issues["duplicates"] or issues["missingInfo"] or issues["ambiguous"])
    return issues


