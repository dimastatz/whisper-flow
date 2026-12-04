""" whisper.cpp and faster-whisper behind openai-whisper's interface

Each adapter loads a model from a path and offers `transcribe(audio, **options)`
with whisper's keyword arguments, returning whisper's result shape:
`{"text": ..., "segments": [{"text", "start", "end", "words": [...]}]}`.
Their libraries are optional and imported only when a backend is chosen.
"""

import math
from typing import Optional, Sequence, Union


def encoder_context(samples: int, rate: int = 16000) -> int:
    """whisper.cpp encoder frames (50 per second) for `samples` of audio

    The audio plus a second of margin, at least 6 s (smaller contexts make the
    decoder loop on short windows) and at most whisper's full 30 s.
    """
    return min(1500, max(300, math.ceil((samples / rate + 1) * 50)))


def first(temperature: Union[float, Sequence[float]]) -> float:
    """the first of a temperature fallback schedule, or the temperature itself"""
    return temperature[0] if isinstance(temperature, (tuple, list)) else temperature


def segment(text: str, start: float, end: float, words: Optional[list] = None) -> dict:
    """one whisper-style segment; times in seconds"""
    return {"text": text, "start": start, "end": end, "words": words or []}


def result(segments: list) -> dict:
    """whisper's result shape: the segments and their joined text"""
    return {"text": "".join(s["text"] for s in segments), "segments": segments}


def word(text: str, start: float, end: float) -> dict:
    """one whisper-style word timestamp"""
    return {"word": text, "start": start, "end": end}


class WhisperCpp:  # pylint: disable=too-few-public-methods
    """whisper.cpp via pywhispercpp: Metal on Apple Silicon, quantized ggml models"""

    def __init__(self, path: str, sized_encoder: bool = False) -> None:
        """load a ggml model file; `sized_encoder` fits the encoder to each window"""
        from pywhispercpp.model import (  # pylint: disable=import-outside-toplevel,import-error
            Model,
        )

        self.model = Model(path, print_progress=False, print_realtime=False)
        self.sized_encoder = sized_encoder

    def transcribe(  # pylint: disable=too-many-arguments
        self,
        audio,
        *,
        language: str = "en",
        temperature: Union[float, Sequence[float]] = 0.0,
        logprob_threshold: float = -1.0,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        **_options,
    ) -> dict:
        """whisper.cpp segments in whisper's shape; one segment per word if asked

        pywhispercpp keeps parameters between calls, so every call sets all of them.
        It also strips each segment's text: whisper's leading space is put back and
        the empty pieces that word mode yields are dropped.
        """
        pieces = self.model.transcribe(
            audio,
            language=language,
            # whisper.cpp falls back to higher temperatures by itself
            temperature=first(temperature),
            logprob_thold=logprob_threshold,
            initial_prompt=initial_prompt or "",
            token_timestamps=word_timestamps,
            split_on_word=word_timestamps,
            max_len=1 if word_timestamps else 0,
            suppress_nst=True,  # no "[BLANK_AUDIO]"-style markers, as in whisper
            audio_ctx=encoder_context(len(audio)) if self.sized_encoder else 0,
        )
        timed = [  # times are in 10 ms ticks
            (f" {p.text}", p.t0 / 100, p.t1 / 100) for p in pieces if p.text
        ]
        return result(
            [segment(*t, [word(*t)] if word_timestamps else None) for t in timed]
        )


class FasterWhisper:  # pylint: disable=too-few-public-methods
    """faster-whisper (CTranslate2): fp16 on CUDA, int8 on CPU"""

    def __init__(self, path: str) -> None:
        """load a CTranslate2 model directory"""
        from faster_whisper import (  # pylint: disable=import-outside-toplevel,import-error
            WhisperModel,
        )

        self.model = WhisperModel(path, compute_type="auto")

    def transcribe(  # pylint: disable=too-many-arguments
        self,
        audio,
        *,
        language: str = "en",
        temperature: Union[float, Sequence[float]] = 0.0,
        logprob_threshold: float = -1.0,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        **_options,
    ) -> dict:
        """faster-whisper segments in whisper's shape"""
        pieces, _info = self.model.transcribe(
            audio,
            language=language,
            temperature=temperature,
            log_prob_threshold=logprob_threshold,
            initial_prompt=initial_prompt,
            word_timestamps=word_timestamps,
        )
        return result(
            [
                segment(
                    p.text,
                    p.start,
                    p.end,
                    [word(w.word, w.start, w.end) for w in p.words or []],
                )
                for p in pieces
            ]
        )
