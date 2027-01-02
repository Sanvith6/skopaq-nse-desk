"""Automated pre-flight gate for the extensions stack.

Runs 6 checks, prints a PASS/FAIL summary table, and exits 1 if any fail.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import psycopg
import redis
from dotenv import dotenv_values
from fastmcp import Client

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
BLOCK_PHRASES = (
    "Just a moment",
    "Attention Required",
    "Access Denied",
    "cf-browser-verification",
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str


def _db_dsn() -> str:
    return os.environ.get("DB_DSN", DEFAULT_DB_DSN)


def _redis_url() -> str:
    return os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)


def check_infra_health() -> CheckResult:
    dsn = _db_dsn()
    rurl = _redis_url()
    with psycopg.connect(dsn, connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            pg_val = cur.fetchone()
    if pg_val != (1,):
        return CheckResult("Infra Health", False, f"Unexpected Postgres SELECT 1 result: {pg_val}")

    client = redis.from_url(rurl, socket_connect_timeout=2, socket_timeout=2)
    pong = client.ping()
    if not pong:
        return CheckResult("Infra Health", False, "Redis PING returned falsy value")

    return CheckResult("Infra Health", True, "Postgres SELECT 1 OK, Redis PING OK")


def check_schema_and_financial_integrity() -> CheckResult:
    required_tables = {"quarterly_financials", "catalyst_events"}
    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public'
                  AND tablename = ANY(%s)
                """,
                (list(required_tables),),
            )
            found = {row[0] for row in cur.fetchall()}
            missing = required_tables - found
            if missing:
                return CheckResult(
                    "Schema & Financial Integrity",
                    False,
                    f"Missing table(s): {', '.join(sorted(missing))}",
                )

            cur.execute(
                """
                SELECT COUNT(*)
                FROM quarterly_financials
                WHERE revenue IS NULL AND pat IS NULL
                """
            )
            bad_rows = cur.fetchone()[0]
            if bad_rows > 0:
                return CheckResult(
                    "Schema & Financial Integrity",
                    False,
                    f"{bad_rows} row(s) have both revenue IS NULL AND pat IS NULL",
                )

            cur.execute("SELECT COUNT(*) FROM quarterly_financials")
            total_rows = cur.fetchone()[0]

    return CheckResult(
        "Schema & Financial Integrity",
        True,
        f"Both tables present; {total_rows} financial row(s), 0 null-rev/pat rows",
    )


def check_scraper_hygiene() -> CheckResult:
    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM catalyst_events WHERE fetched_at IS NULL")
            null_fetched = cur.fetchone()[0]
            if null_fetched > 0:
                return CheckResult(
                    "Scraper Hygiene",
                    False,
                    f"{null_fetched} catalyst row(s) have fetched_at IS NULL",
                )

            patterns = [f"%{phrase}%" for phrase in BLOCK_PHRASES]
            cur.execute(
                """
                SELECT id, url
                FROM catalyst_events
                WHERE body_markdown ILIKE ANY(%s)
                """,
                (patterns,),
            )
            blocked = cur.fetchall()
            if blocked:
                return CheckResult(
                    "Scraper Hygiene",
                    False,
                    f"{len(blocked)} row(s) match block phrases (first id={blocked[0][0]})",
                )

            cur.execute("SELECT COUNT(*) FROM catalyst_events")
            total_rows = cur.fetchone()[0]

    return CheckResult(
        "Scraper Hygiene",
        True,
        f"{total_rows} catalyst row(s) scanned; 0 null fetched_at, 0 block-page matches",
    )


def _extract_payload(result: Any) -> dict[str, Any]:
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(result, "content", None) or []
    if content and hasattr(content[0], "text"):
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected MCP call_tool result: {result!r}")


