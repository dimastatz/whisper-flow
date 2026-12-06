""" tests for preloading and warming up models at startup """

import pytest

import whisperflow.config as cfg
import whisperflow.transcriber as ts
import whisperflow.fast_server as fs
from tests import utils as ut


class Recorder:  # pylint: disable=too-few-public-methods
    """a model that records the calls it gets"""

    def __init__(self):
        """ctor"""
        self.calls = []

    def transcribe(self, audio, **options) -> dict:
        """record the audio length and the options"""
        self.calls.append((len(audio), options["word_timestamps"]))
        return {"text": ""}


@pytest.mark.parametrize(
    "value, items",
    [(None, []), ("", []), ("a.pt", ["a.pt"]), (" a.pt, ,b.bin ", ["a.pt", "b.bin"])],
)
def test_get_list(monkeypatch, value, items):
    """a comma-separated env var becomes a list without empty items"""
    if value is None:
        monkeypatch.delenv("WF_TEST_LIST", raising=False)
    else:
        monkeypatch.setenv("WF_TEST_LIST", value)
    assert cfg.get_list("WF_TEST_LIST") == items


@pytest.mark.parametrize("backend, aligned", [("whisper", 1), ("whispercpp", 0)])
def test_warm_up_runs_every_replica(monkeypatch, backend, aligned):
    """each replica transcribes 1 s with word timestamps; whisper's alignment compiles"""
    dtw = []
    monkeypatch.setattr(ts.config, "BACKEND", backend)
    monkeypatch.setattr(ts.timing, "dtw", dtw.append)
    pool = ts.ModelPool(Recorder(), 2, clone=lambda _model: Recorder())

    ts.warm_up(pool)

    assert [replica.calls for replica in pool.replicas] == [[(16000, True)]] * 2
    assert len(dtw) == aligned


@pytest.mark.parametrize("warmup, warmed", [(True, ["a", "b"]), (False, [])])
def test_startup_loads_and_warms_models(monkeypatch, warmup, warmed):
    """startup loads WF_MODEL and WF_PRELOAD_MODELS once each, warming them up"""
    loaded, warm = [], []
    monkeypatch.setattr(fs.config, "DEFAULT_MODEL", "a")
    monkeypatch.setattr(fs.config, "PRELOAD_MODELS", ["b", "a"])
    monkeypatch.setattr(fs.config, "WARMUP", warmup)
    monkeypatch.setattr(fs.ts, "get_model", lambda name: loaded.append(name) or name)
    monkeypatch.setattr(fs.ts, "warm_up", warm.append)
    with ut.TestClient(fs.app):
        pass
    assert loaded == ["a", "b"] and warm == warmed
