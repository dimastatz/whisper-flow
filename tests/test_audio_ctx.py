""" tests for sizing whisper.cpp's encoder to the window (WF_AUDIO_CTX) """

import sys
import types

import pytest

import whisperflow.backends as bk
import whisperflow.transcriber as ts


class FakeModel:  # pylint: disable=too-few-public-methods
    """stands in for pywhispercpp.model.Model: records transcribe's parameters"""

    def __init__(self, path, **_params):
        """ctor"""
        self.path, self.params = path, {}

    def transcribe(self, _audio, **params):
        """record the parameters; no speech"""
        self.params = params
        return []


@pytest.fixture(name="fake_cpp")
def fixture_fake_cpp(monkeypatch):
    """install a fake pywhispercpp module"""
    module = types.ModuleType("pywhispercpp.model")
    module.Model = FakeModel
    monkeypatch.setitem(sys.modules, "pywhispercpp", types.ModuleType("pywhispercpp"))
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", module)


@pytest.mark.parametrize(
    "seconds, frames",
    [(0.5, 300), (5, 300), (7, 400), (10, 550), (28.9, 1495), (40, 1500)],
)
def test_encoder_context(seconds, frames):
    """the audio plus a second, at 50 frames a second, between 6 s and 30 s"""
    assert bk.encoder_context(int(seconds * 16000)) == frames


@pytest.mark.parametrize("sized, frames", [(True, 550), (False, 0)])
def test_sized_encoder_sets_audio_ctx(
    fake_cpp, sized, frames
):  # pylint: disable=unused-argument
    """a sized encoder gets the window's context; otherwise whisper.cpp's full 30 s"""
    model = bk.WhisperCpp("ggml-tiny.en.bin", sized_encoder=sized)
    model.transcribe([0.0] * 16000 * 10)
    assert model.model.params["audio_ctx"] == frames


@pytest.mark.parametrize("enabled", [True, False])
def test_backend_follows_wf_audio_ctx(
    monkeypatch, fake_cpp, enabled
):  # pylint: disable=unused-argument
    """the whispercpp backend sizes its encoder when WF_AUDIO_CTX is on"""
    monkeypatch.setattr(ts.config, "AUDIO_CTX", enabled)
    assert ts.BACKENDS["whispercpp"].load("ggml-tiny.en.bin").sized_encoder is enabled
