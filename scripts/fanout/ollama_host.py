#!/usr/bin/env python3
"""On-demand Ollama host on a Hyperbolic GPU machine — the cloud arm of the bench.

The model bench is already host-agnostic: `run_model_evals.py` talks to
whatever `OLLAMA_HOST_URL` names, which is how local vs cloud Ollama stay one
harness. This adds a fourth backend the same way — rent a GPU machine, pull
roster models onto it, print the URL. Nothing downstream changes:

    uv run scripts/fanout/ollama_host.py up --models gpt-oss-120b
    OLLAMA_HOST_URL=<printed url> uv run python scripts/run_model_evals.py --models gpt-oss-120b
    uv run scripts/fanout/ollama_host.py down

Models are named by their `local_models.py` roster alias (ROSTER plus the
cloud-only HYPERBOLIC_ROSTER).

Ollama listens on the machine's loopback only, and the printed URL is this
computer's end of an SSH tunnel, so nothing is exposed to the internet. The
local port is not 11434, so a local Ollama can keep running.

The machine bills until `down`. A watchdog on this computer terminates it at the
TTL (default 2h); see machine.py for what that does not cover.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR.parent) not in sys.path:  # pragma: no cover - direct-execution only
    sys.path.insert(0, str(SCRIPT_DIR.parent))

from local_models import BY_ALIAS, HYPERBOLIC_BY_ALIAS  # noqa: E402

from fanout import machine as hyperbolic  # noqa: E402

DEFAULT_GPU = "h100"  # what the existing cloud benchmark rows were measured on
OLLAMA_PORT = 11434
LOCAL_PORT = 11435
STATE_FILE = SCRIPT_DIR.parent.parent / "runs" / "fanout" / "ollama_host.json"
# The installer starts a systemd service with its own model store. Ours replaces
# it, with the store on the machine's largest disk: a 65 GB model may not fit on
# the root disk when the local NVMe is mounted separately.
PROVISION = f"""
command -v ollama >/dev/null || curl -fsSL https://ollama.com/install.sh | sh >&2
sudo systemctl disable --now ollama >/dev/null 2>&1 || true
disk=$(df -l --output=avail,target -x tmpfs -x devtmpfs -x overlay -x squashfs | tail -n +2 | sort -n | tail -n 1)
disk=$(echo "$disk" | awk '{{print $2}}')
if [ "$disk" = / ]; then store="$HOME/.ollama/models"; mkdir -p "$store"
else store="$disk/ollama-models"; sudo mkdir -p "$store"; sudo chown "$(id -u)" "$store"; fi
OLLAMA_HOST=127.0.0.1:{OLLAMA_PORT} OLLAMA_MODELS="$store" \\
    nohup setsid ollama serve >/tmp/ollama.log 2>&1 </dev/null &
for i in $(seq 1 30); do
    curl -s -o /dev/null http://127.0.0.1:{OLLAMA_PORT} && exit 0
    sleep 1
done
tail -n 20 /tmp/ollama.log >&2
exit 1
"""


def resolve_models(aliases: list[str]) -> list[str]:
    """Roster aliases -> ollama model tags; unknown names are an error, not a
    silent pull of whatever Ollama guesses."""
    tags = []
    for alias in aliases:
        # The host runs both tiers: everything the local card runs, plus the
        # models that exist in HYPERBOLIC_ROSTER because the local card is 32 GB.
        spec = BY_ALIAS.get(alias) or HYPERBOLIC_BY_ALIAS.get(alias)
        if spec is None:
            raise SystemExit(f"unknown roster alias {alias!r} — see ROSTER and HYPERBOLIC_ROSTER in local_models.py")
        tags.append(spec.tag)
    return tags


def save_state(machine_id: str, url: str, tunnel_pid: int) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state = {"machine_id": machine_id, "url": url, "tunnel_pid": tunnel_pid, "created_at": time.time()}
    STATE_FILE.write_text(json.dumps(state))


def load_state() -> dict | None:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def is_tunnel(url: str) -> bool:
    """Whether a URL is this host's tunnel: a loopback address, but not the local card."""
    state = load_state()
    return bool(state) and state.get("url") == url.rstrip("/")