def check_mcp_contract_health() -> CheckResult:
    os.environ.setdefault("DB_DSN", _db_dsn())
    from extensions.data_mcp_server import mcp

    async def _run() -> None:
        async with Client(mcp) as client:
            tools = {t.name for t in await client.list_tools()}
            expected_tools = {
                "get_verified_financials",
                "get_fresh_catalysts",
                "get_past_lessons",
                "get_beginner_stock_scorecard",
                "get_smart_money_signals",
                "get_concall_highlights",
                "research_any_company",
                "compare_peers",
            }
            missing = expected_tools - tools
            assert not missing, f"Missing MCP tool(s): {sorted(missing)}"

            # Verify Champion & Universal Researcher extension modules import cleanly
            __import__("extensions.universe")
            __import__("extensions.portfolio_risk")
            __import__("extensions.shp_ingest")
            __import__("extensions.flow_tracker")
            __import__("extensions.concall_ingest")
            __import__("extensions.auto_fundamentals")
            __import__("extensions.bse_filings_fetcher")
            __import__("extensions.research_company")
            __import__("extensions.peer_comparison")
            __import__("extensions.macro_sector_radar")
            __import__("extensions.scrapling_client")
            __import__("extensions.delivery_tracker")

            fin_res = await client.call_tool(
                "get_verified_financials",
                {"symbol": "RELIANCE", "quarters": 4},
            )
            fin = _extract_payload(fin_res)
            expected_fin_keys = {
                "symbol": str,
                "unit": str,
                "quarters_returned": int,
                "records": list,
                "growth_metrics": dict,
                "warnings": list,
            }
            for key, typ in expected_fin_keys.items():
                assert key in fin, f"get_verified_financials missing key {key!r}"
                assert isinstance(fin[key], typ), (
                    f"get_verified_financials[{key!r}] expected {typ.__name__}, "
                    f"got {type(fin[key]).__name__}"
                )
            assert fin["unit"] == "INR_CRORES"

            cat_res = await client.call_tool(
                "get_fresh_catalysts",
                {"symbol": "RELIANCE", "max_age_hours": 72, "limit": 5},
            )
            cat = _extract_payload(cat_res)
            expected_cat_keys = {
                "symbol": str,
                "max_age_hours": int,
                "count": int,
                "security_note": str,
                "items": list,
            }
            for key, typ in expected_cat_keys.items():
                assert key in cat, f"get_fresh_catalysts missing key {key!r}"
                assert isinstance(cat[key], typ), (
                    f"get_fresh_catalysts[{key!r}] expected {typ.__name__}, "
                    f"got {type(cat[key]).__name__}"
                )

            lesson_res = await client.call_tool(
                "get_past_lessons",
                {"symbol": "RELIANCE", "limit": 5},
            )
            lessons = _extract_payload(lesson_res)
            expected_lesson_keys = {
                "symbol": str,
                "limit": int,
                "symbol_lessons": list,
                "global_loss_lessons": list,
            }
            for key, typ in expected_lesson_keys.items():
                assert key in lessons, f"get_past_lessons missing key {key!r}"
                assert isinstance(lessons[key], typ), (
                    f"get_past_lessons[{key!r}] expected {typ.__name__}, "
                    f"got {type(lessons[key]).__name__}"
                )

    asyncio.run(_run())
    return CheckResult(
        "Full MCP Contract",
        True,
        "All 8 MCP tools verified (+ peer_comparison, macro_sector_radar, research_company)",
    )


def check_paper_mode_safety() -> CheckResult:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return CheckResult("Paper-Mode Safety Guard", False, ".env file not found")

    env_vals = dotenv_values(env_path)
    trading_mode = str(env_vals.get("SKOPAQ_TRADING_MODE") or "").strip().lower()
    sched_mode = str(env_vals.get("SKOPAQ_SCHEDULER_MODE") or "").strip().lower()
    confirm_live = str(env_vals.get("SKOPAQ_SCHEDULER_CONFIRM_LIVE") or "").strip().lower()

    if trading_mode != "paper":
        return CheckResult(
            "Paper-Mode Safety Guard",
            False,
            f".env SKOPAQ_TRADING_MODE={trading_mode!r} (expected 'paper')",
        )
    if sched_mode and sched_mode != "paper":
        return CheckResult(
            "Paper-Mode Safety Guard",
            False,
            f".env SKOPAQ_SCHEDULER_MODE={sched_mode!r} (expected 'paper')",
        )
    if confirm_live == "true":
        return CheckResult(
            "Paper-Mode Safety Guard",
            False,
            ".env SKOPAQ_SCHEDULER_CONFIRM_LIVE=true (must be false)",
        )

    from skopaq.config import SkopaqConfig

    cfg = SkopaqConfig()
    cfg_mode = str(getattr(cfg, "trading_mode", "")).strip().lower()
    if cfg_mode != "paper":
        return CheckResult(
            "Paper-Mode Safety Guard",
            False,
            f"SkopaqConfig.trading_mode={cfg_mode!r} (expected 'paper')",
        )

    return CheckResult(
        "Paper-Mode Safety Guard",
        True,
        "SKOPAQ_TRADING_MODE=paper, scheduler=paper, confirm_live=false",
    )


