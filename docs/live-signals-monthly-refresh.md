# Live Signals monthly refresh

Refreshes the news behind the Live Signals feature for all 220 accounts once a
month, following the client's final process document
(`HP_220_News_and_Live_Signals_Pipeline_Final_process.docx`, not in the
repository) and the internal reviews of 1 and 2 Dec 2026.

## What runs

| Step | Script | What it does |
|---|---|---|
| 1 | `scripts/live_signals/fetch_news.py` | Per account: Exa + Google News RSS (English and local language) across the client's 31 topics; company website and Google Search through Gemini for topics still empty; Gemini validation (company, parent/subsidiary, dates from the article text and checked against the link's own date, evidence quoted from the article); a second check of every row against its linked page; link check; merge with the account's history; one row per event (reports at most 7 days apart). A parent and its subsidiaries run together: news mainly about a subsidiary that is one of the 220 is filed on the subsidiary, not the parent, and one article reads the same on every account. USD 2 cap per account; near it, local-language results are left unread before any checking is cut. Writes `<run>/<slug>/google_news.csv`, `dropped.csv`, `report.json`. |
| 2 | `scripts/live_signals/load_news.py load` | Per account: refuses a file that is empty or under half the live file's rows (and the whole load when more than 20% of accounts trip that); downloads the live `google_news` file as the backup; uploads the new one **replacing** it; records the account's state. Then one dashboard refresh (`recent_news_signals` and everything downstream). Writes `load_manifest.json`. |
| 3 | `scripts/live_signals/report.py --send` | `internal_report.txt` (sent to the team; FAILED in the subject if any account, the load or the dashboard refresh failed, DRY RUN for a dry run) and `client_summary.html` (only accounts actually loaded; for the team to forward; no costs or errors). |

`deploy/live-signals-monthly.sh` runs the three in the backend image, as the
deploy user, under a lock. `deploy/install-live-signals-timer.sh` schedules it
for the 1st of each month, 01:00 UTC; a missed run happens when the VM is next
up. If the job fails before it can send its own report (env file missing,
docker down, another run holding the lock, a crash), `hp-live-signals-alert`
sends an alert from the host (`deploy/live-signals-alert.sh`, curl only).

## History: the per-account state

`runs/_state/<slug>.json` names the run whose file is live on the platform for
that account. The load writes it; a rollback puts back the one before. Each
month's fetch builds the rolling 12 months on that file, so a month in which an
account failed loses nothing: next month still builds on the last file that was
loaded. If the state names a run whose file is missing, that account is not
fetched (and so not replaced) and the report says so.

The first run has no state, so it starts with no history: the earlier one-off
export was never validated and is not carried over. That is deliberate. The
empty-file guard above keeps an account with few new rows from losing its old
file.

## One-time setup on the VM

1. Add `EXA_API_KEY=...` to the backend's `.env`.
2. Create the service user: a dedicated super-admin account used only by this job.
3. Copy the 220-account list (`_ACCOUNTS.csv`, client data, not in the repository) to the VM.
4. Create `~/.hp-live-signals.env`, `chmod 600`:

   ```
   HP_API_BASE=https://hp.abx.220.bridgeai.ai
   HP_SERVICE_EMAIL=...
   HP_SERVICE_PASSWORD=...
   LIVE_SIGNALS_ACCOUNTS_FILE=/home/<user>/hp-live-signals/_ACCOUNTS.csv
   LIVE_SIGNALS_REPORT_TO=...,...
   # either SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM
   # or     LIVE_SIGNALS_WEBHOOK_URL
   ```
5. Check every account maps to its platform account (reads only):
   `load_news.py accounts <any run folder>`. Accounts match on their territory
   name plus the overrides in `load_news.py`; a company-name match is used only
   with `--allow-name-fallback` and is logged; two accounts on one platform
   account are both refused.
6. `deploy/install-live-signals-timer.sh`, then check `systemctl list-timers hp-live-signals.timer`.

No key or password goes in the repository or in a command-line argument.

## Operating it

```
LIVE_SIGNALS_DRY_RUN=1 deploy/live-signals-monthly.sh   # fetch + report, load nothing (its own dryrun_ folder)
deploy/live-signals-monthly.sh                          # a full run now, or resume this month's
LIVE_SIGNALS_NEW_RUN=1 deploy/live-signals-monthly.sh   # a second, fresh run this month
LIVE_SIGNALS_REFRESH=run_202612 deploy/live-signals-monthly.sh    # only the dashboard refresh again
LIVE_SIGNALS_ROLLBACK=run_202612 deploy/live-signals-monthly.sh   # undo a run
journalctl -u hp-live-signals -f                        # follow the timer's run
```

**Recovery.** A run that stopped part-way is resumed by running the script
again in the same month: accounts already fetched are kept (nothing is paid for
twice) and accounts already loaded are skipped. A run is marked finished
(`.complete`) only when everything loaded; until then, running it again retries
just what failed.

**Rollback** restores, per account, the live file that run replaced, and only
while that run's file is still the account's only live file: roll back the
newest run first. A second rollback of the same run does nothing.

Runs are kept in `~/.hp-live-signals/runs/`, readable by the deploy user only.

## Time and cost

About 9 minutes per account on average (3-20), five accounts at a time: 6-7
hours for the 220. Google News RSS is paced to one request a second across the
whole run, about 13 requests per account, which alone puts a floor of about 50
minutes under a full run. Exa calls are limited to 8 in flight at once.

Measured on the sample: about USD 1.12 per account, Japanese accounts about
USD 1.6, others about USD 0.66, plus the dashboard refresh. The report shows each
account's cost, whether it hit the USD 2 cap and how many searches the cap
skipped.

## Exit codes

`0` everything loaded and refreshed; `2` some accounts or the refresh failed
(the others are loaded and the report says which); `1` the run itself broke or
the load was refused as a whole, and nothing was loaded; `75` another run held
the lock.
