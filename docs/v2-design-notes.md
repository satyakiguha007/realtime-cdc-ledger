# v2 Design Notes — Simulator & Ledger Model

**Status:** proposed, not implemented. v1 (current `main`) stays as-is and remains the
working, verified pipeline.

This document collects findings from a line-by-line design review of `sim/simulator.py`
against `ledger_schema.sql`, `sim/seed_gl.sql`, and the original design document. It
separates **defects** (the code does something the design didn't intend), **omissions**
(the design promised something the code doesn't do yet), and **model upgrades** (places
where the v1 model is a legitimate simplification of real banking that is worth outgrowing).

Nothing here is urgent. v1 produces a correct, balanced double-entry stream and proves the
full CDC chain end to end. These are the things to fix and build when the project moves
from *"the pipeline works"* to *"the pipeline carries a realistic bank."*

---

## Contents

- [1. Priority summary](#1-priority-summary)
- [2. Defects](#2-defects)
- [3. Omissions against the design doc](#3-omissions-against-the-design-doc)
- [4. Model upgrade: journal header + lines](#4-model-upgrade-journal-header--lines)
- [5. Model upgrade: control accounts and sub-ledger reconciliation](#5-model-upgrade-control-accounts-and-sub-ledger-reconciliation)
- [6. Model upgrade: recovery and the receivable path](#6-model-upgrade-recovery-and-the-receivable-path)
- [7. Realism gaps worth keeping as quirks-lab levers](#7-realism-gaps-worth-keeping-as-quirks-lab-levers)
- [8. Proposed v2 schema sketch](#8-proposed-v2-schema-sketch)
- [9. Suggested sequencing](#9-suggested-sequencing)
- [Appendix A — what real core banking systems do](#appendix-a--what-real-core-banking-systems-do)
- [Appendix B — sourcing note](#appendix-b--sourcing-note)

---

## 1. Priority summary

| # | Item | Kind | Effort | Downstream (CDC) value |
|---|---|---|---|---|
| D1 | Reversal leaves the original transaction `POSTED` | defect | XS | High — restores a missing `op=u` event |
| D2 | The same purchase can be reversed repeatedly | defect | XS | Medium — fixed for free by D1 |
| D3 | `DEPOSIT_SUSPENSE` classed `LIABILITY` but debited | defect | XS | Low — correctness of the GL dimension |
| O1 | No customer or account `DELETE`s | omission | S | **Highest** — the tombstone lesson is not generated at all |
| O2 | `customers` is never written after seed | omission | S | High — that topic is silent post-snapshot |
| O3 | `running_balance` never populated | omission | XS | Medium — gold layer's third balance is missing |
| O4 | Credit accounts behave like debit accounts | omission | S | Medium — the mirror-image lesson isn't demonstrated |
| M1 | Journal header + lines model | upgrade | L | High — correlation, N-leg events, groupable silver |
| M2 | Control accounts / sub-ledger reconciliation | upgrade | M | High — a real gold-layer control |
| M3 | Recovery path (receivable → write-off) | upgrade | M | Medium — new event classes |
| Q1 | Transfer legs commit together (clearing never non-zero) | realism | S | High as a *deliberate* quirks lever |

Legend: XS = minutes, S = under an hour, M = a session, L = a project stage.

---

## 2. Defects

### D1 — a reversal leaves the original transaction `POSTED`

**Design intent.** The lifecycle in the design document is
`PENDING → POSTED → REVERSED / EXPIRED`, with `REVERSED` reached by an **update to the
original row**. That update is one of the change events the pipeline exists to show.

**Current behaviour.** `_op_reversal` never touches the original. It inserts a *new*
transaction which is itself born with `status = 'REVERSED'`, and appends a compensating
ledger entry tagged `entry_type = 'REVERSAL'`.

**Consequence.** The `POSTED → REVERSED` transition never appears in the WAL. Debezium
never emits it. The state machine in the design doc has an arrow the data never travels.
Also, semantically, `status = 'REVERSED'` currently means *"this row is a reversal"*, not
*"this row was reversed"* — two different facts sharing one value.

**Proposed fix.**

```
1. UPDATE the original transaction  → status = 'REVERSED'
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

**Consequence.** Over a long run the same £120 purchase can be credited back to the
customer two or three times. The double-entry check does **not** catch this: each reversal
is an internally valid balanced pair, so `SUM(debits) = SUM(credits)` still holds. This is
a business-correctness bug hiding behind a passing accounting control — which is itself a
good teaching example for the gold layer.

**Fix.** Fixing D1 fixes this automatically: once the original is marked `REVERSED` it
stops matching the predicate. Optionally add an explicit guard (`reversed_by IS NULL`) for
belt and braces.

---

### D3 — `DEPOSIT_SUSPENSE` is classed as a liability but used as an asset

**Current seed.**

```sql
('DEPOSIT_SUSPENSE', 'Deposit Suspense', 'LIABILITY', 'CREDIT', 'SUSPENSE', true)
```

**Current usage.** `_op_deposit` credits the customer and debits `DEPOSIT_SUSPENSE`.
Debiting an account whose normal side is CREDIT drives it steadily negative for the whole
life of the simulation.

**Why it happened.** The account is standing in for the missing *asset* side of a deposit.
A real deposit is:

```
D  VAULT_CASH  /  RESERVES_AT_CENTRAL_BANK      (an asset the bank now holds)
C  customer account                             (a liability the bank now owes)
```

There is no representation of "what the bank physically holds" in the v1 model, so
`DEPOSIT_SUSPENSE` was pressed into that role. But a genuine suspense account is the
*exception* path — money arrived and the owner is unknown — not the normal deposit path.

**Proposed fix (pick one):**

- **Minimal:** reclassify to `ASSET / DEBIT`.
- **Better:** rename to `CASH_RECEIVED_CLEARING`, classed `ASSET / DEBIT`, and keep
  `DEPOSIT_SUSPENSE` as a genuine suspense account used only by a future
  "unidentified deposit" event type.

**Cross-check of the other GL accounts** (all correct today):

| GL account | Class | Normal side | Simulator uses | Verdict |
|---|---|---|---|---|
| `CASH_CLEARING` | ASSET | DEBIT | credited on purchase, debited on reversal | OK |
| `TRANSFER_CLEARING` | ASSET | DEBIT | debited + credited, nets to 0 | OK |
| `WITHDRAWAL_CLEARING` | ASSET | DEBIT | credited on withdrawal | OK |
| `FEE_INCOME` | INCOME | CREDIT | credited on fee | OK |
| `INTEREST_EXPENSE` | EXPENSE | DEBIT | debited on interest | OK |
| `DEPOSIT_SUSPENSE` | LIABILITY | CREDIT | **debited** on deposit | **D3** |
| `INTEREST_INCOME` | INCOME | CREDIT | never referenced | unused |
| `CARD_SETTLEMENT` | LIABILITY | CREDIT | never referenced | unused — see below |

**Related.** `CARD_SETTLEMENT` is arguably the *correct* counterparty for a card purchase:
once a purchase settles, the bank genuinely owes that money onward to the acquirer, which
is a liability. `CASH_CLEARING` is being used in its place. Worth swapping when the card
flow is next revisited.

`INTEREST_INCOME` would become live if the model ever charges interest on credit-card
balances — see O4.

---

## 3. Omissions against the design doc

### O1 — no `DELETE`s are generated (highest-value gap)

The design document assigns the delete/tombstone lesson explicitly to **entity lifecycles**:
a customer erased under GDPR, or an account closed. The simulator generates neither.

**Consequence.** `op = d` and Kafka tombstones never appear on the ledger topics. The
silver `MERGE`'s delete branch is never exercised by real workload — the whole reason the
five-table schema was designed the way it was.

**Proposed.** Two new low-frequency operations:

```
_op_close_account        pick an ACTIVE account with zero balance
                         → UPDATE status='CLOSED'          (soft close, op=u)
                         → later pass: DELETE the row      (op=d + tombstone)

_op_erase_customer       pick a customer whose accounts are all CLOSED
                         → DELETE customer row             (op=d + tombstone)
```

Both need care with foreign keys — a customer can't be deleted while accounts reference
them, and an account can't be deleted while transactions reference it. Options: only erase
customers with no remaining accounts, or add `ON DELETE` behaviour deliberately (which is
itself worth a discussion, since cascade deletes produce interesting multi-table WAL bursts).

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

**Consequence.** The gold-layer **three-balance reconciliation** — statement running
balance vs. account balance vs. sum of ledger entries — currently has only two of its three
inputs. The headline data-quality exercise of the project can't be run as designed.

**Proposed.** At every POST, write the account's post-movement balance into
`running_balance` on the transaction row, inside the same commit.

---

### O4 — credit accounts behave like debit accounts

The seed creates ~15% `CREDIT` accounts with `balance = 0` and
`available_balance = credit_limit`. But every operation treats balance identically: a
purchase decrements it.

**Design intent.** For a credit account, `balance` is money **owed**, so a purchase should
*increase* it, and available should be `credit_limit - balance`. The design doc calls this
the mirror-image lesson and notes the ledger entry is identical for both card types — only
the balance projection differs.

**Proposed.** Branch the balance update on `account_type` (which `_read_balance` already
returns and currently discards). The ledger side needs no change at all, which is precisely
the point the lesson is making.

Follow-on: once credit balances accrue, a monthly interest charge on credit balances
becomes natural — and that finally uses `INTEREST_INCOME`.

---

## 4. Model upgrade: journal header + lines

**This is the big one, and it subsumes several smaller problems.**

### The problem it solves

v1 writes one `ledger_entries` row per movement, with two mandatory foreign keys — a
customer leg and a GL leg. That guarantees balance by construction, which is elegant, but
it has two hard limits:

1. **Exactly two legs, always.** A card purchase with an FX markup and a fee is one
   business event with four legs. v1 cannot express it as one thing.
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
  source_system   ATM/CARDS/ACH       account_ref    1042  or  'CASH_CLEARING'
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

The two-mandatory-FK trick goes away, so balance is no longer guaranteed *structurally* —
it becomes a constraint the writer must honour and a check the pipeline must verify. That
is arguably more realistic and more interesting downstream, but it is a genuine trade of
safety for expressiveness, and should be a conscious decision rather than a drift.

### Migration note

`ledger_entries` can be kept as a **view** over `journal_line` for the transitional period,
so existing Spark jobs and reconciliation queries keep working while the writer is switched
over one operation at a time.

### Cheaper interim option

If the full journal model is too large a step, a single added column gets most of the
correlation benefit:

```sql
ALTER TABLE transactions ADD COLUMN transfer_group_id UUID;
```

Both transfer legs share one value. Sibling lookup becomes a query instead of a guess, and
silver gains something to group on. This unblocks transfer reversal without restructuring
the ledger. Recommended as the stepping stone.

---

## 5. Model upgrade: control accounts and sub-ledger reconciliation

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

**Proposed.** Add control accounts to `chart_of_accounts` (one per `account_type`), and add
a gold-layer job asserting that the sum of customer balances per type equals the control
account balance. This is a far more realistic and more interesting reconciliation than the
current single-account check, and it produces a genuine data-quality finding when the
pipeline is stressed with duplicates or out-of-order events.

**Also worth encoding:** a customer deposit is a **liability** to the bank — the balance is
money the bank owes. v1 doesn't model the bank's own balance sheet at all, which is why D3
happened.

---

## 6. Model upgrade: recovery and the receivable path

Relevant once transfer reversal exists. The governing principle:

> Double-entry is never broken to fix a problem. The imbalance **moves** — from clearing,
> into a receivable, and finally into a loss account. Every step stays balanced.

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

**Why this matters for the simulator.** A correct transfer reversal is not "write two
opposite legs." It is a **branch**:

```
  funds still present at the receiver  → clean reversal, both legs unwound
  funds already spent                  → receivable + a collections state machine
```

That second branch is a meaningful chunk of new business logic and new GL accounts, and it
is a fair reason transfer reversal was left out of v1.

For reference, the operational mechanisms real institutions use (US-centric): ACH reversal
entries within a limited banking-day window; card chargebacks through the network against
the merchant's acquirer; Regulation E placing fraud loss on the bank once reported in time.

---

## 7. Realism gaps worth keeping as quirks-lab levers

These are not defects. They are simplifications that become **teaching instruments** if
made switchable in the quirks lab (S4).

### Q1 — the clearing window is collapsed to zero

Both transfer legs currently commit in the same database transaction, milliseconds apart.
So `TRANSFER_CLEARING` is essentially never non-zero, and the reconciliation check passes
trivially.

Real ACH is a batch system: the sender is debited today, the receiver credited tomorrow
morning. The clearing account carries a live, fluctuating residual all day and returns to
zero only after settlement.

**Proposed lever:** `transfer_settlement_delay_s`. Set it above zero and the in-leg is
parked on the same pending list the card holds use. The clearing account becomes visibly
non-zero, the reconciliation becomes a real question ("is this residual in-flight, or
stuck?"), and the pipeline has to carry a genuinely open item across micro-batches.

### Other levers already scoped for S4

- emit a duplicate change event
- delay an event out of order
- push a mid-stream schema change

Q1 fits naturally alongside these and is arguably the most interesting of the four, because
it produces a *business-meaningful* anomaly rather than a purely mechanical one.

---

## 8. Proposed v2 schema sketch

Additive changes only, in dependency order. Nothing here drops a v1 column.

```sql
-- Interim correlation (do this first; unblocks transfer reversal cheaply)
ALTER TABLE ledger.transactions ADD COLUMN transfer_group_id UUID;
ALTER TABLE ledger.transactions ADD COLUMN reverses_txn_id   UUID
      REFERENCES ledger.transactions(txn_id);

-- O3: the missing third balance
--   (column already exists; this is a writer change, not a schema change)

-- D3: reclassify / rename
UPDATE ledger.chart_of_accounts
   SET account_class = 'ASSET', normal_side = 'DEBIT'
 WHERE gl_account_id = 'DEPOSIT_SUSPENSE';

-- M2: control accounts
INSERT INTO ledger.chart_of_accounts VALUES
  ('CTRL_CHECKING', 'Control — Checking', 'LIABILITY', 'CREDIT', 'CONTROL', true, …),
  ('CTRL_SAVINGS',  'Control — Savings',  'LIABILITY', 'CREDIT', 'CONTROL', true, …),
  ('CTRL_CREDIT',   'Control — Credit',   'ASSET',     'DEBIT',  'CONTROL', true, …);

-- M3: recovery path
INSERT INTO ledger.chart_of_accounts VALUES
  ('RECEIVABLES',      'Recoverable Claims', 'ASSET',   'DEBIT', 'RECOVERY', true, …),
  ('BAD_DEBT_EXPENSE', 'Bad Debt Expense',   'EXPENSE', 'DEBIT', 'EXPENSE',  true, …);

-- M1: the journal model (the large step)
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

**Reminder:** every new table needs `REPLICA IDENTITY FULL` and an entry in
`table.include.list` in `ledger-connector.json`, or it will not be captured.

---

## 9. Suggested sequencing

Grouped so each block is independently shippable and independently verifiable.

**Block A — cheap correctness (one session)**
D1, D2, D3, O3. Four small changes. Restores a missing change-event type, removes a
business-logic bug, fixes the GL dimension, and completes the three-balance reconciliation
inputs.

**Block B — the missing lesson (one session)**
O1, O2. Adds account closure, customer erasure, and customer updates. This is the highest
downstream value in the whole document: without it, `op = d` and tombstones are never
produced by real workload and the silver `MERGE`'s delete branch is dead code.

**Block C — correlation (one session)**
`transfer_group_id` + `reverses_txn_id`, then transfer reversal with the clean-path branch
only. Deliberately skips the recovery branch.

**Block D — the mirror image (one session)**
O4. Credit accounts behave as credit accounts. Ledger unchanged, which is the lesson.

**Block E — the journal model (a stage)**
M1. Header + lines, `ledger_entries` retained as a view during transition, writers migrated
one operation at a time.

**Block F — controls and recovery (a stage)**
M2 + M3. Control accounts, nightly sub-ledger reconciliation in gold, receivable and
write-off path.

**Block Q — quirks lab (parallel, any time after Block C)**
Q1 plus the three already-scoped levers.

---

## Appendix A — what real core banking systems do

Two structural differences from the v1 model, both already covered above but worth stating
in one place.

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

**Sub-ledger and control accounts.** Covered in section 5.

**On tracing money.** Worth recording because it came up during review, and because it
explains why correlation ids matter beyond convenience:

- *Within* one institution, tracing is nearly free — every posting carries a journal id,
  account, amount, timestamp, channel and upstream reference. AML transaction-monitoring
  systems run exactly these queries continuously, and records are retained for years by
  regulation.
- *Between* institutions, there is no query. Each bank holds one hop. The connective tissue
  lives in the **payment message** — ISO 20022 `pacs.008`, SWIFT MT103, NACHA records —
  carrying originator, beneficiary, and an end-to-end reference (SWIFT gpi's UETR exists so
  a payment can be followed across correspondent hops). Reconstruction across institutions
  is a legal and operational process, not a database one. This is exactly what "layering"
  in money laundering exploits.

The lesson for this project: a correlation id is not a convenience feature. It is the thing
that makes a chain of movements followable at all.

---

## Appendix B — sourcing note

Following the project's convention of labelling what is documented versus what is
estimated:

**Documented industry practice** — the journal-header/lines shape used by core banking
platforms; control accounts and sub-ledger reconciliation; customer deposits as a bank
liability; ACH reversal windows and card chargeback mechanics; Regulation E fraud liability;
ISO 20022 / SWIFT MT103 / UETR as the cross-institution correlation carrier; multi-year
record retention under the US Bank Secrecy Act.

**Review findings, specific to this codebase** — every item in sections 2 and 3; the
`DEPOSIT_SUSPENSE` misclassification and the `CARD_SETTLEMENT` substitution; the
observation that D1 causes D2; the assessment that transfer reversal is currently
unimplementable rather than merely unimplemented; the collapsed clearing window (Q1) and its
value as a quirks-lab lever.

**Estimates** — all effort sizings in section 1, and the block sequencing in section 9.

---

*Review date: July 2026. Reviewed against `main` at the commit containing
`sim/simulator.py` (425 lines).*