def check_risk_and_ledger_tables() -> CheckResult:
    required = {
        "paper_portfolio_state",
        "paper_positions",
        "paper_proposals",
        "risk_events",
        "trade_reflections",
    }
    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public'
                  AND tablename = ANY(%s)
                """,
                (list(required),),
            )
            found = {row[0] for row in cur.fetchall()}
            missing = required - found
            if missing:
                return CheckResult(
                    "Risk & Ledger Tables",
                    False,
                    f"Missing table(s): {', '.join(sorted(missing))}",
                )

            cur.execute(
                """
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'paper_positions'
                  AND column_name = 'sector'
                """
            )
            if cur.fetchone() is None:
                return CheckResult(
                    "Risk & Ledger Tables",
                    False,
                    "Missing column paper_positions.sector",
                )

            cur.execute(
                "SELECT starting_capital, cash_balance FROM paper_portfolio_state WHERE id = 1"
            )
            state_row = cur.fetchone()
            if state_row is None:
                return CheckResult(
                    "Risk & Ledger Tables",
                    False,
                    "paper_portfolio_state row id=1 is not initialized",
                )

    return CheckResult(
        "Risk & Ledger Tables",
        True,
        f"All 5 tables + sector col present; cash={state_row[1]}",
    )


def check_sector_map_and_vix_regime() -> CheckResult:
    from extensions.regime_guard import get_current_regime
    from extensions.risk_cage import load_sector_map

    sector_map = load_sector_map()
    watchlist = ("RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK")
    missing_syms = [s for s in watchlist if s not in sector_map]
    if missing_syms:
        return CheckResult(
            "Sector Map & VIX Regime",
            False,
            f"sector_map.json missing watchlist symbols: {', '.join(missing_syms)}",
        )

    regime = get_current_regime()
    if regime.regime not in ("CALM", "ELEVATED", "STRESS"):
        return CheckResult(
            "Sector Map & VIX Regime",
            False,
            f"Invalid VIX regime returned: {regime.regime!r}",
        )

    return CheckResult(
        "Sector Map & VIX Regime",
        True,
        f"{len(sector_map)} symbols mapped; VIX={regime.regime} ({regime.vix_value})",
    )


def check_kill_switch_and_paper_enforcement() -> CheckResult:
    env_vals = dotenv_values(REPO_ROOT / ".env")
    trading_mode = str(env_vals.get("SKOPAQ_TRADING_MODE") or "").strip().lower()
    confirm_live = str(env_vals.get("SKOPAQ_SCHEDULER_CONFIRM_LIVE") or "").strip().lower()
    if trading_mode != "paper" or confirm_live == "true":
        return CheckResult(
            "Kill-Switch & Paper Enforcement",
            False,
            f"Live execution not disabled (mode={trading_mode!r}, confirm_live={confirm_live!r})",
        )

    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT kill_switch_active, kill_switch_reason
                FROM paper_portfolio_state
                WHERE id = 1
                """
            )
            row = cur.fetchone()
    if row is None:
        return CheckResult(
            "Kill-Switch & Paper Enforcement",
            False,
            "paper_portfolio_state row id=1 missing",
        )
    ks_label = "ACTIVE (HALTED)" if row[0] else "CLEAR"
    return CheckResult(
        "Kill-Switch & Paper Enforcement",
        True,
        f"Live broker disabled (paper mode); kill_switch={ks_label}",
    )


