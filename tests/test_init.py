import copy
import logging
import re
from datetime import UTC, datetime
from decimal import Decimal
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError
from pyiceberg.schema import Schema
from pyiceberg.types import StringType

import kybr_pipeline
from kybr_pipeline import (
    MissingDatabaseError,
    MissingTableError,
    Pipeline,
    ReleaseNotFoundError,
    SchemaMismatchError,
    configs,
)
from kybr_pipeline.bronze import SourceFormatError
from kybr_pipeline.transfer import RawFile, RawFileNotFoundError
from kybr_pipeline.utils import to_iceberg_schema


class FakeTransfer:
    """Stands in for `download_file` and `upload_2_s3`.

    `download_file` writes a file into the directory it gets, so the
    test can check where it went and that it is gone at the end. It is
    named like the portal's zip, which a redirect names, or, for a URL
    that ends in a file name, as the Receita's, like that file. Before
    each download, `present` records the files already in the directory.
    """

    def __init__(self):
        self.downloads: list[tuple[str, Path, int]] = []
        self.present: list[list[str]] = []
        self.uploads: list[tuple[Path, str, str, bool]] = []
        self.download_error: Exception | None = None
        self.upload_error: Exception | None = None

    def download_file(self, url, output_dir, chunk_size):
        self.downloads.append((url, output_dir, chunk_size))
        self.present.append(sorted(p.name for p in output_dir.iterdir()))
        if self.download_error is not None:
            raise self.download_error

        name = Path(url).name
        output_path = output_dir / (
            name if "." in name else "202508_Compras.zip"
        )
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


def test_ingest_portal_file_downloads_the_file_and_uploads_it_to_s3(
    tmp_dir, transfer
):
    """Default behavior: download into a run directory, upload, clean up."""
    Pipeline().ingest_portal_file("compras", "202508")

    [(url, run_dir, chunk_size)] = transfer.downloads
    assert url == f"{configs.PORTAL_URL}/compras/202508"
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
def test_ingest_portal_file_uses_a_new_run_directory_each_time(transfer):
    Pipeline().ingest_portal_file("compras", "202508")
    Pipeline().ingest_portal_file("compras", "202508")

    first, second = (run_dir for _, run_dir, _ in transfer.downloads)
    assert first != second


def test_ingest_portal_file_does_not_upload_when_the_download_fails(
    tmp_dir, transfer
):
    transfer.download_error = requests.HTTPError("404 Not Found")

    with pytest.raises(requests.HTTPError):
        Pipeline().ingest_portal_file("compras", "202508")

    assert transfer.uploads == []
    assert list(tmp_dir.iterdir()) == []


def test_ingest_portal_file_cleans_up_when_the_upload_fails(tmp_dir, transfer):
    transfer.upload_error = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        Pipeline().ingest_portal_file("compras", "202508")

    assert list(tmp_dir.iterdir()) == []


