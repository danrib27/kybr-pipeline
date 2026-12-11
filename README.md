# kybr-pipeline

**Supplier risk scoring lakehouse built on Brazilian public data.**

kybr-pipeline is a Know-Your-Business (KYB) pipeline: is an end-to-end data
platform that cross-references Brazil's federal company registry, public
procurement records and government sanction lists to flag high-risk government
suppliers.

## What it answers

- Is a company that just won a public contract currently sanctioned?
- Does it share partners with other suppliers of the same government agency?
- Was it incorporated only a few months before winning a high-value tender?

## Data sources

| Source | Dataset | Publisher |
| --- | --- | --- |
| Company registry | CNPJ open data (companies, establishments, partners) | Receita Federal |
| Public procurement | Tenders and contracts | Portal da Transparência (CGU) |
| Sanctions | CEIS (debarred companies) and CNEP (companies punished under the Anti-Corruption Law) | Portal da Transparência (CGU) |

## Tech stack

Today the code uses:

- **Python 3.12** with `requests` and `boto3`, managed with `uv`
- **AWS S3** for the raw zone, with **RustFS** as the local S3 in
  development
- **Polars** to type the raw CSVs, and **PyIceberg** to write them to
  **Apache Iceberg** bronze tables in the **AWS Glue** catalog
- **Terraform** for the AWS side: S3, Glue Data Catalog, Athena and
  IAM
- **Docker Compose** for the local services
- **GitHub Actions** running Ruff and pytest on every pull request

