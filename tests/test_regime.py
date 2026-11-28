import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src import backtest, refill as rf
from src.check import RULES_VERSION, default_state, evaluate
from src.data import drop_incomplete, fetch_history
from src.regime import add_indicators, regime_path, transition, trigger_levels

CFG = {**json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text()),
       "portfolio_value_eur": 40000, "monthly_contribution_eur": 800}
RULES = CFG["rules"]


def seq(x, n):
    return list(x) if isinstance(x, (list, tuple)) else [x] * n


def frame_of(usd, vix=35.0, eur=None, baa=2.0, start="2024-01-01"):
    """Synthetic frame. eur defaults to the USD values (EUR/USD constant)."""
    n = len(usd)
    return pd.DataFrame({"date": pd.bdate_range(start, periods=n), "usd": [float(x) for x in usd],
                         "eur": [float(x) for x in (eur if eur is not None else usd)],
                         "vix": seq(vix, n), "baa": seq(baa, n)})


def df_of(closes, start="2024-01-01"):  # plain date/close series for the fetch tests
    return pd.DataFrame({"date": pd.bdate_range(start, periods=len(closes)), "close": [float(c) for c in closes]})


def kinds(msgs):
    return [m.kind for m in msgs]


def run(usd, state, today=date(2025, 3, 20), ok=True, err=None, aux=None, **kw):
    return evaluate(frame_of(usd, **kw), CFG, state, today, ok, err, None, aux)


def state_in(regime, manual_from=None):
    s = default_state()
    s["last_notified_regime"] = regime
    s["rules_version"] = RULES_VERSION
    s["manual_from"] = manual_from
    return s


def regimes(usd, **kw):
    return list(regime_path(frame_of(usd, **kw), RULES).df["regime"])


# --- Normal -> Crisis: price (USD or EUR) AND VIX ----------------------------------------

def test_entry_needs_more_than_20pct_and_vix_30():
    assert regimes([100, 80])[-1] == "normal"                  # exactly -20% is not "more than"
    assert regimes([100, 79.99])[-1] == "crisis"
    assert regimes([100, 79], vix=29.9)[-1] == "normal"        # price alone is not enough
    assert regimes([100, 79], vix=30)[-1] == "crisis"


def test_entry_through_eur_view():
    # USD only -15%, but the dollar fell 10% against the euro -> EUR view -22.7%
    assert regimes([100, 85], eur=[100, 85 / 1.1])[-1] == "crisis"
    assert regimes([100, 85])[-1] == "normal"


def test_price_only_where_vix_is_missing():
    assert regimes([100, 79], vix=float("nan"))[-1] == "crisis"


# --- Crisis <-> Escalation (book price rules, either currency) -----------------------------

def test_crisis_to_escalation_25pct_below_crisis_start():
    assert regimes([100, 79, 59.25])[-1] == "crisis"          # 0.75 * 79 = 59.25 (not "more than")
    assert regimes([100, 79, 59.24])[-1] == "escalation"
    # EUR view falls more than 25% from its own start level
    assert regimes([100, 79, 62], eur=[100, 79, 58])[-1] == "escalation"


def test_escalation_to_crisis_50pct_above_3y_low_and_new_anchor():
    assert regimes([100, 79, 59, 88.5])[-1] == "escalation"
    p = regime_path(frame_of([100, 79, 59, 88.51]), RULES)
    assert p.regime == "crisis" and p.anchors["usd"] == 88.51


# --- Crisis -> Normal: calm signals + confirmation ------------------------------------------

def test_history_assumes_confirmation_on_first_calm_day():
    # short frame: VIX/spread averages not yet available -> only "near 3y high" decides
    assert regimes([100, 79, 94]) == ["normal", "crisis", "crisis"]   # -6%: not within 5%
    assert regimes([100, 79, 96])[-1] == "normal"


def test_live_mode_needs_confirmation():
    f = frame_of([100, 79, 96, 97])
    live = regime_path(f, RULES, manual_from="2024-01-02")       # go-live on the Crisis day
    assert live.regime == "crisis" and live.calm
    confirmed = regime_path(f, RULES, manual_from="2024-01-02", confirmations=("2024-01-04",))
    assert list(confirmed.df["regime"]) == ["normal", "crisis", "crisis", "normal"]
    assert confirmed.events[-1]["trigger"] == "confirmed by you"


