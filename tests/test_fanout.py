"""Tests for the fan-out backends and runner.

The rented machine is faked: these tests must never reach billable
infrastructure. Renting and teardown themselves are covered in test_machine.py.
"""

from __future__ import annotations

import json
import tarfile
import types

import pytest
from fanout import get_backend
from fanout.backend import degraded_fitness
from fanout.hyperbolic_backend import (
    HyperbolicBackend,
    HyperbolicSettings,
    build_agent_command,
    build_heartbeat_command,
    build_sidecar_command,
    parse_fitness,
)
from fanout.local import LocalBackend
from fanout.machine import HbError

# ── backend contract ──────────────────────────────────────────────────


def test_degraded_fitness_has_every_key_score_reads():
    from evolve import score

    fitness = degraded_fitness(500)
    assert fitness["turns"] == 500
    assert fitness["stuck_count"] == 500
    # The point of the shape: scoring a failure must not raise.
    assert isinstance(score(fitness), (int, float))


# ── local backend ─────────────────────────────────────────────────────


def test_local_backend_runs_each_candidate_in_order(monkeypatch):
    seen = []

    def fake_run_agent(rom, turns, params, load_state=None, strategy=None):
        seen.append((rom, turns, params["n"], load_state, strategy))
        return {"party_size": params["n"]}

    monkeypatch.setattr("fanout.local.run_agent", fake_run_agent)
    out = LocalBackend().run_batch("rom.gb", 10, [{"n": 1}, {"n": 2}], strategy="medium")

    assert [f["party_size"] for f in out] == [1, 2]
    assert seen[0] == ("rom.gb", 10, 1, None, "medium")


def test_local_backend_defaults_to_heuristic_tier(monkeypatch):
    captured = {}

    def fake_run_agent(rom, turns, params, load_state=None, strategy=None):
        captured["strategy"] = strategy
        return {}

    monkeypatch.setattr("fanout.local.run_agent", fake_run_agent)
    LocalBackend().run_batch("rom.gb", 10, [{}])
    # low makes zero LLM calls; a different default would silently cost money.
    assert captured["strategy"] == "low"


# ── backend registry ──────────────────────────────────────────────────


def test_get_backend_local():
    assert isinstance(get_backend("local"), LocalBackend)


def test_get_backend_unknown_name():
    with pytest.raises(ValueError, match="unknown backend"):
        get_backend("ec2")


def test_get_backend_hyperbolic_requires_cohort():
    with pytest.raises(ValueError, match="needs a cohort"):
        get_backend("hyperbolic")


def test_get_backend_hyperbolic_builds():
    backend = get_backend("hyperbolic", cohort="c", gpu="h200", concurrency=2)
    assert isinstance(backend, HyperbolicBackend)
    assert (backend.settings.gpu, backend.settings.concurrency) == ("h200", 2)


# ── hyperbolic backend ────────────────────────────────────────────────


class FakeMachine:
    """Answers arm scripts with `arm_output`; setup scripts with nothing."""

    id = "r_1"

    def __init__(self, arm_output='{"party_size": 3}'):
        self.arm_output = arm_output
        self.scripts = []
        self.uploads = []
        self.closed = 0

    def run(self, script, timeout):
        self.scripts.append(script)
        if "run --rm" not in script:
            return ""
        out = self.arm_output(script) if callable(self.arm_output) else self.arm_output
        if isinstance(out, BaseException):
            raise out
        return out

    def upload(self, src, dst, timeout=600):
        self.uploads.append((src, dst))

    def close(self):
        self.closed += 1
        return True

    @property
    def arms(self):
        return [s for s in self.scripts if "run --rm" in s]


@pytest.fixture
def race(monkeypatch):
    """Run a batch on a FakeMachine: race(machine, candidates, strategy=..., **settings)."""
    monkeypatch.setattr("fanout.hyperbolic_backend.build_archive", lambda dest: 1)

    def run(machine, candidates, strategy="low", load_state=None, **settings):
        monkeypatch.setattr("fanout.hyperbolic_backend.hyperbolic.rent", lambda *a: machine)
        backend = HyperbolicBackend(HyperbolicSettings(cohort="cohort-1", **settings))
        return backend.run_batch("/rom.gb", 7, candidates, load_state=load_state, strategy=strategy)

    return run


