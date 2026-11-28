"""Regime history since the start of the data, using the same engine as the live check.

In the backtest the return to Normal is assumed to be confirmed on the first calm day.
"""
from __future__ import annotations

import pandas as pd

from .regime import regime_path


def regime_events(frame: pd.DataFrame, rules: dict) -> list[dict]:
    if frame.empty:
        return []
    return [{**e, "source": "backtest"} for e in regime_path(frame, rules).events]