def test_calm_needs_two_thirds_of_spread_widening_reversed():
    n_pre, n_crisis, n_rec = 30, 10, 40
    usd = [100] * n_pre + [79] + [80] * n_crisis + [97] * n_rec + [97] * 30
    vix = [15] * n_pre + [35] + [30] * n_crisis + [15] * n_rec + [15] * 30
    baa = [2.0] * n_pre + [2.5] + [3.0] * n_crisis + [3.0] * n_rec + [2.2] * 30
    p = regime_path(frame_of(usd, vix=vix, baa=baa), RULES, manual_from="2024-01-01")
    calm = list(p.df["calm"])
    rec_start = n_pre + 1 + n_crisis
    assert not any(calm[:rec_start + n_rec])          # spread still at its peak (3.0) -> not calm
    assert any(calm[rec_start + n_rec:])              # 20d avg drops below 2.0 + 0.33 * 1.0 -> calm
    assert p.spread_pre == pytest.approx(2.0, abs=0.05) and p.spread_peak == pytest.approx(3.0)


def test_trigger_levels_per_regime():
    lv = trigger_levels(regime_path(frame_of([100, 95]), RULES), RULES)
    assert [(x["to"], x["op"], round(x["level"], 2)) for x in lv] == [("crisis", "below", 80.0)]
    assert lv[0]["also"] == "VIX >= 30"
    lv = trigger_levels(regime_path(frame_of([100, 79, 80]), RULES, manual_from="2024-01-01"), RULES)
    assert [(x["to"], x["op"]) for x in lv] == [("escalation", "below"), ("normal", "confirm")]
    assert round(lv[0]["level"], 2) == 59.25
    lv = trigger_levels(regime_path(frame_of([100, 79, 59, 60]), RULES), RULES)
    assert [(x["to"], round(x["level"], 2)) for x in lv] == [("crisis", 88.5)]


def test_window_is_three_years_including_today():
    f = pd.DataFrame({"date": pd.date_range("2020-01-01", periods=1200, freq="D"),
                      "usd": [float(i) for i in range(1200)], "eur": float("nan"),
                      "vix": float("nan"), "baa": float("nan")})
    ext = add_indicators(f, 3)
    assert ext["high3y_usd"].iloc[-1] == 1199 and ext["low3y_usd"].iloc[-1] == 1199 - 1095


def test_old_high_rolls_out_of_window():
    assert regimes([100] + [85] * (4 * 261) + [79])[-1] == "normal"
    assert regimes([100] + [85] * (2 * 261) + [79])[-1] == "crisis"


# --- notifications ------------------------------------------------------------------

def test_downward_alert_crisis_mentions_vix():
    s = state_in("normal")
    msgs = run([100, 79], s)
    assert kinds(msgs) == ["regime_down"] and msgs[0].priority == "high"
    assert "-21,0% vs 3y high (USD), VIX 35,0" in msgs[0].body and "Stress: VIX 35,0" in msgs[0].body
    assert s["last_notified_regime"] == "crisis"


def test_upward_alert_starts_refill():
    s = state_in("escalation")
    msgs = run([100, 79, 59, 89], s)
    assert kinds(msgs) == ["regime_up"] and "no sales" in msgs[0].body
    assert s["refill"]["active"] and rf.amounts(s["refill"], CFG)[0] == 4000


def test_calm_reminder_then_every_4_weeks_and_confirmation():
    s = state_in("crisis", manual_from="2024-01-02")
    usd = [100, 79, 96]
    assert kinds(run(usd, s, today=date(2025, 3, 1))) == ["calm_reminder"]
    assert kinds(run(usd, s, today=date(2025, 3, 2))) == []
    assert kinds(run(usd, s, today=date(2025, 3, 29))) == ["calm_reminder"]
    assert s["last_notified_regime"] == "crisis"
    s["confirmations"].append({"date": "2024-01-03"})
    msgs = run(usd, s, today=date(2025, 3, 30))
    assert kinds(msgs) == ["regime_up"] and "confirmed by you" in msgs[0].body
    assert s["refill"]["active"] and s["calm_reminder"] is None


def test_deltas_normal_to_crisis():
    tr = transition("normal", "crisis", CFG["allocations"], 40000)
    assert tr.deltas_pp == {"acwi": 8, "small_cap": 2, "gov_bonds": -4, "ultra_short": -4, "gold": -2}
    assert tr.deltas_eur["acwi"] == 3200 and tr.deltas_eur["gov_bonds"] == -1600 and tr.deltas_eur["gold"] == -800


