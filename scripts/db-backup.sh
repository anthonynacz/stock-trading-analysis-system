#!/usr/bin/env bash
# Database backups, run by the compose service `db-backup` (postgres image, volume db_backups at /backups/db).
#
#   serve     the service: one backup a day at BACKUP_AT Eastern, made up for if the server was off then
#   run [tag] one backup now (deploy.sh runs `run pre-deploy` before a deploy that carries a migration)
#   status    ages, sizes and free disk; changes nothing
#   test      restores the newest backup into a throwaway PostgreSQL inside this container and counts its rows
#   healthy   exit 0 when the newest backup is younger than 30 hours (the compose healthcheck)
#
# A backup is a pg_dump custom archive, written to a .tmp file, read back in full, then renamed. Kept: the newest
# KEEP_DAILY plus the newest of each of the last KEEP_WEEKLY weeks. They hold every row, private ones too: they stay in the
# volume and are never printed. They are on the server's own disk, so they do not survive losing it (docs/deploy.md).
# Restore: docs/deploy.md § Database backups.
set -euo pipefail

DIR="${DB_BACKUP_DIR:-/backups/db}"
AT="${BACKUP_AT:-0430}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
export TZ=America/New_York PGCONNECT_TIMEOUT=10

log() { echo "$(date '+%F %T %Z') backup: $*"; }
files() { find "$DIR" -maxdepth 1 -name 'edgeflow-*.dump' -printf '%f\n' | sort -r; }
newest() { files | head -n 1; }
free_mb() { df -Pm "$DIR" | awk 'NR == 2 { print $4 }'; }
size_mb() { du -m "$DIR/$1" | cut -f 1; }
age_h() { echo $((($(date +%s) - $(stat -c %Y "$DIR/$1")) / 3600)); }

prune() {
  local f week kept=0 weeks=" "
  while read -r f; do
    [ -n "$f" ] || continue
    week=$(date -d "$(echo "$f" | cut -c 10-17)" +%G%V)
    if [ "$kept" -lt "$KEEP_DAILY" ]; then
      kept=$((kept + 1))
      case "$weeks" in *" $week "*) ;; *) weeks="$weeks$week " ;; esac
      continue
    fi
    if [[ "$weeks" != *" $week "* ]] && [ "$(wc -w <<< "$weeks")" -lt "$KEEP_WEEKLY" ]; then
      weeks="$weeks$week "
      continue
    fi
    rm -f -- "${DIR:?}/$f"
  done < <(files)
}