The tools still to come are in the [roadmap](#roadmap).

> **Status:** 🚧 work in progress. See the [roadmap](#roadmap) for what is
> already built.

## How a load is validated

`kybr-pipeline load` reads a raw zip from S3 and writes each of its
CSVs to a bronze Iceberg table. The bronze layer keeps the source as it
is: every column and every row of each CSV, only renamed and typed,
plus the audit columns. Choosing the columns and rows the project uses
is left to the silver layer, the dbt staging models
([#13](https://github.com/danrib27/kybr-pipeline/issues/13)), so a
column that seems useless today can be used later without reloading
the history.

So `config.yaml` describes each source in full: the columns each CSV
must have, and the columns and types of its bronze table. The
load checks both sides against it:

```text
CSV in the zip ──(1)── config.yaml ──(2)── bronze table in Glue
```

1. **The CSV against `config.yaml`** catches a change in the source: the
   portal renamed, added or dropped a column, or changed a value's
   format.
2. **The table against `config.yaml`** catches a change in
   `config.yaml` that the table did not follow. `setup` never changes
   a table that already exists, so a column added to `config.yaml` must
   also be added to the table by hand (see
   [CONTRIBUTING.md](CONTRIBUTING.md#when-the-schema-check-fails)).
   Without this check, a forgotten step either fails while writing,
   after the earlier tables were already written, or passes in silence:
   a column dropped from `config.yaml` but still in the table is just
   written as null.

The checks run in this order, all of them before the first write, so a
failure writes nothing. The tables are checked first, since that only
reads metadata from the catalog: a wrong `config.yaml` fails in seconds,
without reading the zip, even in a backfill of many months.

| Step | Check | Code | Error | Problem it catches |
| --- | --- | --- | --- | --- |
| (2) Tables exist | Each bronze table of the data set exists | `Pipeline.load` in [`__init__.py`](src/kybr_pipeline/__init__.py) | `MissingTableError` | `setup` was not run |
| (2) Schemas | Each table has the columns and types of `config.yaml`, audit columns included, in any order, since PyIceberg writes by name | `compare_schemas` in [utils.py](src/kybr_pipeline/utils.py), called by `Pipeline.load` | `SchemaMismatchError` | `config.yaml` changed and the table did not |
| Find the zip | Exactly one zip of the reference in `raw/` | `read_raw_file` in [transfer.py](src/kybr_pipeline/transfer.py) | `RawFileNotFoundError` | The reference was not ingested, or was ingested twice under different names |
| Open the zip | The zip has the CSV of each table | `read_zip` in [bronze.py](src/kybr_pipeline/bronze.py) | `SourceFormatError` | The portal renamed or dropped a file |
| (1) Header | The CSV has the columns of `config.yaml`, matched by name | `_check_header` in [bronze.py](src/kybr_pipeline/bronze.py) | `SourceFormatError` | The portal renamed, added or dropped a column |
| (1) Decimals | Each decimal has a comma and at most the scale's places | `_check_decimals` in [bronze.py](src/kybr_pipeline/bronze.py) | `SourceFormatError` | A value Polars would round in silence, as `1,23456` in a `decimal(18,4)` |
| (1) Types | Each value parses as its type, as a date from `dd/mm/yyyy` | `_parse`, called by `to_bronze`, in [bronze.py](src/kybr_pipeline/bronze.py) | `SourceFormatError` | The portal changed a value's format |

Passing every check makes the load all or nothing up to the writes, not
through them: the tables are written one by one, with no transaction
across them, so a failure while writing (a network error) is repaired
by loading the reference again
([ADR-006](docs/decisions.md#adr-006-unpartitioned-bronze-tables-overwritten-by-_ref)).

## The CNPJ registry

The Receita Federal publishes the registry in a public share,
<https://arquivos.receitafederal.gov.br/index.php/s/gn672Ad4CF8N6TK>,
folder `Dados/Cadastros/CNPJ/`, with one folder per month, as
`2026-11/`. Each release is the **whole registry**, not the changes of
its month. The releases of 2026-08 to 2026-11 came out between the 9th
and the 16th of their month; older ones stay in the share, back to
2023-05. Layout of the files:
<https://www.gov.br/receitafederal/dados/cnpj-metadados.pdf>.

```sh
make run ARGS="ingest release -l cnpj"            # the latest release
make run ARGS="ingest release -l cnpj -r 202404"  # a given one
```

Every file of the release goes to `raw/cnpj/<YYYYMM>_<file>`, as
`raw/cnpj/202611_Empresas0.zip`. The release of 2026-11, as measured
on 2026-12-05 (the sizes unzipped come from the central directory of
each zip):

| Files | Zips | Zipped | Unzipped |
| --- | --- | --- | --- |
| `Empresas0` to `9` (companies) | 10 | 1.40 GB | 5.55 GB |
| `Estabelecimentos0` to `9` (establishments) | 10 | 5.46 GB | 17.37 GB |
| `Socios0` to `9` (partners) | 10 | 0.70 GB | 2.93 GB |
| `Simples` (simplified tax regime) | 1 | 0.31 GB | 3.23 GB |
| `Cnaes`, `Motivos`, `Municipios`, `Naturezas`, `Paises`, `Qualificacoes` (code lookups) | 6 | < 1 MB | < 1 MB |
| **Release** | **37** | **7.87 GB** | **29.09 GB** |

A release is far larger than the portal files that
[ADR-004](docs/decisions.md#adr-004-one-processing-flow-on-aws-polars-for-bronze-athena-for-dbt)
sized the pipeline for, but the ingest holds no more than one zip:

- **Disk:** the files are downloaded and uploaded one at a time, each
  removed before the next, so `TMP_DIR` needs room for the largest,
  `Estabelecimentos0.zip`, 2.32 GB.
- **Uploads:** boto3's `upload_file` sends a file over 8 MB as a
  multipart upload, in parallel parts, and aborts the parts of an
  upload that fails. Those of one stopped by a crash are aborted by the
  bucket's lifecycle rule after 7 days (`infra/s3.tf`).
- **Time:** bound by the Receita's server, about 1.5 MB/s. On
  2026-12-05 the 30 zips of `Empresas`, `Estabelecimentos` and
  `Socios` took 70 minutes for 2024-04 (6.09 GB) and 86 minutes for
  2026-11 (7.56 GB); the other 7 files add about 0.3 GB.

## Roadmap

### Done

- [x] Ingestion of the Portal da Transparência data sets into the `raw/`
  zone on S3: monthly ones (`compras`, `licitacoes`) by a range of
  months, and the daily snapshots (`ceis`, `cnep`) with a fallback to
  yesterday
- [x] Retries with exponential backoff for transient HTTP errors
  ([#3](https://github.com/danrib27/kybr-pipeline/issues/3))
- [x] Progress logs for each download and upload
  ([#4](https://github.com/danrib27/kybr-pipeline/issues/4))
- [x] CI with lint and tests on every pull request
- [x] A test sample of every data set in the `raw/` zone: one quarter
  of the monthly ones and one snapshot of the daily ones
  ([#7](https://github.com/danrib27/kybr-pipeline/issues/7))
- [x] The AWS side (S3, Glue, Athena and IAM) provisioned with
  **Terraform**
  ([#9](https://github.com/danrib27/kybr-pipeline/issues/9))
- [x] A [data dictionary](docs/data/README.md) for each data set
  ([#10](https://github.com/danrib27/kybr-pipeline/issues/10))
- [x] Load the raw zips with **Polars** into **Apache Iceberg** bronze
  tables, cataloged in **AWS Glue**, reloading a reference without
  duplicating its rows
  ([#11](https://github.com/danrib27/kybr-pipeline/issues/11))
- [x] Ingestion of the monthly release of the CNPJ registry from
  Receita Federal into the `raw/` zone
  ([#12](https://github.com/danrib27/kybr-pipeline/issues/12))

### Next

- [ ] Load the CNPJ registry into bronze by streaming
  ([#39](https://github.com/danrib27/kybr-pipeline/issues/39))
- [ ] Build the staging, intermediate and supplier risk mart with
  **dbt** on Athena
  ([#13](https://github.com/danrib27/kybr-pipeline/issues/13))
- [ ] Run the pipeline as **Airflow** DAGs
  ([#14](https://github.com/danrib27/kybr-pipeline/issues/14))
- [ ] Data quality checks and LGPD notes
  ([#15](https://github.com/danrib27/kybr-pipeline/issues/15))

## Deploying to production

The pipeline is meant to run as Airflow DAGs
([#14](https://github.com/danrib27/kybr-pipeline/issues/14)) in Docker
on a local machine, while the data and the queries live on AWS (S3,
Glue and Athena). The DAGs depend on nothing local, so in production
the same files run on a managed Airflow such as
[Amazon MWAA](https://aws.amazon.com/managed-workflows-for-apache-airflow/)
or Astronomer:

1. Upload the DAGs and a `requirements.txt` with `kybr-pipeline` to the
   S3 bucket of the MWAA environment.
2. Give the environment's execution role access to the data bucket,
   Glue and Athena.
3. Set the variables in `.env` as Airflow variables or in AWS Secrets
   Manager.

**Limitation:** with the local Airflow, schedules only run while it is
up. A month missed while it was down is caught up with
`airflow backfill create`. MWAA removes the limitation, at a fixed cost
of about US$ 365/month, which is why it is not used here
([ADR-002](docs/decisions.md#adr-002-orchestrate-with-airflow-instead-of-dagster)).

The design decisions are recorded in the
[architecture decision records](docs/decisions.md).
