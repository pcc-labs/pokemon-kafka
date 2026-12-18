"""Tests for the on-demand Hyperbolic Ollama host.

The machine is faked because the behavior most worth testing — teardown on
failure, refusing double-up, state hygiene — is exactly what should never be
exercised against billable infrastructure.
"""

from __future__ import annotations

import io
import json
import types

import pytest
from fanout import ollama_host
from fanout.machine import HbError


class FakeMachine:
    id = "r_gpu"

    def __init__(self, fail_on=None):
        self.scripts = []
        self.closed = 0
        self._fail_on = fail_on

    def _identity(self):
        return []

    def run(self, script, timeout):
        self.scripts.append(script)
        if self._fail_on and self._fail_on in script:
            raise HbError("boom")
        return ""

    def close(self):
        self.closed += 1
        return True


class FakeTunnel:
    pid = 4321

    def __init__(self, cmd=(), exited=None, **kw):
        self.cmd, self._exited = cmd, exited

    def poll(self):
        return self._exited


@pytest.fixture
def host(monkeypatch, tmp_path):
    """Fakes for everything outside the module; returns what they recorded."""
    seen = types.SimpleNamespace(machine=FakeMachine(), rented=[], terminated=[], killed=[], ps="hb forward r_gpu")
    monkeypatch.setattr(ollama_host, "STATE_FILE", tmp_path / "runs" / "host.json")
    monkeypatch.setattr(ollama_host.hyperbolic, "rent", lambda *a: seen.rented.append(a) or seen.machine)
    monkeypatch.setattr(ollama_host.hyperbolic, "terminate", lambda i: seen.terminated.append(i) or True)
    monkeypatch.setattr(ollama_host.subprocess, "Popen", FakeTunnel)
    monkeypatch.setattr(ollama_host.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=seen.ps))
    monkeypatch.setattr(ollama_host.os, "killpg", lambda pid, sig: seen.killed.append(pid))
    monkeypatch.setattr(ollama_host.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"{}"))
    monkeypatch.setattr(ollama_host.time, "sleep", lambda s: None)
    return seen


def test_resolve_models_maps_both_tiers():
    assert ollama_host.resolve_models(["qwen38-27b"])[0]
    assert ollama_host.resolve_models(["gpt-oss-120b"]) == ["gpt-oss:120b"]


@pytest.mark.parametrize("alias", ["definitely-not-a-model", "qwen35b"])  # unknown, retired
def test_resolve_models_rejects_unknown_alias(alias):
    with pytest.raises(SystemExit, match="unknown roster alias"):
        ollama_host.resolve_models([alias])


def test_up_provisions_pulls_tunnels_and_saves_state(host, capsys):
    url = ollama_host.up(["gpt-oss-120b"], ttl_minutes=90)
    assert url == "http://127.0.0.1:11435"
    assert host.rented == [("ollama-bench-host", "h100", 90, "")]
    assert "ollama serve" in host.machine.scripts[0]
    assert "ollama pull gpt-oss:120b" in host.machine.scripts[1]
    state = json.loads(ollama_host.STATE_FILE.read_text())
    assert (state["machine_id"], state["url"], state["tunnel_pid"]) == ("r_gpu", url, 4321)
    assert capsys.readouterr().out.strip() == url  # stdout is ONLY the url — scriptable
    assert host.machine.closed == 0


def test_ollama_is_never_exposed_to_the_internet():
    assert "OLLAMA_HOST=127.0.0.1:" in ollama_host.PROVISION


def test_up_refuses_second_host_before_renting(host):
    ollama_host.save_state("r_0", "http://old", 1)
    with pytest.raises(SystemExit, match="already up"):
        ollama_host.up(["qwen38-27b"])
    assert host.rented == []


@pytest.mark.parametrize("stage", ["ollama serve", "ollama pull"])
def test_up_terminates_a_half_built_host(host, stage):
    host.machine = FakeMachine(fail_on=stage)
    with pytest.raises(HbError, match="boom"):
        ollama_host.up(["qwen38-27b"])
    assert host.machine.closed == 1
    assert ollama_host.load_state() is None


def test_up_terminates_when_state_cannot_be_saved(host, monkeypatch):
    """Without state `down` could not find the machine, so it must not survive."""

    def fail(*a):
        raise OSError("disk full")

    monkeypatch.setattr(ollama_host, "save_state", fail)
    with pytest.raises(OSError, match="disk full"):
        ollama_host.up(["qwen38-27b"])
    assert host.machine.closed == 1 and host.killed == [4321]


def test_up_terminates_when_the_tunnel_exits(host, monkeypatch):
    monkeypatch.setattr(ollama_host.subprocess, "Popen", lambda cmd, **kw: FakeTunnel(exited=255))
    with pytest.raises(SystemExit, match="tunnel to r_gpu failed"):
        ollama_host.up(["qwen38-27b"])
    assert host.machine.closed == 1


def test_up_terminates_when_the_tunnel_never_answers(host, monkeypatch):
    def refuse(*a, **k):
        raise ConnectionRefusedError

    monkeypatch.setattr(ollama_host.urllib.request, "urlopen", refuse)
    with pytest.raises(SystemExit, match="tunnel to r_gpu failed"):
        ollama_host.up(["qwen38-27b"])
    assert host.machine.closed == 1 and host.killed == [4321]


def test_is_tunnel_matches_only_the_recorded_url(host):
    assert ollama_host.is_tunnel("http://127.0.0.1:11435") is False
    ollama_host.save_state("r_gpu", "http://127.0.0.1:11435", 1)
    assert ollama_host.is_tunnel("http://127.0.0.1:11435/") is True
    assert ollama_host.is_tunnel("http://127.0.0.1:11434") is False


def test_down_terminates_and_clears_state(host):
    ollama_host.save_state("r_gpu", "http://x", 99)
    assert ollama_host.down() == 0
    assert host.terminated == ["r_gpu"] and host.killed == [99]
    assert ollama_host.load_state() is None


def test_down_spares_a_recycled_pid(host):
    host.ps = "some other program"
    ollama_host.save_state("r_gpu", "http://x", 99)
    assert ollama_host.down() == 0
    assert host.killed == []


def test_down_tolerates_a_tunnel_that_just_exited(host, monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(ollama_host.os, "killpg", gone)
    ollama_host.save_state("r_gpu", "http://x", 99)
    assert ollama_host.down() == 0


def test_down_keeps_state_when_termination_fails(host, monkeypatch):
    monkeypatch.setattr(ollama_host.hyperbolic, "terminate", lambda i: False)
    ollama_host.save_state("r_gpu", "http://x", 99)
    assert ollama_host.down() == 1
    assert ollama_host.load_state()["machine_id"] == "r_gpu"


def test_down_without_state_is_a_noop(host):
    assert ollama_host.down() == 0
    assert host.terminated == []


def test_cli_up_and_down(host, monkeypatch):
    calls = []
    monkeypatch.setattr(ollama_host, "up", lambda *a: calls.append(a))
    monkeypatch.setattr(ollama_host, "down", lambda: calls.append("down") or 0)
    argv = ["up", "--models", "qwen38-27b, gemma4", "--ttl", "45", "--gpu", "h200", "--region", "us-east-1"]
    assert ollama_host.main(argv) == 0
    assert ollama_host.main(["down"]) == 0
    assert calls == [(["qwen38-27b", "gemma4"], 45, "h200", "us-east-1"), "down"]


def test_cli_reports_hb_errors_without_a_traceback(host, capsys):
    host.machine = FakeMachine(fail_on="ollama serve")
    assert ollama_host.main(["up"]) == 1
    assert "boom" in capsys.readouterr().err
