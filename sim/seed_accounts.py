"""
Foundation seed: generate customers and accounts, write to the bank's Postgres.
Run ONCE. Truly random each run (no fixed seed). Idempotent-ish: it appends,
so re-running adds more customers unless you truncate first (see notes below).
"""
import json
import random
import psycopg

# --- config: the seed scale (these become UI-overridable defaults later) ---
N_CUSTOMERS  = 250
BRANCHES     = ["MUM-01", "MUM-02", "DEL-01", "BLR-01", "CHN-01"]
SEGMENTS     = ["RETAIL", "RETAIL", "RETAIL", "PREMIER", "PRIVATE"]  # weighted toward RETAIL
RISK         = ["LOW", "LOW", "MEDIUM", "HIGH"]
FIRST_NAMES  = ["Ada", "Alan", "Grace", "Linus", "Ken", "Dennis", "Barbara",
                "Katherine", "Margaret", "Tim", "Radia", "Vint", "Leslie", "Hedy"]
LAST_NAMES   = ["Lovelace", "Turing", "Hopper", "Torvalds", "Thompson", "Ritchie",
                "Liskov", "Johnson", "Hamilton", "Berners-Lee", "Perlman", "Cerf"]
CURRENCIES   = ["USD", "INR", "EUR", "GBP"]

# account-type mix (~55/30/15) via a weighted pool
TYPE_POOL = (["CHECKING"] * 55) + (["SAVINGS"] * 30) + (["CREDIT"] * 15)

def rand_kyc():
    return json.dumps({"status": "VERIFIED", "pep_flag": random.random() < 0.03})

def rand_address(branch):
    city = {"MUM": "Mumbai", "DEL": "Delhi", "BLR": "Bengaluru", "CHN": "Chennai"}[branch[:3]]
    return json.dumps({"city": city, "country": "IN", "branch": branch})

def main():
    # connect to the bank DB. host 'localhost' + the mapped port works from the
    # host machine; inside a container we'd use host 'postgres'. See notes.
    conn = psycopg.connect(
        host="localhost", port=5432,
        dbname="ledger", user="ledger", password="ledger",
    )
    conn.autocommit = False
    cur = conn.cursor()

    # find the current max ids so re-runs don't collide on primary keys
    cur.execute("SELECT COALESCE(MAX(customer_id), 0) FROM ledger.customers;")
    cust_id = cur.fetchone()[0]
    cur.execute("SELECT COALESCE(MAX(account_id), 1000) FROM ledger.accounts;")
    acct_id = cur.fetchone()[0]

    n_accounts = 0
    for _ in range(N_CUSTOMERS):
        cust_id += 1
        branch = random.choice(BRANCHES)
        full_name = f"{random.choice(FIRST_NAMES)} {random.choice(LAST_NAMES)}"
        email = f"user{cust_id}@example.com"
        cur.execute(
            """INSERT INTO ledger.customers
               (customer_id, full_name, email, segment, risk_rating, kyc, address)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (cust_id, full_name, email,
             random.choice(SEGMENTS), random.choice(RISK),
             rand_kyc(), rand_address(branch)),
        )

        # 1-3 accounts per customer
        for _ in range(random.randint(1, 3)):
            acct_id += 1
            n_accounts += 1
            atype = random.choice(TYPE_POOL)
            currency = random.choice(CURRENCIES)
            if atype == "CREDIT":
                opening = 0.00
                available = round(random.uniform(1000, 5000), 2)  # credit available
                credit_limit = available
                overdraft = 0.00
            else:
                opening = round(random.uniform(200, 8000), 2)
                available = opening
                credit_limit = 0.00
                overdraft = round(random.choice([0, 0, 0, 500, 1000]), 2)
            cur.execute(
                """INSERT INTO ledger.accounts
                   (account_id, customer_id, account_type, currency,
                    balance, available_balance, overdraft_limit, credit_limit,
                    interest_rate, status, metadata)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (acct_id, cust_id, atype, currency,
                 opening, available, overdraft, credit_limit,
                 round(random.uniform(0.0, 4.5), 4), "ACTIVE",
                 json.dumps({"branch": branch, "tier": "standard"})),
            )

    conn.commit()
    cur.close()
    conn.close()
    print(f"Seeded {N_CUSTOMERS} customers and {n_accounts} accounts.")

if __name__ == "__main__":
    main()