def test_build_agent_command_carries_params_and_disables_nested_healing():
    cmd = build_agent_command(500, {"door_cooldown": 4}, "low")
    assert "EVOLVE_PARAMS=" in cmd and "door_cooldown" in cmd
    assert "--max-turns 500" in cmd
    # A race child spawning its own healer would recurse.
    assert "--no-self-heal" in cmd and "--no-in-run-heal" in cmd


@pytest.mark.parametrize("raw", ['{"not_fitness": 1}', "not json at all", "", "[1, 2, 3]"])
def test_parse_fitness_degrades_on_bad_payloads(raw):
    assert parse_fitness(raw, 99)["stuck_count"] == 99


def test_settings_from_env_reads_secrets_not_image(monkeypatch):
    monkeypatch.setenv("FANOUT_CAPTURE_BASE_URL", "http://capture:8080")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("TAPES_POSTGRES_DSN", "postgres://db")
    monkeypatch.setenv("FANOUT_LLM_UPSTREAM", "https://upstream")
    s = HyperbolicSettings.from_env(cohort="c")
    assert s.capture_base_url == "http://capture:8080"
    assert s.anthropic_api_key == "sk-test"
    assert s.postgres_dsn == "postgres://db"
    assert s.llm_upstream == "https://upstream"


def _env(**settings):
    return HyperbolicBackend(HyperbolicSettings(cohort="cohort-1", **settings))._env_for("arm-0")


def test_env_routes_llm_through_the_central_proxy():
    env = _env(capture_base_url="http://capture:8080", anthropic_api_key="sk-x", extra_env={"A": "b"})
    assert (env["FANOUT_COHORT"], env["FANOUT_VARIANT"], env["A"]) == ("cohort-1", "arm-0", "b")
    assert env["ANTHROPIC_BASE_URL"] == "http://capture:8080"
    assert env["ANTHROPIC_API_KEY"] == "sk-x"


def test_dsn_mode_points_agent_at_the_local_sidecar():
    env = _env(postgres_dsn="postgres://db")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080"
    assert env["TAPES_POSTGRES_DSN"] == "postgres://db"


def test_boundary_wins_and_the_dsn_stays_home_when_both_are_set():
    env = _env(capture_base_url="http://capture", postgres_dsn="postgres://u:p@127.0.0.1/db")
    assert env["ANTHROPIC_BASE_URL"] == "http://capture"
    assert "TAPES_POSTGRES_DSN" not in env


def test_env_omits_absent_secrets():
    assert set(_env()) == {"FANOUT_COHORT", "FANOUT_VARIANT"}


def test_sidecar_command_tags_cohort_and_never_inlines_the_dsn():
    cmd = build_sidecar_command("race-1", "https://api.anthropic.com")
    # --project is the cohort tag that makes a fan-out one queryable group.
    assert "--project race-1" in cmd and "--upstream https://api.anthropic.com" in cmd
    assert '"$TAPES_POSTGRES_DSN"' in cmd


def test_sidecar_is_awaited_before_the_agent_and_only_with_a_dsn(race):
    machine = FakeMachine()
    race(machine, [{}], postgres_dsn="postgres://db")
    script = machine.arms[0]
    assert script.index("tapes serve proxy") < script.index("seq 1 20") < script.index("scripts/agent.py")

    for settings in ({}, {"postgres_dsn": "postgres://db", "capture_base_url": "http://capture"}):
        machine = FakeMachine()
        race(machine, [{}], **settings)
        assert "tapes serve proxy" not in machine.arms[0]


def test_run_batch_builds_once_and_returns_fitness_in_candidate_order(race):
    def output(script):
        return json.dumps({"party_size": 1 if "FANOUT_VARIANT=a" in script else 2})

    machine = FakeMachine(output)
    out = race(machine, [{"label": "a"}, {"label": "b"}])
    assert [f["party_size"] for f in out] == [1, 2]
    assert all(f["fanout_elapsed"] >= 0 for f in out)
    assert sum("docker/fanout/Dockerfile" in s for s in machine.scripts) == 1
    assert ("/rom.gb", "fanout/rom.gb") in machine.uploads
    assert machine.closed == 1


def test_unlabeled_candidates_get_positional_labels(race):
    machine = FakeMachine()
    race(machine, [{}])
    assert "FANOUT_VARIANT=variant_0" in machine.arms[0]


