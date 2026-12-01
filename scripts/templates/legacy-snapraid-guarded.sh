#!/usr/bin/env bash
# Recognition template only. Never executed or installed. All identities are fixtures.
set -Eeuo pipefail
export LC_ALL=C
umask 077
MODE="${1:-}"
case "$MODE" in preflight|diff|sync|scrub) ;; *)
  echo "Usage: $0 preflight|diff|sync|scrub" >&2; exit 64 ;;
esac
CONF=/etc/snapraid.conf
SNAPRAID=/usr/bin/snapraid
LOG_DIR=/var/log/snapraid-guarded
LOCK=/run/lock/snapraid-guarded.lock
BASE=/srv/dev-disk-by-uuid-
MAX_ADDED=250
MAX_REMOVED=50
MAX_UPDATED=100
MAX_MOVED=100
MAX_COPIED=250
MAX_RESTORED=50
SCRUB_PERCENT=8
SCRUB_OLDER_THAN_DAYS=10
declare -A DATA_UUID=(
 [sda]=00000000-0000-0000-0000-000000000001
 [sdb]=00000000-0000-0000-0000-000000000002
 [sdc]=00000000-0000-0000-0000-000000000003
 [sdd]=00000000-0000-0000-0000-000000000004
 [sde]=00000000-0000-0000-0000-000000000005
)
PARITY_UUID=00000000-0000-0000-0000-000000000006
say() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S%z')" "$*"; }
fail() {
  say "ERROR: $*" >&2
  logger -p user.err -t snapraid-guarded -- "$MODE: $*" 2>/dev/null || true
  exit 1
}
trap 'r=$?; say "ERROR: Unexpected failure at script line $LINENO (exit $r)" >&2; exit "$r"' ERR
[[ $EUID -eq 0 ]] || fail "Run as root (OMV Scheduled Tasks user: root)."
[[ -r "$CONF" && -x "$SNAPRAID" ]] || fail "Missing config or SnapRAID binary."
command -v findmnt >/dev/null || fail "findmnt not installed."
command -v flock >/dev/null || fail "flock not installed."
command -v blkid >/dev/null || fail "blkid not installed."
install -d -m 0750 "$LOG_DIR"
exec 9>"$LOCK"
flock -n 9 || fail "Another guarded SnapRAID job holds $LOCK."
pgrep -x snapraid >/dev/null && fail "An independent SnapRAID process is running."
check_mount() {
  local uuid="$1" path source actual fstype
  path="${BASE}${uuid}"
  [[ -d "$path" ]] || fail "Missing expected directory: $path"
  source="$(findmnt -nro SOURCE -M "$path" || true)"
  [[ -n "$source" ]] || fail "$path is NOT a mount point (refusing root filesystem fallback)."
  fstype="$(findmnt -nro FSTYPE -M "$path" || true)"
  [[ "$fstype" == xfs ]] || fail "Unexpected filesystem type for $path: $fstype"
  actual="$(findmnt -nro UUID -M "$path" || true)"
  if [[ -z "$actual" ]]; then actual="$(blkid -s UUID -o value "$source" || true)"; fi
  [[ "$actual" == "$uuid" ]] || fail "Incorrect filesystem on $path: expected $uuid, got ${actual:-unknown} from $source"
}
preflight() {
  local label uuid path
  [[ "$(awk '$1=="data" {n++} END {print n+0}' "$CONF")" == 5 ]] || fail "Expected exactly 5 data entries."
  [[ "$(awk '$1=="parity" {n++} END {print n+0}' "$CONF")" == 1 ]] || fail "Expected exactly 1 parity entry."
  [[ "$(awk '$1=="content" {n++} END {print n+0}' "$CONF")" == 6 ]] || fail "Expected exactly 6 content entries."
  for label in sda sdb sdc sdd sde; do
    uuid="${DATA_UUID[$label]}"; path="$BASE$uuid"
    check_mount "$uuid"
    grep -Fqx -- "data $label $path" "$CONF" || fail "Config mismatch for data $label."
    grep -Fqx -- "content $path/snapraid.content" "$CONF" || fail "Config missing content file for $label."
    [[ -s "$path/snapraid.content" ]] || fail "Missing/empty content metadata on $label."
  done
  path="$BASE$PARITY_UUID"
  check_mount "$PARITY_UUID"
  grep -Fqx -- "parity $path/snapraid.parity" "$CONF" || fail "Parity config mismatch."
  grep -Fqx -- "content $path/snapraid.content" "$CONF" || fail "Parity content config mismatch."
  [[ -s "$path/snapraid.parity" && -s "$path/snapraid.content" ]] || fail "Parity or parity content file missing/empty."
  grep -Eq '^[[:space:]]*exclude[[:space:]]+/recordings/[[:space:]]*$' "$CONF" || fail "Missing exclude /recordings/ rule."
  grep -Eq '^[[:space:]]*exclude[[:space:]]+/downloads/[[:space:]]*$' "$CONF" || fail "Missing exclude /downloads/ rule."
  local kb_free
  kb_free="$(df -Pk "$LOG_DIR" | awk 'END{print $4}')"
  [[ "$kb_free" =~ ^[0-9]+$ ]] || fail "Cannot determine free log filesystem space."
  (( kb_free >= 1048576 )) || fail "Less than 1 GiB free on log filesystem."
  say "PASS: six correct UUID-mounted XFS disks; SnapRAID paths, exclusions and metadata verified."
}
LAST_DETAIL=""
LAST_CONSOLE=""
RUN_RC=0
run_snapraid() {
  local operation="$1" stamp
  shift
  stamp="$(date +%Y%m%d-%H%M%S)-$$"
  LAST_CONSOLE="$LOG_DIR/${stamp}-${operation}.console.log"
  LAST_DETAIL="$LOG_DIR/${stamp}-${operation}.detail.log"
  say "Starting $operation. Console: $LAST_CONSOLE ; details: $LAST_DETAIL"
  if "$SNAPRAID" -c "$CONF" -l "$LAST_DETAIL" "$@" >"$LAST_CONSOLE" 2>&1; then
    RUN_RC=0
  else
    RUN_RC=$?
  fi
  say "$operation exit code: $RUN_RC"
  if (( RUN_RC != 0 )) && ! [[ "$operation" == diff && "$RUN_RC" -eq 2 ]]; then
    tail -n 15 "$LAST_CONSOLE" >&2 || true
    grep -m 8 -E '^(error|error_io|error_data|msg:fatal|msg:error):' "$LAST_DETAIL" >&2 || true
  fi
}
summary() {
  local key="$1" file="$2"
  awk -F: -v k="$key" '$1=="summary" && $2==k {val=$3} END {if(val!="") print val}' "$file"
}
status_from_console() {
  local file="$1"
  if grep -Eq '^DANGER! In the array there are [1-9][0-9]* errors!' "$file"; then
    printf '%s\n' bad
  elif grep -Fq 'WARNING! The array is NOT fully synced.' "$file"; then
    printf '%s\n' unsynced
  elif grep -Fq 'No sync is in progress.' "$file" &&
       grep -Fq 'No error detected.' "$file"; then
    printf '%s\n' ok
  else
    return 1
  fi
}
state_status() {
  local detail_state console_state
  run_snapraid status status
  (( RUN_RC == 0 )) || fail "snapraid status failed; inspect $LAST_CONSOLE and $LAST_DETAIL"
  if ! console_state="$(status_from_console "$LAST_CONSOLE")"; then
    fail "Unrecognized or incomplete SnapRAID status output in $LAST_CONSOLE (refusing sync)."
  fi
  detail_state="$(summary exit "$LAST_DETAIL")"
  if [[ -n "$detail_state" && "$detail_state" != "$console_state" ]]; then
    fail "SnapRAID status disagrees between console ($console_state) and detail log ($detail_state)."
  fi
  STATUS_STATE="$console_state"
  case "$STATUS_STATE" in
    ok|unsynced) say "Saved parity state: $STATUS_STATE" ;;
    bad) fail "Status has BAD blocks. Investigate before sync/scrub." ;;
    *) fail "Unknown SnapRAID status state '$STATUS_STATE' in $LAST_CONSOLE" ;;
  esac
}
scan_diff() {
  run_snapraid diff diff
  local d_rc="$RUN_RC" d_detail="$LAST_DETAIL"
  (( d_rc == 0 || d_rc == 2 )) || fail "snapraid diff failed (exit $d_rc); inspect $d_detail"
  DIFF_STATE="$(summary exit "$d_detail")"
  case "$DIFF_STATE" in equal|diff|unsynced) ;; *) fail "Unexpected diff state '$DIFF_STATE' in $d_detail" ;; esac
  local key n
  for key in added removed updated moved copied restored; do
    n="$(summary "$key" "$d_detail")"
    [[ "$n" =~ ^[0-9]+$ ]] || fail "Diff log missing numeric summary:$key: in $d_detail"
    printf -v "DIFF_${key^^}" '%s' "$n"
  done
  DIFF_RELOCATED="$(summary relocated "$d_detail")"
  [[ "$DIFF_RELOCATED" =~ ^[0-9]+$ ]] || DIFF_RELOCATED=0
  say "DIFF: added=$DIFF_ADDED removed=$DIFF_REMOVED updated=$DIFF_UPDATED moved=$DIFF_MOVED copied=$DIFF_COPIED restored=$DIFF_RESTORED relocated=$DIFF_RELOCATED state=$DIFF_STATE"
  if [[ "$DIFF_STATE" == equal && $d_rc -ne 0 ]] || [[ "$DIFF_STATE" == diff && $d_rc -ne 2 ]]; then
    fail "Diff exit code ($d_rc) disagrees with structured summary ($DIFF_STATE)."
  fi
}

