import logging
import re
from pathlib import Path

import pytest
import requests
from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError
from pyiceberg.schema import Schema

import kybr_pipeline
from kybr_pipeline import MissingDatabaseError, Pipeline, configs
from kybr_pipeline.utils import to_iceberg_schema


class FakeTransfer:
    """Stands in for `download_file` and `upload_2_s3`.

    `download_file` writes a file named like the portal's zip into the
    directory it gets, so the test can check where it went and that it
    is gone at the end.
    """

    def __init__(self):
        self.downloads: list[tuple[str, Path, int]] = []
        self.uploads: list[tuple[Path, str, str, bool]] = []
        self.download_error: Exception | None = None
        self.upload_error: Exception | None = None

    def download_file(self, url, output_dir, chunk_size):
        self.downloads.append((url, output_dir, chunk_size))
        if self.download_error is not None:
            raise self.download_error

        output_path = output_dir / "202508_Compras.zip"
        output_path.write_bytes(b"zip")
        return output_path

    def upload_2_s3(self, file_path, bucket_name, object_name):
        self.uploads.append(
            (file_path, bucket_name, object_name, file_path.is_file())
        )
        if self.upload_error is not None:
            raise self.upload_error


@pytest.fixture
def tmp_dir(monkeypatch, tmp_path):
    path = tmp_path / "kybr_pipeline"
    monkeypatch.setattr(configs, "TMP_DIR", path)
    return path


@pytest.fixture
def transfer(monkeypatch):
    fake = FakeTransfer()
    monkeypatch.setattr(kybr_pipeline, "download_file", fake.download_file)
    monkeypatch.setattr(kybr_pipeline, "upload_2_s3", fake.upload_2_s3)
    return fake


def test_ingest_downloads_the_file_and_uploads_it_to_s3(tmp_dir, transfer):
    """Default behavior: download into a run directory, upload, clean up."""
    Pipeline().ingest("compras", "202508")

    [(url, run_dir, chunk_size)] = transfer.downloads
    assert url == f"{configs.BASE_URL}/compras/202508"
    assert run_dir.parent == tmp_dir
    assert chunk_size == configs.CHUNK_SIZE

    assert transfer.uploads == [
        (
            run_dir / "202508_Compras.zip",
            configs.BUCKET_NAME,
            "raw/compras/202508_Compras.zip",
            True,
        )
    ]
    assert list(tmp_dir.iterdir()) == []


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_uses_a_new_run_directory_each_time(transfer):
    Pipeline().ingest("compras", "202508")
    Pipeline().ingest("compras", "202508")

    first, second = (run_dir for _, run_dir, _ in transfer.downloads)
    assert first != second


def test_ingest_does_not_upload_when_the_download_fails(tmp_dir, transfer):
    transfer.download_error = requests.HTTPError("404 Not Found")

    with pytest.raises(requests.HTTPError):
        Pipeline().ingest("compras", "202508")

    assert transfer.uploads == []
    assert list(tmp_dir.iterdir()) == []


def test_ingest_cleans_up_when_the_upload_fails(tmp_dir, transfer):
    transfer.upload_error = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        Pipeline().ingest("compras", "202508")

    assert list(tmp_dir.iterdir()) == []


