"""Regime state machine based on "Erfolgreich wissenschaftlich investieren" (2nd ed., p. 46,
"Steuerung der Regimes in Krisen (vereinfacht)"), with the book's stress signals made explicit:

    Normal -> Crisis       > 20% below the 3-year high (USD or EUR view) AND VIX >= 30
    Crisis -> Escalation   > 25% below the Crisis start level (USD or EUR)
    Escalation -> Crisis   > 50% above the 3-year low (USD or EUR)
    Crisis -> Normal       confirmed by the user; a reminder is sent when price, VIX and
                           corporate bond spreads (Moody's Baa - 10y Treasury) have calmed down

The regime is path-dependent, so it is computed by replaying the full daily history.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

REGIMES = ("normal", "crisis", "escalation")
RANK = {r: i for i, r in enumerate(REGIMES)}
LABEL = {"normal": "Normal", "crisis": "Crisis", "escalation": "Escalation"}
ASSETS = ("acwi", "small_cap", "gov_bonds", "ultra_short", "gold")
EQUITY = ("acwi", "small_cap")
DEFENSIVE = ("gov_bonds", "ultra_short", "gold")  # bonds / liquidity / gold
EPS = 1e-10  # float noise guard: exactly -20% must not count as "more than 20%"


def de_date(iso: str | None) -> str:
    """'2026-11-28' -> '28.11.2026' (display only; data stays ISO)."""
    if not iso:
        return "-"
    y, m, d = str(iso)[:10].split("-")
    return f"{d}.{m}.{y}"


def de_num(x: float, decimals: int = 2) -> str:
    """German number format: 4595.3 -> '4.595,30' (ASCII only, safe for ntfy headers)."""
    return f"{x:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def de_pct(x: float, decimals: int = 1, sign: bool = True) -> str:
    """x in percent: -8.2 -> '-8,2%'."""
    s = f"{x:+.{decimals}f}" if sign else f"{x:.{decimals}f}"
    return s.replace(".", ",") + "%"


def window_days(years: float) -> int:
    return int(round(365.25 * years))


def build_frame(usd: pd.DataFrame, eurusd: pd.DataFrame | None = None, vix: pd.DataFrame | None = None,
                baa: pd.DataFrame | None = None, tolerance_days: int = 7) -> pd.DataFrame:
    """One row per MSCI World (USD) trading day: date, usd, eur, vix, baa.

    Other series are matched to the latest value on or before that day (max. 7 days old).
    eur = USD index / EURUSD (USD per EUR). Missing data stays NaN (e.g. EUR before 2003, VIX before 1990).
    """
    f = usd[["date", "close"]].rename(columns={"close": "usd"}).sort_values("date").reset_index(drop=True)
    for name, src in (("fx", eurusd), ("vix", vix), ("baa", baa)):
        if src is None or src.empty:
            f[name] = float("nan")
            continue
        s = src[["date", "close"]].rename(columns={"close": name}).sort_values("date")
        f = pd.merge_asof(f, s, on="date", direction="backward", tolerance=pd.Timedelta(days=tolerance_days))
    f["eur"] = f["usd"] / f["fx"]
    return f.drop(columns=["fx"])


def add_indicators(f: pd.DataFrame, years: float) -> pd.DataFrame:
    out = f.copy()
    win = f"{window_days(years)}D"
    idx = out.set_index("date")
    for c in ("usd", "eur"):
        out[f"high3y_{c}"] = idx[c].rolling(win).max().to_numpy()
        out[f"low3y_{c}"] = idx[c].rolling(win).min().to_numpy()
        out[f"dd_{c}"] = out[c] / out[f"high3y_{c}"] - 1
    out["vix20"] = out["vix"].rolling(20, min_periods=10).mean()
    out["baa20"] = out["baa"].rolling(20, min_periods=10).mean()
    return out


def window_extreme_dates(f: pd.DataFrame, years: float, col: str = "usd") -> tuple[str, str]:
    """Dates of the current window's high and low (for display)."""
    last = f["date"].iloc[-1]
    w = f[f["date"] > last - pd.Timedelta(days=window_days(years))].dropna(subset=[col])
    return (w.loc[w[col].idxmax(), "date"].strftime("%Y-%m-%d"),
            w.loc[w[col].idxmin(), "date"].strftime("%Y-%m-%d"))


