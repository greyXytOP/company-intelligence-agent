"""Validates AI output against the schema, the evidence and the scoring rubric."""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.ai.criteria import CRITERIA, INSUFFICIENT, fit_score, label_for
from app.utils.text import plain_style

CriterionKey = Literal["business_relevance", "company_size", "growth_signals", "technology_adoption",
                       "business_opportunities"]


class Claim(BaseModel):
    claim: str = Field(min_length=3)
    evidence_ids: list[str]


class CriterionScore(BaseModel):
    criterion: CriterionKey
    score: int = Field(ge=0, le=5)
    explanation: str


class OfferFit(BaseModel):
    score: int = Field(ge=0, le=100)
    explanation: str


class AIOutput(BaseModel):
    company_overview: str = Field(min_length=10)
    industry: str
    criteria: list[CriterionScore]
    ai_automation_fit: OfferFit
    b2b_saas_fit: OfferFit
    key_findings: list[Claim]
    potential_opportunities: list[Claim]
    missing_information: list[str]
    conflicting_information: list[str]
    qualification: Literal["High", "Medium", "Low", "Insufficient Evidence"]
    confidence_score: int = Field(ge=0, le=100)
    reasoning: str = Field(min_length=20)
    follow_up_question: str = Field(min_length=10)


class OutputRejected(Exception):
    """The answer breaks a rule. problems is fed back to the model for one correction."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def response_schema() -> dict[str, Any]:
    """JSON Schema with references inlined, which is the most widely accepted form."""
    schema = AIOutput.model_json_schema()
    definitions = schema.pop("$defs")

    def inline(node: Any) -> Any:
        if isinstance(node, list):
            return [inline(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return inline(definitions[node["$ref"].rsplit("/", 1)[1]])
        return {k: inline(v) for k, v in node.items()
                if not (k == "title" and isinstance(v, str)) and k != "minLength"}

    return inline(schema)


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(text)}


def _claim_problem(claim: Claim, evidence: dict[str, str]) -> str | None:
    cited = [i for i in claim.evidence_ids if i in evidence]
    if not cited:
        return f"No valid evidence id is cited for: {claim.claim}"
    known = _numbers(" ".join(evidence[i] for i in cited))
    unsupported = {n for n in _numbers(claim.claim) if len(n) > 1} - known
    if unsupported:
        return f"Numbers {', '.join(sorted(unsupported))} are not in the cited evidence for: {claim.claim}"
    return None


def parse_output(raw: str, evidence: dict[str, str], *, final: bool) -> tuple[AIOutput, float | None]:
    """Check an answer and return it with the fit score calculated by this application.

    While final is False any problem raises OutputRejected so that the model can correct itself.
    When final is True, unsupported claims are removed and the rubric decides the label.
    """
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    try:
        output = AIOutput.model_validate_json(text)
    except ValidationError as exc:
        raise OutputRejected([f"{'.'.join(map(str, e['loc'])) or 'answer'}: {e['msg']}"
                              for e in exc.errors()[:8]]) from exc

    scores = {c.criterion: c.score for c in output.criteria}
    if len(output.criteria) != len(CRITERIA) or len(scores) != len(CRITERIA):
        raise OutputRejected(["criteria must contain each of the five criteria exactly once"])

    problems = []
    for name in ("key_findings", "potential_opportunities"):
        kept = []
        for claim in getattr(output, name):
            problem = _claim_problem(claim, evidence)
            if problem:
                problems.append(problem)
                continue
            claim.evidence_ids = [i for i in dict.fromkeys(claim.evidence_ids) if i in evidence]
            kept.append(claim)
        setattr(output, name, kept)

    score: float | None = None
    if output.qualification != INSUFFICIENT:
        score = fit_score(scores)
        expected = label_for(score)
        if not output.key_findings and not problems:
            problems.append("At least one key finding with evidence is required")
        if output.qualification != expected:
            problems.append(f"The criteria scores add up to {score}, which means {expected}, "
                            f"but qualification is {output.qualification}")
    if problems and not final:
        raise OutputRejected(problems)

    if output.qualification != INSUFFICIENT:
        if not output.key_findings:
            raise OutputRejected(problems)
        if output.qualification != label_for(score):
            output.qualification = label_for(score)
            output.reasoning += f" The final label follows the scoring rubric (fit score {score:g} of 100)."
    try:
        return _clean(output), score
    except ValidationError as exc:
        raise OutputRejected(["Text fields must contain plain words"]) from exc


def _clean(output: AIOutput) -> AIOutput:
    """Apply the house style to every text field."""
    def walk(node: Any) -> Any:
        if isinstance(node, str):
            return plain_style(node)
        if isinstance(node, list):
            return [walk(n) for n in node]
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        return node

    return AIOutput.model_validate(walk(output.model_dump()))


def cap_confidence(confidence: int, qualification: str, source_types: set[str]) -> int:
    """Limit the stated confidence by how many independent kinds of source were available."""
    if qualification == INSUFFICIENT:
        return min(confidence, 40)
    cap = min(45 + 10 * len(source_types), 95)
    if not source_types & {"company_website", "careers_page"}:
        cap -= 15
    return min(confidence, cap)


