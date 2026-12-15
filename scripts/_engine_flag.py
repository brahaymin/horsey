"""Single switch for the engine tick's paper-TICKET order path (pod_engine.py alpaca-rth-tick -> _alpaca_rth.py).

Decision (CIO, Dec 15): paper tickets are traded by the daily paper runner only. The engine tick keeps its display and
push work, but places NO paper ticket orders unless this flag is turned on explicitly. Default: OFF.

On when either:
  - env HORSEY_ENGINE_TICKET_ORDERS is 1 / true / yes / on, or
  - the file pod/runner_control/ENGINE_TICKET_ORDERS_ON exists.

The daily runner refuses to start while this is on, so there is exactly one order path.
Pure, no network, no side effects.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

ENV = "HORSEY_ENGINE_TICKET_ORDERS"
FLAG_FILE = "ENGINE_TICKET_ORDERS_ON"
_TRUE = ("1", "true", "yes", "on")


def _root(root: Optional[Path] = None) -> Path:
    return Path(root or os.environ.get("HORSEY_ROOT") or Path(__file__).resolve().parents[1])


def flag_file(root: Optional[Path] = None) -> Path:
    return _root(root) / "pod" / "runner_control" / FLAG_FILE


def enabled(root: Optional[Path] = None) -> bool:
    if str(os.environ.get(ENV, "")).strip().lower() in _TRUE:
        return True
    try:
        return flag_file(root).exists()
    except OSError:
        return True      # cannot tell -> treat as on: the runner will not start (fail closed for the one-order-path rule)


def how(root: Optional[Path] = None) -> str:
    """Plain words for why it is on ('' when off)."""
    if str(os.environ.get(ENV, "")).strip().lower() in _TRUE:
        return "the engine order setting is turned on in the environment"
    try:
        if flag_file(root).exists():
            return "the engine order switch file is present"
    except OSError:
        return "the engine order switch could not be read"
    return ""