def test_no_change_no_message():
    assert run([100, 95], state_in("normal")) == []


def test_first_run_sets_go_live_and_sends_started():
    s = default_state()
    msgs = run([100, 79, 96], s)
    assert kinds(msgs) == ["started"]
    assert s["manual_from"] == "2024-01-03" and s["rules_version"] == RULES_VERSION
    assert s["last_notified_regime"] == "normal"      # history: calm day 3 counts as confirmed


def test_rules_change_restarts_instead_of_crossing_alert():
    s = state_in("normal")
    s["rules_version"] = 2
    msgs = run([100, 79], s)
    assert kinds(msgs) == ["restarted"]
    assert s["last_notified_regime"] == "crisis" and s["manual_from"] == "2024-01-02"


def test_missed_days_one_alert_with_all_triggers():
    s = state_in("normal")
    s["last_close_date"] = "2024-01-01"
    msgs = run([100, 79, 59], s)   # Normal -> Crisis -> Escalation while not running
    assert kinds(msgs) == ["regime_down"]
    assert "Normal -> Escalation" in msgs[0].title
    assert msgs[0].body.count(".01.2024: ") == 2


def test_aux_data_problem_alert():
    s = state_in("normal")
    bad = {"vix": {"ok": False, "error": "timeout", "last": "2024-01-01"}}
    assert kinds(run([100, 95], s, aux=bad)) == []
    msgs = run([100, 95], s, aux=bad)
    assert kinds(msgs) == ["data_problem"] and "VIX" in msgs[0].title
    run([100, 95], s, aux={"vix": {"ok": True, "error": None, "last": "2024-01-02"}})
    assert s["aux_failed"]["vix"] == 0


# --- refill ------------------------------------------------------------------------

def test_refill_payday_progress_and_complete():
    s = state_in("crisis")
    run([100, 90], s, today=date(2025, 3, 20))  # Crisis -> Normal, gap 4000 = 5 contributions
    assert s["refill"]["last_reminder_month"] == "2025-03"  # March contribution already went out
    assert kinds(run([100, 90], s, today=date(2025, 3, 21))) == []
    for i, month in enumerate([4, 5, 6, 7], start=1):
        assert kinds(run([100, 90], s, today=date(2025, month, 1))) == ["refill_reminder"]
        assert kinds(run([100, 90], s, today=date(2025, month, 2))) == []  # once per month
        assert s["refill"]["paid_months"] == i
    assert kinds(run([100, 90], s, today=date(2025, 8, 1))) == ["refill_reminder", "refill_complete"]
    assert not s["refill"]["active"]


def test_payday_on_weekend_fires_next_run():
    s = state_in("crisis")
    run([100, 90], s, today=date(2025, 5, 20))
    # 1 June 2025 is a Sunday; the next run is Tuesday 3 June.
    assert kinds(run([100, 90], s, today=date(2025, 6, 3))) == ["refill_reminder"]


def test_refill_cap_triggers_when_gap_large():
    cfg_state = state_in("escalation")
    cfg_state["refill"] = rf.start_or_extend(rf.empty(), 40, date(2025, 1, 15), 1)  # 40pp = EUR 16,000
    events = []
    for m in range(2, 13):
        events += rf.step(cfg_state["refill"], date(2025, m, 3), CFG)
    assert cfg_state["refill"]["paid_months"] == 11
    events = rf.step(cfg_state["refill"], date(2026, 1, 15), CFG)
    types = [e["type"] for e in events]
    assert types == ["refill_reminder", "sell_remainder"]
    assert events[-1]["remaining_eur"] == 6400
    assert not cfg_state["refill"]["active"]


def test_second_upward_crossing_extends_refill_keeps_start():
    s = state_in("escalation")
    run([100, 70], s, today=date(2025, 2, 10))  # Esc -> Crisis, gap 4000
    assert kinds(run([100, 70], s, today=date(2025, 3, 4))) == ["refill_reminder"]
    run([100, 90], s, today=date(2025, 4, 10))  # Crisis -> Normal, +5000
    assert rf.amounts(s["refill"], CFG) == (8000, 1600)  # March + April paydays
    assert s["refill"]["started"] == "2025-02-10"


