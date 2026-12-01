# Live Signals monthly refresh

Refreshes the news behind the Live Signals feature for all 220 accounts once a
month, following the client's final process document
(`HP_220_News_and_Live_Signals_Pipeline_Final_process.docx`, not in the
repository) and the internal review of 1 Dec 2026.

## What runs

| Step | Script | What it does |
|---|---|---|
| 1 | `scripts/live_signals/fetch_news.py` | Per account: Exa + Google News RSS (English and local language) across the client's 31 topics; company website and Google Search through Gemini for topics still empty; Gemini validation (company, parent/subsidiary, dates from the article text, evidence quoted from the article); link check; merge with last month; one row per event. USD 2 cap per account. Writes `<run>/<slug>/google_news.csv`, `dropped.csv`, `report.json`. |
| 2 | `scripts/live_signals/load_news.py load` | Per account: backs up the active `google_news` file, uploads the new one **replacing** it, then starts one dashboard refresh (`recent_news_signals` and everything downstream). Writes `load_manifest.json`. |
| 3 | `scripts/live_signals/report.py --send` | `internal_report.txt` (sent to the team, FAILED in the subject if anything failed) and `client_summary.html` (for the team to forward; no costs or errors). |

`deploy/live-signals-monthly.sh` runs the three in the backend image, under a
lock. `deploy/install-live-signals-timer.sh` schedules it for the 1st of each
month, 01:00 UTC; a missed run happens when the VM is next up.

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
5. `deploy/install-live-signals-timer.sh`, then check `systemctl list-timers hp-live-signals.timer`.

No key or password goes in the repository or in an argument.

## Operating it

```
LIVE_SIGNALS_DRY_RUN=1 deploy/live-signals-monthly.sh   # fetch + report, load nothing
deploy/live-signals-monthly.sh                          # a full run now
LIVE_SIGNALS_ROLLBACK=run_202612 deploy/live-signals-monthly.sh   # undo a run
journalctl -u hp-live-signals -f                        # follow the timer's run
```

Runs are kept in `~/.hp-live-signals/runs/run_YYYYMM/`. The newest run that
was loaded is the next run's "previous run": its rows carry the rolling 12
months, and its files are the backup a rollback restores.

## Exit codes

`0` everything loaded; `2` some accounts failed (the others are loaded and the
report says which); `1` the run itself broke and nothing was loaded.
