# My Portfolio One Monitor

Watches the **MSCI World price index** every trading day, in USD and in a EUR view, together with two stress indicators: the **VIX** and the **corporate bond spread** (Moody's Baa − 10-year Treasury). It works out the portfolio regime following *Erfolgreich wissenschaftlich investieren*, and sends **ntfy push notifications** (with a chart) to an Android phone when an action is due under the configured rules. A **PWA dashboard** on GitHub Pages shows the regime, charts, allocation vs. target and refill progress.

Runs entirely on **GitHub Actions + GitHub Pages + ntfy.sh**. There is no server, database or cost.

| Regime | ACWI | World Small Cap | Govt bonds 1-3Y | Ultra short | Gold |
|---|---|---|---|---|---|
| Normal (A) | 70% | 10% | 8% | 8% | 4% |
| Crisis (B) | 78% | 12% | 4% | 4% | 2% |
| Escalation (C) | 85% | 15% | 0% | 0% | 0% |

- **Equity:** MSCI ACWI, MSCI World Small Cap
- **Defensive (bonds / liquidity / gold):** FTSE MTS HR MacWgt Gov Bd 1-3Y MP TR EUR ("Govt bonds 1-3Y"), JPM GCI Ultra Short x Banks 2% IC TR USD ("Ultra short"), Gold. They're split 40 / 40 / 20.

### Regime changes

Based on *Erfolgreich wissenschaftlich investieren* (2nd ed., p. 46, "Steuerung der Regimes in Krisen (vereinfacht)"). The book names three signals: stock market losses, jumps in volatility, and corporate bond risk premiums. The monitor uses all three:

| Change | Condition | How |
|---|---|---|
| Normal → Crisis | more than **20% below the 3-year high** (USD **or** EUR view) **and VIX ≥ 30** | automatic |
| Crisis → Escalation | more than **25% below the Crisis start level** (USD or EUR) | automatic |
| Escalation → Crisis | more than **50% above the 3-year low** (USD or EUR) | automatic |
| Crisis → Normal | **your confirmation**, with a reminder once all calm-down signals are met | manual |

**Calm-down signals** (reminder, repeated every 4 weeks while they hold):
- the index is within 5% of its 3-year high (USD or EUR view)
- the VIX 20-day average is below 25
- the corporate spread (20-day average) has reversed at least two-thirds of its widening since the Crisis began

**Confirming the return to Normal:** on GitHub (web or app), open *Actions → Daily check → Run workflow*, tick **Confirm return to Normal**, then click **Run**. The dashboard links there when in Crisis. Confirming starts the refill phase. Outside Crisis, the confirmation is ignored, and you get a short notice saying so.

Notes:
- **EUR view** = the MSCI World USD price index divided by the EUR/USD rate. In 2022 only the USD index fell more than 20% (the dollar rose). In 2025 only the EUR view did (the dollar fell). Using either one catches both.
- The **Crisis start level** is the close on the day Crisis was entered, in each currency.
- The 3-year window is rolling: the last 1,096 calendar days including today. Price conditions are strict ("more than").
- The regime is **path-dependent**. It's replayed over the full history every day. For the time before go-live (the first run with these rules), the return to Normal is assumed to be confirmed on the first calm day. That also gives the backtest in the dashboard.
- **Calibration:** since 2004, these rules reproduce all of the fund author's published switches (2020, 2022, 2025) within about a month. Crisis entries: 09.03.2020, 13.06.2022, 07.04.2025. Calm-down reminders: 10.08.2020, 24.07.2023, 01.10.2025. That's only three episodes, so treat the thresholds as a reasonable reading of the book, not a precise model of the fund.
- Data history: MSCI World since 1972, VIX since 1990 (before that, price only), EUR view since December 2003, Baa spread since 1986.
- The allocations are my own, not the book's 80/20 / 90/10 / 100/0. The refill phase (below) is also my variant. The app only automates these rules. It gives no investment advice.

## How it works

- **Daily close only.** Intraday moves don't count.
- **Every regime change alerts.** There is no buffer and no confirmation days. Today's regime is compared with the **last notified** regime in `data/state.json`, so missed days and skipped regimes (Normal ↔ Escalation) produce exactly one alert.
- **First run:** sends "monitoring started" with the current regime, target and the next trigger levels. If the rule engine changes (`RULES_VERSION` in `src/check.py`), the next run sends "monitoring restarted – rules changed" instead of a crossing alert.
- **Regime falls (Normal → Crisis → Escalation):** buy equities using the defensive assets. The alert lists the pp shifts and € amounts. The € figures are based on the `PORTFOLIO_VALUE_EUR` secret, which you update now and then.
- **Regime rises (Escalation → Crisis, or your confirmed Crisis → Normal):** no sales. A **refill phase** starts: 100% of each monthly contribution goes to the defensive assets (40 / 40 / 20: govt bonds 1-3Y / ultra short / gold) until they are back at target.
  - On payday you get a reminder: the first run on or after `payday_day`.
  - When the estimated gap is filled, you get "refill complete".
  - If it isn't filled after 12 months, you get "sell the remainder".
  - A second upward crossing adds to the open refill and keeps the original start date. A downward crossing cancels the refill.
- **Data problems:** if 2 runs in a row bring no new MSCI World close or hit a fetch error, you get an alert, repeated every 5 failed runs after that. The same applies to EUR/USD, VIX and the Baa spread (stale means more than 6 days behind the index). The app never switches to another series.
- **Privacy:** the repo is public (free Pages) and contains only index data and rules. Portfolio value and contribution are **GitHub secrets**: they appear only in notifications, never in committed files. Refill state is stored in percentage points and paid months. Holdings and the contribution amount are entered in the dashboard and stored **only in the phone's localStorage**.

| Notification | Trigger | Priority |
|---|---|---|
| Monitoring started | first run | default |
| Regime falls – buy equities | downward crossing | high + chart |
| Regime rises – refill starts | Escalation → Crisis, or confirmed Crisis → Normal | high + chart |
| Calm-down reminder | in Crisis, all calm-down signals met (every 4 weeks) | default |
| Contribution reminder | payday during refill | default |
| Refill complete | estimated gap filled | low |
| Sell the remainder | refill open after 12 months | high |
| Data problem | 2 failed runs, then every 5 | high |
| Weekly summary | Saturday, if `weekly_summary: true` | low |

## Setup

1. **Repo:** push this folder to a **public** GitHub repo.
2. **Pages:** go to *Settings → Pages → Build and deployment*, choose *Deploy from a branch*, then `main` and `/docs`. The dashboard appears at `https://<user>.github.io/<repo>/`. Put that URL into `config.json` → `dashboard_url`.
3. **ntfy topic:** pick a long random topic name, since anyone who knows it can read your pushes:
   ```sh
   openssl rand -hex 16
   ```
   Then add these under *Settings → Secrets and variables → Actions → New repository secret*:
   - `NTFY_TOPIC`: the random topic
   - `PORTFOLIO_VALUE_EUR`: your portfolio value in € (number only), used for the € amounts in alerts and the refill gap estimate. Update it now and then.
   - `MONTHLY_CONTRIBUTION_EUR`: your monthly contribution in € (number only)
   - optionally `NTFY_SERVER` for a self-hosted server (default `https://ntfy.sh`)

   With the CLI: `gh secret set PORTFOLIO_VALUE_EUR --body <value>`.
4. **Phone:** install **ntfy** from Google Play or F-Droid, tap **+**, and subscribe to the same topic. For a reliable delivery, allow ntfy to ignore battery optimisation.
5. **Test:** go to *Actions → Test notification → Run workflow*. A push should arrive within seconds.
6. **First check:** go to *Actions → Daily check → Run workflow*. You should get "monitoring started", and the workflow commits `data/state.json`. To run it every day, set up the scheduler (see [Scheduling](#scheduling-aws-eventbridge)).
7. **Install the dashboard:** open the Pages URL in Chrome on Android, then choose *⋮ → Add to Home screen / Install app*. Enter your holdings and monthly contribution there.

## Scheduling (AWS EventBridge)

GitHub's own `schedule` trigger is best effort and often started the check hours late or skipped it. Instead, an EventBridge rule in your AWS account calls GitHub's API Tue–Sat at 06:15 UTC (07:15 Berlin in winter, 08:15 in summer). That starts *Daily check* immediately, exactly like *Run workflow*. Everything is in `infra/github-dispatch.yml`: rule → API destination → GitHub, plus a CloudWatch alarm that emails you if the call fails (for example because the token expired).

1. **GitHub token:** *Settings → Developer settings → Fine-grained tokens → Generate new token*. Under repository access, choose only this repository. Under permissions, set **Actions: Read and write** and nothing else. Set an expiry date and put a renewal reminder in your calendar. Starting a workflow through the API requires the write level. The token cannot read or change code, secrets or settings.
2. **Deploy user (once, as root or admin):** `infra/deployer.yml` creates the IAM user `portfolio-deployer`. It may only use `aws login` and manage the `portfolio-daily-dispatch` stack. It also creates the role `portfolio-deployer-cfn-role` that CloudFormation uses, and a permissions boundary for the role the stack creates.
   ```sh
   aws cloudformation deploy --region eu-central-1 --stack-name portfolio-deployer \
     --template-file infra/deployer.yml --capabilities CAPABILITY_NAMED_IAM
   aws iam create-service-linked-role --aws-service-name apidestinations.events.amazonaws.com
   ```
   The second command creates the role EventBridge needs for API destinations. It's needed once per account, and fails harmlessly if the role already exists.
   Then, in the IAM console, open *Users → portfolio-deployer → Security credentials*. Enable console access with a password, and assign an MFA device. Finally run `aws logout` and then `aws login` as `portfolio-deployer`, using the sign-in URL with your account ID.
3. **Deploy the scheduler** (as `portfolio-deployer`). The token is typed in hidden, so it stays out of your shell history:
   ```sh
   read -s GH_TOKEN
   aws cloudformation deploy --region eu-central-1 --stack-name portfolio-daily-dispatch \
     --template-file infra/github-dispatch.yml --capabilities CAPABILITY_IAM \
     --role-arn arn:aws:iam::<account-id>:role/portfolio-deployer-cfn-role \
     --parameter-overrides GitHubToken="$GH_TOKEN" AlertEmail=you@example.com
   unset GH_TOKEN
   ```
   Then confirm the subscription email from AWS SNS.
4. **Test:** deploy once more with `ScheduleExpression="rate(5 minutes)"` added to the overrides. Within 5 minutes, `gh run list --workflow daily-check.yml -L 3` shows a new `workflow_dispatch` run. Then deploy again without that override to go back to the daily schedule.
5. **Renew the token:** run the deploy command again with the new token.
6. **Remove:** `aws cloudformation delete-stack --region eu-central-1 --stack-name portfolio-daily-dispatch` (as `portfolio-deployer`), then as root/admin the same for `portfolio-deployer`.

Cost: a few invocations a month cost practically nothing. EventBridge stores the token in a Secrets Manager secret, which may add a small monthly fee (see the AWS pricing page).

## Configuration (`config.json`)

| Key | Meaning |
|---|---|
| `sources` | `index` `^990100-USD-STRD`, `eurusd` `EURUSD=X`, `vix` `^VIX` (Yahoo), `baa` `fred:BAA10Y` (FRED) |
| `rules` | `normal_to_crisis_drop_from_3y_high` 0.20, `normal_to_crisis_min_vix` 30, `crisis_to_escalation_drop_from_anchor` 0.25, `escalation_to_crisis_rise_from_3y_low` 0.50, `calm` (`near_3y_high` 0.05, `max_vix_20d` 25, `spread_reversal` 0.67) |
| `confirm_url` | link to the Daily check workflow (shown in Crisis) |
| `allocations` | target % per regime |
| `normal_contribution_mode` | `by_target` (70/10/8/8/4) or `all_equity` (outside refill) |
| `payday_day` | day of month for the contribution reminder |
| `refill_cap_months` | safety net, default 12 |
| `data_alert_after_failures` / `data_alert_repeat_every` | data-problem alert cadence |
| `weekly_summary` | `true` for a Saturday summary |
| `dashboard_url` | `Click` link in every notification |

Private values are **not** in `config.json`. They come from the env vars `PORTFOLIO_VALUE_EUR` and `MONTHLY_CONTRIBUTION_EUR` (GitHub secrets), or locally from a gitignored `config.local.json`:

```json
{ "portfolio_value_eur": 40000, "monthly_contribution_eur": 800 }
```

## Local use

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m src.check --dry-run            # prints messages instead of sending
.venv/bin/python -m src.check --dry-run --offline --data-dir /tmp/data --state /tmp/state.json --today 2026-12-01
.venv/bin/python -m src.check --confirm-normal   # same as ticking the box in the workflow
cd docs && python3 -m http.server 8000            # dashboard at http://localhost:8000
```

`--dry-run` still writes `data/`, `docs/data.json` and `docs/chart.png`. Use `--state` and `--docs` pointing at a temp folder to keep the repo clean.

## Layout

```
src/check.py      entry point: fetch → classify → refill → notify → write state + dashboard data
src/data.py       Yahoo/FRED fetch with retries, merge into data/*.csv (index, EUR/USD, VIX, Baa spread)
src/regime.py     regime state machine (price USD/EUR + VIX entry, Crisis anchor, calm-down signals), trigger levels
src/refill.py     refill phase: payday reminders, completion, 12-month cap
src/notify.py     ntfy messages (Title/Priority/Tags/Click, PNG attachment)
src/chart.py      notification/dashboard PNG
src/backtest.py   regime events since 1972 (same engine) for the dashboard
docs/             PWA (Chart.js from cdnjs), data.json + chart.png written daily
```

## Notes

- The workflow has no GitHub `schedule` trigger. If the EventBridge stack is not deployed, nothing runs by itself. A manual *Run workflow* always works.
- Yahoo sometimes rate-limits GitHub runners. The fetch retries 3 times and raises the data-problem alert if it still fails.
- If sending a notification fails, the run exits non-zero and `state.json` is **not** advanced, so the alert is retried on the next run.
