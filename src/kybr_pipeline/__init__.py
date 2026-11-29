import logging
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self

import humanfriendly
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError

from kybr_pipeline import configs
from kybr_pipeline.transfer import download_file, upload_2_s3
from kybr_pipeline.utils import to_iceberg_schema

logger = logging.getLogger(__name__)


class MissingDatabaseError(RuntimeError):
    """The Glue database of the bronze tables does not exist."""


class Pipeline:
    """Pipeline that downloads the source data and loads it.

    The settings come from `kybr_pipeline.configs`.
    """

    def ingest(self, endpoint: str, ref: str) -> None:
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
        url = f"{configs.BASE_URL}/{endpoint}/{ref}"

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
        # Built from config.yaml, so no .pyiceberg.yaml has to be found
        # in the working or home directory.
        catalog = load_catalog(
            "default", **{"type": "glue", "glue.region": configs.GLUE_REGION}
        )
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
