"""
S1 workload engine (commit 2): core Poisson loop + full type mix.
Single-account ops (deposit, withdrawal, card purchase + lifecycle, reversal),
two-account transfers (routed through TRANSFER_CLEARING), and periodic
interest/fee sweeps. Reads live state from the bank's Postgres, writes
faithful double-entry. Run from host, foreground. Ctrl+C to stop.
"""
import json
import random
import signal
import time
import uuid
from datetime import datetime, timezone

import psycopg

# ---- control surface (these become UI-overridable defaults in S2) ----
ARRIVAL_RATE  = 30      # events per virtual hour
SPEED_FACTOR  = 120     # virtual seconds per real second (1 virt hour = 30 real sec)
TYPE_WEIGHTS  = {       # weighted mix of what happens
    "CARD_PURCHASE": 45,
    "DEPOSIT":       18,
    "WITHDRAWAL":    18,
    "TRANSFER":      14,
    "REVERSAL":       5,
}
HOT_FRACTION  = 0.15    # 15% of accounts get most of the activity
EXPIRY_RATE   = 0.10    # 10% of card auths expire instead of posting
SETTLE_MIN_S  = 2       # min real seconds a PENDING waits before resolving
SETTLE_MAX_S  = 8       # max
SWEEP_EVERY_S = 20      # real seconds between periodic interest/fee sweeps

DB = dict(host="localhost", port=5432, dbname="ledger", user="ledger", password="ledger")

# ---- in-memory run-state (NOT banking truth; rebuilt from Postgres on start) ----
pending = []            # scheduled resolutions: (due_real_ts, txn_id, account_id, amount)
accounts_cache = []     # list of (account_id, account_type) — which accounts exist
hot_accounts = []       # the subset that gets extra weight
running = True


def now_utc():
    return datetime.now(timezone.utc)


def load_accounts(conn):
    """Rebuild the account list from Postgres — the sim knows nothing a priori."""
    with conn.cursor() as cur:
        cur.execute("SELECT account_id, account_type FROM ledger.accounts WHERE status='ACTIVE';")
        return cur.fetchall()


def pick_account():
    """Weighted pick: hot accounts chosen far more often, so partitions fill unevenly."""
    if hot_accounts and random.random() < 0.7:
        return random.choice(hot_accounts)
    return random.choice(accounts_cache)


def read_balance(conn, account_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT balance, available_balance, account_type, credit_limit "
            "FROM ledger.accounts WHERE account_id=%s;", (account_id,))
        return cur.fetchone()


def write_ledger_pair(cur, txn_id, cust_acct, gl_acct, direction, amount, ts, entry_type="POSTING"):
    """One balanced entry naming the customer leg."""
    cur.execute(
        """INSERT INTO ledger.ledger_entries
           (entry_id, txn_id, customer_account_id, gl_account_id,
            direction, amount, currency, entry_type, posted_at)
           VALUES (%s,%s,%s,%s,%s,%s,'USD',%s,%s)""",
        (str(uuid.uuid4()), txn_id, cust_acct, gl_acct,
         direction, amount, entry_type, ts))


# ---------- single-account operations ----------

