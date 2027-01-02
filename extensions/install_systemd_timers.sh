#!/usr/bin/env bash
set -euo pipefail

# Portable systemd --user timer installer for SkopaqTrader NSE paper desk.
# Generates .service + .timer units with explicit Asia/Kolkata schedules
# (replacing Ubuntu/Debian Vixie cron, which ignores CRON_TZ).

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "${UNIT_DIR}" "${REPO_DIR}/logs"

RUN_JOB="${REPO_DIR}/extensions/run_scheduled_job.sh"
BACKUP_JOB="${REPO_DIR}/extensions/backup_db.sh"
RESTORE_JOB="${REPO_DIR}/extensions/verify_restore.sh"

install_unit() {
  local name="$1"
  local description="$2"
  local exec_start="$3"
  local on_calendar="$4"
  local persistent="$5"

  cat > "${UNIT_DIR}/${name}.service" <<EOF
[Unit]
Description=${description}
After=network-online.target docker.service

[Service]
Type=oneshot
TimeoutStartSec=300
WorkingDirectory=${REPO_DIR}
Environment=TZ=Asia/Kolkata
ExecStart=${exec_start}
EOF

  cat > "${UNIT_DIR}/${name}.timer" <<EOF
[Unit]
Description=Timer: ${description}

[Timer]
OnCalendar=${on_calendar}
Persistent=${persistent}
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF
}

install_unit \
  "skopaq-premarket" \
  "SkopaqTrader Pre-Market Brief & HITL Queue (08:30 IST Mon-Fri)" \
  "${RUN_JOB} premarket" \
  "Mon..Fri 08:30:00 Asia/Kolkata" \
  "true"

install_unit \
  "skopaq-watchdog-am" \
  "SkopaqTrader Watchdog AM Health Check (09:05 IST Mon-Fri)" \
  "${RUN_JOB} watchdog" \
  "Mon..Fri 09:05:00 Asia/Kolkata" \
  "false"

install_unit \
  "skopaq-expire" \
  "SkopaqTrader Expire Unreviewed Morning Proposals (15:20 IST Mon-Fri)" \
  "${RUN_JOB} expire" \
  "Mon..Fri 15:20:00 Asia/Kolkata" \
  "true"

install_unit \
  "skopaq-postmarket" \
  "SkopaqTrader Post-Market EOD Reconcile & Reflections (16:00 IST Mon-Fri)" \
  "${RUN_JOB} postmarket" \
  "Mon..Fri 16:00:00 Asia/Kolkata" \
  "true"

install_unit \
  "skopaq-backup" \
  "SkopaqTrader Nightly PostgreSQL Backup (16:30 IST Mon-Fri)" \
  "${BACKUP_JOB}" \
  "Mon..Fri 16:30:00 Asia/Kolkata" \
  "true"

install_unit \
  "skopaq-watchdog-pm" \
  "SkopaqTrader Watchdog PM Health Check (16:45 IST Mon-Fri)" \
  "${RUN_JOB} watchdog" \
  "Mon..Fri 16:45:00 Asia/Kolkata" \
  "false"

install_unit \
  "skopaq-weekly-attribution" \
  "SkopaqTrader Weekly Attribution & Drift Report (17:00 IST Fri)" \
  "${RUN_JOB} weekly_attribution" \
  "Fri 17:00:00 Asia/Kolkata" \
  "true"

install_unit \
  "skopaq-restore-drill" \
  "SkopaqTrader Weekly PostgreSQL Restore Drill (10:00 IST Sun)" \
  "${RESTORE_JOB}" \
  "Sun 10:00:00 Asia/Kolkata" \
  "true"

systemctl --user daemon-reload

TIMERS=(
  skopaq-premarket.timer
  skopaq-watchdog-am.timer
  skopaq-expire.timer
  skopaq-postmarket.timer
  skopaq-backup.timer
  skopaq-watchdog-pm.timer
  skopaq-weekly-attribution.timer
  skopaq-restore-drill.timer
)

systemctl --user enable --now "${TIMERS[@]}"
echo "Installed and enabled ${#TIMERS[@]} systemd --user timers in ${UNIT_DIR}."
systemctl --user list-timers 'skopaq-*' --all
