#!/usr/bin/env bash
# Server-side deploy: fast-forward this checkout to origin/main and rebuild the services whose code changed.
#
# Run by the GitHub Actions deploy key through an SSH forced command (docs/deploy.md), where the request
# arrives in SSH_ORIGINAL_COMMAND, or by hand on the server:  scripts/deploy.sh [auto|all|backend|radar|frontend|gate|status|db-backup-status|db-backup-test|quant-backfill|quant-audit|signal-report|news-event-plan|news-event-study|news-event-report|news-label-audit|news-label-report|news-link-retest|finbert-review|score-review|score-v2-report|cheap-options-test|contract-audit|source-audit|ops-audit|contract-replay|contract-replay-report|daytrade-test|monthly-study|monthly-study-report|earnings-data-check|earnings-drift|earnings-drift-report|slow-rules|radar-compare|radar-probe|radar-phase-study|radar-phase-report]
#
#   auto      rebuild what the pulled commits touched (backend/ -> backend + radar, frontend/ -> frontend,
#             docker-compose.yml -> everything; *.md files never count); nothing to pull -> nothing to do
#   all       rebuild backend, radar and frontend whatever changed (and start the backup service)
#   backend   backend + radar (they share one image)      radar / frontend   that service only
#   gate      restart the password gate only (gate/Caddyfile, docs/deploy.md); it also restarts with all,
#             and with auto when gate/ or docker-compose.yml changed. Skipped unless .env enables it.
#   status    print the deployed commit and the containers; changes nothing
#   db-backup-status   changes nothing: the database backups' ages and sizes, free disk
#   db-backup-test   restores the newest backup into a throwaway PostgreSQL inside the backup container (never the
#             production database) and counts its rows
#   quant-backfill   no pull, no rebuild: in the running backend container, fill quant_daily_bars (a 10-year
#             backfill for tickers without bars), score the model, write the forecasts (backend/quant/CLAUDE.md)
#   quant-audit   changes nothing: in the running backend container, audit quant_daily_bars and print the
#             model's scorecard with its per-ticker breakdown (evaluation with --no-record; nothing written)
#   signal-report   changes nothing: in the running backend container, print whether the recommendation signals
#             (news sentiment first) beat the same-day baseline on SPY-adjusted forward returns (python -m
#             services.signal_report: SELECTs only, read-only session, niced; ~1-2 min; hard limit 10 min)
#   news-event-plan   changes nothing, calls no model: in the running backend container, the news event study's plan
#             (docs/news-event-study.md): article-ticker pairs, token and cost estimate, budget, key present yes / no
#   news-event-study   spends LLM credits within the approved cap (APPROVED_MAX_DOLLARS in services/news_event_study.py):
#             starts its classify stage DETACHED in the backend container (niced, single flight, labels to the radar
#             backup volume only, never the database) and returns at once with a status line; refused without the key,
#             while it runs, or beyond the budget. Starting it again resumes (a deploy that recreates the container stops it)
#   news-event-report   changes nothing: the study's status, then its pre-registered report once classification finished
#   news-label-audit   spends LLM credits (at most AUDIT_MAX_DOLLARS in services/news_label_audit.py, $5): starts the
#             accuracy check of the study's labels DETACHED in the backend container; resumable, never the database
#   news-label-report   changes nothing: the check's status and its counts so far
#   news-link-retest   changes nothing, calls no model: the news sentiment signal of the last 180 days recomputed with
#             corrected article links and scored against forward returns (python -m services.news_link_retest)
#   finbert-review   changes nothing, calls no model: FinBERT's stored scores against the labels the news event study
#             and its audit already hold (python -m services.finbert_review); counts only
#   score-review   changes nothing, calls no model: does the recommendation score rank stocks, which signal families
#             help, and four news tests (python -m services.score_review); aggregates only
#   score-v2-report   changes nothing: progress of the new score's test on recommendations dated after 2026-12-24, and
#             its verdicts at 60 and 120 finished dates (python -m services.score_v2, docs/score-v2-test.md)
#   cheap-options-test   changes nothing: did buying the options the Volatility page calls cheap make money
#             (python -m quant.cheap_test); aggregates only
#   contract-audit   changes nothing: are the option contracts attached to recommendations tradable, fairly priced and
#             worth it (python -m services.contract_audit); aggregates only
#   source-audit   changes nothing: are earnings dates, ratings, insider trades, prices and implied vol right, complete and
#             on time (python -m services.source_audit); asks Yahoo, Finnhub and FMP about 40 names; counts only
#   ops-audit   changes nothing: did the scheduled jobs and radar scans run on time, did alerts arrive, how full and fast is
#             the server (python -m services.ops_audit); counts, times and sizes only
#   earnings-data-check   changes nothing: does the FMP plan hold the history a test of earnings surprises needs (about
#             110 FMP requests, 40 at Yahoo, stored bars); counts only
#   earnings-drift   downloads nine years of report dates and share prices from FMP (no extra cost, capped in code), DETACHED
#             in the backend container, to the radar backup volume; resumable; stops in market hours
#   earnings-drift-report   changes nothing: the download's progress, then the results once it is complete
#   slow-rules   changes nothing: do monthly trend and momentum rules on funds and stocks beat holding index funds (the
#             earnings-drift files and 15 price histories from Yahoo)
#   contract-replay   spends MarketData credits (at most MAX_CREDITS in services/contract_replay.py): downloads past option
#             prices for the recommendations' contracts DETACHED in the backend container, to files on the radar backup
#             volume, never the database; resumable; stops in market hours
#   contract-replay-report   changes nothing: the download's progress, then the results once it is complete
#   daytrade-test   changes nothing: does any same-day setup make money with options after their costs (stored 1-minute
#             bars and option quotes; no download)
#   monthly-study   spends MarketData credits up to the limit in the code: downloads nine years of monthly option prices,
#             DETACHED in the backend container, to the radar backup volume; resumable; stops in market hours
#   monthly-study-report   changes nothing: the download's progress, then the results once it is complete
#   radar-compare   changes nothing: in the running radar container, print the MarketData-vs-Yahoo option quote
#             report (python -m radar.source_compare: tickers and aggregate numbers only; backend/radar/CLAUDE.md)
#   radar-probe   writes nothing: in the running radar container, a few MarketData requests (under 200 credits)
#             that show what the `updated` stamp of a cached answer means (python -m radar.marketdata_probe:
#             tickers, times and numbers only, never the token)
#   radar-phase-study   writes only its own cache (radar backup volume, phase-study/): starts the pre-registered
#             phase study (backend/radar/docs/phase-study.md) DETACHED in the radar container: FMP 1-minute history
#             at <= 3 requests/s, then the replays; refused from 09:20 to 16:15 ET on trading days; returns at once.
#             Starting it again resumes (a deploy that recreates the container stops a running study)
#   radar-phase-report   changes nothing: the study's status, then its report once it has finished
#
# The request is checked against that list and nothing else from the caller is ever executed.
set -euo pipefail

