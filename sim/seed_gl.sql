-- Foundation reference data: the general-ledger / contra accounts.
-- Static, set up once, like a bank's finance team would. Not workload.
INSERT INTO ledger.chart_of_accounts
    (gl_account_id, gl_name, account_class, normal_side, gl_code, is_active) VALUES
    ('CASH_CLEARING',     'Cash Clearing',        'ASSET',     'DEBIT',  'CLEARING', true),
    ('TRANSFER_CLEARING', 'Transfer Clearing',    'ASSET',     'DEBIT',  'CLEARING', true),
    ('FEE_INCOME',        'Fee Income',           'INCOME',    'CREDIT', 'INCOME',   true),
    ('INTEREST_INCOME',   'Interest Income',      'INCOME',    'CREDIT', 'INCOME',   true),
    ('INTEREST_EXPENSE',  'Interest Expense',     'EXPENSE',   'DEBIT',  'EXPENSE',  true),
    ('DEPOSIT_SUSPENSE',  'Deposit Suspense',     'LIABILITY', 'CREDIT', 'SUSPENSE', true),
    ('WITHDRAWAL_CLEARING','Withdrawal Clearing', 'ASSET',     'DEBIT',  'CLEARING', true),
    ('CARD_SETTLEMENT',   'Card Settlement',      'LIABILITY', 'CREDIT', 'SETTLE',   true)
ON CONFLICT (gl_account_id) DO NOTHING;