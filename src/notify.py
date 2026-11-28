"""ntfy.sh messages. Only automates the user's own rules; no investment advice."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .regime import ASSETS, DEFENSIVE, LABEL, de_date, de_num, de_pct
from .refill import contribution_split_pct


@dataclass
class Message:
    kind: str
    title: str
    body: str
    priority: str = "default"  # min, low, default, high, urgent
    tags: str = ""
    attach: Path | None = None


def eur(x: float) -> str:
    sign = "-" if x < 0 else ""
    return f"{sign}EUR {de_num(abs(x), 0)}"


def pct(x: float) -> str:
    return de_pct(x * 100, sign=False)


def _status(ctx: dict) -> str:
    s = (f"Close: {de_num(ctx['close'])} ({de_date(ctx['date'])})\n"
         f"3y high: {de_num(ctx['high3y'])} ({de_date(ctx['high3y_date'])}), {de_pct(-ctx['dd'] * 100)}\n"
         f"3y low: {de_num(ctx['low3y'])} ({de_date(ctx['low3y_date'])}), {de_pct(ctx['rise'] * 100)}")
    if ctx.get("dd_eur") is not None:
        s += f"\nEUR view: {de_pct(-ctx['dd_eur'] * 100)} vs 3y high"
    if ctx.get("anchor"):
        s += f"\nCrisis start level: {de_num(ctx['anchor'])}, {de_pct((ctx['close'] / ctx['anchor'] - 1) * 100)}"
        if ctx.get("anchor_eur_move") is not None:
            s += f" (EUR {de_pct(ctx['anchor_eur_move'] * 100)})"
    return s + "\n" + _stress(ctx)


def _n(x, decimals: int = 2) -> str:
    return "-" if x is None else de_num(x, decimals)


def _stress(ctx: dict) -> str:
    st = ctx.get("stress") or {}
    parts = []
    if st.get("vix") is not None:
        parts.append(f"VIX {_n(st['vix'], 1)} (20d {_n(st['vix20'], 1)}, avg {_n(st['vix_avg'], 1)})")
    if st.get("baa") is not None:
        spread = f"Baa spread {_n(st['baa'])}% (avg {_n(st['baa_avg'])}%"
        if st.get("spread_pre") is not None:
            spread += f", pre-crisis {_n(st['spread_pre'])}%, peak {_n(st['spread_peak'])}%"
        parts.append(spread + ")")
    return "Stress: " + (" | ".join(parts) if parts else "-")


def _levels(ctx: dict) -> str:
    parts = []
    for lv in ctx["levels"]:
        if lv["op"] == "confirm":
            parts.append(f"{LABEL[lv['to']]} after {lv['also']}")
            continue
        t = (f"{LABEL[lv['to']]} if close {lv['op']} {de_num(lv['level'], 0)} "
             f"({de_pct(lv['pct'] * 100, 0)} vs {lv['basis']} {de_num(lv['basis_level'], 0)}"
             f"{' - or the EUR view crosses the same line' if lv.get('currency') else ''})")
        if lv.get("also"):
            t += f" and {lv['also']}"
        parts.append(t)
    return "Next: " + "; ".join(parts)


def _triggers(ctx: dict) -> str:
    return "Rule fired: " + " | ".join(ctx.get("triggers") or ["-"])


def _target(cfg: dict, regime: str) -> str:
    a = cfg["allocations"][regime]
    lab = cfg["asset_labels"]
    return "Target " + LABEL[regime] + ": " + ", ".join(f"{lab[k]} {a[k]}%" for k in ASSETS)


def _refill_split(cfg: dict, regime: str) -> str:
    c = cfg["monthly_contribution_eur"]
    split = contribution_split_pct(cfg, True, regime)
    return ", ".join(f"{eur(c * split[a] / 100)} {cfg['asset_labels'][a]}" for a in DEFENSIVE if split[a] > 0)


def started(ctx: dict, cfg: dict, restarted: bool = False) -> Message:
    r = ctx["regime"]
    title = (f"Monitoring restarted - rules changed - regime {LABEL[r]}" if restarted
             else f"Monitoring started - regime {LABEL[r]}")
    return Message("restarted" if restarted else "started", title,
                   f"Regime {LABEL[r]} since {de_date(ctx['since'])}.\n{_status(ctx)}\n{_target(cfg, r)}\n{_levels(ctx)}",
                   "default", "chart_with_upwards_trend")


def regime_down(ctx: dict, cfg: dict, tr) -> Message:
    lab = cfg["asset_labels"]
    lines = []
    for a in ASSETS:
        pp, e = tr.deltas_pp[a], tr.deltas_eur[a]
        if pp:
            verb = "buy" if pp > 0 else "use"
            lines.append(f"  {lab[a]}: {pp:+d} pp ({verb} {eur(abs(e))})")
    return Message(
        "regime_down", f"Regime {LABEL[tr.old]} -> {LABEL[tr.new]}: buy equities with defensive assets",
        f"{_triggers(ctx)}\n{_status(ctx)}\nRule: shift defensive assets (bonds, ultra short, gold) into equities.\n" + "\n".join(lines) +
        f"\n(EUR based on configured portfolio value {eur(cfg['portfolio_value_eur'])}.)\n{_target(cfg, tr.new)}\n"
        f"{_levels(ctx)}",
        "high", "rotating_light,chart_with_downwards_trend", ctx.get("chart"))


def regime_up(ctx: dict, cfg: dict, tr, refill: dict) -> Message:
    c = cfg["monthly_contribution_eur"]
    return Message(
        "regime_up", f"Regime {LABEL[tr.old]} -> {LABEL[tr.new]}: refill phase starts",
        f"{_triggers(ctx)}\n{_status(ctx)}\nRule: no sales. Send 100% of monthly contributions to the defensive assets "
        f"({_refill_split(cfg, tr.new)}) until they are back at target.\n"
        f"Refill gap (estimate): {eur(refill['gap_eur'])} - about {-(-(refill['gap_eur'] - refill['filled_eur']) // c):.0f} months of contributions. "
        f"Safety net: sell the remainder after {cfg['refill_cap_months']} months "
        f"(from {de_date(refill['started'])}).\n{_target(cfg, tr.new)}\n{_levels(ctx)}",
        "high", "white_check_mark,chart_with_upwards_trend", ctx.get("chart"))


def refill_reminder(ctx: dict, cfg: dict, refill: dict, cap: str) -> Message:
    c = cfg["monthly_contribution_eur"]
    return Message(
        "refill_reminder", "Payday: contribution to defensive assets",
        f"Refill phase active. This month: {_refill_split(cfg, ctx['regime'])}, nothing to equities.\n"
        f"Progress (estimate, incl. this month): {eur(refill['filled_eur'])} of {eur(refill['gap_eur'])}. "
        f"Safety-net date: {de_date(cap)}.\nUpdate holdings in the dashboard for the exact gap.\n{_status(ctx)}",
        "default", "moneybag")


def refill_complete(ctx: dict, cfg: dict) -> Message:
    mode = cfg.get("normal_contribution_mode", "by_target")
    return Message("refill_complete", "Refill complete - defensive assets back at target",
                   f"Contributions return to normal mode ({mode}).\n{_target(cfg, ctx['regime'])}\n{_status(ctx)}",
                   "low", "tada")


def sell_remainder(ctx: dict, cfg: dict, remaining: float) -> Message:
    return Message(
        "sell_remainder", "Refill not done after 12 months: sell the remainder",
        f"Safety net reached. Rule: sell equities to bring the defensive assets back to target. "
        f"Remaining gap (estimate): {eur(remaining)} - check the dashboard with current holdings.\n"
        f"{_target(cfg, ctx['regime'])}\n{_status(ctx)}",
        "high", "warning")


def data_problem(failures: int, error: str | None, last_date: str | None, source: str = "MSCI World") -> Message:
    reason = error or "no new close received"
    return Message("data_problem", f"Data problem: {source} data missing",
                   f"{failures} consecutive runs without fresh {source} data. Last value: "
                   f"{de_date(last_date) if last_date else 'none'}.\n"
                   f"Reason: {reason}\nCheck the GitHub Actions log.", "high", "warning")


def calm_reminder(ctx: dict, cfg: dict) -> Message:
    st = ctx["stress"]
    ck = st["checks"]
    mark = lambda ok: "OK" if ok else ("-" if ok is None else "not yet")
    return Message(
        "calm_reminder", "Crisis: stress indicators back to normal - confirm return to Normal?",
        f"All calm-down signals are met:\n"
        f"  Index within {de_pct(st['near_pct'] * 100, 0, sign=False)} of 3y high (USD or EUR): {mark(ck['near_high'])}\n"
        f"  VIX 20-day avg below {st['calm_vix20']}: {mark(ck['vix_calm'])}\n"
        f"  Baa spread 20-day avg back to {_n(st['spread_target'])}% or lower: "
        f"{mark(ck['spread_calm'])}\n"
        f"Your decision: to switch to Normal, run the workflow 'Daily check' with 'Confirm return to Normal' "
        f"ticked: {cfg.get('confirm_url', '')}\n"
        f"Switching starts the refill phase (no sales). Repeated every 4 weeks while calm.\n{_status(ctx)}",
        "default", "white_check_mark,question")


def confirm_ignored(regime: str) -> Message:
    return Message("confirm_ignored", "Confirmation ignored",
                   f"'Confirm return to Normal' only applies in Crisis. Current regime: {LABEL[regime]}.",
                   "low", "information_source")


def weekly(ctx: dict, cfg: dict, refill: dict) -> Message:
    extra = ""
    if refill.get("active"):
        extra = f"\nRefill: {eur(refill['filled_eur'])} of {eur(refill['gap_eur'])}."
    return Message("weekly", f"Weekly: regime {LABEL[ctx['regime']]}, {de_pct(-ctx['dd'] * 100)} vs 3y high",
                   f"{_status(ctx)}\n{_target(cfg, ctx['regime'])}\n{_levels(ctx)}{extra}", "low", "calendar")


def test_message(dashboard_url: str) -> Message:
    return Message("test", "Test notification", f"ntfy works. Dashboard: {dashboard_url}", "default", "bell")


def send(msg: Message, click_url: str, dry_run: bool = False) -> None:
    if dry_run:
        print(f"--- [{msg.kind}] priority={msg.priority} tags={msg.tags} "
              f"attach={msg.attach.name if msg.attach else '-'} click={click_url}")
        print(f"TITLE: {msg.title}\n{msg.body}\n")
        return
    import requests

    server = os.environ.get("NTFY_SERVER") or "https://ntfy.sh"
    topic = os.environ["NTFY_TOPIC"]
    url = f"{server.rstrip('/')}/{topic}"
    headers = {"Title": msg.title, "Priority": msg.priority, "Click": click_url, "Markdown": "no"}
    if msg.tags:
        headers["Tags"] = msg.tags
    if msg.attach and Path(msg.attach).exists():
        # With an attachment the body is the file; the text goes in the Message header.
        headers["Filename"] = Path(msg.attach).name
        headers["Message"] = msg.body.replace("\n", "\\n")
        data = Path(msg.attach).read_bytes()
    else:
        data = msg.body.encode("utf-8")
    r = requests.put(url, data=data, headers=headers, timeout=30)
    r.raise_for_status()
