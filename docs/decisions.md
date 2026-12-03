# Architecture Decision Records

A published ADR is never changed or removed, except for small fixes
(typos, links, wording) that keep its original meaning. A new or
reversed decision gets a new ADR, which amends or supersedes the old
one; the old ADR only gets its status updated.

## ADR-001: Replace staging/archive tables with Iceberg and partition-aware orchestration

- **Status:** Accepted; the orchestrator is amended by ADR-002, the
  audit columns by ADR-005, the bronze overwrite by ADR-006
- **Date:** 2026-11-01

### Context

A common pattern in Hive-based data lakes processes each batch in four steps:
ingest raw files, load them into a temporary Hive external table, transform
with dbt, then move the temporary data into an archive table to record what has
been processed.

The staging and archive tables exist because Hive tables have no
transactions, no history and no notion of which data was already processed.
Batch tracking has to be implemented by hand.

### Decision

Use a three-step flow instead:

1. **Ingestion:** store original files, immutable, in the `raw/` zone on S3.
2. **Bronze:** load each raw partition into a permanent Apache Iceberg table,
   overwriting the partition on reprocessing and adding audit columns
   (`_ingested_at`, `_source_file`, `_batch_id`).
3. **dbt:** incremental models read new data from bronze and build facts and
   dimensions.

Processed-batch tracking comes from Dagster's per-partition materialization
history, row-level lineage from the audit columns, and rollback from Iceberg
snapshots.

### Alternatives considered

- **Staging + archive tables (Hive pattern):** proven, but adds an extra step
  and custom code to maintain for guarantees the table format now provides.
- **Delta Lake instead of Iceberg:** similar capabilities; Iceberg chosen for
  its engine-agnostic design and native support in AWS Glue and Athena.

### Consequences

- ✅ Fewer pipeline steps and less custom code.
- ✅ Idempotent reprocessing: rerunning a partition overwrites it.
- ✅ Trivial backfills through Dagster partitions.
- ✅ Point-in-time queries via Iceberg time travel.
- ⚠️ Requires understanding Iceberg snapshot management (expiring old
  snapshots to control storage costs).

## ADR-002: Orchestrate with Airflow instead of Dagster

- **Status:** Accepted; the bronze overwrite is amended by ADR-006
- **Date:** 2026-11-07
- **Amends:** ADR-001

### Context

ADR-001 relied on Dagster's per-partition materialization history to
track processed batches and on Dagster partitions for backfills.

Dagster was replaced for two reasons:

- Apache Airflow is widely used in the market: it is the orchestrator
  most data teams run, so the pipeline shows the skill most data
  engineering roles ask for.
- The author uses Airflow every day, so the DAGs follow patterns
  already proven in production, with no new tool to learn.

### Decision

Orchestrate the pipeline with Apache Airflow 3. Each DAG run covers one
data interval (a month for `compras` and `licitacoes`, a day for `ceis`
and `cnep`), so processed-batch tracking comes from the DAG run history
and backfills from `airflow backfill create` over a date range. The
rest of ADR-001 holds: immutable files in `raw/`, Iceberg in bronze and
incremental dbt models.

Airflow runs locally in Docker, while the data and the queries live on
AWS (S3, Glue and Athena). The DAGs depend on nothing local, so they
are portable to MWAA or Astronomer.

### Alternatives considered

- **Dagster:** asset-based, with lineage between data assets built in,
  which Airflow lacks; less common in the job market and in managed
  cloud offerings.
- **Amazon MWAA:** the same Airflow, managed by AWS, but with a fixed
  cost of about US$ 365/month for the smallest environment, too much
  for a project that runs a few times a month.
- **AWS Step Functions:** AWS-native and pay per use, but with no
  built-in backfill or notion of a data interval; both would have to be
  written by hand.

### Consequences

- ✅ Idempotent reruns still come from overwriting the Iceberg
  partition of each data interval.