def open_tunnel(machine: hyperbolic.Machine) -> subprocess.Popen:
    """Forward LOCAL_PORT to ollama on the machine, outliving this process."""
    log = STATE_FILE.parent / "ollama_tunnel.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as out:
        tunnel = subprocess.Popen(
            ["hb", "compute", "forward", *machine._identity(), machine.id, f"{LOCAL_PORT}:{OLLAMA_PORT}"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        )
    for _ in range(30):
        if tunnel.poll() is not None:
            break  # e.g. the port is taken; the log says why
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{LOCAL_PORT}/api/tags", timeout=5):
                return tunnel
        except OSError:
            time.sleep(1)
    close_tunnel(tunnel.pid, machine.id)
    raise SystemExit(f"tunnel to {machine.id} failed: {log.read_text()[-300:]}")


def close_tunnel(pid: int, machine_id: str) -> None:
    """Stop the tunnel, checking first that the pid is still that tunnel."""
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    if machine_id in ps.stdout:
        try:
            os.killpg(pid, signal.SIGTERM)  # hb and the ssh it started
        except ProcessLookupError:
            pass


def up(aliases: list[str], ttl_minutes: int = 120, gpu: str = DEFAULT_GPU, region: str = "") -> str:
    """Rent the host, pull the models, open the tunnel, print and return the URL."""
    tags = resolve_models(aliases)
    existing = load_state()
    if existing:
        raise SystemExit(f"host already up ({existing['url']}) — run `down` first, one host at a time")

    machine = hyperbolic.rent("ollama-bench-host", gpu, ttl_minutes, region)
    tunnel = None
    try:
        print("[host] installing ollama ...", file=sys.stderr)
        machine.run(PROVISION, timeout=600)
        for tag in tags:
            print(f"[host] pulling {tag} ...", file=sys.stderr)
            machine.run(
                f"ollama pull {tag} >/dev/null 2>/tmp/pull.log || {{ tail -c 300 /tmp/pull.log >&2; exit 1; }}", 1800
            )
        tunnel = open_tunnel(machine)
        url = f"http://127.0.0.1:{LOCAL_PORT}"
        save_state(machine.id, url, tunnel.pid)
    except BaseException:
        if tunnel:
            close_tunnel(tunnel.pid, machine.id)
        machine.close()  # a half-built host must not survive to bill idle
        raise

    print(f"[host] up: {url} (ttl {ttl_minutes}m, models: {', '.join(tags)})", file=sys.stderr)
    print(url)
    return url


def down() -> int:
    """Tear the host down by state file; idempotent."""
    state = load_state()
    if not state:
        print("[host] no host recorded — nothing to do", file=sys.stderr)
        return 0
    close_tunnel(state["tunnel_pid"], state["machine_id"])
    if not hyperbolic.terminate(state["machine_id"]):
        return 1  # keep the state: it names a machine that may still be billing
    print(f"[host] terminated {state['machine_id']}", file=sys.stderr)
    STATE_FILE.unlink(missing_ok=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="On-demand Ollama host on a Hyperbolic GPU machine")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("up", help="rent the host and pull models")
    p_up.add_argument(
        "--models", default="qwen38-27b", help="comma-separated roster aliases (ROSTER or HYPERBOLIC_ROSTER)"
    )
    p_up.add_argument("--ttl", type=int, default=120, help="minutes before a watchdog terminates the machine")
    p_up.add_argument("--gpu", default=DEFAULT_GPU, help="GPU model; see `hb compute discover`")
    p_up.add_argument("--region", default="", help="region (default: cheapest available)")
    sub.add_parser("down", help="tear the host down")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "up":
            up([a.strip() for a in args.models.split(",") if a.strip()], args.ttl, args.gpu, args.region)
            return 0
        return down()
    except hyperbolic.HbError as exc:
        print(f"[host] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - entrypoint
    sys.exit(main())
