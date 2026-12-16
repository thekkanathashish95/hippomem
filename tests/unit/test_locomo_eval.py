"""Offline tests for the LoCoMo harness in evals/locomo (no network, no API key)."""
import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from evals.locomo import dataset as ds
from evals.locomo import run_locomo, scoring

RAW = [
    {
        "sample_id": "conv-x",
        "conversation": {
            "speaker_a": "Ann",
            "speaker_b": "Bo",
            "session_1_date_time": "1:56 pm on 8 May, 2023",
            "session_1": [
                {"speaker": "Ann", "dia_id": "D1:1", "text": "I adopted a dog called Rex."},
                {"speaker": "Bo", "dia_id": "D1:2", "text": "Nice!", "blip_caption": "a dog on a sofa"},
                {"speaker": "Ann", "dia_id": "D1:3", "text": "He is a beagle."},
            ],
            "session_2_date_time": "10:00 am on 20 June, 2023",
            "session_2": [
                {"speaker": "Bo", "dia_id": "D2:1", "text": "I started pottery classes."},
                {"speaker": "Ann", "dia_id": "D2:2", "text": "Fun."},
            ],
        },
        "qa": [
            {"question": "What is Ann's dog called?", "answer": "Rex", "category": 4, "evidence": ["D1:1"]},
            {"question": "When did Bo start pottery?", "answer": "June 2023", "category": 2},
            {"question": "Trick question?", "adversarial_answer": "n/a", "category": 5},
        ],
    }
]


def test_parse_and_pairs():
    convs = ds.parse(RAW)
    conv = convs[0]
    assert conv.turn_count == 5
    pairs = ds.build_pairs(conv)
    # session 1 has 3 turns -> 2 pairs (last one padded), session 2 -> 1 pair
    assert len(pairs) == 3
    assert pairs[0].user_message == "Ann: I adopted a dog called Rex."
    assert pairs[0].timestamp == datetime(2023, 5, 8, 13, 56)
    assert pairs[2].timestamp == datetime(2023, 6, 20, 10, 0)
    assert ds.last_session_date(conv) == datetime(2023, 6, 20, 10, 0)
    texted = ds.build_pairs(conv, date_in_text=True)
    assert texted[0].user_message == "[1:56 pm on 8 May, 2023] Ann: I adopted a dog called Rex."
    assert "[shares a photo: a dog on a sofa]" in pairs[0].assistant_response
    assert pairs[1].assistant_response == ds.NO_REPLY
    assert pairs[2].session_index == 2
    qs = ds.questions_for(conv, ds.DEFAULT_CATEGORIES)
    assert [q.category for q in qs] == [4, 2]
    assert "=== Session 2 (10:00 am on 20 June, 2023) ===" in ds.transcript(conv)


def test_select():
    convs = ds.parse(RAW)
    assert ds.select(convs, "conv-x")[0].conv_id == "conv-x"
    with pytest.raises(SystemExit):
        ds.select(convs, "conv-missing")


def test_f1_and_judge_parsing():
    assert scoring.token_f1("Rex", "rex.") == 1.0
    assert scoring.token_f1("the dog Rex", "Rex") == pytest.approx(2 / 3)
    assert scoring.token_f1("", "Rex") == 0.0
    assert scoring.parse_judge('{"reasoning": "same", "label": "CORRECT"}') is True
    assert scoring.parse_judge('```json\n{"label": "WRONG"}\n```') is False
    assert scoring.parse_judge("garbage") is None


def _fake_structured(messages, response_model, **kwargs):
    from hippomem.decoder.schemas import ContinuationResult, SynthesisResponse
    from hippomem.memory.episodic.schemas import GenerateNewEventResponse, ShouldCreateNewEventResponse

    if response_model is ShouldCreateNewEventResponse:
        return ShouldCreateNewEventResponse(should_create=True, reason="test")
    if response_model is GenerateNewEventResponse:
        return GenerateNewEventResponse(core_intent="Ann's dog", updates=["Ann adopted a beagle called Rex"])
    if response_model is ContinuationResult:
        return ContinuationResult(decision="SHIFT", confidence=0.9, reasoning="")
    if response_model is SynthesisResponse:
        return SynthesisResponse(synthesized_context="Ann adopted a beagle called Rex.", events_used=[], reasoning="")
    raise ValueError("not faked")  # hippomem logs and carries on


