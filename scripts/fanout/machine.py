"""A rented Hyperbolic GPU machine, driven through the `hb` CLI.

Everything that can leak money lives here, so it is in one place to get right.
A machine bills from the moment it accepts SSH until it is terminated, and the
API has no server-side expiry, so there are three layers:

1. callers terminate in a `finally`, and `terminate` confirms rather than hopes;
2. a rent whose outcome is unknown is reconciled by its unique label;
3. a detached watchdog process terminates the machine at its TTL if this driver
   is killed outright. It runs on THIS computer: it survives a SIGKILL of the
   driver, but not a reboot, and it fires late if the computer was asleep.

Remote scripts travel over stdin, never argv, so secrets inside them do not show
up in a process listing on either side.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass

HB_TIMEOUT = 60
WATCHDOG = """
while [ "$(date +%s)" -lt "$1" ]; do sleep 20; done
for _ in 1 2 3 4 5; do hb compute terminate "$2" --yes && exit 0; sleep 60; done
"""
# The body is a function so bash reads all of it before running any of it;
# otherwise a command that reads stdin would swallow the rest of the script.
# The keepalive stops a long silent command from losing its SSH connection.
REMOTE_WRAPPER = """main() {{
set -euo pipefail
{body}
}}
( while sleep 20 </dev/null >/dev/null 2>&1; do echo keepalive >&2; done ) &
trap "kill $! 2>/dev/null" EXIT
main </dev/null
"""


class HbError(RuntimeError):
    """An `hb` command failed, or `hb` is not installed."""


def hb(*args: str, stdin: str | None = None, timeout: float = HB_TIMEOUT, check: bool = True):
    """Run `hb compute ...`, raising HbError on failure unless check=False."""
    try:
        proc = subprocess.run(
            ["hb", "compute", *args],
            # Without stdin, hand over an empty one: hb must never wait on a prompt.
            input=stdin or "",
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise HbError("hb not found: install it with `curl -fsSL https://cli.hyperbolic.ai | sh`") from None
    except subprocess.TimeoutExpired:
        raise HbError(f"hb compute {args[0]} timed out after {timeout:.0f}s") from None
    if check and proc.returncode != 0:
        detail = proc.stderr.replace("keepalive\n", "").strip()[-400:]
        raise HbError(f"hb compute {args[0]} exited {proc.returncode}: {detail}")
    return proc


def active_machines() -> list[dict]:
    return json.loads(hb("ls", "--json").stdout) or []


def unique_label(prefix: str) -> str:
    """A label no other machine has, so reconciling by label is safe."""
    slug = re.sub(r"[^a-z0-9-]+", "-", prefix.lower()).strip("-")[:40]
    return f"{slug}-{secrets.token_hex(3)}"


def terminate(machine_id: str, attempts: int = 3) -> bool:
    """Terminate a machine. True once the API accepts it or no longer lists it.

    Never raises: this runs in `finally` blocks and must not mask a result. A
    failure is printed loudly instead, because the machine is still billing.
    """
    for attempt in range(attempts):
        if attempt:
            time.sleep(5)
        try:
            if hb("terminate", machine_id, "--yes", check=False).returncode == 0:
                return True
            if all(m.get("rentalId") != machine_id for m in active_machines()):
                return True  # already ended
        except (HbError, ValueError):
            continue
    print(
        f"[hyperbolic] WARNING: could not terminate {machine_id}. IT MAY STILL BE BILLING. "
        f"Run: hb compute terminate {machine_id} --yes",
        file=sys.stderr,
    )
    return False


def _reap_label(label: str) -> None:
    """Terminate whatever a failed or interrupted rent may have created."""
    try:
        for m in active_machines():
            if m.get("label") == label:
                terminate(m["rentalId"])
    except (HbError, ValueError):
        print(f"[hyperbolic] WARNING: check `hb compute ls` for a machine labelled {label}", file=sys.stderr)


@dataclass
class Machine:
    id: str
    watchdog: subprocess.Popen | None = None

    def _identity(self) -> list[str]:
        # Only needed when ssh would not pick the right private key by itself.
        path = os.environ.get("HYPERBOLIC_SSH_IDENTITY")
        return ["-i", path] if path else []

    def run(self, script: str, timeout: float) -> str:
        """Run a bash script on the machine and return its stdout."""
        body = REMOTE_WRAPPER.format(body=script)
        return hb("exec", *self._identity(), self.id, "--", "bash", "-s", stdin=body, timeout=timeout).stdout

    def upload(self, src: str, dst: str, timeout: float = 600) -> None:
        # Absolute: scp would read a relative path with a colon as a remote one.
        hb("cp", *self._identity(), os.path.abspath(src), f"{self.id}:{dst}", timeout=timeout)

    def close(self) -> bool:
        """Terminate. The watchdog is only stood down once that is confirmed."""
        done = terminate(self.id)
        if done and self.watchdog:
            self.watchdog.terminate()
        return done


def rent(prefix: str, gpu: str, ttl_minutes: int, region: str = "", ready_timeout_minutes: int = 15) -> Machine:
    """Rent a one-GPU VM and wait until it accepts SSH."""
    label = unique_label(prefix)
    args = ["rent", gpu, "--count", "1", "--type", "vm", "--label", label, "--yes"]
    if region:
        args += ["--region", region]
    if os.environ.get("HYPERBOLIC_SSH_KEY_ID"):
        args += ["--ssh-key-id", os.environ["HYPERBOLIC_SSH_KEY_ID"]]
    try:
        machine = Machine(hb(*args, timeout=120).stdout.strip())
        if not machine.id:
            raise HbError("hb compute rent printed no machine id")
    except BaseException:  # including Ctrl-C: the request may already have landed
        _reap_label(label)
        raise
    try:
        machine.watchdog = subprocess.Popen(
            ["sh", "-c", WATCHDOG, "hyperbolic-watchdog", str(int(time.time()) + ttl_minutes * 60), machine.id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        print(f"[hyperbolic] rented {gpu} {machine.id}; waiting for SSH", file=sys.stderr)
        hb("wait", machine.id, "--timeout", f"{ready_timeout_minutes}m", timeout=ready_timeout_minutes * 60 + 30)
    except BaseException:
        machine.close()
        raise
    return machine
