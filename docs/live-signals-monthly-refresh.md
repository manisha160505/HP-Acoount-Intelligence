# Live Signals monthly refresh

Refreshes the news behind the Live Signals feature for all 220 accounts once a
month, following the client's final process document
(`HP_220_News_and_Live_Signals_Pipeline_Final_process.docx`, not in the
repository) and the internal reviews of 1 and 2 Dec 2026.

## What runs

| Step | Script | What it does |
|---|---|---|
| 1 | `scripts/live_signals/fetch_news.py` | Per account: Exa + Google News RSS (English and local language) across the client's 31 topics; company website and Google Search through Gemini for topics still empty; Gemini validation (company, parent/subsidiary, dates from the article text and checked against the link's own date, evidence quoted from the article); a second check of every row against its linked page; link check; merge with the account's history; one row per event (reports at most 7 days apart). A parent and its subsidiaries run together: news mainly about a subsidiary that is one of the 220 is filed on the subsidiary, not the parent, and one article reads the same on every account. Every kept row is checked again against its live page (Exa contents) for its evidence sentence; a year the article does not state is never taken from search metadata, and a weekday printed with the date must fit. Cuts, closures, cancellations and sales are typed `restructuring`, never growth. USD 2 hard cap per account: searching stops at 60% of it, every paid call (Gemini included) at the cap; what could not be checked is dropped, and a resumed account starts from what it already spent. Writes `<run>/<slug>/google_news.csv`, `dropped.csv`, `report.json`. |
| 2 | `scripts/live_signals/load_news.py load` | Per account: refuses a file that is empty or under half the live files' rows (and loads nothing more when over 20% of the run's accounts trip that, still refreshing what was loaded); downloads every live `google_news` file as a backup (kept once, never overwritten); records that the upload is about to happen; uploads the new file **replacing** all of them and checks one is left; records the account's state. An upload whose reply was lost is recognised by its hash. Then one dashboard refresh of every section that reads the news file - Live Signals, the Objection Playbook, opportunity, executive, stakeholder and tech-recommendation sections - and everything downstream (more than Live Signals alone, so the refresh costs more; those sections would otherwise run on last month's news). Writes `load_manifest.json`. |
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

### How far back each month searches

- **With a history file** that has validated rows (rows this script wrote), the
  month searches from the history run's date minus 7 days. That date is the run's
  `run_date` in its `report.json` (older runs: worked out from `fetched.json`, or
  the state file's `loaded_at`). So after a missed month the search reaches back
  to the last loaded run, not just to recent weeks. Links and headlines already
  in the carried rows are skipped.
- **The whole year is searched** when there is no history; when the history has
  no validated rows (for example the one-off export); when the history run's date
  can't be told; or with `--full-year`.
- **The last run's window is searched again** (from that run's own start) when it
  reached its cost cap or search share, had errors, or left stories unchecked
  (`skipped_cap`, `not_checked`, `skipped_limit`). A month that was itself such a
  second try isn't tried a third time.
- **Not retried:** a story dropped once (article not found yet, date not
  confirmed, a consent page, indexed late) is not looked at again once it is
  older than the window. To give such stories another chance, set
  `LIVE_SIGNALS_FULL_YEAR_MONTHS="1 4 7 10"` (or `1,4,7,10`) in the env file:
  in those months every account searches the whole year. Each such month costs
  about as much as the first month (USD 200–220), so four a year add roughly
  USD 25–30 a month on average. Off by default; a value that isn't a month stops
  the run with an error.
- **Fallback search:** Google Search through Gemini runs only for topic groups
  with no news at all in the 12 months, counting the rows carried from history.
- Each account's `report.json` shows `search_from` and `search_window` (why).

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

No key, password or webhook URL goes in the repository or in a command-line
argument. Links are only opened (link check) on public hosts, redirects included.
An account without a website domain is reported as failed, not left out.

## Operating it