def check_sebi_shadow_compliance_and_chain() -> CheckResult:
    from extensions.sebi_compliance_guard import assert_live_execution_disabled
    from extensions.shadow_broker import verify_audit_chain

    assert_live_execution_disabled()
    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1
                FROM pg_tables
                WHERE schemaname = 'public' AND tablename = 'execution_audit_log'
                """
            )
            if cur.fetchone() is None:
                return CheckResult(
                    "SEBI Shadow Compliance & Chain",
                    False,
                    "Missing table execution_audit_log",
                )

    ok, detail = verify_audit_chain(_db_dsn())
    return CheckResult(
        "SEBI Shadow Compliance & Chain",
        ok,
        f"LIVE_EXECUTION_ENABLED=false; {detail}",
    )


def check_backup_and_holiday_readiness() -> CheckResult:
    import subprocess

    from extensions.nse_calendar import NSE_HOLIDAYS_2027

    if len(NSE_HOLIDAYS_2027) < 10:
        return CheckResult(
            "Backup & Holiday Readiness",
            False,
            f"Expected >=10 2027 NSE holidays, found {len(NSE_HOLIDAYS_2027)}",
        )

    backup_dir = REPO_ROOT / "backups"
    dumps = sorted(backup_dir.glob("*.sql.gz")) if backup_dir.exists() else []
    if not dumps:
        return CheckResult(
            "Backup & Holiday Readiness",
            False,
            "No .sql.gz backup found in backups/",
        )

    latest = dumps[-1]
    if latest.stat().st_size == 0:
        return CheckResult(
            "Backup & Holiday Readiness",
            False,
            f"Latest backup is empty: {latest.name}",
        )
    gz_proc = subprocess.run(["gzip", "-t", str(latest)], capture_output=True)
    if gz_proc.returncode != 0:
        return CheckResult(
            "Backup & Holiday Readiness",
            False,
            f"Backup failed gzip -t: {latest.name}",
        )

    return CheckResult(
        "Backup & Holiday Readiness",
        True,
        f"{len(NSE_HOLIDAYS_2027)} NSE 2027 holidays loaded; latest backup={latest.name}",
    )


def check_ops_and_graduation_dry_run() -> CheckResult:
    from extensions.sebi_compliance_guard import assert_live_execution_disabled

    assert_live_execution_disabled()
    required = {"job_heartbeats", "oms_orders"}
    with psycopg.connect(_db_dsn(), connect_timeout=2) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public' AND tablename = ANY(%s)
                """,
                (list(required),),
            )
            found = {r[0] for r in cur.fetchall()}
            missing = required - found
            if missing:
                return CheckResult(
                    "OMS, Heartbeats & Graduation Dry-Run",
                    False,
                    f"Missing table(s): {', '.join(sorted(missing))}",
                )

    env = os.environ.copy()
    env["DB_DSN"] = _db_dsn()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "extensions/graduation_gate.py", "--dry-run"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return CheckResult(
            "OMS, Heartbeats & Graduation Dry-Run",
            False,
            f"graduation_gate.py --dry-run exited {proc.returncode}",
        )
    summary_line = next(
        (ln.strip() for ln in proc.stdout.splitlines() if "Graduation Readiness" in ln),
        "OK",
    )
    return CheckResult(
        "OMS, Heartbeats & Graduation Dry-Run",
        True,
        f"LIVE_EXECUTION_ENABLED=false; {summary_line}",
    )


def check_antigravity_and_kite_guard() -> CheckResult:
    cfg_path = REPO_ROOT / ".agents" / "mcp_config.json"
    if not cfg_path.exists():
        return CheckResult(
            "Antigravity MCP & Kite Guard",
            False,
            f"Missing {cfg_path}",
        )
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        servers = cfg.get("mcpServers", {})
        if not isinstance(servers, dict) or "market_intel" not in servers:
            return CheckResult(
                "Antigravity MCP & Kite Guard",
                False,
                ".agents/mcp_config.json missing 'market_intel' server",
            )
    except Exception as exc:
        return CheckResult(
            "Antigravity MCP & Kite Guard",
            False,
            f"Invalid .agents/mcp_config.json: {exc}",
        )

    from extensions.kite_reader import KiteReadOnlyClient

    kite = KiteReadOnlyClient()
    blocked = False
    try:
        kite._run_json(["orders", "place", "--confirm"])
    except PermissionError:
        blocked = True
    if not blocked:
        return CheckResult(
            "Antigravity MCP & Kite Guard",
            False,
            "KiteReadOnlyClient failed to block forbidden write command",
        )
    if not kite.is_installed():
        kite_status = "kite=not_installed"
    elif kite.is_session_active():
        kite_status = "kite=active"
    else:
        kite_status = "kite=not_signed_in"
    return CheckResult(
        "Antigravity MCP & Kite Guard",
        True,
        f"mcp_config.json OK; read-only guard PASS; {kite_status}",
    )


