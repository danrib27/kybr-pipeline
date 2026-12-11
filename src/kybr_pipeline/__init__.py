import logging
import time
import uuid
import warnings
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self

import humanfriendly
import requests
from pyiceberg.catalog import Catalog, load_catalog
from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError
from pyiceberg.expressions import EqualTo

from kybr_pipeline import configs
from kybr_pipeline.bronze import Audit, read_zip, to_arrow, to_bronze
from kybr_pipeline.transfer import (
    download_file,
    list_folder,
    read_raw_file,
    upload_2_s3,
)
from kybr_pipeline.utils import compare_schemas, to_iceberg_schema

logger = logging.getLogger(__name__)


class MissingDatabaseError(RuntimeError):
    """The Glue database of the bronze tables does not exist."""


class MissingTableError(RuntimeError):
    """A bronze table does not exist."""


class ReleaseNotFoundError(LookupError):
    """The Receita's share has no release of a data set, or not this one."""


class SchemaMismatchError(RuntimeError):
    """A bronze table differs from its schema in `config.yaml`."""


def glue_catalog() -> Catalog:
    """Build the Glue catalog of the bronze tables from config.yaml.

    So no `.pyiceberg.yaml` has to be found in the working or home
    directory.

    Returns:
        The catalog, in the region of `glue.region`.
    """
    return load_catalog(
        "default", **{"type": "glue", "glue.region": configs.GLUE_REGION}
    )