def test_ingest_portal_file_logs_one_line_with_the_result(
    tmp_dir, transfer, caplog
):
    """One INFO line has the URL, file, size, S3 object and elapsed time."""
    caplog.set_level(logging.INFO, logger="kybr_pipeline")

    Pipeline().ingest_portal_file("compras", "202508")

    [record] = caplog.records
    assert record.levelno == logging.INFO
    assert re.fullmatch(
        rf"compras 202508: {configs.PORTAL_URL}/compras/202508"
        rf" -> 202508_Compras\.zip \(3 bytes\)"
        rf" -> s3://{configs.BUCKET_NAME}/raw/compras/202508_Compras\.zip"
        r" in \d+\.\ds",
        record.getMessage(),
    )


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_portal_file_logs_the_download_at_debug(transfer, caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")

    Pipeline().ingest_portal_file("compras", "202508")

    assert re.fullmatch(
        r"Downloaded 202508_Compras\.zip \(3 bytes\) in \d+\.\ds",
        caplog.messages[0],
    )


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_portal_file_logs_nothing_when_it_fails(transfer, caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")
    transfer.upload_error = RuntimeError("upload failed")

    with pytest.raises(RuntimeError):
        Pipeline().ingest_portal_file("compras", "202508")

    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


# The files of a release in the fake share, and a subfolder.
RELEASE = ["Cnaes.zip", "Empresas0.zip", "Empresas1.zip", "sub/"]
RELEASE_FOLDER = f"{configs.RECEITA_URL}/CNPJ/2026-11"


@pytest.fixture
def share(monkeypatch):
    """Give the Receita's share the folder of the release 2026-11.

    Records the URLs listed in `listed`.
    """
    listed = []

    def list_folder(url):
        listed.append(url)
        return RELEASE

    monkeypatch.setattr(kybr_pipeline, "list_folder", list_folder)
    return listed


def test_ingest_receita_release_uploads_every_file_of_the_release(
    tmp_dir, transfer, share
):
    """Each file keeps the release in its key; a subfolder is skipped."""
    Pipeline().ingest_receita_release("cnpj", "202611")

    assert share == [RELEASE_FOLDER]
    assert [url for url, _, _ in transfer.downloads] == [
        f"{RELEASE_FOLDER}/{name}" for name in RELEASE[:-1]
    ]
    assert [(bucket, key) for _, bucket, key, _ in transfer.uploads] == [
        (configs.BUCKET_NAME, f"raw/cnpj/202611_{name}")
        for name in RELEASE[:-1]
    ]
    assert list(tmp_dir.iterdir()) == []


def unlisted(monkeypatch, status):
    """Make the share answer `status` to the listing of any folder."""
    response = requests.Response()
    response.status_code = status

    def list_folder(url):
        raise requests.HTTPError(f"{status}", response=response)

    monkeypatch.setattr(kybr_pipeline, "list_folder", list_folder)


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_receita_release_fails_on_a_release_not_published(
    monkeypatch, transfer
):
    """The share answers 404 to a folder it doesn't have yet."""
    unlisted(monkeypatch, HTTPStatus.NOT_FOUND)

    with pytest.raises(ReleaseNotFoundError, match="cnpj 202612 is not"):
        Pipeline().ingest_receita_release("cnpj", "202612")

    assert transfer.downloads == []


@pytest.mark.usefixtures("tmp_dir")
def test_ingest_receita_release_lets_other_http_errors_through(
    monkeypatch, transfer
):
    unlisted(monkeypatch, HTTPStatus.SERVICE_UNAVAILABLE)

    with pytest.raises(requests.HTTPError):
        Pipeline().ingest_receita_release("cnpj", "202611")

    assert transfer.downloads == []


@pytest.mark.usefixtures("tmp_dir", "share")
def test_ingest_receita_release_removes_each_file_before_the_next(transfer):
    Pipeline().ingest_receita_release("cnpj", "202611")

    assert transfer.present == [[], [], []]


@pytest.mark.usefixtures("share")
def test_ingest_receita_release_stops_at_a_failed_upload(tmp_dir, transfer):
    transfer.upload_error = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        Pipeline().ingest_receita_release("cnpj", "202611")

    assert len(transfer.downloads) == 1
    assert list(tmp_dir.iterdir()) == []


@pytest.mark.usefixtures("tmp_dir", "share")
def test_ingest_receita_release_logs_each_file_and_the_release(
    transfer, caplog
):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")

    Pipeline().ingest_receita_release("cnpj", "202611")

    assert re.fullmatch(
        r"cnpj 202611: Cnaes\.zip \(3 bytes\)"
        rf" -> s3://{configs.BUCKET_NAME}/raw/cnpj/202611_Cnaes\.zip"
        r" in \d+\.\ds",
        caplog.messages[0],
    )
    assert re.fullmatch(
        rf"cnpj 202611: 3 files \(9 bytes\) from {RELEASE_FOLDER}"
        r" in \d+\.\ds",
        caplog.messages[-1],
    )
    assert len(caplog.messages) == 4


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


LOADED_AT = datetime(2026, 11, 19, 16, 24, tzinfo=UTC)


def item_compra_row(codigo, valor="1,00"):
    """Give a row of `ItemCompra` with this item code and value."""
    return [
        "26000",
        "MEC",
        "150002",
        "UG",
        "000012024",
        codigo,
        "Item",
        "",
        "2",
        valor,
    ]


@pytest.fixture
def bronze_catalog(monkeypatch, tmp_path):
    """Give a PyIceberg SQL catalog with every bronze table, empty.

    `Pipeline.load` gets it in place of the Glue catalog.
    """
    catalog = SqlCatalog(
        "test",
        uri=f"sqlite:///{tmp_path / 'catalog.db'}",
        warehouse=tmp_path.as_uri(),
    )
    catalog.create_namespace("bronze")
    for table in BRONZE_TABLES:
        catalog.create_table(
            f"bronze.{table['name']}", schema=to_iceberg_schema(table)
        )
    monkeypatch.setattr(
        kybr_pipeline, "load_catalog", lambda *_, **__: catalog
    )
    return catalog


@pytest.fixture
def raw_zone(monkeypatch, make_zip):
    """Stand in for the raw zone, as zips by S3 prefix.

    `put(ref, rows)` stores the compras zip of a reference, with the
    rows of each table by name.
    """
    files: dict[str, RawFile] = {}

    def put(ref, rows=None, tables=configs.COMPRAS_SCHEMAS):
        key = f"raw/compras/{ref}_Compras.zip"
        files[f"raw/compras/{ref}_"] = RawFile(
            key, make_zip(ref, tables, rows), LOADED_AT
        )

    def read_raw_file(bucket_name, prefix):
        assert bucket_name == configs.BUCKET_NAME
        try:
            return files[prefix]

        except KeyError as e:
            raise RawFileNotFoundError(prefix) from e

    monkeypatch.setattr(kybr_pipeline, "read_raw_file", read_raw_file)
    return SimpleNamespace(put=put)


def scan(catalog, name):
    return catalog.load_table(f"bronze.{name}").scan().to_arrow()


def test_load_writes_every_table_of_the_data_set(bronze_catalog, raw_zone):
    raw_zone.put(
        "202402",
        {"item_compra": [item_compra_row("1"), item_compra_row("2")]},
    )

    Pipeline().load("compras", "202402")

    assert scan(bronze_catalog, "item_compra").num_rows == 2
    for name in ("compras", "termo_aditivo", "apostilamento"):
        assert scan(bronze_catalog, name).num_rows == 0
    assert scan(bronze_catalog, "licitacao").num_rows == 0


def test_load_types_the_rows_and_fills_the_audit_columns(
    bronze_catalog, raw_zone
):
    raw_zone.put("202402", {"item_compra": [item_compra_row("1", "3,36")]})

    Pipeline().load("compras", "202402")

    row = scan(bronze_catalog, "item_compra").to_pylist()[0]
    assert row["quantidade_item"] == 2
    assert row["valor_item"] == Decimal("3.36")
    assert row["descricao_complementar_item_compra"] is None
    assert row["_ingested_at"] == LOADED_AT
    assert row["_source_file"] == (
        f"s3://{configs.BUCKET_NAME}/raw/compras/202402_Compras.zip"
    )
    assert re.fullmatch(r"[0-9a-f]{32}", row["_batch_id"])
    assert row["_ref"] == "202402"


def test_load_again_replaces_the_rows_of_the_reference(
    bronze_catalog, raw_zone
):
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})
    raw_zone.put("202403", {"item_compra": [item_compra_row("9")]})
    Pipeline().load("compras", "202402")
    Pipeline().load("compras", "202403")
    raw_zone.put(
        "202402",
        {"item_compra": [item_compra_row("1"), item_compra_row("2")]},
    )

    Pipeline().load("compras", "202402")
    Pipeline().load("compras", "202402")

    rows = scan(bronze_catalog, "item_compra").to_pylist()
    assert sorted((r["_ref"], r["codigo_item_compra"]) for r in rows) == [
        ("202402", "1"),
        ("202402", "2"),
        ("202403", "9"),
    ]


