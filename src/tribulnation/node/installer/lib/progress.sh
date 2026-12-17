# shellcheck shell=bash
# Progress output for install.sh: numbered steps, a live line while a command runs, a full
# log file, and the wait for Ubuntu's automatic updates (apt/dpkg lock). Sourced by install.sh;
# tests/test_progress.py sources it on its own.
#
# Output model: after progress_init, stdout and stderr go to $TN_LOG only (so every command's
# full output lands in the log). Lines for the user go to fd 3 (the original stdout) and to the
# log. On a terminal the live line updates in place; without one (cloud-init, ssh without -t,
# a pipe) it prints a plain line whenever nothing was printed for $TN_TICK seconds, never \r.
#
# Test knobs: TN_TICK (seconds between plain progress lines, default 5), TN_APT_LOCKS (lock
# files to check), TN_APT_PROCS (pgrep -f pattern of apt jobs), TN_APT_WAIT_MAX (seconds).

TN_LOG="${TN_LOG:-/var/log/tn-install.log}"
TN_TICK="${TN_TICK:-5}"
TN_APT_LOCKS="${TN_APT_LOCKS:-/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock /var/cache/apt/archives/lock}"
# unattended-upgrade itself (not unattended-upgrade-shutdown, which idles all day) and the
# apt.systemd.daily script that runs it: between their apt calls no lock is held.
TN_APT_PROCS="${TN_APT_PROCS:-(^|/)unattended-upgrade( |$)|apt\.systemd\.daily}"
TN_APT_WAIT_MAX="${TN_APT_WAIT_MAX:-1800}"

STEP_NUM=0
STEP_TOTAL=0
STEP_NAME=""
STEP_START=0
STEP_OPEN=0
LIVE_SHOWN=0
PROGRESS_READY=0
TERM_COLS=80
_LAST_PRINT_MS=0

now_ms() { local t="${EPOCHREALTIME/[.,]/}"; printf '%s' "$((10#$t / 1000))"; }

# progress_init TOTAL: open the log and route all output into it. Without it (tests, early
# errors) say() just prints to stdout.
progress_init() {
  STEP_TOTAL="$1"
  install -d -m 755 "$(dirname "$TN_LOG")"
  touch "$TN_LOG"
  chmod 600 "$TN_LOG"
  exec 3>&1 4>&2
  exec >>"$TN_LOG" 2>&1
  PROGRESS_READY=1
  TERM_COLS="${COLUMNS:-}"
  if [[ -t 3 && -z "$TERM_COLS" ]]; then
    TERM_COLS="$(stty size <&3 2>/dev/null | cut -d' ' -f2)" || true
  fi
  [[ "$TERM_COLS" =~ ^[0-9]+$ && "$TERM_COLS" -gt 20 ]] || TERM_COLS=80
  printf '\n===== install.sh %s, %s =====\n' "$*" "$(date -Is)"
}

is_tty() { [[ $PROGRESS_READY -eq 1 && -t 3 ]]; }

fmt_secs() {  # 7 -> "7 s", 125 -> "2 min 05 s"
  local s="$1"
  if (( s < 60 )); then printf '%d s' "$s"; else printf '%d min %02d s' $((s / 60)) $((s % 60)); fi
}

clear_live() {
  if [[ $LIVE_SHOWN -eq 1 ]]; then
    printf '\r\033[K' >&3
    LIVE_SHOWN=0
  fi
}

# say TEXT: one line for the user (and the log).
say() {
  _LAST_PRINT_MS="$(now_ms)"
  if [[ $PROGRESS_READY -eq 1 ]]; then
    clear_live
    printf '%s\n' "$*" >&3
    printf '%s\n' "$*"
  else
    printf '%s\n' "$*"
  fi
}

say_err() {
  _LAST_PRINT_MS="$(now_ms)"
  if [[ $PROGRESS_READY -eq 1 ]]; then
    clear_live
    printf '%s\n' "$*" >&4
    printf '%s\n' "$*"
  else
    printf '%s\n' "$*" >&2
  fi
}

# live TEXT: the "still working" line. In place on a terminal; plain line otherwise (callers
# decide how often: every TN_TICK seconds).
live() {
  local text="$1"
  _LAST_PRINT_MS="$(now_ms)"
  if is_tty; then
    printf '\r\033[K%s' "${text:0:$((TERM_COLS - 1))}" >&3
    LIVE_SHOWN=1
  elif [[ $PROGRESS_READY -eq 1 ]]; then
    printf '%s\n' "$text" >&3
  else
    printf '%s\n' "$text"
  fi
}

# step NAME: close the previous step ("done in N s") and start the next numbered one.
step_close() {
  if [[ $STEP_OPEN -eq 1 ]]; then
    say "      done in $(fmt_secs $((SECONDS - STEP_START)))"
    STEP_OPEN=0
  fi
}

step() {
  step_close
  STEP_NUM=$((STEP_NUM + 1))
  # shellcheck disable=SC2034  # read by install.sh
  STEP_NAME="$*"
  STEP_START=$SECONDS
  STEP_OPEN=1
  say ""
  say "[$STEP_NUM/$STEP_TOTAL] $*"
}

# last_output OFFSET: the newest non-empty line the log got after byte OFFSET (progress bars
# split on \r), trimmed, with any Tailscale auth key masked.
last_output() {
  [[ $PROGRESS_READY -eq 1 && -f "$TN_LOG" ]] || return 0
  tail -c "+$(($1 + 1))" "$TN_LOG" 2>/dev/null | tail -c 2000 | tr '\r\t' '\n ' | sed -e 's/[[:space:]]*$//' -e '/^$/d' \
    | tail -n 1 | sed -E 's/tskey-[A-Za-z0-9_-]+/tskey-[redacted]/g; s/^[[:space:]]+//' | cut -c 1-100
}

