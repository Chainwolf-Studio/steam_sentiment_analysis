"""Conservative, auditable screening of the supplied AI disclosure text.

These are reproducible screening rules, not human-validated labels or an AI detector.
Only `included` rows may be sent to the enrichment network collector.
"""
import re

VERSION = "2026-11-29.2"
TARGET = re.compile(
    r"\b(?:marketing|promotional?|promotions?|advertis\w*|press\s*kits?|"
    r"store\s*(?:page|front|assets?|art\w*)|capsule\s*(?:art|image\w*|graphic\w*)?|"
    r"key\s*art|cover\s*(?:art|image\w*)|banners?|trailers?|social\s*media)\b", re.I)
NEGATIVE = re.compile(
    r"\b(?:no|never|without)\s+(?:\w+[\s-]+){0,5}(?:ai|artificial intelligence|generative)|"
    r"\b(?:do(?:es)?\s+not|don['’]t|doesn['’]t|not)\s+(?:\w+[\s-]+){0,5}"
    r"(?:use|used|contain|include|created|generated|employ)|"
    r"\b(?:ai[- ]free|entirely\s+hand[- ](?:drawn|made)|no\s+ai)\b", re.I)
CONDITIONAL = re.compile(r"\b(?:might|may|plan\s+to|planning\s+to|if\s+we|"
                         r"no\s+longer|replaced|removed|previously|formerly)\b", re.I)
NEGATED_SCOPE = re.compile(r"\b(?:not|never)\s+(?:used\s+(?:in|for)\s+)?"
                           r"(?:marketing|promotion\w*|advertis\w*|store\s*page)\b|"
                           r"\b(?:marketing(?:\s+(?:art|materials?|assets?|content))?|promotional?\s+(?:art|materials?))\s+"
                           r"(?:is|are|was|were)\s+(?:entirely\s+)?(?:human|hand|manually)", re.I)
EXACT_DENIAL = re.compile(r"\bAI\s+(?:is|was)\s+(?:not|never)\s+used\s+(?:for|in)\s+"
                          r"(?:marketing|promotion\w*|advertis\w*)\b|"
                          r"\bmarketing\s+materials\s+are\s+(?:entirely\s+)?human\b", re.I)
UNAMBIGUOUS_TARGET = re.compile(r"\b(?:marketing|promotional?|promotions?|advertis\w*|press\s*kits?|"
                               r"store\s*(?:page|front|assets?|art\w*)|capsule|key\s*art|trailers?|social\s*media)\b", re.I)


def classify(text):
    text = str(text or "").replace("\\n", "\n").strip()
    if not text:
        return {"selection_status": "missing", "selection_reason": "empty_disclosure",
                "selection_evidence": "", "screening_version": VERSION}
    clauses = re.split(r"(?:[.!?;\n]+|,\s*(?=but\b|not\b|without\b)|\bhowever\b|\bbut\b)", text,
                       flags=re.I)
    hits = [s.strip() for s in clauses if TARGET.search(s)]
    result = {"selection_status": "not_candidate", "selection_reason": "no_marketing_term",
              "selection_evidence": "", "screening_version": VERSION}
    if not hits:
        return result
    neg = [s for s in hits if NEGATIVE.search(s) or NEGATED_SCOPE.search(s)]
    uncertain = [s for s in hits if CONDITIONAL.search(s)]
    positive = [s for s in hits if s not in neg and s not in uncertain]
    # Do not override a denial with a later bare mention of the same scope.
    if neg:
        # "no AI in-game, only marketing" must not be labeled a marketing denial.
        status = "excluded_negative" if not positive and not uncertain and all(EXACT_DENIAL.search(s) for s in hits) else "review"
        reason = "mixed_or_negated_scope" if status == "review" else "marketing_use_denied"
    elif uncertain:
        status, reason = "review", "conditional_or_changed_use"
    elif not any(UNAMBIGUOUS_TARGET.search(s) for s in hits):
        status, reason = "review", "cover_or_banner_scope_unclear"
    else:
        status, reason = "included", "affirmative_scope_in_ai_disclosure"
    result.update(selection_status=status, selection_reason=reason,
                  selection_evidence=" | ".join(hits))
    return result
