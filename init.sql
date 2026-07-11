CREATE TABLE smoke_test (
    id         BIGINT        PRIMARY KEY,
    msg        TEXT          NOT NULL,
    amount     NUMERIC(18,2) NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ   NOT NULL DEFAULT now()
);

ALTER TABLE smoke_test REPLICA IDENTITY FULL;
