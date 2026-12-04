""" voice activity detection with Silero (WF_VAD=silero)

The amplitude threshold in streaming.is_silent treats any noise above it as speech,
so a noisy room never goes silent and segments only end at the window cap. Silero
is a small speech model that tells speech from noise. It keeps state across
chunks, so each session gets its own detector.
"""

import contextvars
from typing import Callable, Optional

import numpy as np

FRAME = 512  # samples Silero takes per call at 16 kHz
THRESHOLD = 0.5  # speech probability

# the current session's detector; each session's loop runs in its own task
DETECTOR: contextvars.ContextVar[
    Optional[Callable[[bytes], bool]]
] = contextvars.ContextVar("detector", default=None)


def silero(rate: int = 16000) -> Callable[[bytes], bool]:
    """a detector for one session: true when a chunk holds speech"""
    # pylint: disable-next=import-outside-toplevel
    import torch

    # pylint: disable-next=import-outside-toplevel,import-error
    from silero_vad import load_silero_vad

    model = load_silero_vad()

    def detect(chunk: bytes) -> bool:
        samples = np.frombuffer(chunk[: len(chunk) // 2 * 2], np.int16) / 32768
        frames = np.pad(samples, (0, -len(samples) % FRAME)).astype(np.float32)
        with torch.no_grad():  # every frame, so the model's state follows the audio
            probs = [
                model(torch.from_numpy(f), rate).item()
                for f in frames.reshape(-1, FRAME)
            ]
        return max(probs) >= THRESHOLD

    return detect


def use(name: str) -> None:
    """give the current task (one session's loop) a detector: 'silero' or none"""
    DETECTOR.set(silero() if name == "silero" else None)


def is_speech(chunk: bytes) -> bool:
    """the current session's verdict; true without a detector"""
    detector = DETECTOR.get()
    return detector is None or detector(chunk)