def test_end_to_end_offline(tmp_path, monkeypatch):
    data = tmp_path / "locomo10.json"
    data.write_text(json.dumps(RAW))
    monkeypatch.setattr(run_locomo, "DATA_PATH", data)
    monkeypatch.setattr(run_locomo, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    llm = MagicMock()
    llm.chat_structured.side_effect = _fake_structured
    emb = MagicMock()
    emb.embed.return_value = [0.1] * 1536
    emb.embed_batch.side_effect = lambda texts, **k: [[0.1] * 1536 for _ in texts]

    def fake_complete(self, system, user, max_tokens=200):
        usage = {"prompt_tokens": 100, "completion_tokens": 5, "cost": 0.0001}
        self.usage.add(usage)
        if system == scoring.JUDGE_SYSTEM:
            ok = "Rex" in user.split("Generated answer:")[1]
            return ('{"label": "CORRECT"}' if ok else '{"label": "WRONG"}'), usage
        return "Rex", usage

    with patch("hippomem.service.LLMService", return_value=llm), \
         patch("hippomem.service.EmbeddingService", return_value=emb), \
         patch.object(scoring.ChatClient, "complete_full", fake_complete):
        rc = run_locomo.main(["run", "--run", "t", "--convs", "conv-x", "--workers", "2"])
    assert rc == 0
    rdir = tmp_path / "runs" / "t"
    assert json.loads((rdir / "conv-x" / "progress.json").read_text())["pairs_done"] == 3
    judged = run_locomo.read_jsonl(rdir / "judged_hippomem.jsonl")
    assert len(judged) == 2
    assert {r["judge"] for r in judged} == {True}
    # Everything needed to inspect a question later is saved with it.
    row = judged[0]
    assert "beagle called Rex" in row["context"]
    assert row["judge_raw"] and row["answer_usage"]["prompt_tokens"] == 100
    assert "used_engram_ids" in row and "decode_reasoning" in row
    assert len(run_locomo.read_jsonl(rdir / "judged_full-context.jsonl")) == 2
    report = (rdir / "report.md").read_text()
    assert "single-hop" in report and "temporal" in report and "**overall**" in report

    # A second run resumes: nothing is re-ingested or re-answered.
    with patch("hippomem.service.LLMService", return_value=llm), \
         patch("hippomem.service.EmbeddingService", return_value=emb), \
         patch.object(scoring.ChatClient, "complete_full", fake_complete):
        run_locomo.main(["run", "--run", "t", "--convs", "conv-x"])
    assert len(run_locomo.read_jsonl(rdir / "answers_hippomem.jsonl")) == 2


def test_repair_reanswers_empty_from_saved_context(tmp_path, monkeypatch):
    data = tmp_path / "locomo10.json"
    data.write_text(json.dumps(RAW))
    monkeypatch.setattr(run_locomo, "DATA_PATH", data)
    monkeypatch.setattr(run_locomo, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    rdir = tmp_path / "runs" / "r"
    rdir.mkdir(parents=True)
    (rdir / "config.json").write_text(json.dumps({"convs": ["conv-x"]}))
    base = {"conv_id": "conv-x", "category": 4, "question": "What is Ann's dog called?", "gold": "Rex"}
    run_locomo.write_jsonl(rdir / "answers_hippomem.jsonl", [
        {**base, "qid": "a", "prediction": "", "context": "Ann has a beagle called Rex."},
        {**base, "qid": "b", "prediction": "Rex", "context": "Ann has a beagle called Rex."},
    ])
    run_locomo.write_jsonl(rdir / "judged_hippomem.jsonl", [
        {**base, "qid": "a", "prediction": "", "judge": False, "f1": 0.0},
        {**base, "qid": "b", "prediction": "Rex", "judge": True, "f1": 1.0},
    ])
    seen = []

    def fake_complete(self, system, user, max_tokens=2000):
        seen.append(user)
        if system == scoring.JUDGE_SYSTEM:
            return '{"label": "CORRECT"}', {}
        return "Rex", {}

    with patch.object(scoring.ChatClient, "complete_full", fake_complete):
        assert run_locomo.main(["repair", "--run", "r"]) == 0
    answers = {r["qid"]: r for r in run_locomo.read_jsonl(rdir / "answers_hippomem.jsonl")}
    assert answers["a"]["prediction"] == "Rex" and answers["a"]["repaired"]
    assert any("beagle called Rex" in u for u in seen)  # used the saved context, no decode
    judged = {r["qid"]: r for r in run_locomo.read_jsonl(rdir / "judged_hippomem.jsonl")}
    assert judged["a"]["judge"] is True and judged["b"]["judge"] is True
