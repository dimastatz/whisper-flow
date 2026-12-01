""" tests for half-precision inference on CUDA """

import pytest

import whisperflow.transcriber as ts


class FakeModel:  # pylint: disable=too-few-public-methods
    """records the kwargs passed to transcribe"""

    def __init__(self):
        """ctor"""
        self.kwargs = {}

    def transcribe(self, _audio, **kwargs):
        """record and return an empty result"""
        self.kwargs = kwargs
        return {"text": ""}


@pytest.mark.parametrize("device, fp16", [("cuda", True), ("cpu", False)])
def test_fp16_only_on_cuda(monkeypatch, device, fp16):
    """whisper runs in fp16 on a CUDA device and in fp32 everywhere else"""
    monkeypatch.setattr(ts, "DEVICE", device)
    model = FakeModel()
    ts.transcribe_pcm_chunks(model, [b"\x00\x00"])
    assert model.kwargs["fp16"] is fp16
