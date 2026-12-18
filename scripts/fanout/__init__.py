"""Fan-out backends for parameter races.

`local` is the default and always available. `hyperbolic` is opt-in: it rents a
GPU machine through the `hb` CLI and costs money.
"""

from __future__ import annotations

from fanout.backend import RaceBackend, degraded_fitness
from fanout.local import LocalBackend

__all__ = ["LocalBackend", "RaceBackend", "degraded_fitness", "get_backend"]


def get_backend(name: str, **kwargs):
    """Resolve a backend by name."""
    if name == "local":
        return LocalBackend()
    if name == "hyperbolic":
        from fanout.hyperbolic_backend import HyperbolicBackend, HyperbolicSettings

        if not kwargs.get("cohort"):
            raise ValueError("hyperbolic backend needs a cohort")
        return HyperbolicBackend(HyperbolicSettings.from_env(**kwargs))
    raise ValueError(f"unknown backend: {name!r} (expected 'local' or 'hyperbolic')")