main() {
  local want="${SSH_ORIGINAL_COMMAND:-${1:-auto}}"
  case "$want" in
    auto | all | backend | radar | frontend | gate | status | db-backup-status | db-backup-test | quant-backfill | quant-audit | signal-report | news-event-plan | news-event-study | news-event-report | news-label-audit | news-label-report | news-link-retest | finbert-review | score-review | score-v2-report | cheap-options-test | contract-audit | source-audit | ops-audit | contract-replay | contract-replay-report | daytrade-test | monthly-study | monthly-study-report | earnings-data-check | earnings-drift | earnings-drift-report | slow-rules | radar-compare | radar-probe | radar-phase-study | radar-phase-report) ;;
    *)
      echo "deploy: unknown request (use auto, all, backend, radar, frontend, gate, status, db-backup-status, db-backup-test, quant-backfill, quant-audit, signal-report, news-event-plan, news-event-study, news-event-report, news-label-audit, news-label-report, news-link-retest, finbert-review, score-review, score-v2-report, cheap-options-test, contract-audit, source-audit, ops-audit, contract-replay, contract-replay-report, daytrade-test, monthly-study, monthly-study-report, earnings-data-check, earnings-drift, earnings-drift-report, slow-rules, radar-compare, radar-probe, radar-phase-study or radar-phase-report)" >&2
      exit 2
      ;;
  esac

  cd "$(dirname "$(readlink -f "$0")")/.."

  if [ "$want" = quant-audit ]; then
    # Read-only: no pull, no rebuild, no lock needed, nothing recorded. Runs the code deployed in the container.
    echo "quant: $(git log --oneline -1)"
    docker compose exec -T backend python -m quant.audit || echo "quant: the audit failed" >&2
    docker compose exec -T backend python -m quant.evaluate --no-record || echo "quant: the evaluation failed" >&2
    exit 0
  fi

  if [ "$want" = signal-report ]; then
    # Read-only like quant-audit: SELECTs in a read-only session (statement_timeout 60 s), niced, with a hard
    # limit inside the container (the module stops itself at 600 s; timeout kills it at 660 s).
    echo "signals: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.signal_report \
      || echo "signals: the signal report failed" >&2
    exit 0
  fi

  if [ "$want" = news-event-plan ]; then
    # Read-only like signal-report: SELECTs in a read-only session, no model call; counts and estimates only.
    echo "news: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.news_event_study plan \
      || echo "news: the news event plan failed" >&2
    exit 0
  fi

  if [ "$want" = news-event-study ]; then
    # Spends LLM credits, only within the cap approved in code. The preflight prints why a start is refused (no key,
    # already running, not approved, over budget); the classify stage then runs detached, niced, single-threaded,
    # one request at a time, logging to its cache. This SSH session returns after one status print.
    echo "news: $(git log --oneline -1)"
    if ! docker compose exec -T backend python -m services.news_event_study preflight; then
      exit 1
    fi
    docker compose exec -d -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e MKL_NUM_THREADS=1 backend \
      nice -n 19 python -m services.news_event_study classify --log
    sleep 15
    docker compose exec -T backend python -m services.news_event_study status --log-lines 6 || true
    exit 0
  fi

  if [ "$want" = news-event-report ]; then
    # Read-only: the study's status and, once classification has finished, its report (aggregates only, no text).
    echo "news: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.news_event_study report \
      || echo "news: the news event report failed" >&2
    exit 0
  fi

  if [ "$want" = news-label-audit ]; then
    # Same shape as news-event-study: preflight, detached and niced run capped in code, one status print.
    echo "news: $(git log --oneline -1)"
    if ! docker compose exec -T backend python -m services.news_label_audit preflight; then
      exit 1
    fi
    docker compose exec -d backend nice -n 19 python -m services.news_label_audit run --log
    sleep 15
    docker compose exec -T backend python -m services.news_label_audit status || true
    exit 0
  fi

  if [ "$want" = news-label-report ]; then
    # Read-only: counts only, no article text.
    echo "news: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.news_label_audit report \
      || echo "news: the news label report failed" >&2
    exit 0
  fi

  if [ "$want" = news-link-retest ]; then
    # Read-only like signal-report: SELECTs in a read-only session, aggregates only.
    echo "news: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.news_link_retest \
      || echo "news: the news link re-test failed" >&2
    exit 0
  fi

  if [ "$want" = finbert-review ]; then
    # Read-only like news-link-retest: SELECTs and the label files, counts only.
    echo "news: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.finbert_review \
      || echo "news: the FinBERT review failed" >&2
    exit 0
  fi

  if [ "$want" = score-review ]; then
    # Read-only like signal-report: SELECTs in a read-only session, aggregates only.
    echo "score: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.score_review \
      || echo "score: the review failed" >&2
    exit 0
  fi

  if [ "$want" = score-v2-report ]; then
    # Read-only like score-review: SELECTs in a read-only session, aggregates only.
    echo "score: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.score_v2 \
      || echo "score: the new score test failed" >&2
    exit 0
  fi

  if [ "$want" = cheap-options-test ]; then
    # Read-only like quant-audit: SELECTs in a read-only session, aggregates only.
    echo "quant: $(git log --oneline -1)"
    docker compose exec -T backend timeout 960 nice -n 10 python -m quant.cheap_test \
      || echo "quant: the cheap options test failed" >&2
    exit 0
  fi

  if [ "$want" = contract-audit ]; then
    # Read-only like quant-audit: SELECTs in a read-only session, aggregates only.
    echo "contracts: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.contract_audit \
      || echo "contracts: the audit failed" >&2
    exit 0
  fi

  if [ "$want" = source-audit ]; then
    # Read-only: SELECTs in a read-only session plus GET requests about 40 names. No key is ever printed.
    echo "sources: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.source_audit \
      || echo "sources: the audit failed" >&2
    exit 0
  fi

  if [ "$want" = ops-audit ]; then
    # Read-only: SELECTs in a read-only session, host numbers and GET requests to this backend's own pages.
    echo "operations: $(git log --oneline -1)"
    docker compose exec -T backend timeout 300 nice -n 10 python -m services.ops_audit \
      || echo "operations: the audit failed" >&2
    exit 0
  fi

  if [ "$want" = contract-replay ]; then
    # Same shape as news-label-audit: a plan with its credit limit, a detached and niced run capped in code, one status.
    echo "contracts: $(git log --oneline -1)"
    if ! docker compose exec -T backend python -m services.contract_replay plan; then
      exit 1
    fi
    docker compose exec -d backend nice -n 19 python -m services.contract_replay run --log
    sleep 15
    docker compose exec -T backend python -m services.contract_replay status || true
    exit 0
  fi

  if [ "$want" = contract-replay-report ]; then
    # Read-only: progress, then aggregates only.
    echo "contracts: $(git log --oneline -1)"
    docker compose exec -T backend timeout 660 nice -n 10 python -m services.contract_replay report \
      || echo "contracts: the replay report failed" >&2
    exit 0
  fi

  if [ "$want" = daytrade-test ]; then
    # Read-only like quant-audit: SELECTs in a read-only session plus the phase study's cached bars; aggregates only.
    echo "day trades: $(git log --oneline -1)"
    docker compose exec -T -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 backend timeout 900 nice -n 15 \
      python -m services.daytrade_study || echo "day trades: the test failed" >&2
    exit 0
  fi

  if [ "$want" = monthly-study ]; then
    # Same shape as contract-replay: a plan with its credit limit, a detached and niced run capped in code, one status.
    echo "monthly: $(git log --oneline -1)"
    if ! docker compose exec -T backend python -m services.monthly_study plan; then
      exit 1
    fi
    docker compose exec -d backend nice -n 19 python -m services.monthly_study run --log
    sleep 45
    docker compose exec -T backend python -m services.monthly_study status || true
    exit 0
  fi

  if [ "$want" = monthly-study-report ]; then
    # Read-only: progress, then aggregates only.
    echo "monthly: $(git log --oneline -1)"
    docker compose exec -T backend timeout 900 nice -n 10 python -m services.monthly_study report \
      || echo "monthly: the report failed" >&2
    exit 0
  fi

  if [ "$want" = earnings-data-check ]; then
    # Read-only: SELECTs in a read-only session plus GET requests. No key is ever printed.
    echo "earnings: $(git log --oneline -1)"
    docker compose exec -T backend timeout 450 nice -n 10 python -m services.earnings_data_check \
      || echo "earnings: the check failed" >&2
    exit 0
  fi

  if [ "$want" = earnings-drift ]; then
    # Same shape as monthly-study: a plan, a detached and niced run capped in code, one status.
    echo "drift: $(git log --oneline -1)"
    if ! docker compose exec -T backend python -m services.earnings_drift_study plan; then
      exit 1
    fi
    docker compose exec -d backend nice -n 19 python -m services.earnings_drift_study run --log
    sleep 45
    docker compose exec -T backend python -m services.earnings_drift_study status || true
    exit 0
  fi

  if [ "$want" = earnings-drift-report ]; then
    # Read-only: progress, then aggregates only.
    echo "drift: $(git log --oneline -1)"
    docker compose exec -T backend timeout 600 nice -n 10 python -m services.earnings_drift_study report \
      || echo "drift: the report failed" >&2
    exit 0
  fi

  if [ "$want" = slow-rules ]; then
    # Read-only: files on the backup volume and GET requests at Yahoo; aggregates only.
    echo "slow rules: $(git log --oneline -1)"
    docker compose exec -T backend timeout 450 nice -n 10 python -m services.slow_rules_study \
      || echo "slow rules: the test failed" >&2
    exit 0
  fi

  if [ "$want" = radar-compare ]; then
    # Read-only like quant-audit: the source study's report from the running radar container.
    echo "radar: $(git log --oneline -1)"
    docker compose exec -T radar python -m radar.source_compare || echo "radar: the source comparison failed" >&2
    exit 0
  fi

  if [ "$want" = radar-probe ]; then
    # Read-only like radar-compare (nothing written); spends a few MarketData credits (under 200).
    echo "radar: $(git log --oneline -1)"
    docker compose exec -T radar python -m radar.marketdata_probe || echo "radar: the MarketData probe failed" >&2
    exit 0
  fi

  if [ "$want" = radar-phase-study ]; then
    # Production stays untouched (python -m radar.tools.phase_study): no pull, no image change. The check prints why a start
    # is refused (market hours, already running, no FMP key); the study itself runs detached without DATABASE_URL,
    # single-threaded and niced, logging to its cache. This SSH session returns after one status print.
    echo "radar: $(git log --oneline -1)"
    if ! docker compose exec -T radar python -m radar.tools.phase_study preflight; then
      exit 1
    fi
    docker compose exec -d -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e MKL_NUM_THREADS=1 radar \
      env -u DATABASE_URL python -m radar.tools.phase_study auto --log
    sleep 20
    docker compose exec -T radar python -m radar.tools.phase_study status --log-lines 6 || true
    exit 0
  fi

  if [ "$want" = radar-phase-report ]; then
    # Read-only: the phase study's status and, once it has finished, its report (tickers and aggregates only).
    echo "radar: $(git log --oneline -1)"
    docker compose exec -T radar python -m radar.tools.phase_study report || echo "radar: the phase study report failed" >&2
    exit 0
  fi

  if [ "$want" = status ]; then
    git log --oneline -1
    docker compose ps
    exit 0
  fi

  if [ "$want" = db-backup-status ]; then
    docker compose exec -T db-backup bash /scripts/db-backup.sh status || echo "backup: the service is not running" >&2
    # Host-side copies, if any: names of scheduled jobs that mention a dump or backup, never their content.
    echo "backup: host cron files that mention one: $(grep -rlEi 'pg_dump|backup|restic|borg' /etc/cron* /var/spool/cron 2> /dev/null | grep -v dpkg | xargs -r -n 1 basename | tr '\n' ' ')"
    docker compose exec -T db psql -U edgeflow -qAt -c "SELECT 'backup: the database is ' || pg_size_pretty(pg_database_size('edgeflow'))" || true
    exit 0
  fi

  if [ "$want" = db-backup-test ]; then
    docker compose exec -T db-backup bash /scripts/db-backup.sh test || echo "backup: the test restore failed" >&2
    exit 0
  fi

  # One deploy at a time: a second one waits for the first (up to 10 minutes).
  exec 9> /tmp/edgeflow-deploy.lock
  if ! flock -w 600 9; then
    echo "deploy: another deploy is still running" >&2
    exit 1
  fi

  if [ "$want" = quant-backfill ]; then
    echo "quant: $(git log --oneline -1)"
    # Bars must succeed; a failed evaluation is reported and the forecast still runs on the stored bars.
    docker compose exec -T backend python -m quant.run bars
    docker compose exec -T backend python -m quant.evaluate || echo "quant: the evaluation failed" >&2
    docker compose exec -T backend python -m quant.run forecast
    echo "quant: backfill done"
    exit 0
  fi

  local old new changed
  old=$(git rev-parse HEAD)
  # An untracked file in the way (a stray stub left by a container mount) fails here, loudly: remove it and re-run.
  git pull -q --ff-only
  new=$(git rev-parse HEAD)
  # Notes and docs (*.md) rebuild nothing, wherever they live.
  changed=$(git diff --name-only "$old" "$new" | grep -v '\.md$' || true)

  # The password gate runs only where .env enables its compose profile (the server).
  local gate=no
  if grep -Eq '^COMPOSE_PROFILES=.*gate' .env 2> /dev/null; then
    case "$want" in
      all | gate) gate=yes ;;
      auto) if grep -Eq '^(gate/|docker-compose\.yml$)' <<< "$changed"; then gate=yes; fi ;;
    esac
  elif [ "$want" = gate ]; then
    echo "deploy: the gate is not enabled here (COMPOSE_PROFILES=gate is not in .env)" >&2
    exit 1
  fi

  local -a services=()
  case "$want" in
    all) services=(backend radar frontend db-backup) ;;
    backend) services=(backend radar) ;;
    radar) services=(radar) ;;
    frontend) services=(frontend) ;;
    auto)
      if grep -q '^docker-compose\.yml$' <<< "$changed"; then
        services=(backend radar frontend db-backup)
      else
        if grep -q '^backend/' <<< "$changed"; then services+=(backend radar); fi
        if grep -q '^frontend/' <<< "$changed"; then services+=(frontend); fi
      fi
      ;;
  esac

  echo "deploy: $(git log --oneline -1)"
  if [ "${#services[@]}" -eq 0 ] && [ "$gate" = no ]; then
    echo "deploy: no service code changed (${old:0:7} -> ${new:0:7}); nothing rebuilt"
    exit 0
  fi

  if [ "${#services[@]}" -gt 0 ]; then
    # A migration changes the database for good: back it up first. No backup, no migration.
    if grep -q '^backend/alembic/versions/' <<< "$changed"; then
      docker compose up -d --no-deps db-backup
      if ! docker compose exec -T db-backup bash /scripts/db-backup.sh run pre-deploy; then
        echo "deploy: stopped, the backup before the migration failed. Nothing was rebuilt; once it works, request 'all'" >&2
        exit 1
      fi
    fi
    echo "deploy: rebuilding ${services[*]}"
    # A frontend-only rebuild must not touch the backend. The frontend depends on it, so a plain
    # `up --build frontend` rebuilds the backend image too, and its build context (bind-mounted, so it
    # changes while the container runs) yields a new image: the backend restarted mid-run on 2026-12-18.
    local -a deps=()
    if [ "${services[*]}" = frontend ]; then deps=(--no-deps); fi
    docker compose up -d --build "${deps[@]}" "${services[@]}"
  fi
  if [ "$gate" = yes ]; then
    echo "deploy: restarting the password gate"
    docker compose up -d --force-recreate gate
  fi

  # The backend applies migrations before it listens: give it time. Any HTTP answer below 500 means it is up.
  local code=000 i
  for i in $(seq 1 45); do
    code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://localhost:8000/api/radar/health || true)
    if [ "$code" != 000 ] && [ "$code" -lt 500 ]; then break; fi
    sleep 4
  done
  if [ "$code" = 000 ] || [ "$code" -ge 500 ]; then
    echo "deploy: the backend does not answer (HTTP $code) after the rebuild" >&2
    docker compose ps
    exit 1
  fi
  code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' http://localhost:3000/ || true)
  if [ "$code" != 200 ]; then
    echo "deploy: the frontend does not answer (HTTP $code) after the rebuild" >&2
    docker compose ps
    exit 1
  fi
  # The API must also answer THROUGH the frontend: its nginx can keep proxying to a backend address
  # that a rebuild has just replaced. One nginx restart cures that; if it does not, fail loudly.
  for i in 1 2; do
    code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' http://localhost:3000/api/radar/health || true)
    if [ "$code" != 000 ] && [ "$code" -lt 500 ]; then break; fi
    if [ "$i" = 1 ]; then
      echo "deploy: the API does not answer through the frontend (HTTP $code); restarting the frontend's nginx"
      docker compose restart frontend
      sleep 5
    fi
  done
  if [ "$code" = 000 ] || [ "$code" -ge 500 ]; then
    echo "deploy: the API does not answer through the frontend (HTTP $code)" >&2
    docker compose ps
    exit 1
  fi
  if [ "$gate" = yes ]; then
    # The gate must answer on the site's own name, over HTTPS, and ask for the password (401).
    local site
    site=$(grep -m1 '^SITE_ADDRESS=' .env | cut -d= -f2- || true)
    code=000
    for i in $(seq 1 15); do
      code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' --resolve "$site:443:127.0.0.1" "https://$site/" || true)
      if [ "$code" = 401 ]; then break; fi
      sleep 4
    done
    if [ "$code" != 401 ]; then
      echo "deploy: the password gate does not ask for a password on https://$site/ (HTTP $code)" >&2
      docker compose logs --tail=20 gate >&2 || true
      exit 1
    fi
    echo "deploy: the password gate is up on https://$site/"
  fi
  docker compose ps --format '{{.Name}} {{.Status}}'
  echo "deploy: done, ${new:0:7} is live"
}

main "$@"
