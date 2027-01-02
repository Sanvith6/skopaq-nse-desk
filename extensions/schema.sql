CREATE TABLE IF NOT EXISTS quarterly_financials (
    symbol TEXT NOT NULL,
    period_end DATE NOT NULL,
    is_consolidated BOOLEAN NOT NULL DEFAULT TRUE,
    revenue NUMERIC(18, 2),
    pat NUMERIC(18, 2),
    ebitda NUMERIC(18, 2),
    total_assets NUMERIC(18, 2),
    debt_equity_ratio NUMERIC(10, 4),
    raw_facts JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_file TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (symbol, period_end, is_consolidated)
);

ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS filing_available_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS catalyst_events (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    published_at TIMESTAMPTZ,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    body_markdown TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_catalysts_symbol_time
    ON catalyst_events (symbol, fetched_at DESC);

CREATE TABLE IF NOT EXISTS paper_portfolio_state (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    starting_capital NUMERIC(18, 2) NOT NULL DEFAULT 500000.00,
    cash_balance NUMERIC(18, 2) NOT NULL DEFAULT 500000.00,
    daily_peak_equity NUMERIC(18, 2) NOT NULL DEFAULT 500000.00,
    kill_switch_active BOOLEAN NOT NULL DEFAULT FALSE,
    kill_switch_reason TEXT,
    kill_switch_at TIMESTAMPTZ
);

INSERT INTO paper_portfolio_state (id)
VALUES (1)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS paper_positions (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    qty INTEGER NOT NULL CHECK (qty > 0),
    entry_price NUMERIC(14, 2) NOT NULL,
    stop_loss NUMERIC(14, 2) NOT NULL,
    target_price NUMERIC(14, 2) NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
    opened_at TIMESTAMPTZ NOT NULL,
    closed_at TIMESTAMPTZ,
    exit_price NUMERIC(14, 2),
    exit_reason TEXT,
    entry_fees NUMERIC(12, 2) NOT NULL,
    exit_fees NUMERIC(12, 2),
    net_pnl NUMERIC(14, 2),
    thesis_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb
);

ALTER TABLE paper_positions
    ADD COLUMN IF NOT EXISTS sector TEXT NOT NULL DEFAULT 'UNKNOWN';

CREATE TABLE IF NOT EXISTS risk_events (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT,
    action TEXT,
    decision TEXT NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')),
    reason TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS trade_reflections (
    id BIGSERIAL PRIMARY KEY,
    position_id BIGINT NOT NULL UNIQUE REFERENCES paper_positions(id),
    symbol TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('WIN', 'LOSS', 'SCRATCH')),
    net_pnl NUMERIC(14, 2) NOT NULL,
    holding_days INTEGER NOT NULL,
    what_worked TEXT NOT NULL,
    what_failed TEXT NOT NULL,
    lesson_rule TEXT NOT NULL,
    regime_tag TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS paper_proposals (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    sector TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    proposed_entry NUMERIC(14, 2) NOT NULL,
    stop_loss NUMERIC(14, 2) NOT NULL,
    target_price NUMERIC(14, 2) NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    risk_inr NUMERIC(14, 2) NOT NULL,
    vix_regime TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ,
    decision_note TEXT,
    thesis_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS execution_audit_log (
    id BIGSERIAL PRIMARY KEY,
    proposal_id BIGINT REFERENCES paper_proposals(id),
    mode TEXT NOT NULL CHECK (mode = 'SHADOW'),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty INTEGER NOT NULL,
    limit_price NUMERIC(14, 2),
    market_protection_pct NUMERIC(6, 4),
    algo_tag TEXT NOT NULL,
    egress_ip TEXT NOT NULL,
    compliance_status TEXT NOT NULL CHECK (compliance_status IN ('PASSED', 'BLOCKED')),
    block_reason TEXT,
    payload_json JSONB NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS job_heartbeats (
    job_name TEXT PRIMARY KEY,
    last_started_at TIMESTAMPTZ,
    last_succeeded_at TIMESTAMPTZ,
    last_status TEXT NOT NULL CHECK (last_status IN ('OK', 'FAILED', 'SKIPPED_HOLIDAY')),
    duration_ms INTEGER,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS oms_orders (
    client_order_id TEXT PRIMARY KEY,
    proposal_id BIGINT REFERENCES paper_proposals(id),
    broker_name TEXT NOT NULL CHECK (broker_name IN ('SHADOW', 'INDSTOCKS', 'KITE')),
    broker_order_id TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL DEFAULT 'LIMIT',
    qty INTEGER NOT NULL CHECK (qty > 0),
    filled_qty INTEGER NOT NULL DEFAULT 0,
    limit_price NUMERIC(14, 2) NOT NULL,
    avg_fill_price NUMERIC(14, 2),
    state TEXT NOT NULL CHECK (
        state IN (
            'INTENT', 'COMPLIANCE_BLOCKED', 'SUBMITTED', 'OPEN',
            'PARTIAL', 'FILLED', 'CANCELLED', 'REJECTED'
        )
    ),
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS shareholding_patterns (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    period_end DATE NOT NULL,
    filing_available_at TIMESTAMPTZ,
    promoter_pct NUMERIC(8, 4),
    promoter_pledge_pct NUMERIC(8, 4),
    fii_fpi_pct NUMERIC(8, 4),
    dii_mf_pct NUMERIC(8, 4),
    retail_pct NUMERIC(8, 4),
    total_shares BIGINT,
    raw_hash TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (symbol, period_end)
);

CREATE TABLE IF NOT EXISTS fii_dii_daily_flows (
    trade_date DATE PRIMARY KEY,
    fii_buy_cr NUMERIC(14, 2),
    fii_sell_cr NUMERIC(14, 2),
    fii_net_cr NUMERIC(14, 2),
    dii_buy_cr NUMERIC(14, 2),
    dii_sell_cr NUMERIC(14, 2),
    dii_net_cr NUMERIC(14, 2),
    regime_label TEXT,
    source TEXT NOT NULL DEFAULT 'unavailable',
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS concall_documents (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    doc_type TEXT NOT NULL CHECK (
        doc_type IN ('CONCALL_TRANSCRIPT', 'INVESTOR_PRESENTATION', 'ANNUAL_REPORT')
    ),
    period_label TEXT NOT NULL,
    published_date DATE,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    page_count INTEGER NOT NULL DEFAULT 0,
    sections_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Provenance & cash-flow extensions on quarterly_financials (idempotent)
ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS data_source TEXT NOT NULL DEFAULT 'EXCHANGE_XBRL';
ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS operating_cash_flow NUMERIC(18, 2);
ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS free_cash_flow NUMERIC(18, 2);
ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS total_debt NUMERIC(18, 2);
ALTER TABLE quarterly_financials
    ADD COLUMN IF NOT EXISTS total_equity NUMERIC(18, 2);

CREATE TABLE IF NOT EXISTS daily_delivery_stats (
    symbol TEXT NOT NULL,
    trade_date DATE NOT NULL,
    close_price NUMERIC(14, 2),
    traded_qty BIGINT,
    deliverable_qty BIGINT,
    delivery_pct NUMERIC(8, 2),
    avg_20d_delivery_pct NUMERIC(8, 2),
    delivery_signal TEXT NOT NULL DEFAULT 'NO_DELIVERY_DATA',
    source TEXT NOT NULL DEFAULT 'nse_bhavdata_full',
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (symbol, trade_date)
);
