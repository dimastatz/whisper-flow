""" tests for sharing CPU cores between model replicas """

import pytest

import whisperflow.transcriber as ts


@pytest.fixture(name="torch_threads")
def fixture_torch_threads(monkeypatch):
    """torch's thread count, faked: starts at 8 and records every change"""
    calls = []
    monkeypatch.setattr(ts.torch, "get_num_threads", lambda: 8)
    monkeypatch.setattr(ts.torch, "set_num_threads", calls.append)
    monkeypatch.setattr(ts, "DEVICE", "cpu")
    monkeypatch.setattr(ts.config, "BACKEND", "whisper")
    return calls


@pytest.mark.parametrize(
    "replicas, cores, threads", [(2, 8, [4]), (3, 8, [2]), (16, 8, [1]), (2, 32, [8])]
)
def test_replicas_share_the_cores(torch_threads, replicas, cores, threads):
    """each replica gets cores // replicas threads, never more than torch's default"""
    ts.share_cores(replicas, cores)
    assert torch_threads == threads


def test_one_replica_keeps_torch_default(torch_threads):
    """a single replica uses all of torch's threads"""
    ts.share_cores(1, 8)
    assert not torch_threads


@pytest.mark.parametrize(
    "device, backend", [("cuda", "whisper"), ("cpu", "whispercpp")]
)
def test_only_pytorch_on_cpu(torch_threads, monkeypatch, device, backend):
    """GPUs and the native backends manage their own threads"""
    monkeypatch.setattr(ts, "DEVICE", device)
    monkeypatch.setattr(ts.config, "BACKEND", backend)
    ts.share_cores(4, 8)
    assert not torch_threads


def test_cores_default_to_the_machine(torch_threads, monkeypatch):
    """without a core count, the machine's is used"""
    monkeypatch.setattr(ts.os, "cpu_count", lambda: 6)
    ts.share_cores(2)
    assert torch_threads == [3]


def test_get_model_shares_cores(monkeypatch, tmp_path):
    """loading a pool shares the cores between its replicas"""
    shared = []
    (tmp_path / "m.bin").write_bytes(b"")
    monkeypatch.setattr(ts, "MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(ts, "models", {})
    monkeypatch.setitem(ts.BACKENDS, "fake", ts.Backend(lambda path: object(), bool))
    monkeypatch.setattr(ts.config, "BACKEND", "fake")
    monkeypatch.setattr(ts.config, "MODEL_REPLICAS", 3)
    monkeypatch.setattr(ts, "share_cores", shared.append)
    assert len(ts.get_model("m.bin").replicas) == 3
    assert shared == [3]
