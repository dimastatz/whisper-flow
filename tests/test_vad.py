""" tests for Silero voice activity detection (WF_VAD=silero) """

import sys
import types
import asyncio

import numpy as np
import pytest
import torch

from whisperflow import vad
import whisperflow.streaming as st


def chunk(level: int, samples: int = 1024) -> bytes:
    """audio at a constant level"""
    return np.full(samples, level, np.int16).tobytes()


NOISE = chunk(1000)  # above the amplitude threshold, but not speech
SPEECH = chunk(3000)
QUIET = chunk(100)  # below the amplitude threshold


class FakeSilero:  # pylint: disable=too-few-public-methods
    """hears speech in frames louder than 0.05 (about 1600)"""

    def __init__(self):
        """ctor"""
        self.frames = []

    def __call__(self, frame, rate):
        """speech probability of one 512-sample frame"""
        assert rate == 16000 and frame.shape == (vad.FRAME,)
        self.frames.append(frame)
        return torch.tensor(1.0 if float(frame[0]) > 0.05 else 0.0)


@pytest.fixture(name="models")
def fixture_models(monkeypatch):
    """a fake silero_vad package; returns the models it loaded"""
    loaded = []

    def load_silero_vad():
        loaded.append(FakeSilero())
        return loaded[-1]

    module = types.ModuleType("silero_vad")
    module.load_silero_vad = load_silero_vad
    monkeypatch.setitem(sys.modules, "silero_vad", module)
    return loaded


def test_without_detector_amplitude_decides():
    """by default every loud chunk is speech"""
    assert vad.DETECTOR.get() is None
    assert vad.is_speech(NOISE)
    assert not st.is_silent(NOISE) and st.is_silent(QUIET)


@pytest.mark.asyncio
async def test_silero_tells_noise_from_speech(models):
    """with Silero, loud noise is silence; quiet audio never reaches the model"""

    async def session():
        vad.use("silero")
        verdicts = [st.is_silent(c) for c in (NOISE, SPEECH, QUIET)]
        return verdicts, len(models[0].frames)

    verdicts, frames = await asyncio.create_task(session())
    assert verdicts == [True, False, True]
    assert frames == 4  # two 512-sample frames for each loud chunk


@pytest.mark.asyncio
async def test_odd_chunk_is_padded(models):
    """a chunk that isn't a whole number of frames is padded to one"""

    async def session():
        vad.use("silero")
        return vad.is_speech(chunk(3000, 700))

    assert await asyncio.create_task(session())
    assert len(models[0].frames) == 2


@pytest.mark.asyncio
async def test_each_session_has_its_own_detector(models):
    """sessions run in their own tasks and don't share Silero's state"""

    async def session():
        vad.use("silero")
        await asyncio.sleep(0)
        return vad.DETECTOR.get()

    first, second = await asyncio.gather(session(), session())
    assert first is not second and len(models) == 2
    assert vad.DETECTOR.get() is None  # the caller's context is untouched


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["silero", ""])
async def test_loop_uses_wf_vad(monkeypatch, name):
    """the transcription loop sets up the detector WF_VAD names"""
    used = []
    monkeypatch.setattr(st.config, "VAD", name)
    monkeypatch.setattr(st.vad, "use", used.append)
    await st.transcribe([True], st.AudioQueue(), None, None)
    assert used == [name]


def test_no_detector_for_other_names():
    """WF_VAD other than silero leaves the amplitude threshold alone"""
    vad.use("")
    assert vad.DETECTOR.get() is None