def test_load_state_is_uploaded_and_mounted(race):
    machine = FakeMachine()
    race(machine, [{}], load_state="/w/wedge.state")
    assert ("/w/wedge.state", "fanout/start.state") in machine.uploads
    assert "fanout/start.state:/tmp/start.state:ro" in machine.arms[0]
    assert "--load-state /tmp/start.state" in machine.arms[0]


def test_failed_arm_degrades_and_records_why(race):
    machine = FakeMachine(lambda s: HbError("boom") if "FANOUT_VARIANT=bad" in s else '{"party_size": 3}')
    bad, good = race(machine, [{"label": "bad"}, {"label": "good"}])
    assert bad["stuck_count"] == 7 and "HbError: boom" in bad["fanout_error"]
    assert good["party_size"] == 3 and "fanout_error" not in good
    assert machine.closed == 1


def test_multiline_env_value_is_refused(race):
    out = race(FakeMachine(), [{}], extra_env={"K": "a\nINJECTED=1"})
    assert "newline" in out[0]["fanout_error"]


def test_setup_failure_still_terminates(race, monkeypatch):
    machine = FakeMachine()
    monkeypatch.setattr(machine, "upload", lambda *a, **k: (_ for _ in ()).throw(HbError("scp failed")))
    with pytest.raises(HbError, match="scp failed"):
        race(machine, [{}])
    assert machine.closed == 1


def test_interrupt_terminates_the_machine(race):
    machine = FakeMachine(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        race(machine, [{}])
    assert machine.closed == 1


def test_heartbeat_command_is_unique_per_arm_and_leaks_no_secrets():
    a = build_heartbeat_command("race-1", "arm-0")
    # tapes dedupes raw turns by body hash — identical bodies collapse a race.
    assert a != build_heartbeat_command("race-1", "arm-1") and "arm-0" in a and "race-1" in a
    assert "$ANTHROPIC_API_KEY" in a and "sk-" not in a


CAPTURE = {"anthropic_api_key": "sk-x", "capture_base_url": "http://capture"}


@pytest.mark.parametrize(("code", "expected"), [("0", "ok"), ("22", "failed (exit 22)")])
def test_heartbeat_result_is_recorded_beside_the_fitness(race, code, expected):
    machine = FakeMachine(f'capture_heartbeat={code}\n{{"party_size": 3}}')
    out = race(machine, [{}], strategy="medium", **CAPTURE)
    assert "capture-heartbeat cohort-1" in machine.arms[0]
    assert out[0]["capture_heartbeat"] == expected and out[0]["party_size"] == 3


@pytest.mark.parametrize(
    ("strategy", "settings"),
    [("low", CAPTURE), ("medium", {}), ("medium", {"capture_base_url": "http://c"})],
)
def test_no_heartbeat_unless_paid_tier_key_and_capture(race, strategy, settings):
    machine = FakeMachine()
    assert "capture_heartbeat" not in race(machine, [{}], strategy=strategy, **settings)[0]
    assert "capture-heartbeat" not in machine.arms[0]


# ── cli ───────────────────────────────────────────────────────────────


def test_build_work_list_is_deterministic_for_a_seed():
    from fanout.cli import build_work_list

    assert build_work_list(3, "navigation-thrash", 7) == build_work_list(3, "navigation-thrash", 7)


def test_build_work_list_labels_arms():
    from fanout.cli import build_work_list

    assert [v["label"] for v in build_work_list(2, "no-progress", 1)] == ["no-progress-0", "no-progress-1"]


def test_build_work_list_falls_back_for_unknown_rule():
    from fanout.cli import build_work_list

    assert build_work_list(1, "not-a-rule", 0)[0]["label"].startswith("navigation-thrash")


def test_summarize_ranks_by_score():
    from fanout.cli import summarize

    out = summarize([{"label": "lo", "score": 1.0}, {"label": "hi", "score": 9.0}], 12.34, "local", "c1")
    assert out["winner"] == "hi"
    assert out["arms"] == 2
    assert out["cohort"] == "c1"


def test_summarize_handles_empty_results():
    from fanout.cli import summarize

    assert summarize([], 0.0, "local", "c")["winner"] is None


def test_cli_missing_rom_exits_two(capsys):
    from fanout.cli import main

    assert main(["--rom", "/does/not/exist.gb"]) == 2
    assert "ROM not found" in capsys.readouterr().err


def test_cli_local_run_writes_summary(tmp_path, monkeypatch, capsys):
    from fanout import cli

    rom = tmp_path / "r.gb"
    rom.write_bytes(b"\x00")
    out_json = tmp_path / "out.json"

    monkeypatch.setattr(
        cli,
        "get_backend",
        lambda name, **kw: types.SimpleNamespace(run_batch=lambda *a, **k: [{"party_size": 2}, {"party_size": 5}]),
    )
    assert cli.main(["--rom", str(rom), "--variants", "2", "--output-json", str(out_json)]) == 0

    written = json.loads(out_json.read_text())
    assert written["arms"] == 2
    assert written["backend"] == "local"
    assert "cohort" in capsys.readouterr().out


def test_cli_hyperbolic_passes_options_through_and_warns(tmp_path, monkeypatch, capsys):
    from fanout import cli

    rom = tmp_path / "r.gb"
    rom.write_bytes(b"\x00")
    seen = {}

    def capture(name, **kwargs):
        seen.update(name=name, kwargs=kwargs)
        return types.SimpleNamespace(run_batch=lambda *a, **k: [{}])

    monkeypatch.setattr(cli, "get_backend", capture)
    argv = ["--rom", str(rom), "--backend", "hyperbolic", "--cohort", "race-9", "--variants", "1"]
    assert cli.main([*argv, "--concurrency", "4", "--gpu", "h100", "--region", "us-east-1", "--ttl", "30"]) == 0
    assert seen["name"] == "hyperbolic"
    assert seen["kwargs"] == {
        "cohort": "race-9",
        "gpu": "h100",
        "region": "us-east-1",
        "ttl_minutes": 30,
        "concurrency": 4,
    }
    assert "billed until" in capsys.readouterr().err


def test_cli_reports_a_machine_failure_without_a_traceback(tmp_path, monkeypatch, capsys):
    from fanout import cli

    rom = tmp_path / "r.gb"
    rom.write_bytes(b"\x00")

    def fail(*a, **k):
        raise HbError("no capacity")

    monkeypatch.setattr(cli, "get_backend", lambda name, **kw: types.SimpleNamespace(run_batch=fail))
    assert cli.main(["--rom", str(rom), "--backend", "hyperbolic"]) == 1
    assert "no capacity" in capsys.readouterr().err


def test_cli_warns_when_strategy_costs_money(tmp_path, monkeypatch, capsys):
    from fanout import cli

    rom = tmp_path / "r.gb"
    rom.write_bytes(b"\x00")
    monkeypatch.setattr(cli, "get_backend", lambda name, **kw: types.SimpleNamespace(run_batch=lambda *a, **k: [{}]))
    cli.main(["--rom", str(rom), "--variants", "1", "--strategy", "medium"])
    assert "costs money" in capsys.readouterr().err


def test_cli_interrupt_exits_130(tmp_path, monkeypatch, capsys):
    from fanout import cli

    rom = tmp_path / "r.gb"
    rom.write_bytes(b"\x00")

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "get_backend", lambda name, **kw: types.SimpleNamespace(run_batch=interrupt))
    assert cli.main(["--rom", str(rom)]) == 130
    assert "interrupted" in capsys.readouterr().err