def test_contribution_split_modes():
    assert rf.contribution_split_pct(CFG, True, "normal") == {"acwi": 0, "small_cap": 0, "gov_bonds": 40,
                                                              "ultra_short": 40, "gold": 20}
    assert rf.contribution_split_pct(CFG, False, "normal") == {"acwi": 70, "small_cap": 10, "gov_bonds": 8,
                                                               "ultra_short": 8, "gold": 4}
    eq = rf.contribution_split_pct({**CFG, "normal_contribution_mode": "all_equity"}, False, "normal")
    assert eq["acwi"] == 87.5 and eq["gov_bonds"] == 0 and eq["gold"] == 0


def test_public_dashboard_data_has_no_eur_amounts():
    from src.check import dashboard_data
    s = state_in("escalation")
    run([100, 90], s, today=date(2025, 3, 20))
    blob = json.dumps(dashboard_data(frame_of([100, 90]), CFG, s, date(2025, 3, 20)))
    assert "40000" not in blob and "8000" not in blob
    for key in ("gap_eur", "filled_eur", "remaining_eur", "portfolio_value", "monthly_contribution"):
        assert key not in blob
    assert "_eur" not in json.dumps(s)


# --- data problems -----------------------------------------------------------------

def test_data_problem_after_two_failures_then_every_five():
    s = state_in("normal")
    alerts = []
    for i in range(1, 13):
        alerts.append("data_problem" in kinds(run([100, 95], s, ok=False, err=None)))
    assert [i + 1 for i, a in enumerate(alerts) if a] == [2, 7, 12]
    run([100, 95], s, ok=True)
    assert s["failed_fetches"] == 0


def test_fetch_retries_then_reports(tmp_path):
    calls = []

    def boom(ticker, start):
        calls.append(start)
        raise ConnectionError("blocked")

    res = fetch_history(tmp_path / "h.csv", "^X", retries=3, backoff=0, downloader=boom)
    assert len(calls) == 3 and not res.new_close and "blocked" in res.error


def test_fetch_merges_and_detects_new_close(tmp_path):
    path = tmp_path / "h.csv"
    df_of([100, 101]).assign(date=lambda d: d["date"].dt.strftime("%Y-%m-%d")).to_csv(path, index=False)
    now = datetime(2025, 1, 1, 6, 0, tzinfo=ZoneInfo("UTC"))
    res = fetch_history(path, "^X", downloader=lambda t, s: df_of([100, 101, 102]), backoff=0, now=now)
    assert res.new_close and len(res.history) == 3
    res2 = fetch_history(path, "^X", downloader=lambda t, s: df_of([100, 101]), backoff=0, now=now)
    assert not res2.new_close


def test_drop_incomplete_today_bar():
    df = pd.DataFrame({"date": pd.to_datetime(["2025-03-19", "2025-03-20"]), "close": [1.0, 2.0]})
    ny = ZoneInfo("America/New_York")
    assert len(drop_incomplete(df, datetime(2025, 3, 20, 11, 0, tzinfo=ny))) == 1
    assert len(drop_incomplete(df, datetime(2025, 3, 20, 19, 0, tzinfo=ny))) == 2


# --- backtest ----------------------------------------------------------------------

def test_backtest_matches_live_engine():
    ev = backtest.regime_events(frame_of([100, 79, 59, 89, 112]), RULES)
    assert [(e["from"], e["to"]) for e in ev] == [
        ("normal", "crisis"), ("crisis", "escalation"), ("escalation", "crisis"), ("crisis", "normal")]
    assert all(e["source"] == "backtest" for e in ev)


def test_expected_close_date():
    from src.check import expected_close_date
    utc = ZoneInfo("UTC")
    assert expected_close_date(datetime(2026, 11, 24, 6, 15, tzinfo=utc)) == date(2026, 11, 23)  # Tue -> Mon
    assert expected_close_date(datetime(2026, 11, 28, 6, 15, tzinfo=utc)) == date(2026, 11, 27)  # Sat -> Fri
    assert expected_close_date(datetime(2026, 11, 24, 20, 30, tzinfo=utc)) == date(2026, 11, 23)  # session open
    assert expected_close_date(datetime(2026, 11, 24, 23, 30, tzinfo=utc)) == date(2026, 11, 24)  # after close
    assert expected_close_date(datetime(2026, 11, 30, 6, 15, tzinfo=utc)) == date(2026, 11, 27)  # Mon -> Fri


def test_german_number_format():
    from src.regime import de_num, de_pct
    assert de_num(4595.3) == "4.595,30" and de_num(1234567.891, 0) == "1.234.568"
    assert de_pct(-8.2) == "-8,2%" and de_pct(25, 0) == "+25%" and de_pct(8.24, sign=False) == "8,2%"