```
LIVE_SIGNALS_DRY_RUN=1 deploy/live-signals-monthly.sh   # fetch + report, load nothing (its own dryrun_ folder)
deploy/live-signals-monthly.sh                          # a full run now, resume an unfinished one, or "already done"
LIVE_SIGNALS_NEW_RUN=1 deploy/live-signals-monthly.sh   # a second, fresh run this month
LIVE_SIGNALS_REFRESH=run_202612 deploy/live-signals-monthly.sh    # only the dashboard refresh again
LIVE_SIGNALS_ROLLBACK=run_202612 deploy/live-signals-monthly.sh   # undo a run
LIVE_SIGNALS_ROLLBACK=run_202612 LIVE_SIGNALS_ACCOUNTS="SLUG_A SLUG_B" deploy/live-signals-monthly.sh  # undo it for these accounts only
LIVE_SIGNALS_ACCEPT_FAILED=1 deploy/live-signals-monthly.sh  # close the month with accounts still failing (checked by hand)
journalctl -u hp-live-signals -f                        # follow the timer's run
```

A month is closed (`.complete`) only when the load and the report are both
clean: an account whose searches all failed still loads last month's rows, so
the report flags it (INCOMPLETE FETCH) and the next run retries it. An account
that reached its cost cap with nothing new stays flagged however often it is
retried (a resume counts what it already spent): check it by hand and close the
month with `LIVE_SIGNALS_ACCEPT_FAILED=1` on that one command, not in the
settings file. A report that could not be sent (email or webhook) fails the job,
so the host alert goes out, but does not keep the month open; send it again with
`report.py /runs/run_YYYYMM --load-exit 0 --send` (step 4 of the live test below).

### One-account live test (before turning on the timer)

The monthly script always fetches, and pays for, every account. For the first
live test use these commands on the VM, as the deploy user, from the repository
folder. They run the same backend container the script uses; replace `SLUG`
with one account's `account_slug` (for example `ANZ_HOLDINGS_NEW_ZEALAND_LIMITED`).

```
set -a; source ~/.hp-live-signals.env; set +a
umask 077
RUNS=~/.hp-live-signals/runs; mkdir -p "$RUNS/_state"
T="test_$(date -u +%Y%m%d_%H%M)"
lsb() {  # the monthly script's in_backend, by hand
  docker compose -f docker-compose.prod.yml run --rm --no-deps -T --user "$(id -u):$(id -g)"     --label hp-live-signals=manual     -v "$PWD/scripts/live_signals:/opt/live_signals:ro" -v "$RUNS:/runs"     -v "$LIVE_SIGNALS_ACCOUNTS_FILE:/config/accounts.csv:ro"     -e HOME=/tmp -e LIVE_SIGNALS_ACCOUNTS_FILE=/config/accounts.csv -e LIVE_SIGNALS_BACKEND_SRC=/app/src     -e LIVE_SIGNALS_STATE_DIR=/runs/_state -e HP_API_BASE -e HP_SERVICE_EMAIL -e HP_SERVICE_PASSWORD     -e LIVE_SIGNALS_REPORT_TO -e SMTP_HOST -e SMTP_PORT -e SMTP_USER -e SMTP_PASSWORD -e SMTP_FROM     -e LIVE_SIGNALS_WEBHOOK_URL backend python "$@"
}

lsb /opt/live_signals/load_news.py accounts "/runs/$T" --accounts SLUG          # 0. matched on the platform? (reads only, free)
lsb /opt/live_signals/fetch_news.py --accounts SLUG --out "/runs/$T"           # 1. fetch one account (about USD 1.4)
lsb /opt/live_signals/load_news.py load "/runs/$T" --accounts SLUG --dry-run   # 2. what would change
lsb /opt/live_signals/load_news.py load "/runs/$T" --accounts SLUG --wait 240; L=$?  # 3. load + dashboard refresh
lsb /opt/live_signals/report.py "/runs/$T" --load-exit "$L" --send              # 4. report (also tests SMTP / webhook)
# check the account's Live Signals and refreshed sections on the site, then:
lsb /opt/live_signals/load_news.py rollback "/runs/$T" --accounts SLUG --wait 240  # 5. put the old file back
```

