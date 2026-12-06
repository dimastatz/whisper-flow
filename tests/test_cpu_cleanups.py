""" tests for the event-driven loop and the running window duration """

import time
import asyncio
from queue import Queue

import pytest

import whisperflow.streaming as st

SPEECH = b"\xff\x7f" * 800  # 50 ms at full scale
SILENCE = b"\x00\x00" * 800  # 50 ms of silence


def window_sum(segment: st.Segment) -> float:
    """the window's duration, summed the slow way"""
    return sum(st.duration_ms(chunk) for chunk in segment.window)


def words_result(names: list, step: float = 0.05) -> dict:
    """a Whisper-like result with one word per `step` seconds"""
    words = [
        {"word": f" {name}", "start": i * step, "end": (i + 1) * step}
        for i, name in enumerate(names)
    ]
    return {"text": "".join(w["word"] for w in words), "segments": [{"words": words}]}


# --- waiting on the queue ---


@pytest.mark.asyncio
async def test_wait_returns_when_audio_arrives(monkeypatch):
    """an AudioQueue wakes the waiter on put, and the event is cleared after"""
    monkeypatch.setattr(st, "IDLE_WAIT_S", 10)
    queue = st.AudioQueue()
    asyncio.get_running_loop().call_later(0.05, queue.put_nowait, SPEECH)
    start = time.time()
    await st.wait_for_items(queue)
    assert time.time() - start < 1 and not queue.arrived.is_set()
    assert st.get_all(queue) == [SPEECH]


@pytest.mark.asyncio
async def test_wait_gives_up_after_idle_wait(monkeypatch):
    """with nothing queued, the waiter returns after IDLE_WAIT_S"""
    monkeypatch.setattr(st, "IDLE_WAIT_S", 0.01)
    await asyncio.wait_for(st.wait_for_items(st.AudioQueue()), 1)


@pytest.mark.asyncio
async def test_plain_queue_is_polled():
    """a queue without an event falls back to a 10 ms poll"""
    await asyncio.wait_for(st.wait_for_items(Queue()), 1)


@pytest.mark.asyncio
async def test_idle_session_sleeps_and_stops_promptly(monkeypatch):
    """an idle session doesn't cycle every 10 ms, and stop() wakes it at once"""
    monkeypatch.setattr(st, "IDLE_WAIT_S", 10)
    drains = []
    get_all = st.get_all
    monkeypatch.setattr(st, "get_all", lambda queue: drains.append(1) or get_all(queue))

    async def unused(_window, **_options):
        raise AssertionError("nothing to transcribe")

    session = st.TranscribeSession(unused, None)
    await asyncio.sleep(0.3)
    start = time.time()
    await session.stop()
    assert len(drains) <= 2 and time.time() - start < 1


@pytest.mark.asyncio
async def test_session_wakes_for_audio_and_transcribes_a_list():
    """queued audio wakes the loop; the transcriber gets the window as a list"""
    windows, results = [], []

    async def transcriber(window, **_options):
        windows.append(window)
        return {"text": "hello"}

    async def collect(result):
        results.append(result)

    session = st.TranscribeSession(transcriber, collect)
    await asyncio.sleep(0.05)
    session.add_chunk(SPEECH)
    await asyncio.wait_for(session.flush(), 2)
    await session.stop()
    assert results and not results[-1]["is_partial"]
    assert all(isinstance(window, list) and window for window in windows)


# --- running window duration ---


def test_window_ms_follows_lead_in_trimming(monkeypatch):
    """lead-in silence that is trimmed off leaves the running duration"""
    monkeypatch.setattr(st.config, "SILENCE_MS", 100)
    segment = st.Segment()
    for chunk in [SILENCE] * 6 + [SPEECH] * 3:
        segment.add(chunk)
        assert segment.window_ms == pytest.approx(window_sum(segment))
    assert len(segment.window) == 5 and segment.window_ms == pytest.approx(250)


def test_window_ms_follows_commits(monkeypatch):
    """audio dropped by a commit leaves the running duration"""
    monkeypatch.setattr(st.config, "COMMIT_MARGIN_MS", 100)
    segment = st.Segment()
    for _ in range(10):
        segment.add(SPEECH)
    segment.commit(words_result(["a", "b", "c", "d"]))
    segment.commit(words_result(["a", "b", "c", "e", "f"]))
    assert segment.committed == " a b c" and len(segment.window) == 7
    assert segment.window_ms == pytest.approx(window_sum(segment)) == 350


def test_wants_words_uses_the_running_duration(monkeypatch):
    """committing starts once the window reaches WF_COMMIT_AFTER_MS"""
    monkeypatch.setattr(st.config, "COMMIT_PREFIX", True)
    monkeypatch.setattr(st.config, "COMMIT_AFTER_MS", 100)
    segment = st.Segment()
    segment.add(SPEECH)
    assert not segment.wants_words()
    segment.add(SPEECH)
    assert segment.wants_words()
