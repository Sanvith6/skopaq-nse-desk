"""Operational watchdog checking schedules, data freshness, backups, and liveness."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import psycopg
import redis
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.notifier import send_error_alert  # noqa: E402
from extensions.nse_calendar import is_nse_trading_day  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
DEFAULT_DASHBOARD_URL = "http://127.0.0.1:8050/api/snapshot"
DEFAULT_WATCHLIST = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]
MAX_XBRL_AGE_DAYS = 120
MAX_BACKUP_AGE_HOURS = 48


@dataclass(frozen=True)
class WatchdogCheck:
    name: str
    passed: bool
    detail: str


def _db_dsn() -> str:
    return os.environ.get("DB_DSN", DEFAULT_DB_DSN)


def _redis_url() -> str:
    return os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)


def check_missed_schedules(
    *,
    db_dsn: str,
    now_ist: datetime,
) -> WatchdogCheck:
    """Check premarket (after 09:00) and postmarket (after 16:30) on NSE trading days."""
    today = now_ist.date()
    if not is_nse_trading_day(today):
        return WatchdogCheck(
            "Missed Schedule Check",
            True,
            f"Bypassed on non-trading day ({today.isoformat()})",
        )

    cur_time = now_ist.timetz().replace(tzinfo=None)
    required: list[tuple[str, datetime]] = []
    if cur_time >= time(9, 0):
        cutoff = datetime.combine(today, time(8, 30), tzinfo=IST).astimezone(timezone.utc)
        required.append(("premarket", cutoff))
    if cur_time >= time(16, 30):
        cutoff = datetime.combine(today, time(16, 0), tzinfo=IST).astimezone(timezone.utc)
        required.append(("postmarket", cutoff))

    if not required:
        return WatchdogCheck("Missed Schedule Check", True, "Before first schedule check window")

    missed: list[str] = []
    with psycopg.connect(db_dsn, connect_timeout=2) as conn:
        with conn.cursor() as cur:
            for job_name, cutoff_utc in required:
                cur.execute(
                    """
                    SELECT last_succeeded_at, last_status
                    FROM job_heartbeats
                    WHERE job_name = %s
                    """,
                    (job_name,),
                )
                row = cur.fetchone()
                if row is None or row[0] is None:
                    missed.append(f"{job_name} (never succeeded)")
                    continue
                last_ok = row[0]
                if last_ok.tzinfo is None:
                    last_ok = last_ok.replace(tzinfo=timezone.utc)
                if last_ok < cutoff_utc or row[1] == "FAILED":
                    missed.append(f"{job_name} (last_ok={last_ok.isoformat()}, status={row[1]})")

    if missed:
        return WatchdogCheck("Missed Schedule Check", False, "Missed: " + "; ".join(missed))
    return WatchdogCheck("Missed Schedule Check", True, "All due scheduled jobs succeeded on time")


def check_xbrl_freshness(
    *,
    db_dsn: str,
    now_ist: datetime,
    watchlist: Optional[list[str]] = None,
) -> WatchdogCheck:
    """Flag watchlist symbols missing XBRL rows or older than 120 days."""
    symbols = watchlist or DEFAULT_WATCHLIST
    cutoff_date = now_ist.date() - timedelta(days=MAX_XBRL_AGE_DAYS)
    stale_or_missing: list[str] = []

    with psycopg.connect(db_dsn, connect_timeout=2) as conn:
        with conn.cursor() as cur:
            for sym in symbols:
                cur.execute(
                    "SELECT MAX(period_end) FROM quarterly_financials WHERE symbol = %s",
                    (sym.upper(),),
                )
                row = cur.fetchone()
                latest = row[0] if row else None
                if latest is None:
                    stale_or_missing.append(f"{sym}(MISSING)")
                elif latest < cutoff_date:
                    stale_or_missing.append(f"{sym}(stale:{latest.isoformat()})")

    if stale_or_missing:
        return WatchdogCheck(
            "XBRL Freshness Check",
            False,
            f"Missing/stale >{MAX_XBRL_AGE_DAYS}d: {', '.join(stale_or_missing)}",
        )
    return WatchdogCheck("XBRL Freshness Check", True, f"All {len(symbols)} symbols fresh")


def check_catalyst_freshness(*, db_dsn: str, now_ist: datetime) -> WatchdogCheck:
    """Flag if zero new catalyst_events arrived across the last 3 NSE trading days."""
    cur = now_ist.date()
    sessions_back = 0
    while sessions_back < 3:
        cur -= timedelta(days=1)
        if is_nse_trading_day(cur):
            sessions_back += 1
    cutoff_utc = datetime.combine(cur, time(0, 0), tzinfo=IST).astimezone(timezone.utc)

    with psycopg.connect(db_dsn, connect_timeout=2) as conn:
        with conn.cursor() as cur_db:
            cur_db.execute(
                "SELECT COUNT(*) FROM catalyst_events WHERE fetched_at >= %s",
                (cutoff_utc,),
            )
            cnt = int(cur_db.fetchone()[0])

    if cnt == 0:
        return WatchdogCheck(
            "Catalyst Pipeline Freshness",
            False,
            f"0 new catalyst_events since {cutoff_utc.date().isoformat()} (3 NSE sessions)",
        )
    return WatchdogCheck("Catalyst Pipeline Freshness", True, f"{cnt} catalyst(s) in last 3 days")


def check_backup_freshness(
    *, now_ist: datetime, backup_dir: Optional[Path] = None
) -> WatchdogCheck:
    if not is_nse_trading_day(now_ist.date()):
        return WatchdogCheck("Backup Freshness", True, "Bypassed on non-trading day")

    bdir = backup_dir or (REPO_ROOT / "backups")
    dumps = sorted(bdir.glob("*.sql.gz"), key=lambda p: p.stat().st_mtime) if bdir.exists() else []
    if not dumps:
        return WatchdogCheck("Backup Freshness", False, "No .sql.gz backups found")

    latest = dumps[-1]
    age_hours = (datetime.now(timezone.utc).timestamp() - latest.stat().st_mtime) / 3600.0
    if age_hours > MAX_BACKUP_AGE_HOURS:
        return WatchdogCheck(
            "Backup Freshness",
            False,
            f"Latest backup {latest.name} is {age_hours:.1f}h old (>{MAX_BACKUP_AGE_HOURS}h)",
        )
    gz_proc = subprocess.run(["gzip", "-t", str(latest)], capture_output=True)
    if gz_proc.returncode != 0:
        return WatchdogCheck("Backup Freshness", False, f"Corrupt backup: {latest.name}")
    return WatchdogCheck("Backup Freshness", True, f"{latest.name} ({age_hours:.1f}h old)")


def check_infra_and_dashboard_liveness(*, db_dsn: str, redis_url: str) -> WatchdogCheck:
    with psycopg.connect(db_dsn, connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            if cur.fetchone() != (1,):
                return WatchdogCheck("Dashboard & Infra Liveness", False, "Postgres SELECT 1 fail")

    rclient = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    if not rclient.ping():
        return WatchdogCheck("Dashboard & Infra Liveness", False, "Redis PING failed")

    last_err: Optional[str] = None
    for attempt in range(3):  # 1 initial try + 2 retries (1s backoff)
        try:
            resp = requests.get(DEFAULT_DASHBOARD_URL, timeout=5)
            if resp.status_code == 200:
                return WatchdogCheck(
                    "Dashboard & Infra Liveness",
                    True,
                    "Postgres, Redis & Dashboard OK",
                )
            last_err = f"Dashboard HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last_err = f"Dashboard unreachable: {type(exc).__name__}"
        if attempt < 2:
            import time as _time

            _time.sleep(1.0)
    return WatchdogCheck("Dashboard & Infra Liveness", False, last_err or "Dashboard check failed")


def run_watchdog(
    *,
    db_dsn: Optional[str] = None,
    redis_url: Optional[str] = None,
    now_ist: Optional[datetime] = None,
    notify_on_failure: bool = True,
) -> list[WatchdogCheck]:
    dsn = db_dsn or _db_dsn()
    rurl = redis_url or _redis_url()
    now = now_ist or datetime.now(IST)

    from extensions.drift_monitor import evaluate_drift

    drift = evaluate_drift(db_dsn=dsn)
    drift_ok = drift["overall_status"] not in ("DRIFT_CRITICAL", "DECAY_ALERT")
    checks = [
        check_missed_schedules(db_dsn=dsn, now_ist=now),
        check_xbrl_freshness(db_dsn=dsn, now_ist=now),
        check_catalyst_freshness(db_dsn=dsn, now_ist=now),
        check_backup_freshness(now_ist=now),
        check_infra_and_dashboard_liveness(db_dsn=dsn, redis_url=rurl),
        WatchdogCheck(
            "Backtest-to-Live Drift",
            drift_ok,
            f"status={drift['overall_status']} flags={drift['flags']}",
        ),
    ]
    failed = [c for c in checks if not c.passed]
    if failed and notify_on_failure:
        summary = "; ".join(f"{c.name}: {c.detail}" for c in failed)
        send_error_alert("watchdog", summary)
    return checks


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Operational watchdog for Skopaq extensions.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print PASS/FAIL table without sending alerts or writing reports/alerts.log.",
    )
    args = parser.parse_args(argv)

    results = run_watchdog(notify_on_failure=not args.dry_run)
    name_w = max(len("Check"), max(len(r.name) for r in results))
    det_w = max(len("Detail"), max(len(r.detail) for r in results))
    sep = f"+-{'-' * name_w}-+------+{'-' * (det_w + 2)}+"
    print(f"\nWatchdog Health Summary ({'DRY-RUN' if args.dry_run else 'LIVE'})")
    print(sep)
    for r in results:
        tag = "PASS" if r.passed else "FAIL"
        print(f"| {r.name.ljust(name_w)} | {tag.ljust(4)} | {r.detail.ljust(det_w)} |")
    print(sep)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