def test_load_logs_the_rows_of_each_table(bronze_catalog, raw_zone, caplog):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})

    Pipeline().load("compras", "202402")

    assert caplog.messages[:4] == [
        "compras 202402: 0 rows -> bronze.compras",
        "compras 202402: 1 rows -> bronze.item_compra",
        "compras 202402: 0 rows -> bronze.termo_aditivo",
        "compras 202402: 0 rows -> bronze.apostilamento",
    ]
    assert re.fullmatch(
        r"compras 202402: loaded s3://\S+ \(batch [0-9a-f]{32}\) in \S+s",
        caplog.messages[4],
    )


def test_load_fails_naming_setup_and_writes_nothing_when_a_table_is_missing(
    bronze_catalog, raw_zone
):
    bronze_catalog.drop_table("bronze.apostilamento")
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})

    with pytest.raises(
        MissingTableError, match=r"'bronze\.apostilamento'.*setup"
    ):
        Pipeline().load("compras", "202402")

    assert scan(bronze_catalog, "item_compra").num_rows == 0


def test_load_writes_nothing_when_a_file_does_not_parse(
    bronze_catalog, raw_zone
):
    raw_zone.put(
        "202402",
        {
            "compras": [["x"] * 11 + ["31/02/2024"] + ["x"] * 12],
            "item_compra": [item_compra_row("1")],
        },
    )

    with pytest.raises(SourceFormatError, match="compras"):
        Pipeline().load("compras", "202402")

    assert scan(bronze_catalog, "item_compra").num_rows == 0