def op_deposit(conn, acct):
    account_id, _ = acct
    amount = round(random.uniform(20, 2000), 2)
    txn_id = str(uuid.uuid4())
    ts = now_utc()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, value_date, posted_at)
               VALUES (%s,%s,%s,'USD','CREDIT','DEPOSIT','MOBILE','POSTED',
                       CURRENT_DATE,%s)""",
            (txn_id, account_id, amount, ts))
        cur.execute(
            "UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
            " updated_at=%s WHERE account_id=%s",
            (amount, amount, ts, account_id))
        write_ledger_pair(cur, txn_id, account_id, "DEPOSIT_SUSPENSE", "CREDIT", amount, ts)
    conn.commit()
    print(f"  DEPOSIT    acct {account_id}  +{amount:>8.2f}  POSTED")


def op_withdrawal(conn, acct):
    account_id, _ = acct
    bal = read_balance(conn, account_id)
    if bal is None:
        return
    balance, available, atype, climit = bal
    amount = round(random.uniform(20, 800), 2)
    if amount > float(available):
        print(f"  WITHDRAWAL acct {account_id}  {amount:>8.2f}  DECLINED (avail {available})")
        return
    txn_id = str(uuid.uuid4())
    ts = now_utc()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, value_date, posted_at)
               VALUES (%s,%s,%s,'USD','DEBIT','WITHDRAWAL','ATM','POSTED',
                       CURRENT_DATE,%s)""",
            (txn_id, account_id, amount, ts))
        cur.execute(
            "UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
            " updated_at=%s WHERE account_id=%s",
            (amount, amount, ts, account_id))
        write_ledger_pair(cur, txn_id, account_id, "WITHDRAWAL_CLEARING", "DEBIT", amount, ts)
    conn.commit()
    print(f"  WITHDRAWAL acct {account_id}  -{amount:>8.2f}  POSTED")


