"""
sim/simulator.py — S2a: the controllable Simulator.

Same verified double-entry logic as engine.py (commit 2), restructured so a
caller (a CLI driver now, FastAPI later) can start / stop / pause it, read live
stats, and change the workload knobs WHILE it runs.

The Poisson loop runs on its own background thread with its OWN psycopg
connection (a connection is not safe to share across threads). Every knob lives
on self.cfg and is read fresh each pass, so an edit takes effect immediately.
"""
import json
import random
import threading
import time
import uuid
from collections import deque, Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone

import psycopg

DB = dict(host="localhost", port=5432, dbname="ledger", user="ledger", password="ledger")
HOT_PICK_PROB = 0.7   # how often a fired event targets a hot account


# ---- the live-adjustable control surface ----
@dataclass
class SimConfig:
    arrival_rate:  float = 30.0    # events per virtual hour
    speed_factor:  float = 120.0   # virtual seconds per real second
    hot_fraction:  float = 0.15    # share of accounts that are "hot" (applied at start)
    expiry_rate:   float = 0.10    # share of card auths that expire instead of posting
    settle_min_s:  float = 2.0     # min real seconds a PENDING waits before resolving
    settle_max_s:  float = 8.0     # max
    sweep_every_s: float = 20.0    # real seconds between interest/fee sweeps
    fee_amount:    float = 5.00    # maintenance fee per swept checking account
    type_weights:  dict = field(default_factory=lambda: {
        "CARD_PURCHASE": 45, "DEPOSIT": 18, "WITHDRAWAL": 18,
        "TRANSFER": 14, "REVERSAL": 5,
    })


