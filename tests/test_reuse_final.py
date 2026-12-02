""" tests for reusing the last partial as the final """

import asyncio
from queue import Queue

import pytest

import whisperflow.streaming as st


SPEECH = b"\xff\x7f" * 800  # 50 ms at full scale
SILENCE = b"\x00\x00" * 800  # 50 ms of silence


class Recorder:  # pylint: disable=too-few-public-methods
    """a fake transcriber that counts calls and never repeats its text"""

    def __init__(self):
        """ctor"""
        self.calls = 0

    async def __call__(self, _window, **_options) -> dict:
        """return a new text on every call"""
        self.calls += 1
        return {"text": f" words {self.calls}"}


def collector() -> tuple:
    """a results list and the callback that fills it"""
    results = []

    async def collect(result: dict) -> None:
        results.append(result)

    return results, collect


@pytest.mark.asyncio
async def test_final_reuses_last_partial_after_silence():
    """with only silence after the last partial, the final is that partial"""
    transcriber, (results, collect) = Recorder(), collector()
    segment = st.Segment()
    segment.add(SPEECH)
    segment.last = {"text": " cached"}
    segment.add(SILENCE)

    await st.close_segment(transcriber, segment, collect)

    assert transcriber.calls == 0
    assert results == [
        {"is_partial": False, "data": {"text": " cached"}, "time": results[0]["time"]}
    ]


@pytest.mark.asyncio
async def test_new_speech_makes_the_last_partial_stale():
    """speech after the last partial means the final must be transcribed"""
    transcriber, (results, collect) = Recorder(), collector()
    segment = st.Segment()
    segment.add(SPEECH)
    segment.last = {"text": " cached"}
    segment.add(SPEECH)
    assert segment.last is None

    await st.close_segment(transcriber, segment, collect)

    assert transcriber.calls == 1
    assert results[-1]["data"]["text"] == " words 1"


@pytest.mark.asyncio
async def test_loop_closes_by_silence_without_another_call(monkeypatch):
    """a segment ending in silence costs no inference beyond its partials"""
    monkeypatch.setattr(st.config, "SILENCE_MS", 100)
    transcriber, (results, collect) = Recorder(), collector()
    queue, should_stop = Queue(), [False]
    queue.put(SPEECH)
    task = asyncio.create_task(st.transcribe(should_stop, queue, transcriber, collect))

    await asyncio.sleep(0.05)
    for _ in range(3):
        queue.put(SILENCE)
    await asyncio.sleep(0.05)
    should_stop[0] = True
    await task

    partials = [r for r in results if r["is_partial"]]
    finals = [r for r in results if not r["is_partial"]]
    assert partials and len(finals) == 1
    assert finals[0]["data"] == partials[-1]["data"]
    assert transcriber.calls == len(partials)