run() {
  local tag="${1:-daily}" name tmp last need
  umask 077
  mkdir -p "$DIR"
  exec 8> "$DIR/.lock"
  flock -w 900 8 || { log "another backup is still running" >&2; return 1; }
  rm -f -- "$DIR"/*.tmp
  last=$(newest)
  need=500
  if [ -n "$last" ]; then need=$(($(size_mb "$last") * 2 + 500)); fi
  if [ "$(free_mb)" -lt "$need" ]; then
    log "not enough free disk ($(free_mb) MB, need $need MB)" >&2
    return 1
  fi
  name="edgeflow-$(date +%Y%m%d-%H%M%S)-$tag.dump"
  tmp="$DIR/$name.tmp"
  if ! nice -n 10 pg_dump --format=custom --compress=6 --no-owner --file="$tmp"; then
    rm -f -- "$tmp"
    log "pg_dump failed" >&2
    return 1
  fi
  # Read every block back, and make sure the main tables are in it.
  if ! nice -n 10 pg_restore --file=/dev/null "$tmp" \
    || [ "$(pg_restore --list "$tmp" | grep -Ec 'TABLE DATA public (recommendations|positions|users) ')" -ne 3 ]; then
    rm -f -- "$tmp"
    log "the backup cannot be read back; discarded" >&2
    return 1
  fi
  sync "$tmp"
  mv -- "$tmp" "$DIR/$name"
  prune
  log "done, $tag, $(size_mb "$name") MB, $(files | wc -l) kept, $(free_mb) MB free"
}

status() {
  local f n
  f=$(newest)
  n=$(files | wc -l)
  if [ -z "$f" ]; then
    log "no backup yet; $(free_mb) MB free"
    return 0
  fi
  log "$n kept, newest $(age_h "$f") h old ($(size_mb "$f") MB), oldest $(age_h "$(files | tail -n 1)") h old, $(free_mb) MB free"
}

healthy() {
  local f
  f=$(newest)
  [ -n "$f" ] && [ "$(age_h "$f")" -lt 30 ]
}

test_restore() {
  local f work rc=0 as=()
  f=$(newest)
  [ -n "$f" ] || { log "no backup to test" >&2; return 1; }
  if [ "$(free_mb)" -lt $(($(size_mb "$f") * 15 + 1000)) ]; then
    log "not enough free disk for a test restore" >&2
    return 1
  fi
  work=$(mktemp -d /var/tmp/restore.XXXXXX)
  if [ "$(id -u)" = 0 ]; then
    chown postgres "$work"
    as=(setpriv --reuid=postgres --regid=postgres --clear-groups)
  fi
  local bin
  bin=$(pg_config --bindir 2> /dev/null || echo /usr/lib/postgresql/16/bin)
  # Its own server on a private socket: the production database is not touched. Not `( ... ) || rc=1`: bash ignores
  # `set -e` inside a list that is tested, so a failed restore would pass.
  set +e
  (
    set -e
    unset PGHOST PGUSER PGPASSWORD PGDATABASE PGPORT
    cd "$work"
    "${as[@]}" "$bin/initdb" -D "$work/data" -U edgeflow -A trust > /dev/null
    "${as[@]}" "$bin/pg_ctl" -D "$work/data" -w -l "$work/log" \
      -o "-c listen_addresses='' -k $work -c fsync=off -c shared_buffers=64MB" start > /dev/null
    export PGHOST="$work" PGUSER=edgeflow
    psql -qd postgres -c 'CREATE DATABASE edgeflow'
    nice -n 10 pg_restore --exit-on-error --no-owner -d edgeflow < "$DIR/$f"
    psql -qAtd edgeflow -F ' ' -c "SELECT 'restored: ' || (SELECT count(*) FROM recommendations) || ' recommendations, '
      || (SELECT count(*) FROM positions) || ' positions, ' || (SELECT max(recommendation_date) FROM recommendations)
      || ' newest, ' || (SELECT count(*) FROM pg_tables WHERE schemaname = 'public') || ' tables'"
  )
  rc=$?
  set -e
  "${as[@]}" "$bin/pg_ctl" -D "$work/data" -m immediate stop > /dev/null 2>&1 || true
  rm -rf -- "${work:?}"
  if [ "$rc" = 0 ]; then log "test restore passed"; else log "test restore FAILED" >&2; fi
  [ "$rc" = 0 ]
}

serve() {
  local f today
  trap 'exit 0' TERM INT
  log "service started, daily at $AT ET"
  while true; do
    today=$(date +%Y%m%d)
    f=$(files | grep -m 1 -- "-daily.dump" || true)
    if { [ "$(date +%H%M)" -ge "$AT" ] && [[ "$f" != "edgeflow-$today-"* ]]; } || [ -z "$f" ]; then
      # A fresh process, so a script updated by a deploy is used without restarting the service.
      bash "$0" run daily || { sleep 1800 & wait $!; continue; }
    fi
    sleep 300 &
    wait $!
  done
}

case "${1:-}" in
  serve) mkdir -p "$DIR"; serve ;;
  run) run "${2:-manual}" ;;
  status) status ;;
  test) test_restore ;;
  healthy) healthy ;;
  *) echo "usage: db-backup.sh serve | run [tag] | status | test | healthy" >&2; exit 2 ;;
esac
