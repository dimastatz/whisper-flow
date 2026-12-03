""" performance metrics on the whisperflow.metrics logger, printed with WF_METRICS=1 """

import re
import logging
from collections import defaultdict

import numpy as np


LOG = logging.getLogger("whisperflow.metrics")
LINE = re.compile(r"^(inference|final) (.+)$", re.M)
VALUE = re.compile(r"(\w+)=([\d.]+)([a-z]*)")


def enable() -> None:
    """print metrics to stderr"""
    LOG.setLevel(logging.INFO)
    if not LOG.handlers:
        LOG.addHandler(logging.StreamHandler())


def inference(audio_s: float, wait_s: float, run_s: float) -> None:
    """one transcription: its audio, the wait for a free replica, the run itself"""
    LOG.info(
        "inference audio=%.2fs wait=%.0fms run=%.0fms rtf=%.2f",
        audio_s,
        wait_s * 1000,
        run_s * 1000,
        run_s / audio_s if audio_s else 0.0,
    )


def final(after_speech_s: float, chars: int) -> None:
    """one final result and the time since its segment's last speech"""
    if chars:  # an empty segment closes without sending a final
        LOG.info("final after_speech=%.0fms chars=%d", after_speech_s * 1000, chars)


def summary(log: str) -> str:
    """count, mean, p50, p95 and max of each metric found in a log"""
    series, units = defaultdict(list), {}
    for kind, values in LINE.findall(log):
        for key, value, unit in VALUE.findall(values):
            series[f"{kind}.{key}"].append(float(value))
            units[f"{kind}.{key}"] = unit
    return "\n".join(
        f"{name}: n={len(values)} mean={np.mean(values):.4g} "
        f"p50={np.percentile(values, 50):.4g} p95={np.percentile(values, 95):.4g} "
        f"max={max(values):.4g}{units[name] and ' ' + units[name]}"
        for name, values in series.items()
    )