class Simulator:
    _ALLOWED = {"arrival_rate", "speed_factor", "hot_fraction", "expiry_rate",
                "settle_min_s", "settle_max_s", "sweep_every_s", "fee_amount",
                "type_weights"}

    def __init__(self, db=None, verbose=True):
        self.db = db or DB
        self.verbose = verbose
        self.cfg = SimConfig()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread = None
        self.conn = None
        self.pending = []            # (due_real_ts, txn_id, account_id, amount)
        self.accounts_cache = []
        self.hot_accounts = []
        self.recent = deque(maxlen=200)
        self._reset_stats()
        self.OPS = {
            "DEPOSIT": self._op_deposit,
            "WITHDRAWAL": self._op_withdrawal,
            "CARD_PURCHASE": self._op_card_purchase,
            "TRANSFER": self._op_transfer,
            "REVERSAL": self._op_reversal,
        }

    # ---------- lifecycle ----------

    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._paused.clear()
        self.pending = []
        self._reset_stats()
        self._thread = threading.Thread(target=self._run, daemon=True, name="sim-loop")
        self._thread.start()
        return True

    def pause(self):  self._paused.set()
    def resume(self): self._paused.clear()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        return True

    def state(self):
        if self._thread is None or not self._thread.is_alive():
            return "stopped"
        return "paused" if self._paused.is_set() else "running"

    # ---------- config + stats (the UI surface) ----------

    def update_config(self, **kw):
        applied = {}
        with self._lock:
            for k, v in kw.items():
                if k in self._ALLOWED:
                    setattr(self.cfg, k, v)
                    applied[k] = v
        return applied

    def get_config(self):
        return asdict(self.cfg)

    def get_stats(self):
        with self._lock:
            s = dict(self.stats)
            s["by_type"] = dict(self.stats["by_type"])
        s["pending_now"] = len(self.pending)
        s["state"] = self.state()
        s["uptime_s"] = round(time.time() - s["started_at"], 1) if s["started_at"] else 0.0
        return s

    def get_recent(self, n=30):
        return list(self.recent)[-n:]

    def _reset_stats(self):
        with self._lock:
            self.stats = {"events": 0, "posted": 0, "declined": 0, "expired": 0,
                          "reversed": 0, "errors": 0, "pending_now": 0,
                          "accounts": 0, "hot": 0, "started_at": None,
                          "by_type": Counter()}

    def _emit(self, line, **bumps):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            self.recent.append(f"{ts}  {line}")
            for k, v in bumps.items():
                if k == "kind":
                    self.stats["by_type"][v] += 1
                else:
                    self.stats[k] = self.stats.get(k, 0) + v
        if self.verbose:
            print(line)

    # ---------- helpers (unchanged logic) ----------

    def _now(self): return datetime.now(timezone.utc)

    def _load_accounts(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT account_id, account_type FROM ledger.accounts WHERE status='ACTIVE';")
            return cur.fetchall()

    def _pick_account(self):
        if self.hot_accounts and random.random() < HOT_PICK_PROB:
            return random.choice(self.hot_accounts)
        return random.choice(self.accounts_cache)

    def _read_balance(self, account_id):
        with self.conn.cursor() as cur:
            cur.execute("SELECT balance, available_balance, account_type, credit_limit "
                        "FROM ledger.accounts WHERE account_id=%s;", (account_id,))
            return cur.fetchone()

    def _write_ledger_pair(self, cur, txn_id, cust_acct, gl_acct, direction, amount, ts,
                           entry_type="POSTING"):
        cur.execute(
            """INSERT INTO ledger.ledger_entries
               (entry_id, txn_id, customer_account_id, gl_account_id,
                direction, amount, currency, entry_type, posted_at)
               VALUES (%s,%s,%s,%s,%s,%s,'USD',%s,%s)""",
            (str(uuid.uuid4()), txn_id, cust_acct, gl_acct, direction, amount, entry_type, ts))

    # ---------- single-account operations ----------

    def _op_deposit(self, acct):
        account_id, _ = acct
        amount = round(random.uniform(20, 2000), 2)
        txn_id = str(uuid.uuid4()); ts = self._now()
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','CREDIT','DEPOSIT','MOBILE','POSTED',
                           CURRENT_DATE,%s)""", (txn_id, account_id, amount, ts))
            cur.execute("UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, amount, ts, account_id))
            self._write_ledger_pair(cur, txn_id, account_id, "DEPOSIT_SUSPENSE", "CREDIT", amount, ts)
        self.conn.commit()
        self._emit(f"  DEPOSIT    acct {account_id}  +{amount:>8.2f}  POSTED", kind="DEPOSIT", posted=1)

    def _op_withdrawal(self, acct):
        account_id, _ = acct
        bal = self._read_balance(account_id)
        if bal is None: return
        balance, available, atype, climit = bal
        amount = round(random.uniform(20, 800), 2)
        if amount > float(available):
            self._emit(f"  WITHDRAWAL acct {account_id}  {amount:>8.2f}  DECLINED (avail {available})", declined=1)
            return
        txn_id = str(uuid.uuid4()); ts = self._now()
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','DEBIT','WITHDRAWAL','ATM','POSTED',
                           CURRENT_DATE,%s)""", (txn_id, account_id, amount, ts))
            cur.execute("UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, amount, ts, account_id))
            self._write_ledger_pair(cur, txn_id, account_id, "WITHDRAWAL_CLEARING", "DEBIT", amount, ts)
        self.conn.commit()
        self._emit(f"  WITHDRAWAL acct {account_id}  -{amount:>8.2f}  POSTED", kind="WITHDRAWAL", posted=1)

    def _op_card_purchase(self, acct):
        account_id, _ = acct
        bal = self._read_balance(account_id)
        if bal is None: return
        balance, available, atype, climit = bal
        amount = round(random.uniform(5, 300), 2)
        if amount > float(available):
            self._emit(f"  PURCHASE   acct {account_id}  {amount:>8.2f}  DECLINED (avail {available})", declined=1)
            return
        txn_id = str(uuid.uuid4()); ts = self._now()
        merchant = json.dumps({"name": random.choice(["Blue Bottle", "Tesco", "Shell", "Amazon", "Uber"]),
                               "mcc": "5812", "city": "Mumbai"})
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, merchant, value_date)
                   VALUES (%s,%s,%s,'USD','DEBIT','WITHDRAWAL','POS','PENDING',%s,
                           CURRENT_DATE)""", (txn_id, account_id, amount, merchant))
            cur.execute("UPDATE ledger.accounts SET available_balance=available_balance-%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, ts, account_id))
        self.conn.commit()
        due = time.time() + random.uniform(self.cfg.settle_min_s, self.cfg.settle_max_s)
        self.pending.append((due, txn_id, account_id, amount))
        self._emit(f"  PURCHASE   acct {account_id}  {amount:>8.2f}  PENDING (hold)", kind="CARD_PURCHASE")

    def _resolve_pending(self, txn_id, account_id, amount):
        ts = self._now()
        if random.random() < self.cfg.expiry_rate:
            with self.conn.cursor() as cur:
                cur.execute("UPDATE ledger.transactions SET status='EXPIRED' WHERE txn_id=%s", (txn_id,))
                cur.execute("UPDATE ledger.accounts SET available_balance=available_balance+%s,"
                            " updated_at=%s WHERE account_id=%s", (amount, ts, account_id))
            self.conn.commit()
            self._emit(f"    \u21b3 acct {account_id}  {amount:>8.2f}  EXPIRED (hold released)", expired=1)
        else:
            with self.conn.cursor() as cur:
                cur.execute("UPDATE ledger.transactions SET status='POSTED', posted_at=%s WHERE txn_id=%s",
                            (ts, txn_id))
                cur.execute("UPDATE ledger.accounts SET balance=balance-%s, updated_at=%s WHERE account_id=%s",
                            (amount, ts, account_id))
                self._write_ledger_pair(cur, txn_id, account_id, "CASH_CLEARING", "DEBIT", amount, ts)
            self.conn.commit()
            self._emit(f"    \u21b3 acct {account_id}  {amount:>8.2f}  POSTED (ledger written)", posted=1)

    def _op_reversal(self, acct):
        with self.conn.cursor() as cur:
            cur.execute("SELECT txn_id, account_id, amount FROM ledger.transactions "
                        "WHERE status='POSTED' AND type='WITHDRAWAL' AND channel='POS' "
                        "ORDER BY random() LIMIT 1;")
            row = cur.fetchone()
        if row is None: return
        orig_txn, account_id, amount = row
        ts = self._now(); rev_txn = str(uuid.uuid4())
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','CREDIT','REVERSAL','POS','REVERSED',
                           CURRENT_DATE,%s)""", (rev_txn, account_id, amount, ts))
            cur.execute("UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, amount, ts, account_id))
            self._write_ledger_pair(cur, rev_txn, account_id, "CASH_CLEARING", "CREDIT", amount, ts,
                                    entry_type="REVERSAL")
        self.conn.commit()
        self._emit(f"  REVERSAL   acct {account_id}  +{amount:>8.2f}  (reversed {orig_txn[:8]})",
                   kind="REVERSAL", reversed=1)

    # ---------- two-account operation ----------

    def _op_transfer(self, acct):
        src_id, _ = acct
        dst = self._pick_account()
        while dst[0] == src_id:
            dst = self._pick_account()
        dst_id = dst[0]
        bal = self._read_balance(src_id)
        if bal is None: return
        balance, available, atype, climit = bal
        amount = round(random.uniform(50, 1000), 2)
        if amount > float(available):
            self._emit(f"  TRANSFER   {src_id}->{dst_id}  {amount:>8.2f}  DECLINED (avail {available})", declined=1)
            return
        ts = self._now()
        out_txn = str(uuid.uuid4()); in_txn = str(uuid.uuid4())
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','DEBIT','TRANSFER','ACH','POSTED',
                           CURRENT_DATE,%s)""", (out_txn, src_id, amount, ts))
            cur.execute("UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, amount, ts, src_id))
            self._write_ledger_pair(cur, out_txn, src_id, "TRANSFER_CLEARING", "DEBIT", amount, ts)
            cur.execute(
                """INSERT INTO ledger.transactions
                   (txn_id, account_id, amount, currency, direction, type, channel,
                    status, value_date, posted_at)
                   VALUES (%s,%s,%s,'USD','CREDIT','TRANSFER','ACH','POSTED',
                           CURRENT_DATE,%s)""", (in_txn, dst_id, amount, ts))
            cur.execute("UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
                        " updated_at=%s WHERE account_id=%s", (amount, amount, ts, dst_id))
            self._write_ledger_pair(cur, in_txn, dst_id, "TRANSFER_CLEARING", "CREDIT", amount, ts)
        self.conn.commit()
        self._emit(f"  TRANSFER   {src_id}->{dst_id}  {amount:>8.2f}  POSTED (2 legs)",
                   kind="TRANSFER", posted=2)

    # ---------- periodic sweeps ----------

    def _sweep_interest(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT account_id, balance, interest_rate FROM ledger.accounts "
                        "WHERE account_type='SAVINGS' AND status='ACTIVE' AND balance > 0 "
                        "ORDER BY random() LIMIT 10;")
            rows = cur.fetchall()
        ts = self._now(); n = 0
        for account_id, balance, rate in rows:
            interest = round(float(balance) * float(rate) / 100.0 / 12.0, 2)
            if interest < 0.01: continue
            txn_id = str(uuid.uuid4())
            with self.conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO ledger.transactions
                       (txn_id, account_id, amount, currency, direction, type, channel,
                        status, value_date, posted_at)
                       VALUES (%s,%s,%s,'USD','CREDIT','INTEREST','SYSTEM','POSTED',
                               CURRENT_DATE,%s)""", (txn_id, account_id, interest, ts))
                cur.execute("UPDATE ledger.accounts SET balance=balance+%s, available_balance=available_balance+%s,"
                            " updated_at=%s WHERE account_id=%s", (interest, interest, ts, account_id))
                self._write_ledger_pair(cur, txn_id, account_id, "INTEREST_EXPENSE", "CREDIT", interest, ts)
            self.conn.commit(); n += 1
        if n:
            with self._lock:
                self.stats["by_type"]["INTEREST"] += n
                self.stats["posted"] += n
            self._emit(f"  * INTEREST sweep: {n} savings accounts")

    def _sweep_fees(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT account_id, available_balance FROM ledger.accounts "
                        "WHERE account_type='CHECKING' AND status='ACTIVE' "
                        "ORDER BY random() LIMIT 10;")
            rows = cur.fetchall()
        ts = self._now(); fee = self.cfg.fee_amount; n = 0
        for account_id, available in rows:
            if float(available) < fee: continue
            txn_id = str(uuid.uuid4())
            with self.conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO ledger.transactions
                       (txn_id, account_id, amount, currency, direction, type, channel,
                        status, value_date, posted_at)
                       VALUES (%s,%s,%s,'USD','DEBIT','FEE','SYSTEM','POSTED',
                               CURRENT_DATE,%s)""", (txn_id, account_id, fee, ts))
                cur.execute("UPDATE ledger.accounts SET balance=balance-%s, available_balance=available_balance-%s,"
                            " updated_at=%s WHERE account_id=%s", (fee, fee, ts, account_id))
                self._write_ledger_pair(cur, txn_id, account_id, "FEE_INCOME", "DEBIT", fee, ts)
            self.conn.commit(); n += 1
        if n:
            with self._lock:
                self.stats["by_type"]["FEE"] += n
                self.stats["posted"] += n
            self._emit(f"  * FEE sweep: charged {n} checking accounts")

    # ---------- the loop ----------

    def _weighted_op(self):
        w = self.cfg.type_weights
        return random.choices(list(w.keys()), weights=list(w.values()), k=1)[0]

    def _run(self):
        self.conn = psycopg.connect(**self.db)
        self.accounts_cache = self._load_accounts()
        n_hot = max(1, int(len(self.accounts_cache) * self.cfg.hot_fraction))
        self.hot_accounts = random.sample(self.accounts_cache, n_hot)
        with self._lock:
            self.stats["accounts"] = len(self.accounts_cache)
            self.stats["hot"] = len(self.hot_accounts)
            self.stats["started_at"] = time.time()
        self._emit(f"loaded {len(self.accounts_cache)} accounts, {len(self.hot_accounts)} hot")
        last_sweep = time.time()

        while not self._stop.is_set():
            if self._paused.is_set():
                time.sleep(0.2)
                continue
            now = time.time()
            for p in [p for p in self.pending if p[0] <= now]:
                self._resolve_pending(p[1], p[2], p[3])
                self.pending.remove(p)
            if time.time() - last_sweep > self.cfg.sweep_every_s:
                self._sweep_interest()
                self._sweep_fees()
                last_sweep = time.time()
            mean_gap = (3600.0 / self.cfg.arrival_rate) / self.cfg.speed_factor  # read LIVE
            time.sleep(min(random.expovariate(1.0 / mean_gap), 2.0))
            if self._stop.is_set():
                break
            op_name = self._weighted_op()
            acct = self._pick_account()
            try:
                self.OPS[op_name](acct)
            except Exception as e:
                self.conn.rollback()
                self._emit(f"  ! {op_name} failed: {e}", errors=1)
            with self._lock:
                self.stats["events"] += 1

        self.conn.close()
        self._emit("stopped.")