def test_load_fails_when_the_raw_file_is_missing(bronze_catalog, raw_zone):
    with pytest.raises(RawFileNotFoundError):
        Pipeline().load("compras", "202402")


def test_load_writes_the_given_batch_id_to_the_rows_and_the_snapshot(
    bronze_catalog, raw_zone
):
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})

    Pipeline().load("compras", "202402", batch_id="manual__2026-12-02")

    table = bronze_catalog.load_table("bronze.item_compra")
    assert table.scan().to_arrow()["_batch_id"].to_pylist() == [
        "manual__2026-12-02"
    ]
    summary = table.current_snapshot().summary
    assert summary["batch-id"] == "manual__2026-12-02"


# The tables are written in the order of config.yaml, so a change to the
# last one shows that nothing is written before the check.
@pytest.mark.parametrize(
    ("change", "difference"),
    [
        pytest.param(
            lambda update: update.add_column("extra", StringType()),
            "extra: not in config.yaml",
            id="column added to the table",
        ),
        pytest.param(
            lambda update: update.delete_column("numero_contrato"),
            "numero_contrato: missing in the table",
            id="column removed from the table",
        ),
    ],
)
def test_load_fails_and_writes_nothing_when_a_table_differs(
    bronze_catalog, raw_zone, change, difference
):
    table = bronze_catalog.load_table("bronze.apostilamento")
    with table.update_schema() as update:
        change(update)
    schema = bronze_catalog.load_table("bronze.apostilamento").schema()
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})

    with pytest.raises(SchemaMismatchError) as excinfo:
        Pipeline().load("compras", "202402")

    assert f"bronze.apostilamento:\n  - {difference}" in str(excinfo.value)
    assert scan(bronze_catalog, "item_compra").num_rows == 0
    assert bronze_catalog.load_table("bronze.apostilamento").schema() == schema


def test_load_fails_and_writes_nothing_when_a_type_changes_in_the_config(
    monkeypatch, bronze_catalog, raw_zone
):
    compras = copy.deepcopy(configs.SCHEMAS["compras"])
    column = next(
        c for c in compras[-1]["columns"] if c["type"].startswith("decimal")
    )
    column["type"] = "string"
    monkeypatch.setitem(configs.SCHEMAS, "compras", compras)
    raw_zone.put("202402", {"item_compra": [item_compra_row("1")]})
    schema = bronze_catalog.load_table("bronze.apostilamento").schema()
    table_type = schema.find_type(column["bronze_name"])

    with pytest.raises(SchemaMismatchError) as excinfo:
        Pipeline().load("compras", "202402")

    assert (
        f"bronze.apostilamento:\n  - {column['bronze_name']}: {table_type} "
        "in the table, string in config.yaml"
    ) in str(excinfo.value)
    assert scan(bronze_catalog, "item_compra").num_rows == 0
    assert bronze_catalog.load_table("bronze.apostilamento").schema() == schema


def test_load_checks_the_tables_before_reading_the_zip(
    bronze_catalog, raw_zone
):
    """No zip in raw/: the table that differs fails first."""
    table = bronze_catalog.load_table("bronze.apostilamento")
    with table.update_schema() as update:
        update.add_column("extra", StringType())

    with pytest.raises(SchemaMismatchError):
        Pipeline().load("compras", "202402")
