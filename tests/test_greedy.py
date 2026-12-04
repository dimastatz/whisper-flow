""" tests for greedy decoding with a temperature fallback """

import pytest

import whisperflow.backends as bk
import whisperflow.transcriber as ts
from tests.test_backends import fixture_fake_libs  # pylint: disable=unused-import


class Recorder:  # pylint: disable=too-few-public-methods
    """a model that records the options it was called with"""

    def __init__(self):
        """ctor"""
        self.options = {}

    def transcribe(self, _audio, **options) -> dict:
        """record the options"""
        self.options = options
        return {"text": ""}


def test_greedy_first_then_fallback():
    """decoding is greedy, sampling higher temperatures only as a fallback"""
    assert ts.TEMPERATURE[0] == 0.0
    assert list(ts.TEMPERATURE) == sorted(ts.TEMPERATURE)


@pytest.mark.asyncio
async def test_transcriptions_use_the_schedule():
    """both the sync and the async path pass the schedule to the model"""
    model = Recorder()
    ts.transcribe_pcm_chunks(model, [b"\x00\x00"])
    assert model.options["temperature"] == ts.TEMPERATURE
    model.options = {}
    await ts.transcribe_pcm_chunks_async(model, [b"\x00\x00"])
    assert model.options["temperature"] == ts.TEMPERATURE


@pytest.mark.parametrize("given, sent", [(ts.TEMPERATURE, 0.0), (0.3, 0.3)])
def test_whisper_cpp_gets_the_first_temperature(
    fake_libs, given, sent
):  # pylint: disable=unused-argument
    """whisper.cpp takes one temperature and falls back by itself"""
    model = bk.WhisperCpp("ggml-tiny.en.bin")
    model.transcribe("audio", temperature=given)
    assert model.model.calls[-1][1]["temperature"] == sent
