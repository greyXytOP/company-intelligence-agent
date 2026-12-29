"""Sends evidence to the Gemini API and turns the answer into a validated verdict."""

import re
import time
from collections.abc import Sequence
from typing import Protocol

import httpx

from app.ai.criteria import INSUFFICIENT
from app.ai.output_validator import AIOutput, OutputRejected, cap_confidence, parse_output, response_schema
from app.ai.prompts import SYSTEM_PROMPT, build_prompt, build_repair_prompt
from app.database.models import AIVerdict, Company, ResearchSignal
from app.research.types import Signal
from app.utils.logger import get_logger
from app.utils.retry import RetryableError, with_retry
from app.utils.text import truncate

log = get_logger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
MODEL_REST_SECONDS = 900
MAX_EVIDENCE_CHARS = 48_000
MIN_EVIDENCE_CHARS = 400
DESCRIPTIVE = {"company_overview", "products_services", "company_profile", "business_model", "target_customers"}


class AIError(Exception):
    """No model produced a usable verdict."""


class TextModel(Protocol):
    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        """Return (answer, model name)."""


class ModelUnavailable(Exception):
    """This model cannot serve the request, the next one should be tried."""


class GeminiClient:
    def __init__(self, api_key: str, models: list[str], *, timeout: float = 120, attempts: int = 3,
                 transport: httpx.BaseTransport | None = None, sleep=None):
        self._key, self._models, self._attempts = api_key, models, attempts
        self._client = httpx.Client(timeout=timeout, transport=transport)
        self._retry_options = {"sleep": sleep} if sleep else {}
        self._resting: dict[str, float] = {}

    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        if not self._key:
            raise AIError("GEMINI_API_KEY is not set")
        reasons = []
        # A model that just failed is tried last for a while, so that every company does not wait for it again.
        now = time.monotonic()
        order = sorted(self._models, key=lambda m: self._resting.get(m, 0) > now)
        for model in order:
            try:
                answer = with_retry(lambda m=model: self._call(m, system, prompt), attempts=self._attempts,
                                    base_delay=5, max_delay=65, label=f"Gemini {model}", **self._retry_options)
                return answer, model
            except (RetryableError, ModelUnavailable) as exc:
                log.warning("Model %s is unavailable: %s", model, exc)
                reasons.append(f"{model}: {exc}")
                self._resting[model] = time.monotonic() + MODEL_REST_SECONDS
        raise AIError("No Gemini model was available. " + " | ".join(reasons))

    def _call(self, model: str, system: str, prompt: str) -> str:
        body = {
            "model": model,
            "system_instruction": system,
            "input": prompt,
            "store": False,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": response_schema()},
            "generation_config": {"thinking_level": "low"},
        }
        try:
            response = self._client.post(API_URL, json=body, headers={"x-goog-api-key": self._key})
        except httpx.TransportError as exc:
            raise RetryableError(f"{type(exc).__name__} while calling the Gemini API") from exc
        if response.status_code == 200:
            return self._answer(response.json())
        message = self._error_message(response)
        if response.status_code == 429 and re.search(r"per ?day", message, re.I):
            raise ModelUnavailable(f"daily quota used up: {message}")
        if response.status_code in (408, 429) or response.status_code >= 500:
            raise RetryableError(f"HTTP {response.status_code}: {message}", self._retry_after(response))
        if response.status_code == 404:
            raise ModelUnavailable(message)
        raise AIError(f"The Gemini API rejected the request (HTTP {response.status_code}): {message}")

    @staticmethod
    def _answer(data: dict) -> str:
        parts = [part.get("text", "") for step in data.get("steps", []) if step.get("type") == "model_output"
                 for part in step.get("content", []) if part.get("type", "text") == "text"]
        text = "".join(parts)
        if not text.strip():
            raise RetryableError(f"The Gemini API returned no text (status {data.get('status')})")
        return text

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        try:
            return truncate(str(response.json()["error"]["message"]), 400)
        except (ValueError, KeyError, TypeError):
            return truncate(response.text, 200)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        header = response.headers.get("retry-after", "")
        if header.isdigit():
            return float(header)
        match = re.search(r"retry in ([\d.]+)s", response.text) or re.search(
            r'"retryDelay":\s*"([\d.]+)s"', response.text)
        return float(match.group(1)) + 1 if match else None