def op_card_purchase(conn, acct):
    """Born PENDING; scheduled to POST or EXPIRE later. The lifecycle centerpiece."""
    account_id, _ = acct
    bal = read_balance(conn, account_id)
    if bal is None:
        return
    balance, available, atype, climit = bal
    amount = round(random.uniform(5, 300), 2)
    if amount > float(available):
        print(f"  PURCHASE   acct {account_id}  {amount:>8.2f}  DECLINED (avail {available})")
        return
    txn_id = str(uuid.uuid4())
    ts = now_utc()
    merchant = json.dumps({"name": random.choice(
        ["Blue Bottle", "Tesco", "Shell", "Amazon", "Uber"]),
        "mcc": "5812", "city": "Mumbai"})
    with conn.cursor() as cur:
        # PENDING insert: money reserved (available drops), balance unchanged, no ledger
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, merchant, value_date)
               VALUES (%s,%s,%s,'USD','DEBIT','WITHDRAWAL','POS','PENDING',%s,
                       CURRENT_DATE)""",
            (txn_id, account_id, amount, merchant))
        cur.execute(
            "UPDATE ledger.accounts SET available_balance=available_balance-%s,"
            " updated_at=%s WHERE account_id=%s",
            (amount, ts, account_id))
    conn.commit()
    due = time.time() + random.uniform(SETTLE_MIN_S, SETTLE_MAX_S)
    pending.append((due, txn_id, account_id, amount))
    print(f"  PURCHASE   acct {account_id}  {amount:>8.2f}  PENDING (hold)")


def resolve_pending(conn, txn_id, account_id, amount):
    """Called when a PENDING is due: POST it (write ledger) or EXPIRE it (release hold)."""
    ts = now_utc()
    if random.random() < EXPIRY_RATE:
        with conn.cursor() as cur:
            cur.execute("UPDATE ledger.transactions SET status='EXPIRED' WHERE txn_id=%s", (txn_id,))
            cur.execute(
                "UPDATE ledger.accounts SET available_balance=available_balance+%s,"
                " updated_at=%s WHERE account_id=%s", (amount, ts, account_id))
        conn.commit()
        print(f"    ↳ acct {account_id}  {amount:>8.2f}  EXPIRED (hold released)")
    else:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ledger.transactions SET status='POSTED', posted_at=%s WHERE txn_id=%s",
                (ts, txn_id))
            cur.execute(
                "UPDATE ledger.accounts SET balance=balance-%s, updated_at=%s WHERE account_id=%s",
                (amount, ts, account_id))
            write_ledger_pair(cur, txn_id, account_id, "CASH_CLEARING", "DEBIT", amount, ts)
        conn.commit()
        print(f"    ↳ acct {account_id}  {amount:>8.2f}  POSTED (ledger written)")


def op_reversal(conn, acct):
    """Reverse a random POSTED card purchase: append compensating pair, restore balance."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT txn_id, account_id, amount FROM ledger.transactions "
            "WHERE status='POSTED' AND type='WITHDRAWAL' AND channel='POS' "
            "ORDER BY random() LIMIT 1;")
        row = cur.fetchone()
    if row is None:
        return
    orig_txn, account_id, amount = row
    ts = now_utc()
    rev_txn = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, value_date, posted_at)
               VALUES (%s,%s,%s,'USD','CREDIT','REVERSAL','POS','REVERSED',
                       CURRENT_DATE,%s)""",
            (rev_txn, account_id, amount, ts))
        cur.execute(
            "UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
            " updated_at=%s WHERE account_id=%s", (amount, amount, ts, account_id))
        # compensating pair = original flipped: CREDIT customer / DEBIT CASH_CLEARING
        write_ledger_pair(cur, rev_txn, account_id, "CASH_CLEARING", "CREDIT", amount, ts,
                          entry_type="REVERSAL")
    conn.commit()
    print(f"  REVERSAL   acct {account_id}  +{amount:>8.2f}  (reversed {orig_txn[:8]})")


# ---------- two-account operation ----------

def op_transfer(conn, acct):
    """Customer-to-customer transfer, routed through TRANSFER_CLEARING (two pairs)."""
    src_id, _ = acct
    dst = pick_account()
    while dst[0] == src_id:
        dst = pick_account()
    dst_id = dst[0]

    bal = read_balance(conn, src_id)
    if bal is None:
        return
    balance, available, atype, climit = bal
    amount = round(random.uniform(50, 1000), 2)
    if amount > float(available):
        print(f"  TRANSFER   {src_id}->{dst_id}  {amount:>8.2f}  DECLINED (avail {available})")
        return

    ts = now_utc()
    out_txn = str(uuid.uuid4())   # leg 1: source -> clearing
    in_txn = str(uuid.uuid4())    # leg 2: clearing -> destination
    with conn.cursor() as cur:
        # leg 1: debit the source customer, credit clearing
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, value_date, posted_at)
               VALUES (%s,%s,%s,'USD','DEBIT','TRANSFER','ACH','POSTED',
                       CURRENT_DATE,%s)""",
            (out_txn, src_id, amount, ts))
        cur.execute(
            "UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
            " updated_at=%s WHERE account_id=%s", (amount, amount, ts, src_id))
        write_ledger_pair(cur, out_txn, src_id, "TRANSFER_CLEARING", "DEBIT", amount, ts)

        # leg 2: credit the destination customer, debit clearing
        cur.execute(
            """INSERT INTO ledger.transactions
               (txn_id, account_id, amount, currency, direction, type, channel,
                status, value_date, posted_at)
               VALUES (%s,%s,%s,'USD','CREDIT','TRANSFER','ACH','POSTED',
                       CURRENT_DATE,%s)""",
            (in_txn, dst_id, amount, ts))
        cur.execute(
            "UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
            " updated_at=%s WHERE account_id=%s", (amount, amount, ts, dst_id))
        write_ledger_pair(cur, in_txn, dst_id, "TRANSFER_CLEARING", "CREDIT", amount, ts)
    conn.commit()
    print(f"  TRANSFER   {src_id}->{dst_id}  {amount:>8.2f}  POSTED (2 legs)")


# ---------- periodic sweeps (time-driven, system transactions, born POSTED) ----------

