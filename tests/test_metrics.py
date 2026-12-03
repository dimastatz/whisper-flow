""" tests for the performance metrics """

import logging

import pytest

import whisperflow.metrics as mx
import whisperflow.streaming as st
import whisperflow.transcriber as ts
import whisperflow.fast_server as fs
from tests import utils as ut


SPEECH = b"\xff\x7f" * 800  # 50 ms at full scale
ONE_SECOND = b"\x00\x00" * 16000


class FakeModel:  # pylint: disable=too-few-public-methods
    """a model that returns a fixed text"""

    def transcribe(self, _audio, **_options) -> dict:
        """return a fixed text"""
        return {"text": " hello"}


@pytest.fixture(name="logs")
def fixture_logs(caplog):
    """metric lines logged during the test"""
    caplog.set_level(logging.INFO, logger=mx.LOG.name)
    return lambda: [r.getMessage() for r in caplog.records if r.name == mx.LOG.name]


def test_pool_call_logs_audio_wait_and_run(logs):
    """a pooled call logs its audio length, replica wait, run time and rtf"""
    result = ts.transcribe_pcm_chunks(ts.ModelPool(FakeModel()), [ONE_SECOND] * 2)

    assert result == {"text": " hello"}
    [line] = logs()
    assert line.startswith("inference audio=2.00s wait=")
    assert " run=" in line and " rtf=" in line


def test_inference_without_audio_has_zero_rtf(logs):
    """an empty window doesn't divide by zero"""
    mx.inference(0.0, 0.001, 0.002)
    assert logs() == ["inference audio=0.00s wait=1ms run=2ms rtf=0.00"]


@pytest.mark.asyncio
async def test_final_logs_time_since_speech(logs, monkeypatch):
    """a final logs how long after the last speech it was sent"""
    segment = st.Segment()
    segment.add(SPEECH)
    segment.last = {"text": " cached"}
    monkeypatch.setattr(st.time, "time", lambda: segment.speech_at + 0.25)

    async def collect(_result: dict) -> None:
        pass

    await st.close_segment(None, segment, collect)
    assert logs() == ["final after_speech=250ms chars=7"]


def test_enable_adds_one_handler():
    """enabling twice prints at INFO through a single handler"""
    level, handlers = mx.LOG.level, list(mx.LOG.handlers)
    try:
        mx.enable()
        mx.enable()
        assert mx.LOG.level == logging.INFO
        assert len(mx.LOG.handlers) == len(handlers) + 1
    finally:
        mx.LOG.setLevel(level)
        mx.LOG.handlers[:] = handlers


@pytest.mark.parametrize("enabled", [True, False])
def test_startup_enables_metrics_with_wf_metrics(monkeypatch, enabled):
    """the server turns metrics on at startup only when WF_METRICS is set"""
    calls = []
    monkeypatch.setattr(fs.config, "METRICS", enabled)
    monkeypatch.setattr(fs.metrics, "enable", lambda: calls.append(True))
    with ut.TestClient(fs.app):
        pass
    assert calls == ([True] if enabled else [])


@pytest.mark.asyncio
# an empty first result already matches the empty previous one, so it closes sooner
@pytest.mark.parametrize("text, closing_call, lines", [(" same", 3, 1), ("", 2, 0)])
async def test_final_by_stable_text_is_logged(logs, text, closing_call, lines):
    """a segment closed by two equal transcriptions logs a final, unless empty"""
    queue, should_stop, calls = st.AudioQueue(), [False], []

    async def same(_window, **_options) -> dict:
        calls.append(True)
        should_stop[0] = len(calls) >= closing_call
        return {"text": text}

    async def ignore(_result: dict) -> None:
        pass

    for _ in range(3):
        queue.put(SPEECH)
    await st.transcribe(should_stop, queue, same, ignore)

    assert len(logs()) == lines
    assert all(line.endswith(f" chars={len(text)}") for line in logs())


def test_summary_reports_each_metric():
    """the summary gives count, mean, percentiles and max per metric, with units"""
    log = "\n".join(
        [
            "INFO:     Started server process",
            "inference audio=1.00s wait=0ms run=100ms rtf=0.10",
            "inference audio=3.00s wait=10ms run=300ms rtf=0.10",
            "final after_speech=140ms chars=47",
        ]
    )
    assert mx.summary(log).splitlines() == [
        "inference.audio: n=2 mean=2 p50=2 p95=2.9 max=3 s",
        "inference.wait: n=2 mean=5 p50=5 p95=9.5 max=10 ms",
        "inference.run: n=2 mean=200 p50=200 p95=290 max=300 ms",
        "inference.rtf: n=2 mean=0.1 p50=0.1 p95=0.1 max=0.1",
        "final.after_speech: n=1 mean=140 p50=140 p95=140 max=140 ms",
        "final.chars: n=1 mean=47 p50=47 p95=47 max=47",
    ]