class Pipeline:
    """Pipeline that downloads the source data and loads it.

    The settings come from `kybr_pipeline.configs`.
    """

    def ingest_portal_file(self, endpoint: str, ref: str) -> None:
        """Download one open data set and upload it to S3.

        The file goes to its own temporary directory inside `TMP_DIR`,
        removed at the end, so runs in parallel don't touch each other's
        files.

        Logs one INFO line per reference with the URL, the file name and
        size, the S3 object and the elapsed time.

        Args:
            endpoint: The open data set, one of `configs.MONTHLY_ENDPOINTS`
                or `configs.SNAPSHOT_ENDPOINTS`.
            ref: The reference, as 'YYYYMM' or 'YYYYMMDD'.
        """
        url = f"{configs.PORTAL_URL}/{endpoint}/{ref}"

        start = time.perf_counter()
        configs.TMP_DIR.mkdir(parents=True, exist_ok=True)

        with TemporaryDirectory(dir=configs.TMP_DIR) as run_dir:
            output_path = download_file(url, Path(run_dir), configs.CHUNK_SIZE)
            size = humanfriendly.format_size(output_path.stat().st_size)
            logger.debug(
                "Downloaded %s (%s) in %.1fs",
                output_path.name,
                size,
                time.perf_counter() - start,
            )

            object_name = f"raw/{endpoint}/{output_path.name}"

            upload_2_s3(output_path, configs.BUCKET_NAME, object_name)

        logger.info(
            "%s %s: %s -> %s (%s) -> s3://%s/%s in %.1fs",
            endpoint,
            ref,
            url,
            output_path.name,
            size,
            configs.BUCKET_NAME,
            object_name,
            time.perf_counter() - start,
        )

    def ingest_receita_release(self, endpoint: str, ref: str) -> None:
        """Download one release of the Receita and upload it to S3.

        The release is the folder `<ENDPOINT>/<YYYY-MM>/` of the
        Receita's share, as `CNPJ/2026-11/`, and every file in it is
        uploaded to `raw/<endpoint>/<ref>_<name>`, as
        `raw/cnpj/202611_Empresas0.zip`, so the key keeps the release.

        The files go one at a time, each removed before the next, so
        `TMP_DIR` only needs room for the largest. A failure stops the
        release; the files uploaded before it stay, and a new run
        uploads them again, replacing them.

        Logs one INFO line per file, with its size, S3 object and
        elapsed time, and one for the release.

        Args:
            endpoint: The data set, one of `configs.RELEASE_ENDPOINTS`.
            ref: The month of the release, as 'YYYYMM'.

        Raises:
            ReleaseNotFoundError: If the release is not published, which
                the share answers with a 404.
        """
        folder = (
            f"{configs.RECEITA_URL}/{endpoint.upper()}/{ref[:4]}-{ref[4:]}"
        )
        # A name ending in `/` is a subfolder, not part of the release.
        try:
            listing = list_folder(folder)

        except requests.HTTPError as e:
            response = e.response
            if (
                response is None
                or response.status_code != HTTPStatus.NOT_FOUND
            ):
                raise

            raise ReleaseNotFoundError(
                f"{endpoint} {ref} is not published: no folder {folder}/"
            ) from e

        names = [name for name in listing if not name.endswith("/")]
        bucket = configs.BUCKET_NAME
        start = time.perf_counter()
        total = 0
        configs.TMP_DIR.mkdir(parents=True, exist_ok=True)

        with TemporaryDirectory(dir=configs.TMP_DIR) as run_dir:
            for name in names:
                file_start = time.perf_counter()
                path = download_file(
                    f"{folder}/{name}", Path(run_dir), configs.CHUNK_SIZE
                )
                size = path.stat().st_size
                object_name = f"raw/{endpoint}/{ref}_{name}"
                upload_2_s3(path, bucket, object_name)
                path.unlink()
                total += size
                logger.info(
                    "%s %s: %s (%s) -> s3://%s/%s in %.1fs",
                    endpoint,
                    ref,
                    name,
                    humanfriendly.format_size(size),
                    bucket,
                    object_name,
                    time.perf_counter() - file_start,
                )

        logger.info(
            "%s %s: %d files (%s) from %s in %.1fs",
            endpoint,
            ref,
            len(names),
            humanfriendly.format_size(total),
            folder,
            time.perf_counter() - start,
        )

    def setup(self) -> Self:
        """Create the bronze tables that don't exist yet.

        One unpartitioned Iceberg table per file of each data set, in
        the Glue database of `glue.bronze_database`, at
        `s3://<bucket>/<database>/<table>`, with the columns of
        `config.yaml`. A table that exists is left as it is, so a
        second run changes nothing. Logs one INFO line per table,
        saying whether it was created or already existed.

        The database itself is created by Terraform (`infra/glue.tf`).

        Returns:
            The pipeline itself, to chain calls.

        Raises:
            MissingDatabaseError: If the database does not exist. No
                table is created then.
        """
        catalog = glue_catalog()
        database = configs.BRONZE_DATABASE

        try:
            catalog.load_namespace_properties(database)

        except NoSuchNamespaceError as e:
            raise MissingDatabaseError(
                f"Glue database {database!r} does not exist; create it "
                "with Terraform (infra/glue.tf)"
            ) from e

        schemas = (
            configs.COMPRAS_SCHEMAS
            + configs.LICITACOES_SCHEMAS
            + configs.CEIS_SCHEMAS
            + configs.CNEP_SCHEMAS
        )

        for table in schemas:
            identifier = f"{database}.{table['name']}"
            # Not create_table_if_not_exists: on Glue it writes a
            # metadata file to S3 before finding the table exists.
            try:
                catalog.load_table(identifier)

            except NoSuchTableError:
                catalog.create_table(
                    identifier,
                    schema=to_iceberg_schema(table),
                    location=(
                        f"s3://{configs.BUCKET_NAME}/{database}/"
                        f"{table['name']}"
                    ),
                )
                logger.info("%s: created", identifier)

            else:
                logger.info("%s: already exists", identifier)

        return self

    def load(
        self, endpoint: str, ref: str, batch_id: str | None = None
    ) -> Self:
        """Load one raw zip from S3 into the bronze tables of its data set.

        Reads `raw/<endpoint>/<ref>_*.zip`, types the CSV of each table
        (see `kybr_pipeline.bronze`) and, in each table, overwrites the
        rows whose `_ref` is `ref`, so a reference loaded again replaces
        the earlier load instead of adding to it.

        Every table is opened and compared with its schema in
        `config.yaml`, audit columns included, before the zip is read,
        since that only reads metadata from the catalog. Every file is
        then read and typed before the first write, so a missing table,
        a table that differs or a bad file writes nothing. A table is
        never changed to match `config.yaml`. That covers the
        validation, not the writes: the
        tables are written one by one, with no transaction across them,
        so a failure while writing (a network error on the third table)
        leaves the tables before it with the new load and the others
        with the old one. Loading the reference again repairs it.

        The audit columns are the upload time of the zip, its S3 URI,
        `batch_id` and `ref`. The batch id is also recorded in the
        Iceberg snapshot of each write, as its `batch-id` property.

        Logs one INFO line per table with its rows, and one for the
        load with the elapsed time.

        Args:
            endpoint: The data set, a key of `configs.SCHEMAS`.
            ref: The reference, as 'YYYYMM' or 'YYYYMMDD'.
            batch_id: The id of this load, as the `run_id` of the
                Airflow run, so a row leads to the logs of its run. A new
                UUID when not given.

        Returns:
            The pipeline itself, to chain calls.

        Raises:
            RawFileNotFoundError: If there is not exactly one raw zip of
                the reference.
            SourceFormatError: If a CSV is missing from the zip or does
                not match `config.yaml`.
            MissingTableError: If a bronze table does not exist. No
                table is written then.
            SchemaMismatchError: If a bronze table differs from its
                schema in `config.yaml`: a column missing on either side
                or of another type. The message names each table and
                column. No table is written then.
        """
        start = time.perf_counter()
        tables = configs.SCHEMAS[endpoint]

        # The catalog first: it only reads metadata, so a table that is
        # missing or differs fails before the zip is read.
        catalog = glue_catalog()
        database = configs.BRONZE_DATABASE
        targets = {}
        for table in tables:
            identifier = f"{database}.{table['name']}"
            try:
                targets[table["name"]] = catalog.load_table(identifier)

            except (NoSuchTableError, NoSuchNamespaceError) as e:
                raise MissingTableError(
                    f"bronze table {identifier!r} does not exist; create "
                    "it with `kybr-pipeline setup`"
                ) from e

        failures = []
        for table in tables:
            differences = compare_schemas(
                to_iceberg_schema(table), targets[table["name"]].schema()
            )
            if differences:
                failures.append(
                    "\n  - ".join(
                        [f"{database}.{table['name']}:", *differences]
                    )
                )

        if failures:
            raise SchemaMismatchError(
                f"{len(failures)} bronze table(s) don't match config.yaml; "
                "see CONTRIBUTING.md:\n" + "\n".join(failures)
            )

        bucket = configs.BUCKET_NAME
        raw = read_raw_file(bucket, f"raw/{endpoint}/{ref}_")
        audit = Audit(
            # The upload time, right after the download. It would stop
            # being the download time (ADR-005) if the object were
            # copied, or restored from an older version.
            ingested_at=raw.last_modified,
            source_file=f"s3://{bucket}/{raw.key}",
            batch_id=batch_id or uuid.uuid4().hex,
            ref=ref,
        )
        frames = read_zip(raw.body, ref, tables)
        rows = {
            table["name"]: to_arrow(
                to_bronze(frames[table["name"]], table, audit), table
            )
            for table in tables
        }

        for name, arrow in rows.items():
            with warnings.catch_warnings():
                # The first load of a reference has no rows to replace.
                warnings.filterwarnings(
                    "ignore", "Delete operation did not match any records"
                )
                targets[name].overwrite(
                    arrow,
                    overwrite_filter=EqualTo("_ref", ref),
                    snapshot_properties={"batch-id": audit.batch_id},
                )
            logger.info(
                "%s %s: %d rows -> %s.%s",
                endpoint,
                ref,
                arrow.num_rows,
                database,
                name,
            )

        logger.info(
            "%s %s: loaded %s (batch %s) in %.1fs",
            endpoint,
            ref,
            audit.source_file,
            audit.batch_id,
            time.perf_counter() - start,
        )
        return self