# ── staging ───────────────────────────────────────────────────────────


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A miniature repo root, so tests never archive 800 real files."""
    from fanout import staging

    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/agent.py").write_text("print('hi')")
    monkeypatch.setattr(staging, "REPO_ROOT", root)

    def fake_git(cmd, **kw):
        listing = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
        # git can list a path that is gone from the working tree.
        return types.SimpleNamespace(stdout="\n".join([*listing, "ghost/gone.py"]))

    monkeypatch.setattr(staging.subprocess, "run", fake_git)
    return root


def test_archive_holds_the_git_listing(fake_repo, tmp_path):
    from fanout.staging import build_archive

    assert build_archive(tmp_path / "a.tgz") == 1
    with tarfile.open(tmp_path / "a.tgz") as tar:
        assert tar.getnames() == ["scripts/agent.py"]


@pytest.mark.parametrize("name", ["sneaky.gb", "wedge.state", ".env", "api-key-PROD.txt"])
def test_archive_refuses_roms_and_secrets(fake_repo, tmp_path, name):
    from fanout.staging import build_archive

    (fake_repo / "scripts" / name).write_text("x")
    with pytest.raises(SystemExit, match="REFUSING"):
        build_archive(tmp_path / "a.tgz")
    assert not (tmp_path / "a.tgz").exists()
