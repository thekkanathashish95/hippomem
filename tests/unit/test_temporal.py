"""Event dates: encode/decode timestamps, dated memory statements, dates in synthesis."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from hippomem import temporal
from hippomem.config import MemoryConfig
from hippomem.decoder.llm_ops import DecoderLLMOps
from hippomem.memory.entity.llm_ops import EntityLLMOps
from hippomem.memory.entity.schemas import EntityExtractionResult, ExtractedEntity
from hippomem.memory.episodic.llm_ops import EpisodicLLMOps
from hippomem.memory.episodic.schemas import (
    ExtractEventUpdateResponse,
    GenerateNewEventResponse,
    MaybeAppendToEtsResponse,
)


def test_stamp_and_label():
    assert temporal.label() == ""
    assert temporal.stamp("Adopted Rex") == "Adopted Rex"  # no turn time set
    with temporal.turn_time(datetime(2023, 5, 8, 13, 56)):
        assert temporal.label() == "8 May 2023"
        assert temporal.stamp("Adopted Rex") == "[8 May 2023] Adopted Rex"
        assert temporal.stamp("[1 June 2023] Already dated") == "[1 June 2023] Already dated"
        assert temporal.stamp_all(["a", "", None]) == ["[8 May 2023] a"]
        assert "8 May 2023" in temporal.prompt_note()
    assert temporal.current() is None


def test_unstamped():
    assert temporal.unstamped("[8 May 2023] Beagle") == "Beagle"
    assert temporal.unstamped("Beagle") == "Beagle"


def test_turn_time_defaults_to_now_and_accepts_iso():
    with temporal.turn_time(None) as ts:
        assert ts.tzinfo is not None
        assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 5
    with temporal.turn_time("2023-05-08T13:56:00Z") as ts:
        assert ts == datetime(2023, 5, 8, 13, 56, tzinfo=timezone.utc)


def test_episodic_ops_date_their_output():
    llm = MagicMock()
    ops = EpisodicLLMOps(llm)
    with temporal.turn_time(datetime(2023, 5, 8)):
        llm.chat_structured.return_value = GenerateNewEventResponse(core_intent="Dog", updates=["Adopted Rex"])
        event = ops.generate_new_event("I adopted a dog", "Nice")
        assert event["updates"] == ["[8 May 2023] Adopted Rex"]
        prompt = llm.chat_structured.call_args.kwargs["messages"][1]["content"]
        assert "This turn took place on 8 May 2023" in prompt

        llm.chat_structured.return_value = ExtractEventUpdateResponse.model_validate(
            {"updates": [{"add_update": True, "update": "Rex is a beagle", "refined_core_intent": None}]}
        )
        out = ops.extract_event_update([{"core_intent": "Dog", "updates": []}], "He is a beagle", "Cute")
        assert out[0]["update"] == "[8 May 2023] Rex is a beagle"

        llm.chat_structured.return_value = MaybeAppendToEtsResponse(store=True, trace_summary="Likes walks")
        assert ops.maybe_append_to_ets("I like walks", "ok") == (True, "[8 May 2023] Likes walks")


def test_entity_facts_are_dated():
    llm = MagicMock()
    llm.chat_structured.return_value = EntityExtractionResult(entities=[ExtractedEntity(
        canonical_name="Rex", entity_type="pet", mention_type="subject", facts=["Beagle"], significant=True)])
    with temporal.turn_time(datetime(2023, 5, 8)):
        result = EntityLLMOps(llm).extract_entities("Rex is a beagle", "ok", "")
    assert result.entities[0].facts == ["[8 May 2023] Beagle"]


def test_synthesis_prompt_has_todays_date():
    ops = DecoderLLMOps(MagicMock())
    from hippomem.prompts import get_decoder_prompts

    prompts = get_decoder_prompts("synthesis")
    events = [{"event_id": "E1", "core_intent": "Dog", "updates": ["[8 May 2023] Adopted Rex"]}]
    with temporal.turn_time(datetime(2023, 6, 20)):
        text = ops._build_synthesis_prompt(events, "When did I get Rex?", prompts)
    assert "**Today's date:** 20 June 2023" in text
    assert "[8 May 2023] Adopted Rex" in text
    assert "Keep dates" in prompts["system"]


@pytest.mark.asyncio
async def test_encode_timestamp_reaches_stored_memory(tmp_path):
    from hippomem.decoder.schemas import ContinuationResult, SynthesisResponse
    from hippomem.memory.episodic.schemas import ShouldCreateNewEventResponse
    from hippomem.models.engram import Engram
    from hippomem.service import MemoryService

    def structured(messages, response_model, **kwargs):
        if response_model is ShouldCreateNewEventResponse:
            return ShouldCreateNewEventResponse(should_create=True, reason="")
        if response_model is GenerateNewEventResponse:
            return GenerateNewEventResponse(core_intent="Dog", updates=["Adopted Rex"])
        if response_model is ContinuationResult:
            return ContinuationResult(decision="SHIFT", confidence=0.9, reasoning="")
        if response_model is SynthesisResponse:
            return SynthesisResponse(synthesized_context="", events_used=[], reasoning="")
        raise ValueError("not used")

    llm = MagicMock()
    llm.chat_structured.side_effect = structured
    emb = MagicMock()
    emb.embed.return_value = [0.1] * 1536
    emb.embed_batch.side_effect = lambda texts, **k: [[0.1] * 1536 for _ in texts]
    config = MemoryConfig(db_url=f"sqlite:///{tmp_path}/m.db", vector_dir=str(tmp_path / "v"),
                          enable_entity_extraction=False, enable_self_memory=False)
    with patch("hippomem.service.LLMService", return_value=llm), \
         patch("hippomem.service.EmbeddingService", return_value=emb):
        memory = MemoryService(llm_api_key="k", llm_base_url="https://example.invalid/v1", config=config)
        await memory.setup()
        try:
            when = datetime(2023, 5, 8, 13, 56)
            r = await memory.decode("u", "I adopted a dog", timestamp=when)
            await memory.encode("u", "I adopted a dog", "Nice", decode_result=r, timestamp=when)
            await asyncio.gather(*list(memory._background_tasks), return_exceptions=True)
            db = memory._get_db()
            try:
                rows = db.query(Engram).filter(Engram.user_id == "u").all()
                updates = [u for row in rows for u in (row.updates or [])]
            finally:
                db.close()
        finally:
            await memory.close()
    assert "[8 May 2023] Adopted Rex" in updates
    assert temporal.current() is None  # turn time does not leak out of the call
