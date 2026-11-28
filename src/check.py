"""Daily entry point: fetch -> regime path -> reminders/refill -> notify -> write state and dashboard data.

    python -m src.check [--dry-run] [--offline] [--data-dir DIR] [--state PATH] [--today YYYY-MM-DD]
                        [--confirm-normal] [--test-notification]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import chart, notify, refill as rf
from .data import fetch_history, load_history, save_history
from .regime import (ASSETS, DEFENSIVE, LABEL, build_frame, de_date, defensive_pct, regime_path, transition,
                     trigger_levels, window_extreme_dates)

ROOT = Path(__file__).resolve().parent.parent
BERLIN = ZoneInfo("Europe/Berlin")
NY = ZoneInfo("America/New_York")
MAX_LIVE_EVENTS = 200
RULES_VERSION = 3  # 3 = price + VIX entry, book price rules for Escalation, confirmed return to Normal
CALM_REMINDER_EVERY_DAYS = 28
# data file per source key in config["sources"]
FILES = {"index": "history.csv", "eurusd": "eurusd.csv", "vix": "vix.csv", "baa": "baa10y.csv"}
AUX_LABEL = {"eurusd": "EUR/USD rate", "vix": "VIX", "baa": "Baa corporate spread"}
AUX_MAX_LAG_DAYS = 6  # aux series may lag the index a little (FRED publishes with a delay)


def expected_close_date(now: datetime) -> date:
    """Most recent weekday whose US session has finished (18:00 New York). Ignores holidays,
    so a holiday costs at most one 'stale' run, below the 2-run alert threshold."""
    ny = now.astimezone(NY)
    d = ny.date() if ny.hour >= 18 else ny.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def default_state() -> dict:
    return {"rules_version": None, "last_notified_regime": None, "regime_since": None, "refill": rf.empty(),
            "failed_fetches": 0, "last_close_date": None, "last_error": None, "events": [],
            "manual_from": None, "confirmations": [], "calm_reminder": None, "aux_failed": {}}


def load_json(path: Path, default):
    if path.exists() and path.stat().st_size:
        return json.loads(path.read_text())
    return default


def write_json(path: Path, obj, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        path.write_text(json.dumps(obj, separators=(",", ":")) + "\n")
    else:
        path.write_text(json.dumps(obj, indent=2) + "\n")


def live_path(frame: pd.DataFrame, cfg: dict, state: dict):
    return regime_path(frame, cfg["rules"], manual_from=state.get("manual_from"),
                       confirmations=tuple(c["date"] for c in state.get("confirmations", [])))


def _alert_due(n: int, cfg: dict) -> bool:
    first, every = cfg["data_alert_after_failures"], cfg["data_alert_repeat_every"]
    return n == first or (n > first and (n - first) % every == 0)


def evaluate(frame: pd.DataFrame, cfg: dict, state: dict, today: date, fetch_ok: bool,
             fetch_error: str | None, chart_path: Path | None, aux: dict | None = None) -> list[notify.Message]:
    """Core logic: mutates state, returns messages. Used by tests with synthetic frames.

    aux: {source: {"ok": bool, "error": str|None, "last": "YYYY-MM-DD"|None}} for EUR/USD, VIX, Baa spread.
    """
    msgs: list[notify.Message] = []

    # Data health: index (primary)
    if fetch_ok:
        state["failed_fetches"] = 0
        state["last_error"] = None
    else:
        state["failed_fetches"] += 1
        state["last_error"] = fetch_error
        if _alert_due(state["failed_fetches"], cfg):
            msgs.append(notify.data_problem(state["failed_fetches"], fetch_error, state.get("last_close_date")))
    # Data health: auxiliary series
    for key, st in (aux or {}).items():
        n = 0 if st["ok"] else state["aux_failed"].get(key, 0) + 1
        state["aux_failed"][key] = n
        if n and _alert_due(n, cfg):
            msgs.append(notify.data_problem(n, st.get("error"), st.get("last"), source=AUX_LABEL.get(key, key)))

    if frame.empty:
        return msgs

    last_date = frame["date"].iloc[-1].strftime("%Y-%m-%d")
    restart = state.get("last_notified_regime") is not None and state.get("rules_version") != RULES_VERSION
    first_run = state.get("last_notified_regime") is None
    if first_run or restart:
        # From today on, Crisis -> Normal needs the user's confirmation; history assumes it was given.
        state["manual_from"] = last_date
        state["confirmations"] = []
        state["calm_reminder"] = None
    state["rules_version"] = RULES_VERSION

    path = live_path(frame, cfg, state)
    regime = path.regime
    prev_close_date = state.get("last_close_date")
    state["last_close_date"] = last_date
    ctx = market_context(path, cfg["rules"])
    ctx["chart"] = chart_path
    new_events = [e for e in path.events if prev_close_date is None or e["date"] > prev_close_date]
    ctx["triggers"] = [f"{LABEL[e['from']]} -> {LABEL[e['to']]} on {de_date(e['date'])}: {e['trigger']}"
                       for e in new_events]
    if not ctx["triggers"] and path.events:
        e = path.events[-1]
        ctx["triggers"] = [f"{LABEL[e['from']]} -> {LABEL[e['to']]} on {de_date(e['date'])}: {e['trigger']}"]

    if first_run or restart:
        msgs.append(notify.started(ctx, cfg, restarted=restart))
        state["last_notified_regime"] = regime
        state["regime_since"] = path.since
    else:
        tr = transition(state["last_notified_regime"], regime, cfg["allocations"], cfg["portfolio_value_eur"])
        if tr is not None and tr.direction != "none":
            if tr.direction == "down":
                state["refill"] = rf.cancel(state["refill"])
                msgs.append(notify.regime_down(ctx, cfg, tr))
            else:
                gap_pp = defensive_pct(cfg["allocations"][tr.new]) - defensive_pct(cfg["allocations"][tr.old])
                state["refill"] = rf.start_or_extend(state["refill"], gap_pp, today, cfg["payday_day"])
                gap_eur, filled_eur = rf.amounts(state["refill"], cfg)
                msgs.append(notify.regime_up(ctx, cfg, tr, {**state["refill"], "gap_eur": gap_eur,
                                                            "filled_eur": filled_eur}))
            state["events"].append({"date": ctx["date"], "from": tr.old, "to": tr.new, "direction": tr.direction,
                                    "trigger": "; ".join(e["trigger"] for e in new_events) or None,
                                    "close": round(ctx["close"], 2), "source": "live"})
            state["events"] = state["events"][-MAX_LIVE_EVENTS:]
            state["last_notified_regime"] = regime
            state["regime_since"] = path.since

    # Calm reminder: Crisis and stress indicators back to normal -> ask the user to confirm Normal.
    if regime == "crisis" and path.calm:
        cr = state.get("calm_reminder")
        due = cr is None or (today - date.fromisoformat(cr["last_sent"])).days >= CALM_REMINDER_EVERY_DAYS
        if due:
            msgs.append(notify.calm_reminder(ctx, cfg))
            state["calm_reminder"] = {"since": (cr or {}).get("since", last_date), "last_sent": today.isoformat()}
    else:
        state["calm_reminder"] = None

    for ev in rf.step(state["refill"], today, cfg):
        if ev["type"] == "refill_reminder":
            cap = rf.cap_date(ev, cfg["refill_cap_months"])
            msgs.append(notify.refill_reminder(ctx, cfg, ev, cap.isoformat() if cap else "-"))
        elif ev["type"] == "refill_complete":
            msgs.append(notify.refill_complete(ctx, cfg))
        elif ev["type"] == "sell_remainder":
            msgs.append(notify.sell_remainder(ctx, cfg, ev["remaining_eur"]))

    if cfg.get("weekly_summary") and today.weekday() == 5:
        gap_eur, filled_eur = rf.amounts(state["refill"], cfg)
        msgs.append(notify.weekly(ctx, cfg, {**state["refill"], "gap_eur": gap_eur, "filled_eur": filled_eur}))
    return msgs


def _f(x, nd=4):
    return None if x is None or pd.isna(x) else round(float(x), nd)


def market_context(path, rules: dict) -> dict:
    f = path.df
    r = f.iloc[-1]
    hi_date, lo_date = window_extreme_dates(f, rules["window_years"])
    calm_cfg = rules["calm"]
    pre, peak = path.spread_pre, path.spread_peak
    spread_target = None if pre is None else pre + (1 - calm_cfg["spread_reversal"]) * (peak - pre)
    near = any(_f(r[f"dd_{c}"]) is not None and r[f"dd_{c}"] > -calm_cfg["near_3y_high"] for c in ("usd", "eur"))
    vix_calm = None if pd.isna(r.vix20) else bool(r.vix20 < calm_cfg["max_vix_20d"])
    spread_calm = None if spread_target is None or pd.isna(r.baa20) else bool(r.baa20 <= spread_target)
    a = path.anchors
    return {
        "close": float(r.usd), "date": r.date.strftime("%Y-%m-%d"), "regime": path.regime, "since": path.since,
        "high3y": float(r.high3y_usd), "high3y_date": hi_date, "low3y": float(r.low3y_usd), "low3y_date": lo_date,
        "dd": float(-r.dd_usd), "rise": float(r.usd / r.low3y_usd - 1),
        "dd_eur": None if pd.isna(r.dd_eur) else float(-r.dd_eur),
        "anchor": a["usd"], "anchor_eur_move": None if not a["eur"] else float(r.eur / a["eur"] - 1),
        "levels": trigger_levels(path, rules),
        "stress": {
            "vix": _f(r.vix, 2), "vix20": _f(r.vix20, 2), "vix_avg": _f(f["vix"].mean(), 2),
            "baa": _f(r.baa, 2), "baa20": _f(r.baa20, 3), "baa_avg": _f(f["baa"].mean(), 2),
            "spread_pre": _f(pre, 3), "spread_peak": _f(peak, 3), "spread_target": _f(spread_target, 3),
            "entry_vix": rules["normal_to_crisis_min_vix"], "calm_vix20": calm_cfg["max_vix_20d"],
            "near_pct": calm_cfg["near_3y_high"],
            "checks": {"near_high": near, "vix_calm": vix_calm, "spread_calm": spread_calm},
            "calm": path.calm,
        },
    }


def segments(path) -> list:
    """Run-length encoded regime path: [start_index, regime, anchor_usd]."""
    out, prev = [], None
    for i, (r, a) in enumerate(zip(path.df["regime"], path.df["anchor_usd"])):
        key = (r, None if pd.isna(a) else round(float(a), 2))
        if key != prev:
            out.append([i, key[0], key[1]])
            prev = key
    return out


def dashboard_data(frame: pd.DataFrame, cfg: dict, state: dict, today: date) -> dict:
    """Public file: no EUR amounts, nothing that reveals portfolio size."""
    rules = cfg["rules"]
    out = {"generated": datetime.now(BERLIN).isoformat(timespec="seconds"), "today": today.isoformat(),
           "index_name": cfg["index_name"], "rules": rules, "allocations": cfg["allocations"],
           "asset_labels": cfg["asset_labels"], "asset_names": cfg.get("asset_names", {}),
           "assets": list(ASSETS), "defensive": list(DEFENSIVE),
           "normal_contribution_mode": cfg.get("normal_contribution_mode", "by_target"),
           "refill_cap_months": cfg["refill_cap_months"],
           "payday_day": cfg["payday_day"], "failed_fetches": state["failed_fetches"],
           "data_alert_after_failures": cfg["data_alert_after_failures"],
           "last_error": state.get("last_error"), "confirm_url": cfg.get("confirm_url")}
    if frame.empty:
        return out
    path = live_path(frame, cfg, state)
    history = regime_path(frame, rules)  # backtest: confirmation assumed on the first calm day
    ctx = market_context(path, rules)
    r = path.regime
    cap = rf.cap_date(state["refill"], cfg["refill_cap_months"])
    lv_out = [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in lv.items()} for lv in ctx["levels"]]
    out.update({
        "series": {"dates": frame["date"].dt.strftime("%Y-%m-%d").tolist(),
                   "closes": [round(float(c), 2) for c in frame["usd"]]},
        "regime_segments": segments(path),
        "close": round(ctx["close"], 2), "close_date": ctx["date"],
        "high3y": round(ctx["high3y"], 2), "high3y_date": ctx["high3y_date"],
        "low3y": round(ctx["low3y"], 2), "low3y_date": ctx["low3y_date"],
        "drawdown": round(ctx["dd"], 5), "drawdown_eur": _f(ctx["dd_eur"], 5), "rise": round(ctx["rise"], 5),
        "anchor": round(ctx["anchor"], 2) if ctx["anchor"] else None,
        "regime": r, "regime_label": LABEL[r], "regime_since": path.since,
        "levels": lv_out, "stress": ctx["stress"],
        "calm_reminder": state.get("calm_reminder"),
        "refill": {"active": state["refill"]["active"], "started": state["refill"]["started"],
                   "gap_pp": state["refill"]["gap_pp"], "cap_date": cap.isoformat() if cap else None,
                   "progress": round(rf.progress(state["refill"], cfg), 4) if state["refill"]["active"] else 0,
                   "months_left_estimate": rf.months_left(state["refill"], cfg) if state["refill"]["active"] else 0},
        "contribution_split_pct": rf.contribution_split_pct(cfg, state["refill"]["active"], r),
        "events": {"live": state["events"], "backtest": [{**e, "source": "backtest"} for e in history.events]},
    })
    return out


PRIVATE_KEYS = {"portfolio_value_eur": "PORTFOLIO_VALUE_EUR", "monthly_contribution_eur": "MONTHLY_CONTRIBUTION_EUR"}


def load_config(path: Path) -> dict:
    """Public config.json + private amounts from env (GitHub secrets) or config.local.json (gitignored)."""
    cfg = json.loads(path.read_text())
    local = path.with_name("config.local.json")
    if local.exists():
        cfg.update(json.loads(local.read_text()))
    for key, env in PRIVATE_KEYS.items():
        if os.environ.get(env):
            cfg[key] = float(os.environ[env])
    return cfg


def load_sources(data_dir: Path, cfg: dict, offline: bool, state: dict, now: datetime):
    """Fetch (unless offline) and load all series. Returns (frames, index_ok, index_error, aux_status)."""
    frames, aux = {}, {}
    index_ok, index_err = False, None
    for key, ticker in cfg["sources"].items():
        path = data_dir / FILES[key]
        if offline:
            df, new, err = load_history(path), None, None
        else:
            res = fetch_history(path, ticker)
            df, new, err = res.history, res.new_close, res.error
            if err:
                print(f"Fetch error ({key}): {err}", file=sys.stderr)
            elif not df.empty:
                save_history(df, path)
        frames[key] = df
        if key == "index":
            if offline:
                prev = pd.Timestamp(state["last_close_date"]) if state.get("last_close_date") else None
                new = not df.empty and (prev is None or df["date"].max() > prev)
            index_ok, index_err = bool(new), err
            # Only a failure if the data is stale, not merely unchanged since an earlier run today.
            if not err and not df.empty and df["date"].max().date() >= expected_close_date(now):
                index_ok = True
        else:
            aux[key] = {"ok": err is None, "error": err,
                        "last": None if df.empty else df["date"].max().strftime("%Y-%m-%d")}
    # Aux series too far behind the index count as failures as well.
    if not frames["index"].empty:
        idx_last = frames["index"]["date"].max()
        for key, st in aux.items():
            if st["ok"] and (st["last"] is None or (idx_last - pd.Timestamp(st["last"])).days > AUX_MAX_LAG_DAYS):
                st["ok"], st["error"] = False, f"latest value {de_date(st['last'])}, index {de_date(str(idx_last.date()))}"
    return frames, index_ok, index_err, aux


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="MSCI World regime monitor")
    p.add_argument("--dry-run", action="store_true", help="print messages instead of sending")
    p.add_argument("--offline", action="store_true", help="use the CSV files in --data-dir without fetching")
    p.add_argument("--data-dir", type=Path, default=ROOT / "data")
    p.add_argument("--state", type=Path, default=ROOT / "data" / "state.json")
    p.add_argument("--docs", type=Path, default=ROOT / "docs")
    p.add_argument("--config", type=Path, default=ROOT / "config.json")
    p.add_argument("--today", type=date.fromisoformat, help="override run date (testing)")
    p.add_argument("--confirm-normal", action="store_true", help="confirm Crisis -> Normal (your judgment)")
    p.add_argument("--test-notification", action="store_true", help="send one test push and exit")
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    if args.test_notification:
        notify.send(notify.test_message(cfg["dashboard_url"]), cfg["dashboard_url"], args.dry_run)
        return 0
    missing = [env for key, env in PRIVATE_KEYS.items() if not cfg.get(key)]
    if missing:
        print(f"Missing {', '.join(missing)}: set them as GitHub secrets or in config.local.json.", file=sys.stderr)
        return 2

    today = args.today or datetime.now(BERLIN).date()
    # With --today, pretend we run at the scheduled time (06:15 UTC) on that day.
    now = datetime.combine(args.today, time(6, 15), timezone.utc) if args.today else datetime.now(timezone.utc)
    state = {**default_state(), **load_json(args.state, {})}
    state["refill"] = {**rf.empty(), **state.get("refill", {})}

    frames, ok, err, aux = load_sources(args.data_dir, cfg, args.offline, state, now)
    frame = (build_frame(frames["index"], frames.get("eurusd"), frames.get("vix"), frames.get("baa"))
             if not frames["index"].empty else pd.DataFrame())

    pre_msgs: list[notify.Message] = []
    if args.confirm_normal and not frame.empty:
        current = live_path(frame, cfg, state)
        if current.regime == "crisis" and state.get("rules_version") == RULES_VERSION:
            d = frame["date"].iloc[-1].strftime("%Y-%m-%d")
            if d not in [c["date"] for c in state["confirmations"]]:
                state["confirmations"].append({"date": d, "confirmed_at": datetime.now(BERLIN).isoformat(timespec="seconds")})
            print(f"Return to Normal confirmed for {de_date(d)}.")
        else:
            pre_msgs.append(notify.confirm_ignored(current.regime))

    chart_path = args.docs / "chart.png"
    if not frame.empty:
        chart.render(live_path(frame, cfg, state) if state.get("rules_version") == RULES_VERSION
                     else regime_path(frame, cfg["rules"]), cfg["rules"], chart_path)

    msgs = pre_msgs + evaluate(frame, cfg, state, today, ok, err, chart_path if chart_path.exists() else None, aux)

    failed = 0
    for m in msgs:
        try:
            notify.send(m, cfg["dashboard_url"], args.dry_run)
        except Exception as e:
            failed += 1
            print(f"Send failed for {m.kind}: {e}", file=sys.stderr)

    write_json(args.docs / "data.json", dashboard_data(frame, cfg, state, today), compact=True)
    if failed:
        # Keep the previous state so the alert is retried on the next run.
        print(f"{failed} message(s) failed; state not advanced.", file=sys.stderr)
        return 1
    write_json(args.state, state)
    if not msgs:
        print("No notifications today.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
