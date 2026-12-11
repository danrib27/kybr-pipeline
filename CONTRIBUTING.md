# Contributing

## Setup

1. Install [uv](https://docs.astral.sh/uv/). It reads the Python
   version (3.12) from `.python-version`.
2. Install the dependencies, dev tools included:

   ```sh
   uv sync
   ```

3. Copy `.env.example` to `.env` and fill in the variables.
4. Start the local S3 (RustFS) if you don't want to upload to AWS:

   ```sh
   make up
   ```

   Then set `AWS_ENDPOINT_URL=http://localhost:9000` and the RustFS
   keys as `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in `.env`.
   The web console is at <http://localhost:9001>.

## AWS infrastructure

The AWS side lives in `infra/` as Terraform (1.10 or newer), in two
stacks. It needs credentials of an admin, not the pipeline's.

Bucket names are unique across AWS. If a bucket with the name of the
state or the data bucket already exists outside Terraform, delete it,
or bring it in with an `import` block, before the first `apply`.

1. Once per account, create the bucket that holds the Terraform state.
   Its own state stays local, in `infra/bootstrap/`:

   ```sh
   terraform -chdir=infra/bootstrap init
   terraform -chdir=infra/bootstrap apply
   ```

2. Create the data bucket, the Glue databases, the Athena workgroup
   and the pipeline's IAM user and policy:

   ```sh
   terraform -chdir=infra init
   terraform -chdir=infra apply
   ```

3. Create an access key for the `kybr-pipeline` user and put it in
   `.env`. It is made outside Terraform so the secret never lands in
   the state:

   ```sh
   aws iam create-access-key --user-name kybr-pipeline
   ```

4. Create the bronze tables, one per file of each data set, in the
   `bronze` database:

   ```sh
   make run ARGS="setup"
   ```

   Run it again after a table is added to `schemas` in `config.yaml`.
   A table that already exists is left as it is, so a column added to
   or changed in `config.yaml` does not reach it. If the database is
   missing, the command fails and says so: apply step 2 first.

5. Load the raw zips into the bronze tables, after `ingest` put them
   in `raw/`:

   ```sh
   make run ARGS="load monthly -l compras -i 202402 -f 202404"
   make run ARGS="load snapshot -l ceis"
   ```

   Each run replaces the rows of its reference (`_ref`), so loading a
   month again does not duplicate it. `load snapshot` takes the latest
   day in `raw/`, or the one given with `-r YYYYMMDD`. Every CSV of the
   zip is typed before the first write, so a file that does not match
   `config.yaml` (another header, a value of another type) fails the
   load with nothing written. A missing table fails naming `setup`, and
   a table that differs from `config.yaml` fails too (see
   [When the schema check fails](#when-the-schema-check-fails)).

   That covers the validation, not the writes: the tables of a data
   set are written one by one, with no transaction across them, so a
   failure while writing (a network error) can leave some tables with
   the new load and others with the old one. Load the reference again
   to repair it.

   `--batch-id` sets `_batch_id`, as the `run_id` of an Airflow run;
   each load gets a new UUID when it is not given.

The region is the `region` variable (`us-east-1` by default). The
backend in `infra/terraform.tf` cannot read variables, so a new region
also goes there, in `infra/bootstrap` and in `glue.region` of
`config.yaml`, where the pipeline finds the Glue catalog.

`terraform destroy` refuses to delete a data bucket that has objects.
To rebuild everything, apply `force_destroy` first, which also deletes
the data:

```sh
terraform -chdir=infra apply -var force_destroy=true
terraform -chdir=infra destroy -var force_destroy=true
```

Before a pull request, run `terraform fmt -recursive infra` and
`terraform validate` in each stack. CI runs both on every pull
request, without AWS credentials.

### When the schema check fails

Before reading the zip, `load` compares each bronze table of the data
set with its schema in `config.yaml`, audit columns included. If any
differs, the load fails with nothing written, listing per table each
column that is missing in the table, not in `config.yaml` or of
another type. The order of the columns is not compared, since PyIceberg
writes by name. The table is never changed: decide which side is right.

- **`config.yaml` is wrong** (a typo, an edit that was not meant to
  reach the tables): fix `config.yaml` and load again.
- **The table must change** (the source added a column, a type was
  wrong): evolve the table on purpose, by hand, with PyIceberg's
  `update_schema()`, in a reviewed change, then make `config.yaml`
  match it. Record a decision in `docs/decisions.md` when it changes
  what the bronze layer holds. A bronze table can be dropped and
  recreated with `setup` only while its data can be loaded again from
  the raw zips.

Iceberg only widens types in place (`int` to `long`, `float` to
`double`, a decimal to a greater precision with the same scale). Any
other change, such as `decimal(18,2)` to `decimal(18,4)`, means a new
column or a new table.

## Everyday commands

| Command | What it does |
| --- | --- |
| `make` / `make help` | lists these commands |
| `make run ARGS="..."` | runs the `kybr-pipeline` CLI with the variables in `.env` and the arguments in `ARGS` |
| `make test` | runs the whole pytest suite |
| `make lint` | checks the code with Ruff |
| `make format` | applies Ruff's fixes and formats the code |
| `make up` / `make down` | starts / stops the services in `docker-compose.yml` |
| `make explore` | installs Jupyter and Polars and strips notebook outputs on `git add` |

The CLI needs a subcommand, so `make run` takes it in `ARGS`. For
example, to ingest `compras` from 2024-02 to 2024-04 and load it into
bronze:

```sh
make run ARGS="ingest monthly -l compras -i 202402 -f 202404"
make run ARGS="load monthly -l compras -i 202402 -f 202404"
```

Dependencies are added with `uv add <package>` (or `uv add --dev`),
never with `pip`.

## Workflow

1. Branch from `main` as `<type>/<name>`, where the type is the
   Conventional Commits one: `feature/` (for `feat`), `fix/`, `build/`,
   `chore/` or `docs/`. For example, `docs/5-fix-broken-links`.
2. Write the code with type hints and Google-style docstrings, in lines
   of at most 79 columns. Use f-strings, except in logging calls,
   which take `%s` arguments (Ruff G004). Each module in
   `src/kybr_pipeline/` has its own `tests/test_<module>.py`.
3. Run `make lint` and `make test` before committing.
4. Record the change in `CHANGELOG.md`, and update `README.md` when what
   the project does or how it is used changes.
5. Bump the version, following
   [Semantic Versioning](https://semver.org/): `major` for a breaking
   change, `minor` for a new feature, `patch` for a fix or docs.

   ```sh
   uv version --bump minor
   ```

   It updates `pyproject.toml` and `uv.lock`. Then turn
   `## [Unreleased]` in `CHANGELOG.md` into
   `## [<version>] - <YYYY-MM-DD>`, leaving an empty `## [Unreleased]`
   above it.
6. Commit with [Conventional Commits](https://www.conventionalcommits.org/)
   and open a pull request. CI runs the lint and the tests on it, and
   fails if the version is not greater than the one on `main` or has no
   section in `CHANGELOG.md`.

## Good practices

### Test data

Tests and local runs ingest a small sample, never the whole history:

- **Monthly data sets** (`compras`, `licitacoes`): at most three
  months. The sample is 2024-02 to 2024-04, the same months for both,
  so they can be joined, and the months profiled in the
  [data dictionary](docs/data/README.md):

  ```sh
  make run ARGS="ingest monthly -l compras -i 202402 -f 202404"
  make run ARGS="ingest monthly -l licitacoes -i 202402 -f 202404"
  ```

- **Daily data sets** (`ceis`, `cnep`): only one snapshot.
- **The CNPJ registry** (`cnpj`): only the release of 2024-04, the
  last month of the monthly sample, so they can be joined. Each release
  is the whole registry, so one is enough. It is about 6 GB to
  download and upload, and `TMP_DIR` needs 2.5 GB free:

  ```sh
  make run ARGS="ingest release -l cnpj -r 202404"
  ```
- Ingest one endpoint at a time. The Portal da Transparência sits
  behind a firewall that answers many requests in a row with a CAPTCHA
  (HTTP 405) for some minutes.
- The portal publishes the monthly files months late, and a month not
  published yet answers HTTP 403.

### What to test

Test the project's own logic and decisions, not Python or its
libraries: a test that `strptime` rejects 31 February, or that Polars
fails to cast `"1,5"` to an integer, only checks the library. Where the
code wraps a library's behaviour, such as turning a Polars error into
`SourceFormatError`, one test of the wrapping is enough.

### Notebooks

Data exploration lives in Jupyter notebooks in `notebooks/`, with the
`explore` dependency group (Jupyter and Polars). Run once per clone:

```sh
make explore
```

It installs the group and sets up the `nbstrip` git filter, which
`.gitattributes` applies to every `.ipynb`: `git add` stores the
notebook without its outputs, while the file on disk keeps them. The
outputs hold samples of the data, which stays out of git. CI fails a
pull request with a notebook that has outputs.

What a notebook finds about a data set goes into its page of the
[data dictionary](docs/data/README.md).

### Architecture decision records

A published ADR in [`docs/decisions.md`](docs/decisions.md) is never
changed or removed, except for small fixes (typos, links, wording) that
keep its original meaning. A new or reversed decision gets a new ADR,
which amends or supersedes the old one, and the old ADR only gets its
status updated, as in "Accepted; amended by ADR-002".
