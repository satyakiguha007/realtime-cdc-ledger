# Real-Time CDC Ledger

A self-hosted, end-to-end change-data-capture pipeline: a PostgreSQL banking ledger whose
inserts, updates, and deletes are captured from the write-ahead log and streamed, seconds
later, into an ACID lakehouse with full history.

```
PostgreSQL  ──▶  Debezium  ──▶  Redpanda  ──▶  Spark Structured  ──▶  Delta Lake
(source of       (reads the      (topics,        Streaming             (bronze / silver,
 truth, WAL)      WAL, emits      offsets,        (readStream,          ACID, time travel)
                  change          per-key         foreachBatch
                  envelopes)      ordering)       + MERGE)
```

Everything runs locally under Docker Compose on a single small cloud server — free of
managed services, deliberately: the broker's log segments, consumer offsets, and the
change envelope itself are all directly observable instead of hidden behind an API.

## Why this exists

This project teaches the **motion half** of data engineering — the part a file-based
pipeline never exercises:

| A file-based lakehouse taught | This project teaches |
|---|---|
| bronze / silver / gold layering | **log-based capture** — reading a database's WAL |
| schema inference | schema travels **with** the data |
| MERGE, data-quality gates | the **change envelope**: before / after / op / tombstone |
| file discovery | **broker mechanics**: topics, partitions, offsets, groups |
| append-only inserts | **updates & deletes as first-class events** |

It is the sibling of a retail lakehouse project (bronze/silver/gold over file ingestion);
the learning goals barely overlap by design.

## The domain

A **double-entry banking ledger** — chosen because CDC's whole reason to exist is updates
and deletes, and a ledger produces them naturally:

- Transactions live a `PENDING → POSTED → REVERSED / EXPIRED` lifecycle (update-heavy)
- Ledger entries are immutable and insert-only — reversals append compensating entries
- Customer erasure (GDPR) and account closure provide genuine hard deletes — the
  tombstone lesson
- Balances are never primitive truth: they are projections of an ordered stream of
  balanced entries, which is exactly the tension a CDC pipeline has to carry faithfully

## Stack

| Stage | Tool | Why |
|---|---|---|
| Source | PostgreSQL 16 | first-class logical replication; rich types (`NUMERIC`, `JSONB`, `UUID`) that each exercise real capture behaviour |
| Capture | Debezium 3.4 (Kafka Connect) | the open-source standard for log-based CDC; emits the before/after/op envelope |
| Broker | Redpanda | Kafka-identical API, single binary, no JVM/ZooKeeper; built-in schema registry; swappable for Kafka with zero code change |
| Processing | Spark 3.5.1 Structured Streaming | `readStream` from the broker; `foreachBatch` + `MERGE` branching on the op code |
| Sink | Delta Lake 3.2 | ACID tables, time travel, full history + current state queryable side by side |

## Status

**Stage 2 complete — the full five-stage chain is proven end to end** on a smoke-test
table: events written to Postgres are captured off the WAL, land on a Redpanda topic as
Debezium envelopes (`c`/`u`/`d` + tombstone all verified), and are streamed by Spark into
a bronze Delta table, replayable from offset 0.

### Roadmap

- [x] Stage 1 — capture + broker: Postgres → Debezium → Redpanda, envelope anatomy verified
- [x] Stage 2 — processing + sink: Spark streaming job landing raw envelopes in bronze Delta
- [ ] Five-table ledger schema (`customers`, `accounts`, `chart_of_accounts`, `transactions`, `ledger_entries`) with `REPLICA IDENTITY FULL`
- [ ] Silver layer: decimal re-casting, JSONB re-inflation, `MERGE` on op code (upserts + deletes)
- [ ] Workload simulator: Poisson arrivals, speed control, realistic transaction mix — doubles as a quirks lab (duplicates, out-of-order, schema drift)
- [ ] Gold layer: balance-over-time, point-in-time queries, three-balance reconciliation

## Repository layout

```
.
├── docker-compose.yml        # the whole stack: postgres, connect, redpanda, console, spark
├── init.sql                  # source database bootstrap
├── smoke-connector.json      # Debezium connector registration (smoke test)
├── spark/
│   └── jobs/
│       ├── bronze_smoke.py   # streaming job: topic → bronze Delta (raw envelopes)
│       └── read_bronze.py    # batch read-back: bronze table as queryable rows
└── .vscode/
    └── tasks.json            # one-keystroke runs of the jobs above
```

## Running it

```bash
docker compose up -d          # start the stack
# register the Debezium connector (once):
curl -X POST -H "Content-Type: application/json" \
     --data @smoke-connector.json http://localhost:8083/connectors
```

Then submit the bronze job (or use the VS Code task `bronze: run streaming job`):

```bash
docker exec -it spark /opt/spark/bin/spark-submit \
  --master local[*] --driver-memory 1g \
  --packages org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.1,io.delta:delta-spark_2.12:3.2.0 \
  /opt/jobs/bronze_smoke.py
```

Insert/update/delete rows in Postgres and watch them land in
`/data/bronze/smoke_test` as change events, in order, deletes included.

## Key design decisions

- **Two-sided ledger, one movement per row** — every entry carries two mandatory FKs
  (customer leg + GL leg), so balanced pairs are guaranteed by construction
- **Zero nullable structural columns** — GL accounts live in their own table; limit
  columns are `NOT NULL` with `0` meaning "not applicable"
- **Awkward types ride the wire as strings** — `NUMERIC` as exact decimal strings,
  `JSONB` as escaped text; both reconstructed to real types in silver (no float money)
- **`REPLICA IDENTITY FULL`** on every captured table, so the envelope's *before* image
  is the whole row, not just the key
- **Local-first** — free, breakable, transparent; lifting to managed Kafka/Databricks
  later is a config change, not a rewrite

## License

MIT
