""" streaming transcription module """

import re
import time
import uuid
import asyncio
import logging
from queue import Queue
from collections import deque
from contextlib import suppress
from asyncio import FIRST_COMPLETED
from functools import partial
from typing import Callable, Optional

import numpy as np

from whisperflow import config, metrics, vad


LOG = logging.getLogger(__name__)


def get_all(queue: Queue) -> list:
    """get_all from queue"""
    res = []
    while queue and not queue.empty():
        res.append(queue.get())
    return res


# an idle loop re-checks should_stop at least this often
IDLE_WAIT_S = 1.0


class AudioQueue(Queue):
    """queue that tracks how many audio bytes it holds, and wakes the idle loop"""

    def __init__(self) -> None:
        """ctor"""
        self.queued_bytes = 0
        self.arrived = asyncio.Event()
        super().__init__()

    def _put(self, item) -> None:
        super()._put(item)
        self.arrived.set()
        if isinstance(item, bytes):
            self.queued_bytes += len(item)

    def _get(self):
        item = super()._get()
        if isinstance(item, bytes):
            self.queued_bytes -= len(item)
        return item


async def wait_for_items(queue: Queue) -> None:
    """wait until something is queued: on an AudioQueue's event, else by polling"""
    arrived = getattr(queue, "arrived", None)
    if arrived is None:
        await asyncio.sleep(0.01)
        return
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(arrived.wait(), IDLE_WAIT_S)
    arrived.clear()


async def pause(queue: Queue, segment: "Segment") -> None:
    """between cycles: 10 ms when a transcription is due, else until audio arrives"""
    if segment.has_speech and segment.is_due():
        await asyncio.sleep(0.01)
    else:
        await wait_for_items(queue)


class FlushRequest:  # pylint: disable=too-few-public-methods
    """queue marker: finalize everything queued before it"""

    def __init__(self) -> None:
        """ctor"""
        self.done = asyncio.get_running_loop().create_future()


async def safe_transcribe(transcriber: Callable[[list], dict], window: list):
    """run the transcriber with a timeout, returning None on error/timeout"""
    try:
        return await asyncio.wait_for(
            transcriber(window), timeout=config.TRANSCRIBE_TIMEOUT
        )
    except asyncio.TimeoutError:
        LOG.warning("transcription timed out after %ss", config.TRANSCRIBE_TIMEOUT)
    except Exception:  # pylint: disable=broad-except
        LOG.exception("transcription failed")
    return None