@dataclass
class PathResult:
    df: pd.DataFrame  # frame + indicators + regime, anchor_usd, anchor_eur, calm
    events: list = field(default_factory=list)
    spread_pre: float | None = None   # Baa spread before the current Crisis episode
    spread_peak: float | None = None  # highest Baa spread since then

    @property
    def regime(self) -> str:
        return self.df["regime"].iloc[-1]

    @property
    def anchors(self) -> dict:
        r = self.df.iloc[-1]
        return {c: (None if pd.isna(r[f"anchor_{c}"]) else float(r[f"anchor_{c}"])) for c in ("usd", "eur")}

    @property
    def calm(self) -> bool:
        return bool(self.df["calm"].iloc[-1])

    @property
    def since(self) -> str:
        return self.events[-1]["date"] if self.events else self.df["date"].iloc[0].strftime("%Y-%m-%d")


def _ok(x) -> bool:
    return x is not None and not pd.isna(x)


def regime_path(frame: pd.DataFrame, rules: dict, manual_from: str | None = None,
                confirmations: tuple = ()) -> PathResult:
    """Replay the full history.

    Normal -> Crisis       > X% below 3y high (USD or EUR) AND VIX >= min (price only where VIX is missing)
    Crisis -> Escalation   > 25% below the Crisis start level (USD or EUR)
    Escalation -> Crisis   > 50% above the 3y low (USD or EUR)
    Crisis -> Normal       on the user's confirmation. "calm" marks days when a reminder is due:
                           within 5% of 3y high (USD or EUR), VIX 20d avg < 25, and at least half of
                           the Baa spread widening since the episode began reversed.
                           Days up to `manual_from` (go-live) assume confirmation on the first calm day.
    """
    nc = rules["normal_to_crisis_drop_from_3y_high"]
    min_vix = rules["normal_to_crisis_min_vix"]
    ce = rules["crisis_to_escalation_drop_from_anchor"]
    ec = rules["escalation_to_crisis_rise_from_3y_low"]
    calm_cfg = rules["calm"]
    confirm = set(confirmations)
    manual_ts = pd.Timestamp(manual_from) if manual_from else None

    f = add_indicators(frame, rules["window_years"])
    baa_by_date = f.set_index("date")["baa"]
    regime, anchors = "normal", {"usd": None, "eur": None}
    pre = peak = None
    cols = {"regime": [], "anchor_usd": [], "anchor_eur": [], "calm": []}
    events = []

    def event(d, old, new, trigger, close):
        events.append({"date": d.strftime("%Y-%m-%d"), "from": old, "to": new,
                       "direction": "down" if RANK[new] > RANK[old] else "up",
                       "trigger": trigger, "close": round(float(close), 2)})

    for r in f.itertuples(index=False):
        d, calm = r.date, False
        if regime == "normal":
            hits = [(c, getattr(r, f"dd_{c}")) for c in ("usd", "eur") if _ok(getattr(r, f"dd_{c}"))
                    and getattr(r, f"dd_{c}") < -nc - EPS]
            vix_ok = (not _ok(r.vix)) or r.vix >= min_vix
            if hits and vix_ok:
                c, dd = min(hits, key=lambda h: h[1])
                vix_txt = f", VIX {de_num(r.vix, 1)}" if _ok(r.vix) else ""
                event(d, "normal", "crisis", f"{de_pct(dd * 100)} vs 3y high ({c.upper()}){vix_txt}", r.usd)
                regime = "crisis"
                anchors = {"usd": r.usd, "eur": r.eur if _ok(r.eur) else None}
                w = baa_by_date[d - pd.Timedelta(days=90):d].dropna()
                pre = float(w.mean()) if len(w) else None
                peak = pre
        elif regime == "crisis":
            if _ok(r.baa) and pre is not None:
                peak = max(peak, r.baa)
            drops = [(c, getattr(r, c) / anchors[c] - 1) for c in ("usd", "eur")
                     if anchors[c] and _ok(getattr(r, c))]
            esc = [(c, m) for c, m in drops if m < -ce - EPS]
            if esc:
                c, m = min(esc, key=lambda h: h[1])
                event(d, "crisis", "escalation", f"{de_pct(m * 100)} vs Crisis start ({c.upper()})", r.usd)
                regime = "escalation"
                anchors = {"usd": None, "eur": None}
            else:
                near = any(_ok(getattr(r, f"dd_{c}")) and getattr(r, f"dd_{c}") > -calm_cfg["near_3y_high"]
                           for c in ("usd", "eur"))
                vix_calm = (not _ok(r.vix20)) or r.vix20 < calm_cfg["max_vix_20d"]
                spread_calm = (pre is None or not _ok(r.baa20)
                               or r.baa20 <= pre + (1 - calm_cfg["spread_reversal"]) * (peak - pre))
                calm = near and vix_calm and spread_calm
                key = d.strftime("%Y-%m-%d")
                if key in confirm:
                    event(d, "crisis", "normal", "confirmed by you", r.usd)
                    regime, anchors = "normal", {"usd": None, "eur": None}
                elif calm and (manual_ts is None or d <= manual_ts):
                    event(d, "crisis", "normal", "stress back to normal (assumed confirmed)", r.usd)
                    regime, anchors = "normal", {"usd": None, "eur": None}
        else:  # escalation
            if _ok(r.baa) and pre is not None:
                peak = max(peak, r.baa)
            rises = [(c, getattr(r, c) / getattr(r, f"low3y_{c}") - 1) for c in ("usd", "eur")
                     if _ok(getattr(r, c)) and _ok(getattr(r, f"low3y_{c}"))]
            up = [(c, m) for c, m in rises if m > ec + EPS]
            if up:
                c, m = max(up, key=lambda h: h[1])
                event(d, "escalation", "crisis", f"{de_pct(m * 100)} vs 3y low ({c.upper()})", r.usd)
                regime = "crisis"
                anchors = {"usd": r.usd, "eur": r.eur if _ok(r.eur) else None}
        cols["regime"].append(regime)
        cols["anchor_usd"].append(anchors["usd"])
        cols["anchor_eur"].append(anchors["eur"])
        cols["calm"].append(calm and regime == "crisis")

    for k, v in cols.items():
        f[k] = v
    return PathResult(f, events, pre if regime != "normal" else None, peak if regime != "normal" else None)


