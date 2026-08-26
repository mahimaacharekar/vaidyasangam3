"""
ai_copilot.py
-------------
Deliverable: "AI Clinical Copilot" layer from the architecture diagram -
medical concept extraction, semantic search, synonym detection, and
candidate generation with ranking + confidence scores + explainability.

A clinician types free-text ("burning in stomach after meals", "excessive
thirst and urination") instead of the exact NAMASTE term, and this module
returns the top-N ranked NAMASTE concepts (each already dual-coded with
TM2 + Biomedicine), a confidence score, and *why* it matched.

Approach (deliberately lightweight for a prototype - no external model
calls, runs fully offline):
  1. Build a small text corpus: one "document" per NAMASTE concept =
     NAMASTE term + short definition + a hand-curated synonym list of
     common clinical phrasings (the "synonym detection" piece).
  2. TF-IDF vectorize the corpus + the query, rank by cosine similarity
     (the "semantic search" piece - bag-of-words semantic overlap rather
     than exact substring match).
  3. Return top-N matches with a 0-1 similarity score, a human-readable
     confidence bucket, and the overlapping keywords that drove the match
     (the "explainable AI" piece - *why this mapping*).

Swap-in point for production: replace the TfidfVectorizer/cosine_similarity
block with a real embedding model (e.g. a clinical sentence-transformer)
without changing the public rank_candidates() signature.
"""

import os
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.terminology_builder import load_namaste_csv

CSV_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "namaste_sample.csv")

# Hand-curated synonym expansion: common clinical/lay phrasings mapped to
# each NAMASTE code's corpus document. This is what lets "acid reflux after
# meals" surface Amlapitta even though the word "Amlapitta" never appears
# in the query - a small stand-in for a real synonym/terminology service.
SYNONYMS = {
    "AAA-1.1": ["acid reflux", "heartburn", "hyperacidity", "sour belching", "GERD symptoms", "burning stomach"],
    "AAA-2.3": ["poor digestion", "malabsorption", "irritable bowel", "bloating after food", "weak digestive fire"],
    "AAA-3.7": ["persistent cough", "dry cough", "chest congestion cough", "coughing fits"],
    "AAA-4.2": ["excessive urination", "excessive thirst", "frequent urination", "high blood sugar", "diabetes symptoms"],
    "SID-1.4": ["joint swelling", "gout attack", "big toe pain", "uric acid joint pain"],
    "SID-2.9": ["breathlessness", "wheezing", "asthma attack", "difficulty breathing"],
    "UNA-1.2": ["common cold", "runny nose", "nasal congestion", "sneezing catarrh"],
    "UNA-2.5": ["joint pain", "arthritis pain", "painful joints", "stiffness in joints"],
}


class ConceptRanker:
    def __init__(self, csv_path: str = CSV_PATH):
        self.rows = load_namaste_csv(csv_path)
        self.docs = []
        self.by_index = {}
        for i, row in enumerate(self.rows):
            synonyms = " ".join(SYNONYMS.get(row["NAMC_CODE"], []))
            doc = " ".join([
                row["NAMC_TERM"], row["SHORT_DEFINITION"], row["SYSTEM"], synonyms,
            ])
            self.docs.append(doc)
            self.by_index[i] = row

        self.vectorizer = TfidfVectorizer(stop_words="english")
        self.doc_matrix = self.vectorizer.fit_transform(self.docs)

    def _explain(self, query: str, doc_index: int) -> list:
        """Returns overlapping meaningful tokens between query and the matched doc,
        used as the 'why this mapping' explanation."""
        query_tokens = set(self.vectorizer.build_analyzer()(query))
        doc_tokens = set(self.vectorizer.build_analyzer()(self.docs[doc_index]))
        return sorted(query_tokens & doc_tokens)

    @staticmethod
    def _confidence_label(score: float) -> str:
        if score >= 0.45:
            return "high"
        if score >= 0.2:
            return "medium"
        return "low"

    def rank_candidates(self, query: str, top_n: int = 3) -> list:
        query_vec = self.vectorizer.transform([query])
        sims = cosine_similarity(query_vec, self.doc_matrix)[0]
        ranked_idx = sims.argsort()[::-1][:top_n]

        results = []
        for idx in ranked_idx:
            score = float(sims[idx])
            if score <= 0:
                continue  # no meaningful overlap at all - don't suggest noise
            row = self.by_index[idx]
            results.append({
                "namaste_code": row["NAMC_CODE"],
                "namaste_term": row["NAMC_TERM"],
                "system": row["SYSTEM"],
                "who_ayurveda_code": row["WHO_AYURVEDA_TERM_CODE"],
                "icd11_tm2": {"code": row["ICD11_TM2_CODE"], "display": row["ICD11_TM2_TITLE"]},
                "icd11_biomedicine": {"code": row["ICD11_BIOMED_CODE"], "display": row["ICD11_BIOMED_TITLE"]},
                "similarityScore": round(score, 4),
                "confidence": self._confidence_label(score),
                "matchedKeywords": self._explain(query, idx),
            })
        return results


_ranker = None


def get_ranker() -> ConceptRanker:
    global _ranker
    if _ranker is None:
        _ranker = ConceptRanker()
    return _ranker


if __name__ == "__main__":
    ranker = get_ranker()
    for q in ["burning sensation in stomach after eating", "excessive thirst and frequent urination",
              "joint pain and stiffness", "runny nose and sneezing"]:
        print(f"\nQuery: {q!r}")
        for c in ranker.rank_candidates(q):
            print(f"  {c['confidence']:>6} ({c['similarityScore']:.3f})  {c['namaste_term']:<15} "
                  f"-> TM2 {c['icd11_tm2']['code']}, Biomed {c['icd11_biomedicine']['code']}  "
                  f"[matched: {', '.join(c['matchedKeywords'])}]")
