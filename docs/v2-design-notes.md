# v2 Design Notes — Simulator & Ledger Model

**Status:** proposed, not implemented. v1 (current `main`) stays as-is and remains the
working, verified pipeline.

This document collects findings from a line-by-line design review of `sim/simulator.py`
against `ledger_schema.sql`, `sim/seed_gl.sql`, `sim/seed_accounts.py`, and the original
design document — plus a reconciliation query run against a live simulator run, which
turned several suspicions into measurements (see [Appendix C](#appendix-c--measured-evidence)).

Findings are grouped as **integrity gaps** (the books do not currently balance as a
balance sheet), **defects** (the code does something the design didn't intend),
**omissions** (the design promised something the code doesn't do yet), and
**model upgrades** (places where v1 is a legitimate simplification of real banking that is
worth outgrowing).

Nothing here is urgent. v1 produces a correct, internally balanced double-entry stream and
proves the full CDC chain end to end. These are the things to fix and build when the project
moves from *"the pipeline works"* to *"the pipeline carries a realistic bank."*

---

## Contents

- [1. Priority summary](#1-priority-summary)
- [2. Integrity gaps — the books are not whole](#2-integrity-gaps--the-books-are-not-whole)
- [3. Defects](#3-defects)
- [4. Omissions against the design doc](#4-omissions-against-the-design-doc)
- [5. Model upgrade: journal header + lines](#5-model-upgrade-journal-header--lines)
- [6. Model upgrade: control accounts and sub-ledger reconciliation](#6-model-upgrade-control-accounts-and-sub-ledger-reconciliation)
- [7. Model upgrade: recovery and the receivable path](#7-model-upgrade-recovery-and-the-receivable-path)
- [8. Realism gaps worth keeping as quirks-lab levers](#8-realism-gaps-worth-keeping-as-quirks-lab-levers)
- [9. Proposed v2 schema sketch](#9-proposed-v2-schema-sketch)
- [10. Suggested sequencing](#10-suggested-sequencing)
- [Appendix A — what real core banking systems do](#appendix-a--what-real-core-banking-systems-do)
- [Appendix B — sourcing note](#appendix-b--sourcing-note)
- [Appendix C — measured evidence](#appendix-c--measured-evidence)

---

## 1. Priority summary

| # | Item | Kind | Effort | Downstream (CDC) value | Evidence |
|---|---|---|---|---|---|
| **F1** | **Opening balances were never journalized** | integrity | S | **High — blocks M2 entirely** | measured |
| **F2** | **Clearing accounts are never settled** | integrity | M | High — adds a new event class | measured |
| D1 | Reversal leaves the original transaction `POSTED` | defect | XS | High — restores a missing `op=u` event | code review |
| D2 | The same purchase can be reversed repeatedly | defect | XS | Medium — fixed for free by D1 | code review |
| D3 | `DEPOSIT_SUSPENSE` classed `LIABILITY` but debited | defect | XS | Low — correctness of the GL dimension | **measured** |
| D4 | `CASH_CLEARING` used where `CARD_SETTLEMENT` belongs | defect | XS | Low — correctness of the GL dimension | **measured** |
| O1 | No customer or account `DELETE`s | omission | S | **Highest** — the tombstone lesson is not generated at all | code review |
| O2 | `customers` is never written after seed | omission | S | High — that topic is silent post-snapshot | code review |
| O3 | `running_balance` never populated | omission | XS | Medium — gold layer's third balance is missing | code review |
| O4 | Credit accounts behave like debit accounts | omission | S | Medium — the mirror-image lesson isn't demonstrated | code review |
| M1 | Journal header + lines model | upgrade | L | High — correlation, N-leg events, groupable silver | design |
| M2 | Control accounts / sub-ledger reconciliation | upgrade | M | High — a real gold-layer control | design |
| M3 | Recovery path (receivable → write-off) | upgrade | M | Medium — new event classes | design |
| Q1 | Transfer legs commit together (clearing never non-zero) | realism | S | High as a *deliberate* quirks lever | measured |

Legend: XS = minutes, S = under an hour, M = a session, L = a project stage.

**Read this first:** F1 and F2 are new, are backed by measurements rather than reading, and
between them explain every wrong-sided GL balance observed in a live run. F1 in particular
is a **prerequisite for M2** — the control-account reconciliation cannot be built until the
opening position exists on the books.

---

## 2. Integrity gaps — the books are not whole

Both findings in this section came out of running a per-GL-account reconciliation against a
live simulator run. The full output is in Appendix C. The headline:

```
  account              class      normal side   actual position       verdict
  ────────────────────────────────────────────────────────────────────────────
  FEE_INCOME           INCOME     CREDIT        credit   1,800.00     ok
  INTEREST_EXPENSE     EXPENSE    DEBIT         debit    2,793.12     ok
  TRANSFER_CLEARING    ASSET      DEBIT         flat         0.00     ok
  ────────────────────────────────────────────────────────────────────────────
  DEPOSIT_SUSPENSE     LIABILITY  CREDIT        debit  212,183.81     wrong side
  CASH_CLEARING        ASSET      DEBIT         credit  64,793.02     wrong side
  WITHDRAWAL_CLEARING  ASSET      DEBIT         credit  78,984.40     wrong side
```

Half the general ledger is sitting on the wrong side of itself. Two of those are
misclassifications (D3, D4). The third is not — and chasing it produced F1.

**Important caveat, so this isn't over-read:** double-entry integrity is *not* broken. Every
entry is a balanced pair, and `TRANSFER_CLEARING` nets to exactly zero across ~65,000 of
movement in each direction, which proves no transfer was ever written half-completed. What
is broken is the **balance sheet**: the ledger doesn't represent a bank that could exist.

---

### F1 — opening balances were never journalized

**What happens now.** `sim/seed_accounts.py` writes exactly two tables:

```
  line 54   INSERT INTO ledger.customers
  line 79   INSERT INTO ledger.accounts      ← balance set directly
  ────────  no ledger_entries write anywhere
```

Roughly 425 debit accounts are handed opening balances of 200–8,000 each with **no
offsetting entry anywhere in the ledger**.

**Consequence.** From the ledger's point of view the bank began life holding nothing and
owing nothing, and then customers started spending money that, on the books, never arrived.
This is why the asset clearing accounts run negative: there was no cash to draw down.

```
  WHAT accounts SAYS                  WHAT ledger_entries SAYS
  ──────────────────                  ────────────────────────
  customers hold ~1.7M                bank holds  0
                                      bank owes   0
                                      └── the entire opening position
                                          is missing from the books
```

Measure the hole:

```sql
SELECT SUM(balance) AS unjournalized_opening
FROM ledger.accounts
WHERE account_type IN ('CHECKING','SAVINGS');
```

**Why this blocks M2.** The control-account reconciliation in section 6 compares the sum of
customer sub-ledger balances against a GL control account. That control account can never
match, because it was never funded. **F1 is a prerequisite for M2, not an aesthetic fix.**

**Proposed fix.** One extra ledger entry per account at seed time:

```
  D  VAULT_CASH               4,200.00     asset the bank now holds
  C  customer account 1042    4,200.00     liability the bank now owes
```

If modelling vault cash is too much for now, the standard bookkeeping device is
`OPENING_BALANCE_EQUITY` as the contra side — one account, seeded once, and every asset
lands on the correct side from then on.

**Bonus for the pipeline.** Seeding through the ledger means ~425 extra `ledger_entries`
inserts at startup, which gives the bronze layer a realistic initial burst instead of an
empty table followed by a drip.

---

### F2 — clearing accounts are never settled

**The principle.** A real clearing account **oscillates around zero**. It fills during the
day and empties when settlement actually happens — the acquirer pays, the ATM network
settles, the deposits reconcile.

**What happens now.** Three of the four clearing/suspense accounts only ever move in one
direction, so they accumulate forever:

```
  DEPOSIT_SUSPENSE      212k and climbing   ── one direction only
  CASH_CLEARING          65k and climbing   ── one direction only
  WITHDRAWAL_CLEARING    79k and climbing   ── one direction only

  TRANSFER_CLEARING        0                ── the only one with a
                                               matched counter-flow
```

An account that only ever moves one way is not a clearing account; it is an accumulator.
There is no settlement event in the simulator at all.

**Proposed fix.** A periodic `_sweep_settlement`, alongside the existing interest and fee
sweeps. Every N seconds, flatten each clearing account against a cash/reserves account:

```
  D  CASH_CLEARING      64,793.02      ← flatten it
  C  RESERVES           64,793.02      ← the acquirer paid us
```

**Why this is valuable beyond the books.** It introduces a **low-frequency, high-amount**
event class, which is a completely different traffic shape from the steady drip of small
transactions — exactly the shape that stresses partition balance, micro-batch sizing, and
watermarking downstream. It also turns *"is this clearing balance in-flight or stuck?"* into
a real gold-layer question instead of a rhetorical one.

**Pairs with Q1.** Once transfers have a genuine in-flight window (Q1) and clearing accounts
have a genuine settlement cycle (F2), the reconciliation becomes an operational check rather
than a tautology.

New config knobs: `settlement_every_s`, and optionally `settlement_jitter` so the sweep
doesn't land on a perfectly regular beat.

---

## 3. Defects

### D1 — a reversal leaves the original transaction `POSTED`

**Design intent.** The lifecycle in the design document is
`PENDING → POSTED → REVERSED / EXPIRED`, with `REVERSED` reached by an **update to the
original row**. That update is one of the change events the pipeline exists to show.

**Current behaviour.** `_op_reversal` never touches the original. It inserts a *new*
transaction which is itself born with `status = 'REVERSED'`, and appends a compensating
ledger entry tagged `entry_type = 'REVERSAL'`.

**Consequence.** The `POSTED → REVERSED` transition never appears in the WAL. Debezium never
emits it. The state machine in the design doc has an arrow the data never travels. Also,
semantically, `status = 'REVERSED'` currently means *"this row is a reversal"*, not
*"this row was reversed"* — two different facts sharing one value.

**Proposed fix.**

```
1. UPDATE the original transaction    → status = 'REVERSED'
2. INSERT the compensating transaction → status = 'POSTED', type = 'REVERSAL'
3. Append the compensating ledger entry (unchanged — entry_type = 'REVERSAL')
```

The compensating transaction is a real, settled movement, so `POSTED` is the honest status
for it. `type = 'REVERSAL'` already carries the "this is a reversal" meaning.

**Note.** The ledger side of v1 is already correct — originals are never mutated, a
compensating pair is appended. Only the `transactions` status is wrong.

---

### D2 — the same purchase can be reversed more than once

**Cause.** A consequence of D1. The reversal search predicate is
`status='POSTED' AND type='WITHDRAWAL' AND channel='POS'`. Because the original keeps its
`POSTED` status after being reversed, it still matches, and can be drawn again on a later
pass.

**Consequence.** Over a long run the same purchase can be credited back to the customer two
or three times. The double-entry check does **not** catch this: each reversal is an
internally valid balanced pair, so debits still equal credits. This is a business-correctness
bug hiding behind a passing accounting control — which is itself a good teaching example for
the gold layer.

**Fix.** Fixing D1 fixes this automatically: once the original is marked `REVERSED` it stops
matching the predicate. Optionally add an explicit guard (`reversed_by IS NULL`).

**Detection query** (run this before fixing, to see whether it has actually fired):

```sql
SELECT r.account_id, r.amount, COUNT(*) AS times_reversed
FROM ledger.transactions r
WHERE r.type = 'REVERSAL'
GROUP BY r.account_id, r.amount
HAVING COUNT(*) > 1
ORDER BY times_reversed DESC LIMIT 20;
```

A count of 2 on one pair is suspicious but explainable (two identical genuine purchases).
Counts of 3+ are D2 firing.

---

### D3 — `DEPOSIT_SUSPENSE` is classed as a liability but used as an asset

**Confirmed by measurement: 212,183.81 debited into a CREDIT-normal account.**

**Current seed.**

```sql
('DEPOSIT_SUSPENSE', 'Deposit Suspense', 'LIABILITY', 'CREDIT', 'SUSPENSE', true)
```

**Current usage.** `_op_deposit` credits the customer and debits `DEPOSIT_SUSPENSE`, driving
it steadily negative for the whole life of the simulation.

**Why it happened.** The account is standing in for the missing *asset* side of a deposit. A
real deposit is:

```
D  VAULT_CASH  /  RESERVES_AT_CENTRAL_BANK      an asset the bank now holds
C  customer account                             a liability the bank now owes
```

There is no representation of "what the bank physically holds" in the v1 model, so
`DEPOSIT_SUSPENSE` was pressed into that role. A genuine suspense account is the *exception*
path — money arrived and the owner is unknown — not the normal deposit path.

**Proposed fix (pick one):**

- **Minimal:** reclassify to `ASSET / DEBIT`.
- **Better:** rename to `CASH_RECEIVED_CLEARING`, classed `ASSET / DEBIT`, and keep
  `DEPOSIT_SUSPENSE` as a genuine suspense account used only by a future
  "unidentified deposit" event type.

---

### D4 — `CASH_CLEARING` is used where `CARD_SETTLEMENT` belongs

**Confirmed by measurement: `CASH_CLEARING` holds a net credit position of 64,793.02 while
classed ASSET / DEBIT. `CARD_SETTLEMENT` is seeded and never referenced.**

Once a card purchase settles, the bank genuinely owes that money onward to the merchant's
acquirer. That is a **liability**, and a growing credit balance is exactly correct for it —
which is precisely what `CARD_SETTLEMENT` is already seeded as (`LIABILITY / CREDIT`).

So the number is not wrong; the account name on it is. The seed contains the right account,
unused, while the wrong one does its job.

**Proposed fix.** Point `_op_card_purchase` and `_op_reversal` at `CARD_SETTLEMENT` instead
of `CASH_CLEARING`. One string change in two places. `CASH_CLEARING` can then either be
retired or repurposed for genuine cash-in-transit.

---

### GL account cross-check

| GL account | Class | Normal side | Simulator uses | Verdict |
|---|---|---|---|---|
| `TRANSFER_CLEARING` | ASSET | DEBIT | debited + credited, nets to 0 | OK |
| `FEE_INCOME` | INCOME | CREDIT | credited on fee | OK |
| `INTEREST_EXPENSE` | EXPENSE | DEBIT | debited on interest | OK |
| `WITHDRAWAL_CLEARING` | ASSET | DEBIT | credited on withdrawal | wrong side — **F1/F2**, not a misclassification |
| `DEPOSIT_SUSPENSE` | LIABILITY | CREDIT | **debited** on deposit | **D3** |
| `CASH_CLEARING` | ASSET | DEBIT | credited on purchase | **D4** |
| `INTEREST_INCOME` | INCOME | CREDIT | never referenced | unused — becomes live with **O4** |
| `CARD_SETTLEMENT` | LIABILITY | CREDIT | never referenced | should replace `CASH_CLEARING` — **D4** |

`WITHDRAWAL_CLEARING` is worth calling out: it is classed correctly and used correctly. It
runs negative purely because the bank's cash was never funded (F1) and is never replenished
(F2). It is the finding that led to both.

---

## 4. Omissions against the design doc

### O1 — no `DELETE`s are generated (highest-value gap)

The design document assigns the delete/tombstone lesson explicitly to **entity lifecycles**:
a customer erased under GDPR, or an account closed. The simulator generates neither.

**Consequence.** `op = d` and Kafka tombstones never appear on the ledger topics. The silver
`MERGE`'s delete branch is never exercised by real workload — the whole reason the five-table
schema was designed the way it was. It is currently dead code.

**Proposed.** Two new low-frequency operations:

```
_op_close_account        pick an ACTIVE account with zero balance
                         → UPDATE status='CLOSED'          (soft close, op=u)
                         → later pass: DELETE the row      (op=d + tombstone)

_op_erase_customer       pick a customer whose accounts are all CLOSED
                         → DELETE customer row             (op=d + tombstone)
```

Both need care with foreign keys — a customer can't be deleted while accounts reference them,
and an account can't be deleted while transactions reference it. Options: only erase customers
with no remaining accounts, or add `ON DELETE` behaviour deliberately (itself worth a
discussion, since cascade deletes produce interesting multi-table WAL bursts).

New config knobs: `close_rate`, `erasure_rate`, both very small.

---

### O2 — `customers` is never written after seeding

The simulator reads accounts constantly and never touches `customers` at all. That topic
carries the Debezium snapshot and then goes silent forever.

**Proposed.** A rare `_op_customer_update` that changes an address, a segment, or a risk
rating. Cheap to build, and it makes `customers` a genuine slowly-changing dimension in
silver rather than a static lookup — which is what the design doc describes it as.

---

### O3 — `running_balance` is never populated

The column exists on `transactions` and the design doc says *"populated at POST."* It is
always null.

**Consequence.** The gold-layer **three-balance reconciliation** — statement running balance
vs. account balance vs. sum of ledger entries — currently has only two of its three inputs.
The headline data-quality exercise of the project can't be run as designed.

**Proposed.** At every POST, write the account's post-movement balance into `running_balance`
on the transaction row, inside the same commit.

---

### O4 — credit accounts behave like debit accounts

The seed creates ~15% `CREDIT` accounts with `balance = 0` and
`available_balance = credit_limit`. But every operation treats balance identically: a purchase
decrements it.

**Design intent.** For a credit account, `balance` is money **owed**, so a purchase should
*increase* it, and available should be `credit_limit - balance`. The design doc calls this the
mirror-image lesson and notes the ledger entry is identical for both card types — only the
balance projection differs.

**Proposed.** Branch the balance update on `account_type` (which `_read_balance` already
returns and currently discards). The ledger side needs no change at all, which is precisely
the point the lesson is making.

Follow-on: once credit balances accrue, a monthly interest charge on credit balances becomes
natural — and that finally uses `INTEREST_INCOME`.

---

## 5. Model upgrade: journal header + lines

**The largest single change, and it subsumes several smaller problems.**

### The problem it solves

v1 writes one `ledger_entries` row per movement, with two mandatory foreign keys — a customer
leg and a GL leg. That guarantees balance by construction, which is elegant, but it has two
hard limits:

1. **Exactly two legs, always.** A card purchase with an FX markup and a fee is one business
   event with four legs. v1 cannot express it as one thing.
2. **No correlation between related rows.** A transfer creates two independent transactions
   with two unrelated UUIDs and nothing linking them. Given the out leg there is no reliable
   way to find the in leg. Matching on amount + timestamp is a heuristic that breaks the
   moment two customers move the same amount in the same second.

Limit 2 is why a transfer reversal is not merely unimplemented but currently
**unimplementable**.

### The shape

```
  journal_header                     journal_line
  ────────────────                   ─────────────────
  journal_id      PK                 journal_id   FK ──▶ header
  business_date                      line_no
  value_date                         account_kind   CUSTOMER | GL
  source_system   ATM/CARDS/ACH      account_ref    1042  or  'CASH_CLEARING'
  event_reference                    dr_cr          D | C
  status          POSTED|REVERSED    amount
  reverses_journal_id  (nullable)    currency
  posted_at
                                     PK (journal_id, line_no)

  INVARIANT: for each journal_id, Σ(D amounts) = Σ(C amounts)
```

### What it buys

| Problem | How the journal model solves it |
|---|---|
| Transfer legs uncorrelated | Both legs share one `journal_id` |
| Transfer reversal impossible | Reverse the journal, not the row |
| Can't express fee + FX + purchase as one event | N lines under one header |
| Balance guaranteed only pairwise | A per-journal sum check, closer to real controls |
| Silver has nothing to group on | `journal_id` is a natural grouping key |

### What it costs

The two-mandatory-FK trick goes away, so balance is no longer guaranteed *structurally* — it
becomes a constraint the writer must honour and a check the pipeline must verify. That is
arguably more realistic and more interesting downstream, but it is a genuine trade of safety
for expressiveness, and should be a conscious decision rather than a drift.

### Migration note

`ledger_entries` can be kept as a **view** over `journal_line` for the transitional period, so
existing Spark jobs and reconciliation queries keep working while the writer is switched over
one operation at a time.

### Cheaper interim option

If the full journal model is too large a step, a single added column gets most of the
correlation benefit:

```sql
ALTER TABLE ledger.transactions ADD COLUMN transfer_group_id UUID;
```

Both transfer legs share one value. Sibling lookup becomes a query instead of a guess, and
silver gains something to group on. This unblocks transfer reversal without restructuring the
ledger. **Recommended as the stepping stone.**

---

## 6. Model upgrade: control accounts and sub-ledger reconciliation

> **Blocked by F1.** Do not start this until opening balances are journalized.

Real banks do not hold a GL line per customer — there are millions. Customer accounts are a
**sub-ledger**; the general ledger holds a single aggregate **control account** per product
class:

```
   SUB-LEDGER (millions)                GENERAL LEDGER (thousands)
   ─────────────────────                ──────────────────────────
   acct 1042     4,200.00
   acct 1043       880.50   ──sum──▶    GL 21100
   acct 1044    12,004.00               "Retail Demand Deposits"
   …                                     LIABILITY   1,842,004,110.20
   ─────────────────────────
   Σ = 1,842,004,110.20   ═══ must match exactly, every night ═══
```

That nightly equality is the single most important operational control in banking. The
existing `TRANSFER_CLEARING = 0` check is a small cousin of it.

**Proposed.** Add control accounts to `chart_of_accounts` (one per `account_type`), and add a
gold-layer job asserting that the sum of customer balances per type equals the control account
balance. This is a far more realistic and more interesting reconciliation than the current
single-account check, and it produces a genuine data-quality finding when the pipeline is
stressed with duplicates or out-of-order events.

**Also worth encoding:** a customer deposit is a **liability** to the bank — the balance is
money the bank owes. v1 doesn't model the bank's own balance sheet at all, which is why D3 and
F1 both happened.

---

## 7. Model upgrade: recovery and the receivable path

Relevant once transfer reversal exists. The governing principle:

> Double-entry is never broken to fix a problem. The imbalance **moves** — from clearing, into
> a receivable, and finally into a loss account. Every step stays balanced.

```
  ① Erroneous credit lands           C  customer 1387        250
                                     D  TRANSFER_CLEARING    250

  ② Recovery attempted, funds gone. The bank books a claim:
                                     D  RECEIVABLE_1387      250   (asset)
                                     C  TRANSFER_CLEARING    250
     → clearing is square again; the problem is now a debt.

  ③ Unrecoverable. Write-off:
                                     D  BAD_DEBT_EXPENSE     250   (expense)
                                     C  RECEIVABLE_1387      250
     → books balanced; the bank absorbed the loss.
```

**Why this matters for the simulator.** A correct transfer reversal is not "write two opposite
legs." It is a **branch**:

```
  funds still present at the receiver  → clean reversal, both legs unwound
  funds already spent                  → receivable + a collections state machine
```

That second branch is a meaningful chunk of new business logic and new GL accounts, and it is
a fair reason transfer reversal was left out of v1.

For reference, the operational mechanisms real institutions use (US-centric): ACH reversal
entries within a limited banking-day window; card chargebacks through the network against the
merchant's acquirer; Regulation E placing fraud loss on the bank once reported in time.

---

## 8. Realism gaps worth keeping as quirks-lab levers

These are not defects. They are simplifications that become **teaching instruments** if made
switchable in the quirks lab (S4).

### Q1 — the clearing window is collapsed to zero

**Measured:** `TRANSFER_CLEARING` nets to exactly `0.00` across 64,980.66 of movement in each
direction. That is a *good* result — it proves no transfer was ever written half-completed —
but it is also trivially true, because both legs commit in the same database transaction
milliseconds apart.

Real ACH is a batch system: the sender is debited today, the receiver credited tomorrow
morning. The clearing account carries a live, fluctuating residual all day and returns to zero
only after settlement.

**Proposed lever:** `transfer_settlement_delay_s`. Set it above zero and the in-leg is parked
on the same pending list the card holds use. The clearing account becomes visibly non-zero,
the reconciliation becomes a real question ("is this residual in-flight, or stuck?"), and the
pipeline has to carry a genuinely open item across micro-batches.

### Other levers already scoped for S4

- emit a duplicate change event
- delay an event out of order
- push a mid-stream schema change

Q1 fits naturally alongside these and is arguably the most interesting of the four, because it
produces a *business-meaningful* anomaly rather than a purely mechanical one. Combined with F2
it turns the whole clearing story from static to dynamic.

---

## 9. Proposed v2 schema sketch

Additive changes only, in dependency order. Nothing here drops a v1 column.

```sql
-- ── F1: the opening position (do this first) ──────────────────────────
INSERT INTO ledger.chart_of_accounts VALUES
  ('VAULT_CASH',              'Vault Cash',              'ASSET',  'DEBIT',  'CASH',   true, …),
  ('RESERVES',                'Reserves at Central Bank','ASSET',  'DEBIT',  'CASH',   true, …),
  ('OPENING_BALANCE_EQUITY',  'Opening Balance Equity',  'EQUITY', 'CREDIT', 'EQUITY', true, …);
-- then: seed_accounts.py writes one balanced ledger pair per opening balance

-- ── D3 / D4: fix the misclassifications ───────────────────────────────
UPDATE ledger.chart_of_accounts
   SET account_class = 'ASSET', normal_side = 'DEBIT'
 WHERE gl_account_id = 'DEPOSIT_SUSPENSE';
-- and: point _op_card_purchase / _op_reversal at CARD_SETTLEMENT

-- ── Interim correlation; unblocks transfer reversal cheaply ───────────
ALTER TABLE ledger.transactions ADD COLUMN transfer_group_id UUID;
ALTER TABLE ledger.transactions ADD COLUMN reverses_txn_id   UUID
      REFERENCES ledger.transactions(txn_id);

-- ── O3: the missing third balance ─────────────────────────────────────
--   (column already exists; this is a writer change, not a schema change)

-- ── M2: control accounts (blocked by F1) ──────────────────────────────
INSERT INTO ledger.chart_of_accounts VALUES
  ('CTRL_CHECKING', 'Control — Checking', 'LIABILITY', 'CREDIT', 'CONTROL', true, …),
  ('CTRL_SAVINGS',  'Control — Savings',  'LIABILITY', 'CREDIT', 'CONTROL', true, …),
  ('CTRL_CREDIT',   'Control — Credit',   'ASSET',     'DEBIT',  'CONTROL', true, …);

-- ── M3: recovery path ─────────────────────────────────────────────────
INSERT INTO ledger.chart_of_accounts VALUES
  ('RECEIVABLES',      'Recoverable Claims', 'ASSET',   'DEBIT', 'RECOVERY', true, …),
  ('BAD_DEBT_EXPENSE', 'Bad Debt Expense',   'EXPENSE', 'DEBIT', 'EXPENSE',  true, …);

-- ── M1: the journal model (the large step) ────────────────────────────
CREATE TABLE ledger.journal_header (
    journal_id          UUID PRIMARY KEY,
    business_date       DATE        NOT NULL,
    value_date          DATE        NOT NULL,
    source_system       TEXT        NOT NULL,
    event_reference     TEXT        NOT NULL,
    status              TEXT        NOT NULL,      -- POSTED / REVERSED
    reverses_journal_id UUID        REFERENCES ledger.journal_header(journal_id),
    posted_at           TIMESTAMPTZ NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE ledger.journal_line (
    journal_id   UUID          NOT NULL REFERENCES ledger.journal_header(journal_id),
    line_no      INT           NOT NULL,
    account_kind TEXT          NOT NULL,           -- CUSTOMER / GL
    account_ref  TEXT          NOT NULL,           -- account_id or gl_account_id
    dr_cr        CHAR(1)       NOT NULL,           -- D / C
    amount       NUMERIC(18,2) NOT NULL,
    currency     CHAR(3)       NOT NULL,
    PRIMARY KEY (journal_id, line_no)
);

ALTER TABLE ledger.journal_header REPLICA IDENTITY FULL;
ALTER TABLE ledger.journal_line   REPLICA IDENTITY FULL;
```

**Reminder:** every new table needs `REPLICA IDENTITY FULL` **and** an entry in
`table.include.list` in `ledger-connector.json`, or it will not be captured.

---

## 10. Suggested sequencing

Grouped so each block is independently shippable and independently verifiable.

**Block A′ — make the books whole (one session) ★ start here**
F1, F2, D3, D4. Journalize opening balances, add a settlement sweep, fix the two
misclassifications. After this block, every GL account sits on its normal side and the
reconciliation query tells the truth. **F1 unblocks M2**, so this genuinely has to come first.

*Verification:* re-run the Appendix C query. Every `gl_net` should match its `normal_side`,
and clearing accounts should oscillate around zero rather than climb.

**Block A — cheap correctness (one session)**
D1, D2, O3. Restores a missing change-event type, removes a business-logic bug, and completes
the three-balance reconciliation inputs.

**Block B — the missing lesson (one session)**
O1, O2. Adds account closure, customer erasure, and customer updates. Highest downstream value
in the document: without it, `op = d` and tombstones are never produced by real workload and
the silver `MERGE`'s delete branch stays dead code.

**Block C — correlation (one session)**
`transfer_group_id` + `reverses_txn_id`, then transfer reversal with the clean-path branch
only. Deliberately skips the recovery branch.

**Block D — the mirror image (one session)**
O4. Credit accounts behave as credit accounts. Ledger unchanged, which is the lesson.

**Block E — the journal model (a stage)**
M1. Header + lines, `ledger_entries` retained as a view during transition, writers migrated one
operation at a time.

**Block F — controls and recovery (a stage)**
M2 + M3. Control accounts, nightly sub-ledger reconciliation in gold, receivable and write-off
path. *Requires Block A′.*

**Block Q — quirks lab (parallel, any time after Block C)**
Q1 plus the three already-scoped levers. Best after Block A′, since F2 and Q1 reinforce each
other.

```
  A′ ──▶ A ──▶ B ──▶ C ──▶ D ──▶ E
   │                     │
   └──────────▶ F        └──────▶ Q
     (needs A′)            (best after A′)
```

---

## Appendix A — what real core banking systems do

Two structural differences from the v1 model, both already covered above but worth stating in
one place.

**Journals, not entry pairs.** Core platforms (Temenos, Finacle, Flexcube, Thought Machine,
Mambu and similar) model one business event as one journal with N balanced lines. A
foreign-currency card purchase with a fee is one journal, four lines:

```
  journal 88f1 · card purchase, foreign currency
  ──────────────────────────────────────────────
  line 1   D   customer 1042        58.00
  line 2   C   CARD_SETTLEMENT      55.00
  line 3   C   FX_INCOME             1.50
  line 4   C   FEE_INCOME            1.50
                                   ───────
                          balanced:  58.00
```

**Sub-ledger and control accounts.** Covered in section 6.

**On tracing money.** Worth recording because it came up during review, and because it explains
why correlation ids matter beyond convenience:

- *Within* one institution, tracing is nearly free — every posting carries a journal id,
  account, amount, timestamp, channel and upstream reference. AML transaction-monitoring
  systems run exactly these queries continuously, and records are retained for years by
  regulation.
- *Between* institutions, there is no query. Each bank holds one hop. The connective tissue
  lives in the **payment message** — ISO 20022 `pacs.008`, SWIFT MT103, NACHA records —
  carrying originator, beneficiary, and an end-to-end reference (SWIFT gpi's UETR exists so a
  payment can be followed across correspondent hops). Reconstruction across institutions is a
  legal and operational process, not a database one. This is exactly what "layering" in money
  laundering exploits.

The lesson for this project: a correlation id is not a convenience feature. It is the thing
that makes a chain of movements followable at all.

---

## Appendix B — sourcing note

Following the project's convention of labelling what is documented versus what is estimated:

**Documented industry practice** — the journal-header/lines shape used by core banking
platforms; control accounts and sub-ledger reconciliation; customer deposits as a bank
liability; clearing accounts settling to zero on a cycle; ACH reversal windows and card
chargeback mechanics; Regulation E fraud liability; ISO 20022 / SWIFT MT103 / UETR as the
cross-institution correlation carrier; multi-year record retention under the US Bank Secrecy
Act.

**Measured against this codebase** — F1, F2, D3, D4 and Q1 are all backed by the query output
in Appendix C, run against a live simulator session.

**Review findings from code reading** — D1, D2, and all of section 4; the observation that D1
causes D2; the assessment that transfer reversal is currently unimplementable rather than
merely unimplemented.

**Estimates** — all effort sizings in section 1, and the block sequencing in section 10.

---

## Appendix C — measured evidence

Query run against a live simulator session. Note that `ledger_entries.direction` is the
direction on the **customer** leg, so the GL-side position is its negation — this query does
that flip, so the columns read from the general ledger's point of view.

```sql
SELECT e.gl_account_id, c.account_class, c.normal_side,
       SUM(CASE WHEN e.direction='CREDIT' THEN e.amount ELSE 0 END)        AS gl_debits,
       SUM(CASE WHEN e.direction='DEBIT'  THEN e.amount ELSE 0 END)        AS gl_credits,
       SUM(CASE WHEN e.direction='CREDIT' THEN e.amount ELSE -e.amount END) AS gl_net
FROM ledger.ledger_entries e
JOIN ledger.chart_of_accounts c USING (gl_account_id)
GROUP BY 1,2,3 ORDER BY 1;
```

Result (`gl_net` positive = net **debit** position):

```
 gl_account_id        account_class  normal_side   gl_debits    gl_credits   gl_net
 ─────────────────────────────────────────────────────────────────────────────────────
 CASH_CLEARING        ASSET          DEBIT          10801.79     75594.81    -64793.02
 DEPOSIT_SUSPENSE     LIABILITY      CREDIT        212183.81            0   +212183.81
 FEE_INCOME           INCOME         CREDIT                0      1800.00     -1800.00
 INTEREST_EXPENSE     EXPENSE        DEBIT           2793.12            0     +2793.12
 TRANSFER_CLEARING    ASSET          DEBIT          64980.66     64980.66         0.00
 WITHDRAWAL_CLEARING  ASSET          DEBIT                0      78984.40    -78984.40
```

**What this proves, item by item:**

| Observation | Finding |
|---|---|
| `TRANSFER_CLEARING` = 0.00 on 65k each way | Double-entry integrity holds; no half-written transfer. Also Q1 — trivially true because both legs share a commit. |
| `DEPOSIT_SUSPENSE` +212k debit on a CREDIT-normal account | **D3** confirmed |
| `CASH_CLEARING` −64.8k credit on a DEBIT-normal account | **D4** confirmed — that is the correct shape for `CARD_SETTLEMENT` (LIABILITY) |
| `WITHDRAWAL_CLEARING` −79k credit, correctly classed, correctly used | **F1** — the bank's cash was never funded, so it draws down from zero |
| All three clearing accounts monotonic, only `TRANSFER_CLEARING` flat | **F2** — no settlement event exists |
| `FEE_INCOME` and `INTEREST_EXPENSE` on their normal sides | Those two paths are correct as written |

**Regression check after Block A′:** re-run the query above. Success looks like every `gl_net`
sign agreeing with its `normal_side`, and the clearing accounts oscillating around zero across
successive runs rather than climbing.

---

*Review date: July 2026. Reviewed against `main` at the commit containing `sim/simulator.py`
(425 lines). Appendix C measurements taken from a live session on the same commit.*
