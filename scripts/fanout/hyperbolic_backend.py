"""Hyperbolic backend — opt-in fan-out across containers on one rented machine.

Never the default. Selected with `--backend hyperbolic`, which needs the `hb`
CLI and a Hyperbolic credential, and spends money.

Shape: Hyperbolic rents whole GPU machines, and an arm is one CPU-bound emulator
process, so a machine per arm would pay for N idle GPUs. Instead one machine is
rented, the race image is built on it from docker/fanout/Dockerfile, and every
arm runs in its own container. Arms stay isolated (the agent writes notes and
frames beside its own code) and demonstrably run the same image.

The image carries neither the ROM nor any secret. The ROM is uploaded and
mounted read-only; secrets go in a private env file that dies with the machine.
Teardown is `machine.py`'s job.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from fanout import machine as hyperbolic
from fanout.backend import degraded_fitness
from fanout.staging import build_archive

# Races are CPU-bound, so the default is the cheapest machine, not the fastest GPU.
DEFAULT_GPU = "rtx-6000-pro"
IMAGE = "pokemon-fanout"
CONTAINER_ROM = "/tmp/rom.gb"
CONTAINER_STATE = "/tmp/start.state"
CONTAINER_FITNESS = "/tmp/fitness.json"
SIDECAR_PORT = 8080
SIDECAR_LOG = "/tmp/tapes-proxy.log"
DEFAULT_LLM_UPSTREAM = "https://api.anthropic.com"
HEARTBEAT_PREFIX = "capture_heartbeat="
# Docker is preinstalled, but the login user may not be in its group.
DOCKER = 'D=docker; docker info >/dev/null 2>&1 || D="sudo docker"'


@dataclass(frozen=True)
class HyperbolicSettings:
    """Everything the backend needs that must not live in the image."""

    cohort: str
    gpu: str = DEFAULT_GPU
    region: str = ""
    concurrency: int = 8
    run_timeout: int = 600
    setup_timeout: int = 1200
    # Backstop for a killed driver. See machine.py for what it does not cover.
    ttl_minutes: int = 60
    capture_base_url: str | None = None
    anthropic_api_key: str | None = None
    # When set, each container runs its own tapes proxy writing to this ONE
    # central store. Injected at launch, never baked into the image.
    postgres_dsn: str | None = None
    llm_upstream: str = DEFAULT_LLM_UPSTREAM
    extra_env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, cohort: str, **overrides) -> HyperbolicSettings:
        """Read the DSN, capture proxy, and upstream key from the launching shell."""
        return cls(
            cohort=cohort,
            capture_base_url=os.environ.get("FANOUT_CAPTURE_BASE_URL"),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY"),
            postgres_dsn=os.environ.get("TAPES_POSTGRES_DSN"),
            llm_upstream=os.environ.get("FANOUT_LLM_UPSTREAM", DEFAULT_LLM_UPSTREAM),
            **overrides,
        )


def build_sidecar_command(cohort: str, upstream: str) -> str:
    """Start the in-container tapes proxy and wait for its socket.

    `--project` is the cohort tag, so one fan-out is one queryable group. The
    DSN comes from the container's environment. A sidecar that never comes up
    must not fail the race: capture problems surface as an empty cohort.
    """
    return (
        f'nohup tapes serve proxy --postgres "$TAPES_POSTGRES_DSN" '
        f"--project {shlex.quote(cohort)} --provider anthropic "
        f"--upstream {shlex.quote(upstream)} --listen :{SIDECAR_PORT} > {SIDECAR_LOG} 2>&1 &\n"
        f"for i in $(seq 1 20); do "
        f"curl -s -o /dev/null http://127.0.0.1:{SIDECAR_PORT} && break; sleep 0.5; done"
    )


def build_heartbeat_command(cohort: str, label: str) -> str:
    """One tiny real /v1/messages call through the capture path, per arm.

    agent.py has no in-process LLM client (should_call_llm has no caller), so
    a race emits no capture traffic of its own yet. Until it does, this is how
    a fan-out proves its capture path end to end: one ~10-token request whose
    content carries the cohort and arm label. Content-addressing matters —
    tapes dedupes raw turns by request-body hash, so the body must be unique
    per arm or a whole race collapses into one row.

    The key and base URL come from the container's environment; they are never
    interpolated into this string.
    """
    body = json.dumps(
        {
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 4,
            "messages": [{"role": "user", "content": f"capture-heartbeat {cohort} {label} — reply OK"}],
        }
    )
    return (
        'curl -sf --max-time 60 "$ANTHROPIC_BASE_URL/v1/messages" '
        '-H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01" '
        f"-H 'content-type: application/json' -d {shlex.quote(body)} -o /dev/null"
    )


def build_agent_command(turns: int, params: dict, strategy: str, load_state: str | None = None) -> str:
    """The in-container agent invocation, mirroring `evolve.run_agent`'s flags.

    `--no-self-heal` and `--no-in-run-heal` matter as much here as locally: a
    race child that spawned its own healer would recurse.
    """
    cmd = (
        f"EVOLVE_PARAMS={shlex.quote(json.dumps(params))} "
        f"uv run scripts/agent.py {shlex.quote(CONTAINER_ROM)} "
        f"--max-turns {turns} --output-json {CONTAINER_FITNESS} "
        f"--no-self-heal --no-in-run-heal --strategy {shlex.quote(strategy)}"
    )
    if load_state:
        cmd += f" --load-state {shlex.quote(load_state)}"
    return cmd


def parse_fitness(raw: str, turns: int) -> dict:
    """Parse the fitness JSON a run wrote, degrading rather than raising."""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return degraded_fitness(turns)
    if not isinstance(parsed, dict) or "party_size" not in parsed:
        return degraded_fitness(turns)
    return parsed


class HyperbolicBackend:
    """Every variant in its own container, on one rented machine."""

    name = "hyperbolic"

    def __init__(self, settings: HyperbolicSettings):
        self.settings = settings

    def _env_for(self, label: str) -> dict[str, str]:
        """Per-arm env. Secrets are injected, never baked into the image."""
        s = self.settings
        # In-container provenance only; the capture tag is the sidecar's `--project`.
        env = {"FANOUT_COHORT": s.cohort, "FANOUT_VARIANT": label}
        if s.capture_base_url:
            # Capture-at-boundary: an already-running central proxy. This wins
            # over the DSN because a host commonly has BOTH — the DSN serves
            # host-side verification, while a loopback DSN inside a container
            # would resolve to the container's own empty database.
            env["ANTHROPIC_BASE_URL"] = s.capture_base_url
        elif s.postgres_dsn:
            # Capture-in-image: the container's own sidecar is the agent's
            # upstream. Needs a DSN reachable FROM the machine.
            env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{SIDECAR_PORT}"
            env["TAPES_POSTGRES_DSN"] = s.postgres_dsn
        if s.anthropic_api_key:
            env["ANTHROPIC_API_KEY"] = s.anthropic_api_key
        env.update(s.extra_env)
        return env

    def _container_script(self, turns: int, params: dict, label: str, strategy: str, load_state: str | None) -> str:
        """What runs inside the container. Stdout is the result and nothing else."""
        s = self.settings
        lines = []
        if s.postgres_dsn and not s.capture_base_url:
            lines.append(build_sidecar_command(s.cohort, s.llm_upstream))
        agent = build_agent_command(turns, params, strategy, CONTAINER_STATE if load_state else None)
        # The limit applies in the container, so a hung arm frees its slot.
        lines.append(f"timeout {s.run_timeout} bash -c {shlex.quote(agent)} >/tmp/agent.log 2>&1")
        lines.append("rc=$?")
        if strategy != "low" and s.anthropic_api_key and (s.capture_base_url or s.postgres_dsn):
            # Recorded, not fatal: a race with broken capture still ranks its variants.
            lines.append(f"{build_heartbeat_command(s.cohort, label)}; echo {HEARTBEAT_PREFIX}$?")
        lines.append(
            f"cat {CONTAINER_FITNESS} 2>/dev/null || "
            '{ echo "agent wrote no fitness (exit $rc)" >&2; tail -n 5 /tmp/agent.log >&2; exit 1; }'
        )
        return "\n".join(lines)

    def _arm_script(self, index: int, env: dict[str, str], container_script: str, load_state: str | None) -> str:
        """What runs on the machine: write the arm's files, then run its container."""
        if any("\n" in v for v in env.values()):
            raise ValueError("an environment value contains a newline, which docker --env-file cannot carry")
        env_file = "\n".join(f"{k}={v}" for k, v in env.items())
        mounts = f'-v "$HOME/fanout/rom.gb:{CONTAINER_ROM}:ro" -v "$d/arm.sh:/arm.sh:ro"'
        if load_state:
            mounts += f' -v "$HOME/fanout/start.state:{CONTAINER_STATE}:ro"'
        return (
            f'd="$HOME/fanout/arm-{index}"; umask 077; mkdir -p "$d"; {DOCKER}\n'
            f"printf '%s\\n' {shlex.quote(env_file)} > \"$d/env\"\n"
            f"printf '%s\\n' {shlex.quote(container_script)} > \"$d/arm.sh\"\n"
            f'$D run --rm --env-file "$d/env" {mounts} {IMAGE} bash /arm.sh'
        )

    def _setup(self, machine: hyperbolic.Machine, rom: str, load_state: str | None) -> None:
        """Upload the inputs and build the image."""
        machine.run('mkdir -p "$HOME/fanout/src"', timeout=60)
        with tempfile.TemporaryDirectory(prefix="fanout-") as tmp:
            archive = Path(tmp) / "src.tar.gz"
            count = build_archive(archive)
            print(f"[fanout] uploading {count} files and building the race image", file=sys.stderr)
            machine.upload(str(archive), "fanout/src.tar.gz")
        # The ROM is uploaded, never baked: it is not ours to redistribute.
        machine.upload(rom, "fanout/rom.gb")
        if load_state:
            machine.upload(load_state, "fanout/start.state")
        machine.run(
            f'cd "$HOME/fanout/src"; tar -xzf ../src.tar.gz; {DOCKER}\n'
            f"$D build --platform=linux/amd64 -f docker/fanout/Dockerfile -t {IMAGE} . >&2",
            timeout=self.settings.setup_timeout,
        )

    def _run_one(self, machine, index, turns, params, label, strategy, load_state) -> dict:
        start = time.monotonic()
        try:
            container = self._container_script(turns, params, label, strategy, load_state)
            script = self._arm_script(index, self._env_for(label), container, load_state)
            # Allow for the sidecar, heartbeat and container start on top of the run.
            out = machine.run(script, timeout=self.settings.run_timeout + 120)
            heartbeat = None
            if out.startswith(HEARTBEAT_PREFIX):
                first, out = out.split("\n", 1)
                heartbeat = first.removeprefix(HEARTBEAT_PREFIX)
            fitness = parse_fitness(out, turns)
            if heartbeat is not None:
                fitness["capture_heartbeat"] = "ok" if heartbeat == "0" else f"failed (exit {heartbeat})"
        except Exception as exc:  # noqa: BLE001 - one bad variant must not abort a race
            # Degrade, but say why, so diagnosing it means reading the summary.
            fitness = degraded_fitness(turns)
            fitness["fanout_error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        # score() reads its keys via .get, so an extra key never affects ranking.
        fitness["fanout_elapsed"] = round(time.monotonic() - start, 1)
        return fitness

    def run_batch(
        self,
        rom: str,
        turns: int,
        candidates: list[dict],
        load_state: str | None = None,
        strategy: str = "low",
    ) -> list[dict]:
        """Race every candidate. Raises HbError only if there is no machine to race on."""
        s = self.settings
        machine = hyperbolic.rent(s.cohort, s.gpu, s.ttl_minutes, s.region)
        pool = ThreadPoolExecutor(max_workers=s.concurrency)
        try:
            self._setup(machine, rom, load_state)
            futures = [
                pool.submit(
                    self._run_one, machine, i, turns, p, str(p.get("label", f"variant_{i}")), strategy, load_state
                )
                for i, p in enumerate(candidates)
            ]
            return [f.result() for f in futures]
        finally:
            # Terminate before joining the workers: on Ctrl-C, waiting for arms
            # to finish first would keep the machine billing.
            pool.shutdown(wait=False, cancel_futures=True)
            machine.close()