check_thresholds() {
  (( DIFF_ADDED <= MAX_ADDED )) || fail "Added $DIFF_ADDED exceeds $MAX_ADDED; review manually."
  (( DIFF_REMOVED <= MAX_REMOVED )) || fail "Removed $DIFF_REMOVED exceeds $MAX_REMOVED; review manually."
  (( DIFF_UPDATED <= MAX_UPDATED )) || fail "Updated $DIFF_UPDATED exceeds $MAX_UPDATED; review manually."
  (( DIFF_MOVED <= MAX_MOVED )) || fail "Moved $DIFF_MOVED exceeds $MAX_MOVED; review manually."
  (( DIFF_COPIED <= MAX_COPIED )) || fail "Copied $DIFF_COPIED exceeds $MAX_COPIED; review manually."
  (( DIFF_RESTORED <= MAX_RESTORED )) || fail "Restored $DIFF_RESTORED exceeds $MAX_RESTORED; review manually."
  (( DIFF_RELOCATED <= MAX_COPIED )) || fail "Relocated $DIFF_RELOCATED exceeds $MAX_COPIED; review manually."
}
preflight
case "$MODE" in
  preflight)
    say "PASS: preflight complete. No SnapRAID operation started."
    ;;
  diff)
    state_status
    scan_diff
    if [[ "$STATUS_STATE" != ok || "$DIFF_STATE" != equal ]]; then
      fail "Differences or unfinished sync found; no modifications made."
    fi
    say "PASS: array synced; no file differences."
    ;;
  sync)
    state_status
    scan_diff
    check_thresholds
    if [[ "$STATUS_STATE" == ok && "$DIFF_STATE" == equal ]]; then
      say "PASS: already synchronized. Nothing to do."
      exit 0
    fi
    preflight
    run_snapraid sync sync
    (( RUN_RC == 0 )) || fail "Sync failed. Consult $LAST_CONSOLE and $LAST_DETAIL"
    [[ "$(summary exit "$LAST_DETAIL")" == ok ]] || fail "Sync did not report summary:exit:ok; investigate $LAST_DETAIL"
    for key in error_file error_soft error_io error_data; do
      count="$(summary "$key" "$LAST_DETAIL")"
      if [[ -n "$count" ]]; then
        [[ "$count" =~ ^[0-9]+$ ]] || fail "Invalid $key metric."
        (( count == 0 )) || fail "Sync reported $count $key errors."
      fi
    done
    preflight
    state_status
    [[ "$STATUS_STATE" == ok ]] || fail "Sync returned success but parity is still $STATUS_STATE."
    say "PASS: sync completed; parity state is fully synchronized."
    ;;
  scrub)
    state_status
    [[ "$STATUS_STATE" == ok ]] || fail "Cannot scrub: parity is $STATUS_STATE. Sync first."
    scan_diff
    [[ "$DIFF_STATE" == equal ]] || fail "Cannot scrub: file changes present. Sync first."
    preflight
    run_snapraid scrub -p "$SCRUB_PERCENT" -o "$SCRUB_OLDER_THAN_DAYS" scrub
    (( RUN_RC == 0 )) || fail "Scrub failed. Consult $LAST_CONSOLE and $LAST_DETAIL"
    [[ "$(summary exit "$LAST_DETAIL")" == ok ]] || fail "Scrub did not report summary:exit:ok."
    preflight
    state_status
    [[ "$STATUS_STATE" == ok ]] || fail "Post-scrub status is $STATUS_STATE."
    say "PASS: scrub complete ($SCRUB_PERCENT% plan, age > $SCRUB_OLDER_THAN_DAYS days)."
    ;;
esac
