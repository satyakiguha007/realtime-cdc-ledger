CREATE SCHEMA IF NOT EXISTS ledger;
SET search_path = ledger;          -- unqualified names below land in ledger

-- 1. customers — no FK; slow-changing dimension, GDPR delete
CREATE TABLE customers (
    customer_id  BIGINT       PRIMARY KEY,
    full_name    TEXT         NOT NULL,
    email        TEXT         NOT NULL,
    segment      TEXT         NOT NULL,          -- RETAIL / PREMIER / PRIVATE
    risk_rating  TEXT         NOT NULL,          -- LOW / MEDIUM / HIGH
    kyc          JSONB        NOT NULL,
    address      JSONB        NOT NULL,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- 2. chart_of_accounts — no FK; near-static GL/contra reference
CREATE TABLE chart_of_accounts (
    gl_account_id  TEXT         PRIMARY KEY,      -- e.g. CASH_CLEARING
    gl_name        TEXT         NOT NULL,
    account_class  TEXT         NOT NULL,         -- ASSET/LIABILITY/INCOME/EXPENSE/EQUITY
    normal_side    TEXT         NOT NULL,         -- DEBIT / CREDIT
    gl_code        TEXT         NOT NULL,         -- rollup category, many share one
    is_active      BOOLEAN      NOT NULL DEFAULT true,
    effective_from DATE         NOT NULL DEFAULT CURRENT_DATE,
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- 3. accounts — FK to customers; update-heavy, closure delete
CREATE TABLE accounts (
    account_id        BIGINT        PRIMARY KEY,
    customer_id       BIGINT        NOT NULL REFERENCES customers(customer_id),
    account_type      TEXT          NOT NULL,     -- CHECKING / SAVINGS / CREDIT
    currency          CHAR(3)       NOT NULL,     -- ISO 4217
    balance           NUMERIC(18,2) NOT NULL DEFAULT 0,
    available_balance NUMERIC(18,2) NOT NULL DEFAULT 0,
    overdraft_limit   NUMERIC(18,2) NOT NULL DEFAULT 0,   -- 0 = N/A for credit
    credit_limit      NUMERIC(18,2) NOT NULL DEFAULT 0,   -- 0 = N/A for debit
    interest_rate     NUMERIC(6,4)  NOT NULL DEFAULT 0,
    status            TEXT          NOT NULL DEFAULT 'ACTIVE', -- ACTIVE/FROZEN/CLOSED/DORMANT
    metadata          JSONB         NOT NULL,
    opened_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ   NOT NULL DEFAULT now()
);

-- 4. transactions — FK to accounts; insert-then-update lifecycle
CREATE TABLE transactions (
    txn_id          UUID          PRIMARY KEY,
    account_id      BIGINT        NOT NULL REFERENCES accounts(account_id),
    amount          NUMERIC(18,2) NOT NULL,
    currency        CHAR(3)       NOT NULL,
    direction       TEXT          NOT NULL,       -- DEBIT / CREDIT
    type            TEXT          NOT NULL,       -- DEPOSIT/WITHDRAWAL/TRANSFER/FEE/INTEREST/REVERSAL
    channel         TEXT          NOT NULL,       -- ATM/POS/WIRE/ACH/MOBILE/BRANCH
    status          TEXT          NOT NULL,       -- PENDING/POSTED/REVERSED/EXPIRED
    counterparty    JSONB,                        -- nullable, optional attribute
    merchant        JSONB,                        -- nullable
    fx              JSONB,                        -- nullable
    running_balance NUMERIC(18,2),                -- populated at POST
    value_date      DATE          NOT NULL,
    posted_at       TIMESTAMPTZ,                  -- NULL while PENDING / EXPIRED
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT now()
);

-- 5. ledger_entries — three FKs; immutable, insert-only, balanced by construction
CREATE TABLE ledger_entries (
    entry_id            UUID          PRIMARY KEY,
    txn_id              UUID          NOT NULL REFERENCES transactions(txn_id),
    customer_account_id BIGINT        NOT NULL REFERENCES accounts(account_id),
    gl_account_id       TEXT          NOT NULL REFERENCES chart_of_accounts(gl_account_id),
    direction           TEXT          NOT NULL,   -- accounting DEBIT/CREDIT on customer leg
    amount              NUMERIC(18,2) NOT NULL,   -- always positive; direction carries sign
    currency            CHAR(3)       NOT NULL,
    entry_type          TEXT          NOT NULL,   -- POSTING / REVERSAL / ADJUSTMENT
    posted_at           TIMESTAMPTZ   NOT NULL,
    created_at          TIMESTAMPTZ   NOT NULL DEFAULT now()
);

ALTER TABLE customers          REPLICA IDENTITY FULL;
ALTER TABLE chart_of_accounts  REPLICA IDENTITY FULL;
ALTER TABLE accounts           REPLICA IDENTITY FULL;
ALTER TABLE transactions       REPLICA IDENTITY FULL;
ALTER TABLE ledger_entries     REPLICA IDENTITY FULL;