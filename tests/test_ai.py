import json

import httpx
import pytest

from app.ai.criteria import CRITERIA, fit_score, label_for
from app.ai.output_validator import OutputRejected, cap_confidence, parse_output, response_schema
from app.ai.qualification import AIError, GeminiClient, QualificationEngine
from app.database.models import Company, ResearchSignal
from tests.conftest import FakeModel, answer, signals

EVIDENCE = {"S1": "Acme employs 1,200 people", "S2": "Hiring support agents"}


def test_rubric_adds_up():
    assert sum(c.weight for c in CRITERIA) == 100
    assert fit_score({c.key: 5 for c in CRITERIA}) == 100
    assert [label_for(s) for s in (70, 69.9, 45, 44.9)] == ["High", "Medium", "Medium", "Low"]


def test_schema_has_no_references():
    text = json.dumps(response_schema())
    assert "$ref" not in text and "$defs" not in text
    assert "criteria" in response_schema()["required"]


def test_valid_answer_passes():
    output, score = parse_output(answer(), EVIDENCE, final=False)
    assert (output.qualification, score) == ("High", 76)


@pytest.mark.parametrize(("changes", "problem"), [
    ({"key_findings": [{"claim": "Has offices", "evidence_ids": ["S99"]}]}, "No valid evidence"),
    ({"key_findings": [{"claim": "Employs 5,000 people", "evidence_ids": ["S1"]}]}, "5000"),
    ({"key_findings": []}, "At least one key finding"),
    ({"qualification": "Low"}, "which means High"),
    ({"criteria": []}, "each of the five criteria"),
    ({"confidence_score": 140}, "confidence_score"),
])
def test_bad_answers_are_rejected(changes, problem):
    with pytest.raises(OutputRejected, match=problem):
        parse_output(answer(**changes), EVIDENCE, final=False)


def test_final_pass_drops_unsupported_claims_and_applies_the_rubric():
    raw = answer(qualification="Medium", key_findings=[
        {"claim": "Employs 1,200 people", "evidence_ids": ["S1", "S77"]},
        {"claim": "Won 45 awards", "evidence_ids": ["S1"]}])
    output, _score = parse_output(raw, EVIDENCE, final=True)
    assert output.qualification == "High"
    assert [(f.claim, f.evidence_ids) for f in output.key_findings] == [("Employs 1,200 people", ["S1"])]


def test_confidence_is_capped_by_source_variety():
    assert cap_confidence(99, "High", {"company_website"}) == 55
    assert cap_confidence(99, "High", {"news"}) == 40
    assert cap_confidence(60, "High", {"company_website", "news", "careers_page"}) == 60
    assert cap_confidence(90, "Insufficient Evidence", {"company_website"}) == 40


def company():
    return Company(id=1, name="Acme", website="https://acme.com/", industry="", location="")


def stored(items):
    return [ResearchSignal(id=i, company_id=1, **s.as_record()) for i, s in enumerate(items, start=10)]


def test_engine_links_claims_to_sources():
    verdict = QualificationEngine(FakeModel(answer())).qualify(company(), stored(signals()), 1)
    first = verdict.supporting_evidence[0]
    assert first["source"] == "https://acme.com/about" and first["signal_id"] == 10
    assert verdict.confidence_score == 75


def test_engine_asks_for_one_correction():
    model = FakeModel(answer(qualification="Low"), answer())
    assert QualificationEngine(model).qualify(company(), stored(signals()), 1).qualification == "High"
    assert "Problems to fix" in model.prompts[1]


def test_engine_fails_after_two_bad_answers():
    with pytest.raises(AIError, match="twice"):
        QualificationEngine(FakeModel("not json")).qualify(company(), stored(signals()), 1)


def test_thin_evidence_is_insufficient_without_an_ai_call():
    model = FakeModel(answer())
    for items in ([], signals()[2:]):
        verdict = QualificationEngine(model).qualify(company(), stored(items), 1)
        assert verdict.qualification == "Insufficient Evidence"
        assert "not a judgement" in verdict.reasoning
    assert model.prompts == []


def reply(text="{}"):
    return httpx.Response(200, json={"status": "completed", "steps": [
        {"type": "thought"}, {"type": "model_output", "content": [{"type": "text", "text": text}]}]})


def gemini(handler, waits=None):
    waits = [] if waits is None else waits
    return GeminiClient("key", ["first", "second"], transport=httpx.MockTransport(handler), attempts=2,
                        sleep=waits.append)


def test_gemini_waits_on_rate_limit_then_succeeds():
    replies, waits = [httpx.Response(429, json={"error": {"message": "Please retry in 12.5s."}}), reply("ok")], []
    assert gemini(lambda _r: replies.pop(0), waits).generate("s", "p") == ("ok", "first")
    assert waits[0] >= 13.5


def test_gemini_moves_to_the_next_model():
    def handler(request):
        if json.loads(request.content)["model"] == "first":
            return httpx.Response(429, json={"error": {"message": "Quota exceeded: requests per day"}})
        return reply("ok")

    waits, asked = [], []
    client = gemini(lambda r: asked.append(json.loads(r.content)["model"]) or handler(r), waits)
    assert client.generate("s", "p") == ("ok", "second")
    assert waits == []
    client.generate("s", "p")
    assert asked == ["first", "second", "second"]


def test_gemini_reports_a_bad_key():
    with pytest.raises(AIError, match="API key not valid"):
        gemini(lambda _r: httpx.Response(400, json={"error": {"message": "API key not valid"}})).generate("s", "p")