def check_drift_and_restore_script() -> CheckResult:
    from extensions.drift_monitor import evaluate_drift

    report = evaluate_drift(db_dsn=_db_dsn())
    restore_script = REPO_ROOT / "extensions" / "verify_restore.sh"
    if not restore_script.exists() or not os.access(restore_script, os.X_OK):
        return CheckResult(
            "Drift Monitor & Restore Script",
            False,
            "extensions/verify_restore.sh missing or not executable",
        )
    return CheckResult(
        "Drift Monitor & Restore Script",
        True,
        f"drift={report['overall_status']}; verify_restore.sh executable",
    )


def check_code_quality_and_tests() -> CheckResult:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.setdefault("DB_DSN", _db_dsn())

    pytest_proc = subprocess.run(
        [sys.executable, "-m", "pytest", "extensions/", "-q"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if pytest_proc.returncode != 0:
        tail = (pytest_proc.stdout + "\n" + pytest_proc.stderr).strip().splitlines()[-1:]
        return CheckResult(
            "Code Quality & Unit Tests",
            False,
            f"pytest failed (exit {pytest_proc.returncode}): {' '.join(tail)}",
        )

    pytest_lines = pytest_proc.stdout.strip().splitlines()
    pytest_summary = pytest_lines[-1] if pytest_lines else "ok"

    venv_ruff = Path(sys.executable).parent / "ruff"
    ruff_bin = str(venv_ruff) if venv_ruff.exists() else shutil.which("ruff")
    if ruff_bin:
        ruff_proc = subprocess.run(
            [ruff_bin, "check", "extensions/"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        if ruff_proc.returncode != 0:
            ruff_lines = ruff_proc.stdout.strip().splitlines()
            first_err = ruff_lines[0] if ruff_lines else "lint errors"
            return CheckResult(
                "Code Quality & Unit Tests",
                False,
                f"ruff failed: {first_err}",
            )
        return CheckResult(
            "Code Quality & Unit Tests",
            True,
            f"pytest: {pytest_summary}; ruff: clean",
        )

    return CheckResult(
        "Code Quality & Unit Tests",
        True,
        f"pytest: {pytest_summary}; ruff: not installed",
    )


def print_results_table(results: list[CheckResult]) -> None:
    name_w = max(len("Check"), max(len(r.name) for r in results))
    status_w = len("Status")
    detail_w = max(len("Detail"), max(len(r.detail) for r in results))
    sep = f"+-{'-' * name_w}-+-{'-' * status_w}-+-{'-' * detail_w}-+"
    print("\nPre-Flight Verification Summary")
    print(sep)
    print(f"| {'Check'.ljust(name_w)} | {'Status'.ljust(status_w)} | {'Detail'.ljust(detail_w)} |")
    print(sep)
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(f"| {r.name.ljust(name_w)} | {status.ljust(status_w)} | {r.detail.ljust(detail_w)} |")
    print(sep)


def main() -> int:
    checks: list[Callable[[], CheckResult]] = [
        check_infra_health,
        check_schema_and_financial_integrity,
        check_risk_and_ledger_tables,
        check_sector_map_and_vix_regime,
        check_scraper_hygiene,
        check_mcp_contract_health,
        check_paper_mode_safety,
        check_kill_switch_and_paper_enforcement,
        check_sebi_shadow_compliance_and_chain,
        check_backup_and_holiday_readiness,
        check_ops_and_graduation_dry_run,
        check_antigravity_and_kite_guard,
        check_drift_and_restore_script,
        check_code_quality_and_tests,
    ]

    results: list[CheckResult] = []
    for check in checks:
        try:
            results.append(check())
        except Exception as exc:
            label = check.__name__.replace("check_", "").replace("_", " ").title()
            results.append(CheckResult(label, False, f"Exception: {exc}"))

    print_results_table(results)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
