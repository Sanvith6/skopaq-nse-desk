#!/usr/bin/env bash
set -euo pipefail

export TZ="Asia/Kolkata"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${REPO_ROOT}/backups"
DATE_STR="$(date +%Y-%m-%d)"
OUT_FILE="${BACKUP_DIR}/market_intel_${DATE_STR}.sql.gz"
TMP_FILE="${OUT_FILE}.tmp"

mkdir -p "${BACKUP_DIR}"
cd "${REPO_ROOT}"

PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
# shellcheck source=extensions/_wait_for_infra.sh
source "${REPO_ROOT}/extensions/_wait_for_infra.sh"
wait_for_infra 60

docker compose -f extensions/docker-compose.infra.yml exec -T postgres \
  pg_dump -U trader market_intel | gzip > "${TMP_FILE}"

if [[ ! -s "${TMP_FILE}" ]]; then
  rm -f "${TMP_FILE}"
  echo "[ERROR] Backup archive is empty: ${OUT_FILE}" >&2
  exit 1
fi

if ! gzip -t "${TMP_FILE}"; then
  rm -f "${TMP_FILE}"
  echo "[ERROR] Backup archive failed gzip integrity check: ${OUT_FILE}" >&2
  exit 1
fi

mv "${TMP_FILE}" "${OUT_FILE}"
find "${BACKUP_DIR}" -maxdepth 1 -name 'market_intel_*.sql.gz' -type f -mtime +30 -delete

SIZE_BYTES="$(wc -c < "${OUT_FILE}")"
echo "[OK] Backup verified: ${OUT_FILE} (${SIZE_BYTES} bytes)"

PYTHONPATH="${REPO_ROOT}" "${REPO_ROOT}/.venv/bin/python" -m extensions.heartbeats \
  --job backup --status OK --details "{\"file\":\"$(basename "${OUT_FILE}")\",\"bytes\":${SIZE_BYTES}}" || true