def test_ingest_logs_one_line_with_the_result(tmp_dir, transfer, caplog):
    """One INFO line has the URL, file, size, S3 object and elapsed time."""
    caplog.set_level(logging.INFO, logger="kybr_pipeline")

    Pipeline().ingest("compras", "202508")

    [record] = caplog.records
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        rf"compras 202508: {configs.BASE_URL}/compras/202508"
        rf" -> 202508_Compras\.zip \(3 bytes\)"
        rf" -> s3://{configs.BUCKET_NAME}/raw/compras/202508_Compras\.zip"
        r" in \d+\.\ds",
        record.getMessage(),
    )


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_logs_the_download_at_debug(transfer, caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")

    Pipeline().ingest("compras", "202508")

    assert re.fullmatch(
        r"Downloaded 202508_Compras\.zip \(3 bytes\) in \d+\.\ds",
        caplog.messages[0],
    )


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_logs_nothing_when_it_fails(transfer, caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")
    transfer.upload_error = RuntimeError("upload failed")

    with pytest.raises(RuntimeError):
        Pipeline().ingest("compras", "202508")

    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


class FakeCatalog:
    """Stands in for the Glue catalog that `load_catalog` returns.

    It knows the databases in `namespaces` and the tables in `tables`,
    and records each `create_table` call in `created`, and the
    arguments that `load_catalog` got in `loaded_with`.
    """

    def __init__(self, namespaces=("bronze",), tables=()):
        self.namespaces = set(namespaces)
        self.tables = set(tables)
        self.created: list[tuple[str, Schema, str]] = []
        self.loaded_with: list[tuple[str, dict[str, str]]] = []

    def load_catalog(self, name, **properties):
        self.loaded_with.append((name, properties))
        return self

    def load_namespace_properties(self, namespace):
        if namespace not in self.namespaces:
            raise NoSuchNamespaceError(namespace)
        return {}

    def load_table(self, identifier):
        if identifier not in self.tables:
            raise NoSuchTableError(identifier)

    def create_table(self, identifier, schema, location):
        self.created.append((identifier, schema, location))
        self.tables.add(identifier)


BRONZE_TABLES = [
    table
    for schemas in (
        configs.COMPRAS_SCHEMAS,
        configs.LICITACOES_SCHEMAS,
        configs.CEIS_SCHEMAS,
        configs.CNEP_SCHEMAS,
    )
    for table in schemas
]


@pytest.fixture
def catalog(monkeypatch):
    fake = FakeCatalog()
    monkeypatch.setattr(kybr_pipeline, "load_catalog", fake.load_catalog)
    return fake


def test_setup_builds_a_glue_catalog_from_the_config(monkeypatch, catalog):
    monkeypatch.setattr(configs, "GLUE_REGION", "sa-east-1")

    Pipeline().setup()

    assert catalog.loaded_with == [
        ("default", {"type": "glue", "glue.region": "sa-east-1"})
    ]


def test_setup_creates_every_table_in_the_bronze_database(catalog):
    Pipeline().setup()

    assert catalog.created == [
        (
            f"bronze.{table['name']}",
            to_iceberg_schema(table),
            f"s3://{configs.BUCKET_NAME}/bronze/{table['name']}",
        )
        for table in BRONZE_TABLES
    ]


def test_setup_leaves_an_existing_table_as_it_is(catalog):
    catalog.tables.add("bronze.compras")

    Pipeline().setup()

    created = [identifier for identifier, _, _ in catalog.created]
    assert "bronze.compras" not in created
    assert len(created) == len(BRONZE_TABLES) - 1


def test_setup_twice_creates_nothing_the_second_time(catalog, caplog):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")
    Pipeline().setup()
    caplog.clear()

    Pipeline().setup()

    assert len(catalog.created) == len(BRONZE_TABLES)
    assert caplog.messages == [
        f"bronze.{table['name']}: already exists" for table in BRONZE_TABLES
    ]


def test_setup_logs_each_table_it_creates(catalog, caplog):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")

    Pipeline().setup()

    assert caplog.messages == [
        f"bronze.{table['name']}: created" for table in BRONZE_TABLES
    ]


def test_setup_uses_the_configured_database(monkeypatch, catalog):
    monkeypatch.setattr(configs, "BRONZE_DATABASE", "dev_bronze")
    catalog.namespaces.add("dev_bronze")

    Pipeline().setup()

    identifier, _, location = catalog.created[0]
    assert identifier == "dev_bronze.compras"
    assert location == f"s3://{configs.BUCKET_NAME}/dev_bronze/compras"


def test_setup_fails_when_the_database_is_missing(catalog):
    catalog.namespaces.clear()

    with pytest.raises(MissingDatabaseError, match=r"'bronze'.*Terraform"):
        Pipeline().setup()

    assert catalog.created == []
