""" dictation streamed in real time, as a microphone delivers it """

import asyncio

import numpy as np
import pytest

import whisperflow.streaming as st


WORDS = "when we took our seats at the breakfast table".split()
CHUNKS_PER_WORD = 4  # 200 ms a word
CHUNK_S = 0.05  # 800 samples at 16 kHz
SILENCE_CHUNKS = 14  # 700 ms, past WF_SILENCE_MS


def chunk(value: int) -> bytes:
    """50 ms of audio at a constant level; the level tags which word it belongs to"""
    return np.full(int(16000 * CHUNK_S), value, np.int16).tobytes()


def level(word: int, part: int) -> int:
    """a loud level that encodes the word and the part of it a chunk carries"""
    return 1000 + 10 * word + part


def sentence() -> list:
    """the words spoken without a pause, then silence"""
    speech = [
        chunk(level(word, part))
        for word in range(len(WORDS))
        for part in range(CHUNKS_PER_WORD)
    ]
    return speech + [chunk(0)] * SILENCE_CHUNKS


async def model(window: list, **_options) -> dict:
    """a fake model: like Whisper, it guesses a word from the first half of its audio"""
    await asyncio.sleep(0.04)  # inference takes about one chunk of time
    levels = {int(np.frombuffer(c, np.int16)[0]) for c in window}
    heard = [
        text
        for word, text in enumerate(WORDS)
        if {level(word, 0), level(word, 1)} <= levels
    ]
    return {"text": "".join(f" {text}" for text in heard)}


@pytest.mark.asyncio
async def test_sentence_spoken_in_real_time_is_one_final():
    """a sentence without pauses becomes one final, with every word

    The "same text twice" rule closes a segment whenever two transcriptions
    agree. In real time each new transcription sees only ~50 ms more audio, so
    two agree whenever no word finished in between: the segment closes mid
    sentence, and the word being spoken at the cut is lost.
    """
    finals = []

    async def collect(result: dict) -> None:
        if not result["is_partial"]:
            finals.append(result["data"]["text"])

    session = st.TranscribeSession(model, collect)
    for audio in sentence():
        session.add_chunk(audio)
        await asyncio.sleep(CHUNK_S)  # a microphone delivers audio in real time
    await session.flush()
    await session.stop()

    assert finals == [" " + " ".join(WORDS)]