def is_silent(chunk: bytes) -> bool:
    """true when every int16 sample is below the silence threshold, or when the
    session's voice detector (WF_VAD) hears no speech in it"""
    samples = np.frombuffer(chunk[: len(chunk) // 2 * 2], np.int16).astype(np.int32)
    quiet = not samples.size or int(np.max(np.abs(samples))) < config.SILENCE_THRESHOLD
    return quiet or not vad.is_speech(chunk)


def duration_ms(chunk: bytes) -> float:
    """playback duration of an int16 mono chunk"""
    return len(chunk) / 2 / config.SAMPLE_RATE * 1000


def normalize(text: str) -> str:
    """lowercase and strip punctuation so cosmetic changes compare equal"""
    return " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())


# characters of committed text passed back to Whisper as context
CONTEXT_CHARS = 200


def words_of(data: dict) -> list:
    """the word-level timestamps of a Whisper result, or [] when it has none"""
    return [
        word
        for segment in data.get("segments") or []
        for word in segment.get("words") or []
    ]


def common_prefix(prev: list, curr: list) -> int:
    """number of leading words two hypotheses agree on, ignoring case/punctuation"""
    count = 0
    for old, new in zip(prev, curr):
        if normalize(old["word"]) != normalize(new["word"]):
            break
        count += 1
    return count


class Segment:  # pylint: disable=too-many-instance-attributes
    """audio of the segment being transcribed, plus its endpointing state

    With WF_COMMIT_PREFIX, words that two consecutive partials agree on are
    committed: their text moves to `committed` and their audio leaves the window.
    Each cycle then re-transcribes only the uncommitted tail instead of the whole
    segment, and the committed words no longer change between partials.
    """

    def __init__(self) -> None:
        """ctor"""
        self.window, self.prev_result, self.cycles = deque(), {}, 0
        # playback duration of the window, kept as chunks come and go
        self.window_ms = 0.0
        self.has_speech, self.silent_ms = False, 0.0
        # audio since speech started; how much of it the last transcription saw, and
        # how much there was when the text last changed
        self.audio_ms = self.seen_ms = self.changed_ms = 0.0
        # how much audio there was at the latest speech chunk
        self.voiced_ms = 0.0
        self.committed, self.prev_words = "", []
        # the latest partial's data; new speech makes it stale
        self.last: Optional[dict] = None
        # when the latest speech chunk was read, for time-to-final
        self.speech_at = 0.0

    def add(self, chunk: bytes):
        """append a chunk, tracking trailing silence"""
        chunk_ms, silent = duration_ms(chunk), is_silent(chunk)
        self.window.append(chunk)
        self.window_ms += chunk_ms
        if silent:
            self.silent_ms += chunk_ms
        else:
            self.has_speech, self.silent_ms, self.last = True, 0.0, None
            self.speech_at = time.time()
        if self.has_speech:
            self.audio_ms += chunk_ms
        if not silent:
            self.voiced_ms = self.audio_ms

        # before any speech, keep only WF_SILENCE_MS of lead-in audio
        while not self.has_speech and len(self.window) > 1:
            if self.silent_ms - duration_ms(self.window[0]) < config.SILENCE_MS:
                break
            self.silent_ms -= self.drop_first()

    def drop_first(self) -> float:
        """drop the oldest chunk; return its duration"""
        chunk_ms = duration_ms(self.window.popleft())
        self.window_ms -= chunk_ms
        return chunk_ms

    def is_due(self) -> bool:
        """true when enough new audio arrived for a transcription to tell more

        With WF_MIN_NEW_AUDIO_MS, a cycle without that much new audio, or whose new
        audio is all silence, can't change the transcript and is skipped.
        """
        return not config.MIN_NEW_AUDIO_MS or (
            self.audio_ms - self.seen_ms >= config.MIN_NEW_AUDIO_MS
            and self.voiced_ms > self.seen_ms
        )

    def is_full(self) -> bool:
        """true when the window reached the cap"""
        return len(self.window) >= config.MAX_WINDOW_CHUNKS

    def ended_by_silence(self) -> bool:
        """true when speech was followed by WF_SILENCE_MS of silence"""
        return self.has_speech and self.silent_ms >= config.SILENCE_MS

    def wants_words(self) -> bool:
        """true when the window is long enough for committing to pay off"""
        return config.COMMIT_PREFIX and self.window_ms >= config.COMMIT_AFTER_MS

    def context(self) -> str:
        """the end of the committed text, to keep Whisper's context across commits"""
        return self.committed[-CONTEXT_CHARS:].strip()

    def full_text(self, data: Optional[dict]) -> str:
        """committed text followed by the transcript of the uncommitted window"""
        return self.committed + ((data or {}).get("text") or "")

    def commit(self, data: dict) -> None:
        """commit the words this result agrees on with the previous one"""
        words = words_of(data)
        agreed = common_prefix(self.prev_words, words)
        # keep the tail: words near the end of the window may still change
        margin_ms = self.window_ms - config.COMMIT_MARGIN_MS
        while agreed and words[agreed - 1]["end"] * 1000 > margin_ms:
            agreed -= 1
        self.prev_words = words
        if not agreed or agreed >= len(words):
            return

        # cut where the first uncommitted word starts, on a chunk boundary
        cut_ms, dropped = words[agreed]["start"] * 1000, 0
        while (
            dropped < len(self.window) - 1
            and duration_ms(self.window[dropped]) <= cut_ms
        ):
            cut_ms -= duration_ms(self.window[dropped])
            dropped += 1
        if not dropped:
            return
        self.committed += "".join(word["word"] for word in words[:agreed])
        for _ in range(dropped):
            self.drop_first()
        self.prev_words = words[agreed:]


async def transcribe_segment(
    transcriber: Callable[..., dict], segment: Segment, words: bool = False
):
    """transcribe the segment's window, passing committed text as context

    `words` asks for word timestamps, which committing needs. They make a call
    slower, so short windows, where re-transcribing is cheap, go without.
    """
    options = {}
    if segment.context():
        options["context"] = segment.context()
    if words:
        options["words"] = True
    return await safe_transcribe(partial(transcriber, **options), list(segment.window))


def with_committed(segment: Segment, data: Optional[dict]) -> dict:
    """the result data with the committed text in front of its transcript"""
    data = dict(data or {"text": ""})
    data["text"] = segment.full_text(data)
    return data


async def final_data(
    transcriber: Callable[..., dict], segment: Segment
) -> Optional[dict]:
    """the segment's final transcript

    When only silence followed the last partial, that partial already covers all
    the speech, so it is reused instead of transcribing the window again.
    """
    if segment.last is not None:
        return segment.last
    data = await transcribe_segment(transcriber, segment)
    return with_committed(segment, data) if data or segment.committed else None


async def close_segment(
    transcriber: Callable[..., dict],
    segment: Segment,
    segment_closed: Callable[[dict], None],
) -> Segment:
    """send the segment's whole window as a final result; return a fresh one"""
    start = time.time()
    data = await final_data(transcriber, segment) if segment.has_speech else None
    if data and data["text"]:
        await segment_closed(
            {"is_partial": False, "data": data, "time": (time.time() - start) * 1000}
        )
        metrics.final(time.time() - segment.speech_at, len(data["text"]))
    return Segment()


async def transcribe(
    should_stop: list,
    queue: Queue,
    transcriber: Callable[[list], dict],
    segment_closed: Callable[[dict], None],
):
    """the transcription loop"""
    vad.use(config.VAD)
    segment = Segment()

    while not should_stop[0]:
        await pause(queue, segment)
        start = time.time()

        for item in get_all(queue):
            if isinstance(item, FlushRequest):
                segment = await close_segment(transcriber, segment, segment_closed)
                item.done.set_result(True)
                continue
            segment.add(item)
            if segment.is_full():
                # close the segment at the cap instead of dropping its start
                segment = await close_segment(transcriber, segment, segment_closed)

        if segment.ended_by_silence():
            segment = await close_segment(transcriber, segment, segment_closed)
            continue

        if not segment.has_speech or not segment.is_due():
            continue

        data = await transcribe_segment(transcriber, segment, segment.wants_words())
        if data is None:
            continue
        if config.COMMIT_PREFIX:
            # this result covers the whole window, so build it before committing
            full = with_committed(segment, data)
            segment.commit(data)
            data = full
        segment.last = data

        result = {
            "is_partial": True,
            "data": data,
            "time": (time.time() - start) * 1000,
        }

        # In real time each call sees ~one chunk more, so equal text on two calls is
        # mid-word as often as done. Text is stable once it held over WF_SILENCE_MS
        # of new audio, or over repeated calls on the same audio.
        same_audio = segment.audio_ms == segment.seen_ms
        segment.seen_ms = segment.audio_ms
        held = segment.audio_ms - segment.changed_ms >= config.SILENCE_MS
        if should_close_segment(result, segment.prev_result, segment.cycles, held=held):
            metrics.final(time.time() - segment.speech_at, len(data["text"]))
            segment = Segment()
            result["is_partial"] = False
        elif same_text(result, segment.prev_result):
            segment.cycles = segment.cycles + 1 if same_audio else 0
        else:
            segment.cycles, segment.changed_ms = 0, segment.audio_ms
            segment.prev_result = result

        if result["data"]["text"]:
            await segment_closed(result)


def same_text(result: dict, prev_result: dict) -> bool:
    """true when two results differ only in case/punctuation/spacing"""
    return normalize(result["data"]["text"]) == normalize(
        prev_result.get("data", {}).get("text", "")
    )


def should_close_segment(
    result: dict, prev_result: dict, cycles, max_cycles=1, *, held=False
):
    """true when the text is unchanged and stable: repeated on the same audio for
    max_cycles calls, or held over enough new audio"""
    return (cycles >= max_cycles or held) and same_text(result, prev_result)


class TranscribeSession:  # pylint: disable=too-few-public-methods
    """transcription state"""

    def __init__(self, transcribe_async, send_back_async) -> None:
        """ctor"""
        self.id = uuid.uuid4()  # pylint: disable=invalid-name
        self.queue = AudioQueue()
        self.should_stop = [False]
        self.task = asyncio.create_task(
            transcribe(self.should_stop, self.queue, transcribe_async, send_back_async)
        )

    def add_chunk(self, chunk: bytes) -> bool:
        """queue a chunk; drop it and return False when the backlog is full"""
        if (
            self.queue.qsize() >= config.MAX_WINDOW_CHUNKS
            or self.queue.queued_bytes + len(chunk) > config.MAX_QUEUED_BYTES
        ):
            return False
        self.queue.put_nowait(chunk)
        return True

    async def flush(self):
        """finalize all audio queued so far and send it as a final result"""
        request = FlushRequest()
        self.queue.put_nowait(request)
        await asyncio.wait({request.done, self.task}, return_when=FIRST_COMPLETED)

    async def stop(self):
        """stop session"""
        self.should_stop[0] = True
        self.queue.arrived.set()
        await self.task