What to check: the step 3 load says `loaded`; the dashboard refresh status is
`SUCCEEDED` with no sections that cannot run; the report email arrives; the
refresh usage line gives the dashboard's cost; after step 5 the account shows
its previous news again.

**Recovery.** A run that stopped part-way is resumed by running the script
again in the same month: accounts already fetched are kept (nothing is paid for
twice; an account that ended with no rows because a service was down is fetched
again), accounts already loaded are skipped, and an upload interrupted by a crash
is recognised by its hash. A run is marked finished (`.complete`) only when
everything loaded; until then, running it again retries just what failed. Once
finished, running the script again does nothing: a second paid run this month
needs `LIVE_SIGNALS_NEW_RUN=1`.

**Rollback** restores, per account, the live file(s) that run replaced (an
account that had none gets the run's file removed), and only while that run's
file is still the account's only live file: roll back the newest run first. An
interrupted rollback is finished by running it again; a second rollback of the
same run does nothing. It refreshes the dashboards again and, with `--wait`,
waits for that refresh.

Runs are kept in `~/.hp-live-signals/runs/`, readable by the deploy user only.

## What the checks catch (v4 sample, 3 Dec 2026)

- **Old news re-dated:** an agency dateline ("SYDNEY (May 17)") that does not fit
  the row's date or publication date drops the row; a year the article does
  not state is never taken from search metadata; a recent page re-reporting an
  event from an earlier year (a 2022 app launch "going live" on a 2026 page) is
  flagged by Gemini and dropped only when Google Search confirms it.
- **Not news:** opinion, interviews, speeches, blogs, advice notices and
  filing notices; "not due until 2030" / "delayed until" items; sponsorships.
- **Cuts are not growth:** closures, cancellations, decommissioning,
  divestments and job losses are typed `restructuring`; a cost saving or a
  results headline that mentions a reduction is not.
- **One row per event:** the same evidence sentence, the same large amount
  (¥1tn = 1 trillion yen = 1兆円) within ten days, near-identical headlines on
  one topic within a week, or one person's departure within two days.

What remains is judgement on individual articles (low-value items, a group
story on a subsidiary): about 7% of rows in the v4 sample were borderline.

## Time and cost

About 9 minutes per account on average (3-20), five accounts at a time: 6-7
hours for the 220. Google News RSS is paced to one request a second across the
whole run, about 13 requests per account, which alone puts a floor of about 50
minutes under a full run. Exa calls are limited to 8 in flight at once.

Measured on the sample: about USD 1.12 per account, Japanese accounts about
USD 1.6, others about USD 0.66, plus the dashboard refresh. The report shows each
account's cost, whether searching stopped at USD 1.20 (60% of the cap, the
rest kept for checking), whether the USD 2 cap itself was reached and how many
calls the cap skipped. The old-news confirmation through Google Search adds
about USD 0.2 per account. The v4 sample averaged USD 1.41 per account (about
USD 310 a month for 220 accounts) before the dashboard refresh.

## Gemini batch mode (optional, half price)

Off by default. When on, the main round of the two largest Gemini steps goes
to Google as batch jobs, billed at half the list price: the full validation,
and the headline check with the old-event screen. Everything else (first
filter, pre-check, evidence, merging, Google Search) stays as normal calls.

- **How a run works:** every account runs on its own up to a batch step, hands
  its requests over and waits. When every unfinished account is waiting, one
  batch job carries all their requests (one for validation, one for the
  headline check). `--workers` accounts work at a time; waiting ones don't count.
- **Same checks:** same prompts, model, settings and row codes; only the way the
  requests are sent changes.
- **Retries are normal calls:** an answer the batch didn't give, mixed up or that
  isn't JSON is asked again the usual way, without another batch round.
