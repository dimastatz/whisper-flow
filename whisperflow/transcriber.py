""" transcriber """

import os
import time
import copy
import queue
import asyncio
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Callable, Iterator, NamedTuple, Optional, Union

import torch
import numpy as np

import whisper
from whisper import Whisper, timing

from whisperflow import backends, config, metrics


models = {}
_models_lock = threading.Lock()
MODELS_DIR = os.path.join(os.path.dirname(__file__), "models")
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"


class Backend(NamedTuple):
    """an inference engine: how it loads a model and which paths hold its models"""

    load: Callable[[str], Any]
    is_model: Callable[[str], bool]


def has_suffix(suffix: str) -> Callable[[str], bool]:
    """a model-path check: a file with the given suffix"""
    return lambda path: path.endswith(suffix) and os.path.isfile(path)


BACKENDS = {
    "whisper": Backend(
        lambda path: whisper.load_model(path).to(DEVICE), has_suffix(".pt")
    ),
    "whispercpp": Backend(
        lambda path: backends.WhisperCpp(path, sized_encoder=config.AUDIO_CTX),
        has_suffix(".bin"),
    ),
    "faster-whisper": Backend(backends.FasterWhisper, os.path.isdir),
}


def backend() -> Backend:
    """the inference engine chosen by WF_BACKEND"""
    if config.BACKEND not in BACKENDS:
        raise ValueError(f"unknown WF_BACKEND: {config.BACKEND}")
    return BACKENDS[config.BACKEND]


# greedy decoding first: deterministic, so consecutive partials agree; whisper
# samples at the higher temperatures only when greedy decoding fails
TEMPERATURE = (0.0, 0.2, 0.4)

# transcriptions run here rather than on the default executor, which also serves
# model loading and other blocking work
EXECUTOR = ThreadPoolExecutor(
    max_workers=config.TRANSCRIBE_WORKERS, thread_name_prefix="transcribe"
)


class ModelPool:  # pylint: disable=too-few-public-methods
    """replicas of one model; each replica runs one transcription at a time

    A Whisper model is not safe to use from two threads at once: decoding installs
    kv-cache hooks on the model's layers, so concurrent calls corrupt each other's
    output or crash. Sessions share the pool and wait for a free replica.
    """

    def __init__(
        self, model: Whisper, replicas: int = 1, clone: Callable = copy.deepcopy
    ) -> None:
        """ctor: the model plus replicas - 1 clones (deep copies by default)"""
        self.replicas = [model] + [clone(model) for _ in range(replicas - 1)]
        self.free = queue.Queue()
        for replica in self.replicas:
            self.free.put(replica)

    @contextmanager
    def acquire(self) -> Iterator[Whisper]:
        """borrow a replica, blocking until one is free"""
        replica = self.free.get()
        try:
            yield replica
        finally:
            self.free.put(replica)


def list_models() -> list:
    """names of the models in the models dir that the chosen backend can load"""
    is_model = backend().is_model
    return sorted(
        name
        for name in os.listdir(MODELS_DIR)
        if is_model(os.path.join(MODELS_DIR, name))
    )


def check_prompt(prompt: Optional[str]) -> Optional[str]:
    """validate a vocabulary prompt; empty means no prompt"""
    if prompt is None or prompt == "":
        return None
    if not isinstance(prompt, str):
        raise ValueError("prompt must be a string")
    if len(prompt) > config.MAX_PROMPT_CHARS:
        raise ValueError(f"prompt longer than {config.MAX_PROMPT_CHARS} characters")
    return prompt


def resolve_model_path(file_name: str) -> str:
    """validate a model name and return its path inside the models dir"""
    path = os.path.normpath(os.path.join(MODELS_DIR, file_name))
    if os.path.dirname(path) != MODELS_DIR:
        raise ValueError(f"invalid model name: {file_name}")
    if not backend().is_model(path):
        raise ValueError(f"unknown model: {file_name}")
    return path


def share_cores(replicas: int, cores: Optional[int] = None) -> None:
    """with several PyTorch replicas on CPU, cap torch's threads at cores // replicas,
    so replicas running at once share the cores instead of each taking all of them"""
    if config.BACKEND == "whisper" and DEVICE == "cpu" and replicas > 1:
        budget = max(1, (cores or os.cpu_count() or 1) // replicas)
        torch.set_num_threads(min(torch.get_num_threads(), budget))


def get_model(file_name: Optional[str] = None) -> ModelPool:
    """load a model from disk into a pool of WF_MODEL_REPLICAS replicas (cached)"""
    name = file_name or config.DEFAULT_MODEL
    if name not in models:
        path = resolve_model_path(name)
        with _models_lock:
            if name not in models:
                # replicas are loaded again: native models can't be deep-copied
                load, replicas = backend().load, max(1, config.MODEL_REPLICAS)
                share_cores(replicas)
                models[name] = ModelPool(
                    load(path), replicas, clone=lambda _model: load(path)
                )
    return models[name]


def warm_up(pool: ModelPool) -> None:
    """transcribe once with each replica, so the first session doesn't pay for lazy
    initialization: GPU kernels, and numba compiling whisper's word alignment"""
    silence = [bytes(2 * config.SAMPLE_RATE)]  # 1 s
    for replica in pool.replicas:
        transcribe_pcm_chunks(replica, silence, word_timestamps=True)
    if config.BACKEND == "whisper":
        # silence has no words to align, so compile the alignment directly
        timing.dtw(torch.zeros(8, 8))


def transcribe_pcm_chunks(  # pylint: disable=too-many-arguments
    model: Union[ModelPool, Whisper],
    chunks: list,
    lang="en",
    temperature=TEMPERATURE,
    log_prob=-0.5,
    *,
    prompt=None,
    word_timestamps=False,
) -> dict:
    """transcribes pcm chunks list; a pool is borrowed from for the call"""
    if isinstance(model, ModelPool):
        asked = time.perf_counter()
        with model.acquire() as replica:
            started = time.perf_counter()
            result = transcribe_pcm_chunks(
                replica,
                chunks,
                lang,
                temperature,
                log_prob,
                prompt=prompt,
                word_timestamps=word_timestamps,
            )
        audio_s = sum(map(len, chunks)) / 2 / config.SAMPLE_RATE
        metrics.inference(audio_s, started - asked, time.perf_counter() - started)
        return result
    arr = (
        np.frombuffer(b"".join(chunks), np.int16).flatten().astype(np.float32) / 32768.0
    )
    return model.transcribe(
        arr,
        fp16=DEVICE == "cuda",  # half precision is fast on GPUs, unsupported on CPU
        language=lang,
        logprob_threshold=log_prob,
        temperature=temperature,
        initial_prompt=prompt,
        word_timestamps=word_timestamps,
    )


async def transcribe_pcm_chunks_async(  # pylint: disable=too-many-arguments
    model: Union[ModelPool, Whisper],
    chunks: list,
    lang="en",
    temperature=TEMPERATURE,
    log_prob=-0.5,
    *,
    prompt=None,
    word_timestamps=False,
) -> dict:
    """transcribes pcm chunks async, on the transcription executor"""
    run = partial(transcribe_pcm_chunks, prompt=prompt, word_timestamps=word_timestamps)
    return await asyncio.get_running_loop().run_in_executor(
        EXECUTOR, run, model, chunks, lang, temperature, log_prob
    )