def evidence_gap(signals: Sequence[ResearchSignal | Signal]) -> str | None:
    """Explain why the evidence is too thin for a verdict, or return None when it is enough."""
    if not signals:
        return "No public information could be collected about this company."
    described = [s for s in signals if s.signal_type in DESCRIPTIVE]
    if not described:
        return "The sources found do not describe what the company does."
    if sum(len(s.content) for s in described) < MIN_EVIDENCE_CHARS and len(signals) < 4:
        return "Only a few lines of public information were found, which is not enough for a fair score."
    return None


class QualificationEngine:
    def __init__(self, model: TextModel):
        self._model = model

    def qualify(self, company: Company, signals: Sequence[ResearchSignal], run_id: int) -> AIVerdict:
        gap = evidence_gap(signals)
        if gap:
            return self._insufficient(company, signals, run_id, gap)

        numbered = self._number(signals)
        texts = {key: f"{s.content} {s.source_name}" for key, s in numbered.items()}
        prompt = build_prompt(
            {"name": company.name, "website": company.website, "industry": company.industry,
             "location": company.location},
            [{"id": key, "type": s.signal_type, "source": s.source_name, "source_type": s.source_type,
              "url": truncate(s.source_url, 200), "collected_at": s.collected_at.date().isoformat(),
              "content": s.content} for key, s in numbered.items()],
        )
        answer, model = self._model.generate(SYSTEM_PROMPT, prompt)
        try:
            output, score = parse_output(answer, texts, final=False)
        except OutputRejected as exc:
            log.info("Answer for %s needs a correction: %s", company.name, exc)
            answer, model = self._model.generate(
                SYSTEM_PROMPT, build_repair_prompt(prompt, answer, exc.problems))
            try:
                output, score = parse_output(answer, texts, final=True)
            except OutputRejected as final:
                raise AIError(f"The AI answer failed validation twice: {final}") from final
        return self._verdict(company, run_id, output, score, numbered, model)

    @staticmethod
    def _number(signals: Sequence[ResearchSignal]) -> dict[str, ResearchSignal]:
        numbered, used = {}, 0
        for index, signal in enumerate(signals, start=1):
            used += len(signal.content)
            if used > MAX_EVIDENCE_CHARS:
                log.info("Evidence limit reached, %d signals left out", len(signals) - index + 1)
                break
            numbered[f"S{index}"] = signal
        return numbered

    @staticmethod
    def _verdict(company: Company, run_id: int, output: AIOutput, score: float | None,
                 numbered: dict[str, ResearchSignal], model: str) -> AIVerdict:
        details = output.model_dump()
        evidence = []
        for name in ("key_findings", "potential_opportunities"):
            for item in details[name]:
                for key in item["evidence_ids"]:
                    signal = numbered[key]
                    evidence.append({
                        "claim": item["claim"], "signal_id": signal.id, "source": signal.source_url,
                        "source_name": signal.source_name, "source_type": signal.source_type,
                        "collected_at": signal.collected_at.isoformat(),
                    })
        details["company_name"] = company.name
        return AIVerdict(
            company_id=company.id, run_id=run_id, qualification=output.qualification, fit_score=score,
            confidence_score=cap_confidence(output.confidence_score, output.qualification,
                                            {s.source_type for s in numbered.values()}),
            reasoning=output.reasoning, supporting_evidence=evidence,
            follow_up_question=output.follow_up_question, details=details, model=model,
        )

    @staticmethod
    def _insufficient(company: Company, signals: Sequence[ResearchSignal], run_id: int, gap: str) -> AIVerdict:
        """No AI call is made: with nothing to analyse, a model could only guess."""
        return AIVerdict(
            company_id=company.id, run_id=run_id, qualification=INSUFFICIENT, fit_score=None,
            confidence_score=min(5 * len(signals), 20),
            reasoning=f"{gap} This is not a judgement that the company is unsuitable.",
            supporting_evidence=[
                {"claim": "Limited information found", "signal_id": s.id, "source": s.source_url,
                 "source_name": s.source_name, "source_type": s.source_type,
                 "collected_at": s.collected_at.isoformat()} for s in signals[:5]],
            follow_up_question=f"What does {company.name} do, who are its customers and how large is the team?",
            details={"company_name": company.name, "company_overview": "", "industry": "", "criteria": [],
                     "ai_automation_fit": None, "b2b_saas_fit": None, "key_findings": [],
                     "potential_opportunities": [],
                     "missing_information": ["Business description", "Company size", "Customers"],
                     "conflicting_information": []},
            model="none (evidence check)",
        )