def sweep_interest(conn):
    """Post interest to a sample of SAVINGS accounts."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT account_id, balance, interest_rate FROM ledger.accounts "
            "WHERE account_type='SAVINGS' AND status='ACTIVE' AND balance > 0 "
            "ORDER BY random() LIMIT 10;")
        rows = cur.fetchall()
    ts = now_utc()
    for account_id, balance, rate in rows:
        interest = round(float(balance) * float(rate) / 100.0 / 12.0, 2)
        if interest < 0.01:
            continue
        txn_id = str(uuid.uuid4())
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','CREDIT','INTEREST','SYSTEM','POSTED',
                           CURRENT_DATE,%s)""",
                (txn_id, account_id, interest, ts))
            cur.execute(
                "UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
                " updated_at=%s WHERE account_id=%s", (interest, interest, ts, account_id))
            # interest paid TO customer: DEBIT interest-expense (bank's cost), CREDIT customer
            write_ledger_pair(cur, txn_id, account_id, "INTEREST_EXPENSE", "CREDIT", interest, ts)
        conn.commit()
    if rows:
        print(f"  * INTEREST sweep: {len(rows)} savings accounts")


def sweep_fees(conn):
    """Charge a maintenance fee to a sample of CHECKING accounts."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT account_id, available_balance FROM ledger.accounts "
            "WHERE account_type='CHECKING' AND status='ACTIVE' "
            "ORDER BY random() LIMIT 10;")
        rows = cur.fetchall()
    ts = now_utc()
    fee = 5.00
    for account_id, available in rows:
        if float(available) < fee:
            continue
        txn_id = str(uuid.uuid4())
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','DEBIT','FEE','SYSTEM','POSTED',
                           CURRENT_DATE,%s)""",
                (txn_id, account_id, fee, ts))
            cur.execute(
                "UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
                " updated_at=%s WHERE account_id=%s", (fee, fee, ts, account_id))
            # fee charged: DEBIT customer, CREDIT fee-income (bank's revenue)
            write_ledger_pair(cur, txn_id, account_id, "FEE_INCOME", "DEBIT", fee, ts)
        conn.commit()
    if rows:
        print(f"  * FEE sweep: charged {len(rows)} checking accounts")


# ---------- dispatch ----------

OPS = {
    "DEPOSIT": op_deposit,
    "WITHDRAWAL": op_withdrawal,
    "CARD_PURCHASE": op_card_purchase,
    "TRANSFER": op_transfer,
    "REVERSAL": op_reversal,
}


def weighted_op():
    types = list(TYPE_WEIGHTS.keys())
    weights = list(TYPE_WEIGHTS.values())
    return random.choices(types, weights=weights, k=1)[0]


def stop(signum, frame):
    global running
    running = False
    print("\nstopping...")


def main():
    global accounts_cache, hot_accounts
    signal.signal(signal.SIGINT, stop)
    conn = psycopg.connect(**DB)

    accounts_cache = load_accounts(conn)
    n_hot = max(1, int(len(accounts_cache) * HOT_FRACTION))
    hot_accounts = random.sample(accounts_cache, n_hot)
    print(f"loaded {len(accounts_cache)} accounts, {len(hot_accounts)} hot. "
          f"arrival={ARRIVAL_RATE}/vhr  speed={SPEED_FACTOR}x  (Ctrl+C to stop)\n")

    mean_gap = (3600.0 / ARRIVAL_RATE) / SPEED_FACTOR
    last_sweep = time.time()

    while running:
        # 1) resolve any due PENDINGs first
        now = time.time()
        due = [p for p in pending if p[0] <= now]
        for p in due:
            resolve_pending(conn, p[1], p[2], p[3])
            pending.remove(p)

        # 2) periodic interest/fee sweeps (time-driven, not event-driven)
        if time.time() - last_sweep > SWEEP_EVERY_S:
            sweep_interest(conn)
            sweep_fees(conn)
            last_sweep = time.time()

        # 3) Poisson wait, then fire one event
        gap = random.expovariate(1.0 / mean_gap)
        time.sleep(min(gap, 2.0))
        if not running:
            break
        op_name = weighted_op()
        acct = pick_account()
        try:
            OPS[op_name](conn, acct)
        except Exception as e:
            conn.rollback()
            print(f"  ! {op_name} failed: {e}")

    conn.close()
    print("stopped.")


if __name__ == "__main__":
    main()