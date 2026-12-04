""" tests for pacing re-transcription by new audio (WF_MIN_NEW_AUDIO_MS) """

import asyncio

import pytest

import whisperflow.streaming as st
from tests import test_realtime as rt


SPEECH = rt.chunk(1000)  # 50 ms
SILENCE = rt.chunk(0)


@pytest.fixture(name="paced")
def fixture_paced(monkeypatch):
    """transcribe after 250 ms of new audio"""
    monkeypatch.setattr(st.config, "MIN_NEW_AUDIO_MS", 250)


def test_due_after_enough_new_speech(paced):  # pylint: disable=unused-argument
    """a transcription waits for 250 ms of new audio that isn't all silence"""
    segment = st.Segment()
    for _ in range(4):
        segment.add(SPEECH)
    assert not segment.is_due()  # 200 ms
    segment.add(SPEECH)
    assert segment.is_due()  # 250 ms

    segment.seen_ms = segment.audio_ms  # transcribed
    for _ in range(6):
        segment.add(SILENCE)
    assert not segment.is_due()  # 300 ms, all silence
    segment.add(SPEECH)
    assert segment.is_due()


def test_off_by_default():
    """without WF_MIN_NEW_AUDIO_MS every cycle with speech transcribes"""
    segment = st.Segment()
    segment.add(SPEECH)
    segment.seen_ms = segment.audio_ms
    assert segment.is_due()


@pytest.mark.asyncio
async def test_real_time_sentence_takes_fewer_calls(
    paced,
):  # pylint: disable=unused-argument
    """paced, a real-time sentence is still one final, in far fewer calls"""
    finals, calls = [], []

    async def model(window: list, **options) -> dict:
        calls.append(len(window))
        return await rt.model(window, **options)

    async def collect(result: dict) -> None:
        if not result["is_partial"]:
            finals.append(result["data"]["text"])

    session = st.TranscribeSession(model, collect)
    for audio in rt.sentence():
        session.add_chunk(audio)
        await asyncio.sleep(rt.CHUNK_S)
    await session.flush()
    await session.stop()

    assert finals == [" " + " ".join(rt.WORDS)]
    speech_ms = len(rt.WORDS) * rt.CHUNKS_PER_WORD * rt.CHUNK_S * 1000
    assert len(calls) <= speech_ms / 250 + 1  # none for the trailing silence
