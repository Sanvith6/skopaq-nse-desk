#!/usr/bin/env bash
set -euo pipefail

export TZ="Asia/Kolkata"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${REPO_ROOT}/backups"
SCRATCH_DB="market_intel_restore_test"
COMPOSE_FILE="${REPO_ROOT}/extensions/docker-compose.infra.yml"
PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"

cd "${REPO_ROOT}"

# shellcheck source=extensions/_wait_for_infra.sh
source "${REPO_ROOT}/extensions/_wait_for_infra.sh"
wait_for_infra 60

cleanup() {
  docker compose -f "${COMPOSE_FILE}" exec -T postgres \
    psql -U trader -d postgres -v ON_ERROR_STOP=0 \
    -c "DROP DATABASE IF EXISTS ${SCRATCH_DB};" >/dev/null 2>&1 || true
}
trap cleanup EXIT

LATEST_BACKUP="$(ls -1t "${BACKUP_DIR}"/market_intel_*.sql.gz 2>/dev/null | head -n 1 || true)"
if [[ -z "${LATEST_BACKUP}" ]]; then
  echo "[ERROR] No market_intel_*.sql.gz backup found in ${BACKUP_DIR}" >&2
  PYTHONPATH="${REPO_ROOT}" "${PYTHON_BIN}" -m extensions.heartbeats \
    --job backup_restore_drill --status FAILED --details '{"error":"no_backup_found"}' || true
  exit 1
fi

gzip -t "${LATEST_BACKUP}"

docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  psql -U trader -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS ${SCRATCH_DB};" >/dev/null

docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  psql -U trader -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE ${SCRATCH_DB};" >/dev/null

gunzip -c "${LATEST_BACKUP}" | docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  psql -U trader -d "${SCRATCH_DB}" -v ON_ERROR_STOP=1 >/dev/null

TABLE_COUNT="$(docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  psql -U trader -d "${SCRATCH_DB}" -tAc \
  "SELECT COUNT(*) FROM pg_tables WHERE schemaname='public' AND tablename IN (
    'quarterly_financials','catalyst_events','paper_portfolio_state','paper_positions',
    'risk_events','trade_reflections','paper_proposals','execution_audit_log',
    'job_heartbeats','oms_orders'
  );")"

# Verify scratch DB restored at least the 7 tables captured in the backup archive
if [[ "${TABLE_COUNT}" -lt 7 ]]; then
  echo "[ERROR] Restore drill found only ${TABLE_COUNT} core tables in ${SCRATCH_DB}" >&2
  PYTHONPATH="${REPO_ROOT}" "${PYTHON_BIN}" -m extensions.heartbeats \
    --job backup_restore_drill --status FAILED \
    --details "{\"file\":\"$(basename "${LATEST_BACKUP}")\",\"tables\":${TABLE_COUNT}}" || true
  exit 1
fi

echo "[OK] Restore drill passed for $(basename "${LATEST_BACKUP}") (${TABLE_COUNT} core tables verified)"
PYTHONPATH="${REPO_ROOT}" "${PYTHON_BIN}" -m extensions.heartbeats \
  --job backup_restore_drill --status OK \
  --details "{\"file\":\"$(basename "${LATEST_BACKUP}")\",\"tables\":${TABLE_COUNT}}" || true