- ✅ No fixed orchestration cost: the local Airflow costs nothing.
- ⚠️ Airflow tracks task runs, not data assets: lineage between tables
  comes from dbt, not from the orchestrator.
- ⚠️ Schedules only run while the local Airflow is up; a missed run is
  caught up by a backfill.

## ADR-003: Use RustFS as the local S3

- **Status:** Accepted
- **Date:** 2026-11-07

### Context

Development and tests need an S3-compatible service on the local
machine, so the pipeline can run without an AWS account and without
paying for requests. The code talks to S3 through `boto3`, so any
service that implements the S3 API works by setting
`AWS_ENDPOINT_URL`.

### Decision

Run [RustFS](https://rustfs.com/) in `docker-compose.yml` as the local
S3, with one bucket holding the `raw/`, `bronze/` and `gold/`
prefixes, the same layout as on AWS.

### Alternatives considered

- **MinIO:** the usual choice, but its community edition was archived
  and no longer gets releases or images.
- **LocalStack:** emulates S3 and other AWS services, but its images
  now require an auth token, even for local use.

### Consequences

- ✅ The same code runs against RustFS and AWS; only the variables in
  `.env` change.
- ✅ No account, token or cost for local runs.
- ⚠️ RustFS is younger than MinIO; S3 features beyond objects and
  buckets may behave differently from AWS.

## ADR-004: One processing flow on AWS: Polars for bronze, Athena for dbt

- **Status:** Accepted
- **Date:** 2026-11-14

### Context

The bronze layer reads the raw zips and writes Iceberg tables, and dbt
builds the staging, intermediate and mart models on top of them. The
data sets are small: monthly files of a few megabytes and daily
snapshots, which fit in the memory of one machine.

Each SQL engine has its own dialect. If dbt ran on one engine in
development and another in production, a model could pass locally and
fail in production.

### Decision

Keep a single processing flow, on AWS:

- **Polars** does the bronze transformations, in single-machine Python
  jobs that write the Iceberg tables on S3.
- **Athena** is the only SQL engine for dbt (`dbt-athena`), with a
  `dev` and a `prod` target that write to separate Glue databases.
- **DuckDB** is only for ad-hoc exploration of the files and tables,
  outside the pipeline; no model or job depends on it.

### Alternatives considered

- **Apache Spark (EMR, Glue jobs or Databricks):** scales to data that
  does not fit one machine, but needs a cluster, its startup time and
  cost, and JVM tooling, for a volume that fits one machine.
- **dbt-duckdb for local development:** fast and free to run, but a
  second engine with another SQL dialect, so models could pass locally
  and fail on Athena.

### Consequences

- ✅ The models are developed and tested on the engine that runs them
  in production.
- ✅ Less infrastructure: the bronze jobs run in the Airflow worker or
  on a laptop, with no cluster to provision.
- ⚠️ Developing the dbt models needs AWS credentials and network
  access, and each run pays for the data Athena scans.
- ⚠️ If the volume outgrows one machine, the bronze jobs need to move
  to a distributed engine; the Iceberg tables stay as they are.

## ADR-005: Add `_ref` to the bronze audit columns

- **Status:** Accepted
- **Date:** 2026-11-29
- **Amends:** ADR-001

### Context

ADR-001 gives every bronze table three audit columns: `_ingested_at`,
`_source_file` and `_batch_id`. It names them but sets no types.

Each raw file covers one reference: a month (`YYYYMM`) for `compras`
and `licitacoes`, a day (`YYYYMMDD`) for `ceis` and `cnep`. It is the
data interval of the DAG run (ADR-002) and the unit that reprocessing
overwrites (ADR-001). No source column gives it for every data set:
the month cut is `Data Publicação DOU` in `compras` and
`Data Resultado Compra` in `licitacoes`, and the snapshots have no
such column. The reference is only in the name of the file.

A month is never final: the portal keeps adding amendments to old
months (see `docs/data/compras.md`), and a month can be loaded into
bronze again, from the same zip, long after it was downloaded. How
current a row is comes from when its file was downloaded, not from
when it was loaded.

### Decision

Add a fourth audit column, `_ref`, the reference of the file the row
came from, as the pipeline received it (`202403`, `20261119`).

The audit columns, last in every bronze table, have these Iceberg
types:

| Column | Type | Content |
| --- | --- | --- |
| `_ingested_at` | `timestamptz` | when the raw file was downloaded into `raw/`, the ingestion step of ADR-001, in UTC |
| `_source_file` | `string` | the raw file the row came from |
| `_batch_id` | `string` | the load the row belongs to |
| `_ref` | `string` | the reference of the file: `YYYYMM` or `YYYYMMDD` |

### Alternatives considered

- **Parse the reference out of `_source_file`:** no extra column, but
  every query and every overwrite would depend on the file naming of
  the portal, which differs between data sets.
- **`_ref` as a `date`:** typed and sortable, but a month would need
  an invented day (`2024-03-01`), and a monthly and a daily reference
  would look alike.
- **`_ingested_at` as the time of the load into bronze:** known
  without reading the raw zone, but a month loaded again from an old
  zip would look current.

### Consequences

- ✅ Overwriting or deleting the rows of one reference is a filter on
  one column, the same in every table.
- ✅ The reference of a row is visible in queries, without knowing the
  file names.
- ⚠️ `_ref` has two formats, by cadence; comparing references only
  makes sense within one data set.

## ADR-006: Unpartitioned bronze tables, overwritten by `_ref`

- **Status:** Accepted
- **Date:** 2026-12-02
- **Amends:** ADR-001, ADR-002

### Context

ADR-001 and ADR-002 reprocess a batch by overwriting its Iceberg
partition. The bronze tables are small: a month of `compras` is about
10 MB of CSV across its four files, a month of `licitacoes` about
60 MB, and a snapshot of `ceis` about 34 MB (see `docs/data/`). A
partition per month or per day would split each table into files of
a few megabytes or less, which slows every query down with more
files and metadata to read, for no pruning that the volume needs.

ADR-005 gives every row `_ref`, the reference of its file, so the rows
of a batch can be found without a partition.

### Decision

Create the bronze tables with no partition, and load each reference
with an Iceberg overwrite filtered on `_ref`
(`overwrite_filter=EqualTo("_ref", ref)` in PyIceberg): in one commit,
it deletes the rows of the reference and appends the new ones. A
reference loaded again replaces its earlier load, from the same zip or
a newer one.

The snapshots (`ceis`, `cnep`) follow the same rule: each day loaded
is kept under its `_ref`, and a query reads the latest one.

### Alternatives considered

- **A partition on `_ref`, or on the month of a date column:** the
  overwrite would replace whole files, but at this volume every
  partition would hold one small file, and the pruning saves little.
  Iceberg can add the partition later (partition evolution) without
  rewriting the data written so far.
- **Append only, deduplicated in dbt:** the simplest write, but every
  reload would grow the table and every model would need to pick the
  latest load of each reference.

### Consequences

- ✅ Reloading a reference is idempotent, the same in every table.
- ✅ Few, larger files per table, cheaper for Athena to plan and scan.
- ⚠️ The overwrite reads the table's metadata to find the files that
  hold the reference, and rewrites those that also hold other ones; a
  cost that grows with the table, small at the volume of `docs/data/`.
- ⚠️ Each table commits on its own: PyIceberg has no transaction
  across tables, so a load that fails while writing the third of the
  four `compras` tables leaves the first two with the new reference.
  Reloading the reference repairs it, since the overwrite is
  idempotent.
- ⚠️ The snapshot tables grow by a full copy of the list for each day
  loaded; old days can be deleted, by `_ref`, if that grows too much.
- ⚠️ Revisit if a table outgrows a few GB, adding a partition on
  `_ref` or on the month of a date column.
