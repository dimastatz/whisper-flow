""" tests for the pluggable inference backends """

import sys
import types
from types import SimpleNamespace as NS

import pytest

import whisperflow.backends as bk
import whisperflow.transcriber as ts


class FakeCppModel:  # pylint: disable=too-few-public-methods
    """stands in for pywhispercpp.model.Model: records its arguments"""

    def __init__(self, path, **params):
        """ctor"""
        self.path, self.params, self.calls = path, params, []

    def transcribe(self, audio, **params):
        """two words in 10 ms ticks, stripped, after an empty piece, as pywhispercpp does"""
        self.calls.append((audio, params))
        return [
            NS(text="", t0=0, t1=0),
            NS(text="use", t0=0, t1=30),
            NS(text="memo", t0=30, t1=75),
        ]


class FakeFasterModel:  # pylint: disable=too-few-public-methods
    """stands in for faster_whisper.WhisperModel: records its arguments"""

    def __init__(self, path, **kwargs):
        """ctor"""
        self.path, self.kwargs, self.calls = path, kwargs, []

    def transcribe(self, audio, **kwargs):
        """one segment of two words, timed in seconds"""
        self.calls.append((audio, kwargs))
        words = [
            NS(word=" use", start=0.0, end=0.3),
            NS(word=" memo", start=0.3, end=0.75),
        ]
        return iter([NS(text=" use memo", start=0.0, end=0.75, words=words)]), None


@pytest.fixture(name="fake_libs")
def fixture_fake_libs(monkeypatch):
    """install fake pywhispercpp and faster_whisper modules"""
    cpp = types.ModuleType("pywhispercpp.model")
    cpp.Model = FakeCppModel
    faster = types.ModuleType("faster_whisper")
    faster.WhisperModel = FakeFasterModel
    for name, module in [
        ("pywhispercpp", types.ModuleType("pywhispercpp")),
        ("pywhispercpp.model", cpp),
        ("faster_whisper", faster),
    ]:
        monkeypatch.setitem(sys.modules, name, module)


def words_of(result: dict) -> list:
    """(word, start, end) for every word of a whisper-shaped result"""
    return [
        (w["word"], w["start"], w["end"])
        for s in result["segments"]
        for w in s["words"]
    ]


def test_whisper_cpp_maps_options_and_shape(
    fake_libs,
):  # pylint: disable=unused-argument
    """whisper's options map to whisper.cpp's; segments come back in whisper's shape"""
    model = bk.WhisperCpp("ggml-tiny.en.bin")
    assert model.model.path == "ggml-tiny.en.bin"
    assert model.model.params == {"print_progress": False, "print_realtime": False}

    plain = model.transcribe("audio", language="de", temperature=0.1, fp16=True)
    assert plain["text"] == " use memo"
    assert [(s["start"], s["end"]) for s in plain["segments"]] == [
        (0, 0.3),
        (0.3, 0.75),
    ]
    assert not words_of(plain)
    assert model.model.calls[-1][1] == {
        "language": "de",
        "temperature": 0.1,
        "logprob_thold": -1.0,
        "initial_prompt": "",
        "token_timestamps": False,
        "split_on_word": False,
        "max_len": 0,
        "suppress_nst": True,
        "audio_ctx": 0,
    }

    timed = model.transcribe(
        "audio", initial_prompt="useMemo", logprob_threshold=-0.5, word_timestamps=True
    )
    assert words_of(timed) == [(" use", 0, 0.3), (" memo", 0.3, 0.75)]
    params = model.model.calls[-1][1]
    assert params["initial_prompt"] == "useMemo" and params["logprob_thold"] == -0.5
    assert params["token_timestamps"] and params["split_on_word"]
    assert params["max_len"] == 1


def test_faster_whisper_maps_options_and_shape(
    fake_libs,
):  # pylint: disable=unused-argument
    """whisper's options map to faster-whisper's; words keep their timestamps"""
    model = bk.FasterWhisper("tiny.en-ct2")
    assert model.model.kwargs == {"compute_type": "auto"}

    result = model.transcribe(
        "audio", initial_prompt="useMemo", word_timestamps=True, fp16=False
    )
    assert result["text"] == " use memo"
    assert words_of(result) == [(" use", 0.0, 0.3), (" memo", 0.3, 0.75)]
    assert model.model.calls[-1][1] == {
        "language": "en",
        "temperature": 0.0,
        "log_prob_threshold": -1.0,
        "initial_prompt": "useMemo",
        "word_timestamps": True,
    }


def test_segment_without_words():
    """a segment always has a words list"""
    assert bk.segment(" hi", 0, 1)["words"] == []


@pytest.fixture(name="models_dir")
def fixture_models_dir(monkeypatch, tmp_path):
    """a models dir holding one model per backend, and an empty model cache"""
    (tmp_path / "tiny.en.pt").write_bytes(b"")
    (tmp_path / "ggml-tiny.en.bin").write_bytes(b"")
    (tmp_path / "tiny.en-ct2").mkdir()
    monkeypatch.setattr(ts, "MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(ts, "models", {})
    return tmp_path


@pytest.mark.parametrize(
    "name, expected",
    [
        ("whisper", ["tiny.en.pt"]),
        ("whispercpp", ["ggml-tiny.en.bin"]),
        ("faster-whisper", ["tiny.en-ct2"]),
    ],
)
def test_list_models_per_backend(
    monkeypatch, models_dir, name, expected
):  # pylint: disable=unused-argument
    """each backend lists only the models it can load"""
    monkeypatch.setattr(ts.config, "BACKEND", name)
    assert ts.list_models() == expected


def test_resolve_rejects_another_backends_model(
    monkeypatch, models_dir
):  # pylint: disable=unused-argument
    """a model file of another backend is unknown to the chosen one"""
    monkeypatch.setattr(ts.config, "BACKEND", "whispercpp")
    assert ts.resolve_model_path("ggml-tiny.en.bin").endswith("ggml-tiny.en.bin")
    with pytest.raises(ValueError, match="unknown model"):
        ts.resolve_model_path("tiny.en.pt")


def test_unknown_backend(monkeypatch):
    """an unknown WF_BACKEND is a clear error"""
    monkeypatch.setattr(ts.config, "BACKEND", "nope")
    with pytest.raises(ValueError, match="unknown WF_BACKEND"):
        ts.backend()


def test_get_model_loads_each_replica(
    monkeypatch, models_dir
):  # pylint: disable=unused-argument
    """every replica is loaded from disk, since native models can't be deep-copied"""
    loaded = []

    def load(path):
        loaded.append(path)
        return object()

    monkeypatch.setitem(ts.BACKENDS, "fake", ts.Backend(load, lambda path: True))
    monkeypatch.setattr(ts.config, "BACKEND", "fake")
    monkeypatch.setattr(ts.config, "MODEL_REPLICAS", 3)

    pool = ts.get_model("anything")
    assert len(loaded) == 3 and len(set(map(id, pool.replicas))) == 3
    assert ts.get_model("anything") is pool and len(loaded) == 3
