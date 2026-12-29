"""The qualification framework.

A company is scored as a prospective customer for two offers:
1. AI and workflow automation services.
2. B2B SaaS (business software) in general.
"""

from dataclasses import dataclass

HIGH, MEDIUM, LOW, INSUFFICIENT = "High", "Medium", "Low", "Insufficient Evidence"
HIGH_THRESHOLD = 70
MEDIUM_THRESHOLD = 45


@dataclass(frozen=True)
class Criterion:
    key: str
    weight: int
    question: str
    zero: str
    five: str


CRITERIA = (
    Criterion("business_relevance", 25,
              "Does the company run processes that AI automation or business software typically improves?",
              "No operational process is visible, for example a personal site",
              "Core business depends on high volume, repeatable workflows such as support, logistics or claims"),
    Criterion("company_size", 15,
              "Is the operation large enough to need and pay for these solutions?",
              "Single person or dormant business",
              "Hundreds of staff or more, or operations across many sites or countries"),
    Criterion("growth_signals", 15,
              "Is the company expanding through hiring, new markets, launches or funding?",
              "Clear contraction or closure",
              "Several recent and independent signs of expansion"),
    Criterion("technology_adoption", 15,
              "Does it already use modern software that shows willingness and ability to adopt more?",
              "No digital tooling is visible",
              "Several business tools detected, or an explicit digital programme"),
    Criterion("business_opportunities", 30,
              "Can specific, evidence backed automation or software opportunities be named?",
              "No opportunity can be named from the evidence",
              "Three or more specific opportunities, each tied to evidence"),
)


def fit_score(scores: dict[str, int]) -> float:
    """Weighted score from 0 to 100. Each criterion is scored from 0 to 5."""
    return round(sum(c.weight * scores[c.key] / 5 for c in CRITERIA), 1)


def label_for(score: float) -> str:
    if score >= HIGH_THRESHOLD:
        return HIGH
    return MEDIUM if score >= MEDIUM_THRESHOLD else LOW