- **Waiting limit:** a batch goes when every unfinished account is waiting, or
  when requests are waiting and nothing has happened for 10 minutes (no account
  asked, finished or left, and no batch finished;
  `LIVE_SIGNALS_BATCH_MAX_WAIT_MINUTES`), so one stuck account can't stall the
  rest; accounts still working join the next batch round. It is inactivity, not
  age: accounts reaching a step spread over hours don't split it into partial
  rounds.
- **Fallback:** a batch that fails, can't be reached (a 4xx answer, or errors
  for 30 minutes in a row), or isn't done after 6 hours
  (`LIVE_SIGNALS_BATCH_TIMEOUT_HOURS`), is cancelled. Answers the cancelled job
  had finished are used when Vertex writes them (the run waits up to 5 minutes
  for that); only the rest are answered by normal calls, so the month still
  finishes. Batching then stays off for the rest of the run, and for a restart
  of it, so nothing is sent twice.
- **Resume:** every answer is saved in `<run>/_batches/answers.jsonl` and every
  job in `_batches/jobs.json`, so a restarted run doesn't resend what was
  answered (and doesn't charge it again). A job still running at the restart is
  cancelled at once, so it stops billing (the run waits up to 5 minutes for
  Vertex to write what it had finished, and uses and charges that once), and
  its requests go out again in a new job; answers of a job that had already finished are used and charged
  once at the batch price. Reuse after a restart works only for identical
  requests: the prompts carry the run's own start day (`run_day.txt`), so this
  holds for a restart on a later day too.
- **Report:** each account's `gemini_batch_calls`, `gemini_batch_usd` (at half
  price) and `batch_wait_minutes`; `batch_report.json` lists each batch's
  requests, answers, fallbacks and minutes.
- **Run time:** a batch usually takes minutes (about 5 in the 3-account test),
  so the run takes a little longer. With batch mode set in the env file,
  `install-live-signals-timer.sh` allows the service 12h of normal work, plus
  six waits of up to the timeout (two steps, each possibly on a resumed job and
  then a new one, plus two for partial rounds a stuck account can cause; a
  strict bound isn't possible, but a failed or timed-out round turns batching
  off), 1h extra each, plus 4h: 58 hours with the 6-hour default. It
  reads the settings from the env file, then the repository's and the backend's
  `.env` files, as the run does (re-run it after switching or changing the
  timeout).

Setup, in `~/.hp-live-signals.env` (then re-run `deploy/install-live-signals-timer.sh`):

| Setting | Value |
|---|---|
| `LIVE_SIGNALS_BATCH` | `vertex` (`off` or unset = normal calls) |
| `LIVE_SIGNALS_BATCH_BUCKET` | `<bucket>` (private, us-central1, files deleted after 30 days) |
| `LIVE_SIGNALS_BATCH_LOCATION` | `us-central1` |
| `LIVE_SIGNALS_BATCH_PROJECT` | the project the batch jobs run in, if not the backend's `VERTEX_PROJECT` |
| `LIVE_SIGNALS_BATCH_TIMEOUT_HOURS` | 6 by default |
| `LIVE_SIGNALS_BATCH_MAX_WAIT_MINUTES` | 10 by default |

Batch jobs run on the same model as the normal calls (gemini-2.5-flash). Each
run writes to `runs/<run>/batch-<n>-<time>/` in the bucket. They sign in as the
VM's service account (`<service-account>`: Vertex AI User on the project;
Storage Object Creator and Storage Object Viewer on the bucket are enough,
Object Admin also works) through Application Default Credentials. The VM needs
the `cloud-platform` access scope, or ADC gets no token for Vertex and Storage.
This works inside the containers too; no key file. The normal calls keep
the express-mode key and the region rotation. The express key alone can't run
batch jobs: Vertex batch reads its requests from Cloud Storage. The backend
image needs `google-auth` (in requirements.txt). If the setup is missing, the
run prints a warning and uses normal calls.

## Exit codes

`0` everything loaded and refreshed; `2` some accounts or the refresh failed
(the others are loaded and the report says which); `1` the run itself broke or
the load was refused as a whole, and nothing was loaded; `75` another run held
the lock.
