""" tests for the opt-in slim results (start option `result`) """

import pytest
from starlette.websockets import WebSocketDisconnect

import tests.utils as ut
import whisperflow.fast_server as fs

SPEECH = b"\xff\x7f" * 800  # 50 ms at full scale
FULL = {"text": "hello", "segments": [{"text": "hello", "tokens": [1, 2]}]}


def results(monkeypatch, start: str) -> list:
    """every result of a session that sends one chunk and stops"""

    async def fake(_model, _chunks, lang="en", prompt=None, word_timestamps=False):
        return dict(FULL, language=lang, prompt=prompt, words=word_timestamps)

    monkeypatch.setattr(fs.ts, "transcribe_pcm_chunks_async", fake)
    received = []
    with ut.TestClient(fs.app).websocket_connect("/ws") as websocket:
        if start:
            websocket.send_text(start)
        websocket.send_bytes(SPEECH)
        websocket.send_text('{"type": "stop"}')
        while not received or received[-1]["is_partial"]:
            received.append(websocket.receive_json())
    return received


@pytest.mark.parametrize("start", ["", '{"type": "start", "result": "full"}'])
def test_full_results_by_default(monkeypatch, start):
    """without the option, or with "full", data is Whisper's whole result"""
    assert all(result["data"]["segments"] for result in results(monkeypatch, start))


def test_text_results(monkeypatch):
    """with "text", data holds only the transcript; the envelope is unchanged"""
    received = results(monkeypatch, '{"type": "start", "result": "text"}')
    assert {tuple(result) for result in received} == {("is_partial", "data", "time")}
    assert all(result["data"] == {"text": "hello"} for result in received)
    assert not received[-1]["is_partial"]


def test_unknown_result_closes_the_socket():
    """an unknown value closes the socket with 4000 and says why"""
    with ut.TestClient(fs.app).websocket_connect("/ws") as websocket:
        websocket.send_text('{"type": "start", "result": "words"}')
        with pytest.raises(WebSocketDisconnect) as error:
            websocket.receive_json()
    assert error.value.code == fs.CLOSE_INVALID_OPTIONS
    assert "result" in error.value.reason