def trigger_levels(path: PathResult, rules: dict) -> list[dict]:
    """The exit conditions active in the current regime (USD index levels + % for EUR)."""
    r = path.df.iloc[-1]
    reg = path.regime
    a = path.anchors
    out = []
    if reg == "normal":
        p = rules["normal_to_crisis_drop_from_3y_high"]
        out.append({"to": "crisis", "op": "below", "level": r.high3y_usd * (1 - p), "basis": "3y high",
                    "basis_level": r.high3y_usd, "pct": -p, "currency": "usd",
                    "eur_now": None if pd.isna(r.dd_eur) else float(r.dd_eur),
                    "also": f"VIX >= {rules['normal_to_crisis_min_vix']}"})
    elif reg == "crisis":
        p = rules["crisis_to_escalation_drop_from_anchor"]
        out.append({"to": "escalation", "op": "below", "level": a["usd"] * (1 - p), "basis": "Crisis start",
                    "basis_level": a["usd"], "pct": -p, "currency": "usd",
                    "eur_now": None if not a["eur"] else float(r.eur / a["eur"] - 1), "also": None})
        out.append({"to": "normal", "op": "confirm", "level": None, "basis": "stress indicators",
                    "basis_level": None, "pct": None, "currency": None, "eur_now": None,
                    "also": "your confirmation (reminder when calm)"})
    else:
        p = rules["escalation_to_crisis_rise_from_3y_low"]
        out.append({"to": "crisis", "op": "above", "level": r.low3y_usd * (1 + p), "basis": "3y low",
                    "basis_level": r.low3y_usd, "pct": p, "currency": "usd",
                    "eur_now": None if pd.isna(r.eur) else float(r.eur / r.low3y_eur - 1), "also": None})
    return out


def defensive_pct(alloc: dict) -> float:
    return sum(alloc[a] for a in DEFENSIVE)


@dataclass
class Transition:
    old: str
    new: str
    direction: str  # "down" (worse regime), "up" (recovery) or "none"
    deltas_pp: dict = field(default_factory=dict)  # per asset, new - old target
    deltas_eur: dict = field(default_factory=dict)


def transition(old: str | None, new: str, allocations: dict, portfolio_value: float) -> Transition | None:
    """Compare the current regime with the last *notified* regime. None on first run."""
    if old is None:
        return None
    if old == new:
        return Transition(old, new, "none")
    direction = "down" if RANK[new] > RANK[old] else "up"
    pp = {a: allocations[new][a] - allocations[old][a] for a in ASSETS}
    eur = {a: round(portfolio_value * v / 100.0, 2) for a, v in pp.items()}
    return Transition(old, new, direction, pp, eur)
