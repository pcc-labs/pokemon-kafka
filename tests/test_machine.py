"""Tests for renting and, above all, not leaking a Hyperbolic machine.

`hb` is faked at subprocess.run. Teardown is the behavior most worth testing and
the least safe to test for real, since a bug there leaks a billing machine.
"""

from __future__ import annotations

import json
import subprocess
import types

import pytest
from fanout import machine as m


class FakeHb:
    """Stands in for `hb compute`. `on[verb]` overrides a verb's behavior."""

    def __init__(self):
        self.calls = []
        self.stdins = []
        self.live = {}  # id -> label
        self.on = {}

    def __call__(self, cmd, input=None, capture_output=None, text=None, timeout=None):
        assert cmd[:2] == ["hb", "compute"]
        args = cmd[2:]
        self.calls.append(args)
        self.stdins.append(input)
        result = self.on[args[0]](args) if args[0] in self.on else getattr(self, f"_{args[0]}")(args)
        if isinstance(result, BaseException):
            raise result
        code, out, err = result
        return types.SimpleNamespace(returncode=code, stdout=out, stderr=err)

    def _rent(self, args):
        self.live["r_1"] = args[args.index("--label") + 1]
        return 0, "r_1\n", ""

    def _ls(self, args):
        return 0, json.dumps([{"rentalId": i, "label": label} for i, label in self.live.items()] or None), ""

    def _terminate(self, args):
        if self.live.pop(args[1], None) is None:
            return 1, "", "already ended"
        return 0, "", ""

    def _ok(self, args):
        return 0, "out", ""

    _wait = _exec = _cp = _ok

    def verbs(self):
        return [c[0] for c in self.calls]


class FakeWatchdog:
    def __init__(self, cmd, **kw):
        self.cmd, self.kw, self.stopped = cmd, kw, False

    def terminate(self):
        self.stopped = True


@pytest.fixture
def fake(monkeypatch):
    fake = FakeHb()
    monkeypatch.setattr(m.subprocess, "run", fake)
    monkeypatch.setattr(m.subprocess, "Popen", FakeWatchdog)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    for name in ("HYPERBOLIC_SSH_KEY_ID", "HYPERBOLIC_SSH_IDENTITY"):
        monkeypatch.delenv(name, raising=False)
    return fake


def test_rent_waits_for_ssh_and_arms_a_detached_watchdog(fake, monkeypatch):
    monkeypatch.setattr(m.time, "time", lambda: 1000)
    machine = m.rent("Race #1", "h100", ttl_minutes=2, region="us-east-1")
    assert machine.id == "r_1"
    assert fake.verbs() == ["rent", "wait"]
    rent = fake.calls[0]
    assert rent[:2] == ["rent", "h100"] and "--yes" in rent
    assert rent[rent.index("--region") + 1] == "us-east-1"
    assert fake.live["r_1"].startswith("race-1-")
    assert machine.watchdog.cmd[-2:] == ["1120", "r_1"]
    assert machine.watchdog.kw["start_new_session"] is True  # must survive this driver's death


def test_labels_are_unique():
    assert m.unique_label("race") != m.unique_label("race")


def test_ssh_options_come_from_the_environment(fake, monkeypatch):
    monkeypatch.setenv("HYPERBOLIC_SSH_KEY_ID", "42")
    monkeypatch.setenv("HYPERBOLIC_SSH_IDENTITY", "/k")
    machine = m.rent("race", "h100", 60)
    assert fake.calls[0][-2:] == ["--ssh-key-id", "42"]
    machine.run("true", 5)
    assert fake.calls[-1] == ["exec", "-i", "/k", "r_1", "--", "bash", "-s"]


@pytest.mark.parametrize("failure", [(3, "", "unknown outcome"), KeyboardInterrupt(), (0, "\n", "")])
def test_a_failed_rent_reaps_the_machine_it_may_have_created(fake, failure):
    def rent(args):
        fake._rent(args)
        fake.live["r_other"] = "someone-elses"
        return failure

    fake.on["rent"] = rent
    with pytest.raises((m.HbError, KeyboardInterrupt)):
        m.rent("race", "h100", 60)
    assert list(fake.live) == ["r_other"]  # ours is gone, and nobody else's was touched


def test_a_failed_rent_that_cannot_be_reconciled_says_so(fake, capsys):
    fake.on["rent"] = fake.on["ls"] = lambda args: (1, "", "api down")
    with pytest.raises(m.HbError, match="exited 1: api down"):
        m.rent("race", "h100", 60)
    assert "check `hb compute ls` for a machine labelled race-" in capsys.readouterr().err


def test_a_machine_that_never_accepts_ssh_is_terminated(fake):
    fake.on["wait"] = lambda args: (1, "", "timed out")
    with pytest.raises(m.HbError, match="timed out"):
        m.rent("race", "h100", 60)
    assert fake.live == {}


def test_close_stands_the_watchdog_down(fake):
    machine = m.rent("race", "h100", 60)
    assert machine.close() is True
    assert machine.watchdog.stopped


def test_close_keeps_the_watchdog_when_termination_fails(fake, capsys):
    machine = m.rent("race", "h100", 60)
    fake.on["terminate"] = lambda args: (1, "", "503")
    assert machine.close() is False
    assert not machine.watchdog.stopped
    assert fake.verbs().count("terminate") == 3
    assert "MAY STILL BE BILLING" in capsys.readouterr().err


def test_terminate_treats_an_ended_machine_as_done(fake):
    assert m.terminate("r_gone") is True


def test_terminate_never_raises(fake):
    fake.on["terminate"] = lambda args: subprocess.TimeoutExpired("hb", 1)
    assert m.terminate("r_1") is False


def test_run_sends_the_script_over_stdin_not_argv(fake):
    assert m.Machine("r_1").run("echo SECRET", timeout=5) == "out"
    assert "SECRET" in fake.stdins[-1]
    assert not any("SECRET" in arg for arg in fake.calls[-1])


def test_upload_makes_the_local_path_absolute(fake):
    m.Machine("r_1").upload("a:b.gb", "fanout/rom.gb")
    assert fake.calls[-1][1].startswith("/")
    assert fake.calls[-1][2] == "r_1:fanout/rom.gb"


def test_errors_drop_keepalive_noise(fake):
    fake.on["exec"] = lambda args: (1, "", "keepalive\nkeepalive\nreal error")
    with pytest.raises(m.HbError, match="exited 1: real error"):
        m.Machine("r_1").run("x", 5)


def test_missing_hb_says_how_to_install_it(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(m.subprocess, "run", missing)
    with pytest.raises(m.HbError, match="cli.hyperbolic.ai"):
        m.hb("ls")


@pytest.mark.parametrize(("body", "code", "out"), [("cat; echo hi", 0, "hi\n"), ("false; echo no", 1, "")])
def test_remote_wrapper_survives_stdin_readers_and_keeps_the_exit_code(body, code, out):
    """Real bash: `cat` must not swallow the script, and a failure must surface."""
    proc = subprocess.run(
        ["bash", "-s"], input=m.REMOTE_WRAPPER.format(body=body), capture_output=True, text=True, timeout=10
    )
    assert (proc.returncode, proc.stdout) == (code, out)