# _tick LABEL START [DETAIL]: one live update. On a terminal every call; otherwise only when
# nothing was printed for TN_TICK seconds (so short commands in a row are not silent either).
_tick() {
  local label="$1" start="$2" detail="${3:-}" el=$((SECONDS - $2))
  if is_tty || (( $(now_ms) - _LAST_PRINT_MS >= TN_TICK * 1000 )); then
    live "      $label $(fmt_secs "$el")${detail:+  $detail}"
  fi
}

# run LABEL CMD...: run CMD with its output going to the log while a live line shows the
# elapsed time and CMD's latest output line. Returns CMD's exit status.
run() {
  local label="$1"; shift
  local start=$SECONDS rc=0 pid off=0
  [[ $PROGRESS_READY -eq 0 ]] || off="$(stat -c %s "$TN_LOG" 2>/dev/null || echo 0)"
  "$@" </dev/null &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    _tick "$label" "$start" "$(last_output "$off")"
    sleep 0.25
  done
  wait "$pid" || rc=$?
  clear_live
  return $rc
}

# wait_until LABEL TIMEOUT CMD...: poll CMD (every 2 s) until it succeeds, with a ticking
# line. Returns 1 on timeout.
wait_until() {
  local label="$1" timeout="$2"; shift 2
  local start=$SECONDS next=0
  while (( SECONDS - start < timeout )); do
    if (( SECONDS >= next )); then
      if "$@" </dev/null >/dev/null 2>&1; then clear_live; return 0; fi
      next=$((SECONDS + 2))
    fi
    _tick "$label" "$start"
    sleep 0.25
  done
  clear_live
  return 1
}

# --- apt / dpkg lock -------------------------------------------------------------------

# apt_busy: print what holds apt (one line, for the log) and return 0 if apt is busy: a lock
# on one of the lock files (POSIX or flock, read from /proc/locks so no fuser/lsof needed) or
# an unattended-upgrade / apt.systemd.daily process.
apt_busy() {
  local f ino pids=""
  for f in $TN_APT_LOCKS; do
    [[ -e "$f" ]] || continue
    ino="$(stat -c %i "$f" 2>/dev/null)" || continue
    # /proc/locks: "1: POSIX  ADVISORY  WRITE 1234 08:01:131 0 EOF" (waiters add "->").
    pids+="$(awk -v ino="$ino" '{ sub(/ -> /, " "); n = split($6, d, ":");
              if (d[n] == ino && $5 > 0) printf "%s ", $5 }' /proc/locks 2>/dev/null)"
  done
  local procs
  procs="$(pgrep -f -- "$TN_APT_PROCS" 2>/dev/null | tr '\n' ' ')" || true
  pids="$(printf '%s %s' "$pids" "$procs" | tr ' ' '\n' | grep -v "^$$\$" | sort -un | tr '\n' ' ')"
  pids="${pids% }"; pids="${pids# }"
  [[ -n "$pids" ]] || return 1
  local p desc=""
  for p in $pids; do
    desc+="$p:$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null | cut -c 1-80) "
  done
  printf 'apt is busy: %s\n' "${desc% }"
  return 0
}

# wait_for_apt: if apt is busy, wait (ticking line) until it is free. Fails after
# TN_APT_WAIT_MAX seconds with what to check.
wait_for_apt() {
  local why
  why="$(apt_busy)" || return 0
  printf '%s\n' "$why"   # log only
  local start=$SECONDS label="Waiting for Ubuntu's automatic updates to finish (normal on a new machine)…"
  # The first line right away, so the wait is never silent.
  if is_tty; then live "      $label 0 s"; else live "      $label"; fi
  local next=$((SECONDS + 1))
  while true; do
    if (( SECONDS >= next )); then
      why="$(apt_busy)" || break
      next=$((SECONDS + 1))
    fi
    if (( SECONDS - start >= TN_APT_WAIT_MAX )); then
      clear_live
      printf '%s\n' "$why"
      say_err "Ubuntu's automatic updates still hold apt after $(fmt_secs "$TN_APT_WAIT_MAX")."
      say_err "  What runs:  ${why#apt is busy: }"
      say_err "  Check:      systemctl status apt-daily.service apt-daily-upgrade.service unattended-upgrades.service"
      say_err "  Then run tn node install again once it is done."
      return 1
    fi
    _tick "$label" "$start"
    sleep 0.25
  done
  clear_live
  say "      Ubuntu's automatic updates are done (waited $(fmt_secs $((SECONDS - start))))."
}

# apt_get ARGS...: apt-get with the lock wait first, apt's own lock timeout as a fallback,
# and one line per package in the log (no fancy progress bar). Retries twice if apt was
# grabbed again between the check and the call.
apt_get() {
  local attempt rc=0
  for attempt in 1 2 3; do
    wait_for_apt || return 1
    rc=0
    run "apt-get $1…" env DEBIAN_FRONTEND=noninteractive apt-get \
      -o DPkg::Lock::Timeout=600 -o Dpkg::Progress-Fancy=0 -o Dpkg::Use-Pty=0 \
      -o APT::Color=0 "$@" || rc=$?
    [[ $rc -ne 0 ]] || return 0
    apt_busy >/dev/null || return $rc
    printf 'apt-get %s failed (exit %d) while apt was busy; retry %d\n' "$1" "$rc" "$attempt"
  done
  return $rc
}
