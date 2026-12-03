from datetime import UTC, date, datetime
from decimal import Decimal

import polars as pl
import pytest
from pyiceberg.io.pyarrow import schema_to_pyarrow

from kybr_pipeline import configs
from kybr_pipeline.bronze import (
    Audit,
    SourceFormatError,
    read_csv,
    read_zip,
    to_arrow,
    to_bronze,
)
from kybr_pipeline.utils import to_iceberg_schema

AUDIT_COLUMNS: list[configs.Column] = [
    {
        "name": "_ingested_at",
        "bronze_name": "_ingested_at",
        "type": "timestamptz",
    },
    {"name": "_source_file", "bronze_name": "_source_file", "type": "string"},
    {"name": "_batch_id", "bronze_name": "_batch_id", "type": "string"},
    {"name": "_ref", "bronze_name": "_ref", "type": "string"},
]

TABLE: configs.Table = {
    "name": "item",
    "file": "ItemCompra",
    "columns": [
        {
            "name": "Código Item",
            "bronze_name": "codigo_item",
            "type": "string",
        },
        {"name": "Quantidade", "bronze_name": "quantidade", "type": "long"},
        {"name": "Valor", "bronze_name": "valor", "type": "decimal(18,4)"},
        {"name": "Data Publicação", "bronze_name": "data", "type": "date"},
        *AUDIT_COLUMNS,
    ],
}
HEADER = ["Código Item", "Quantidade", "Valor", "Data Publicação"]

AUDIT = Audit(
    ingested_at=datetime(2026, 11, 19, 16, 24, tzinfo=UTC),
    source_file="s3://bucket/raw/compras/202402_Compras.zip",
    batch_id="batch-1",
    ref="202402",
)


def csv(*rows, header=HEADER):
    """Write a CSV in the portal's format: latin-1, `;`, all quoted."""
    lines = [";".join(f'"{v}"' for v in line) for line in [header, *rows]]
    return "\r\n".join(lines).encode("latin-1") + b"\r\n"


def bronze(*rows, header=HEADER):
    return to_bronze(read_csv(csv(*rows, header=header)), TABLE, AUDIT)


def test_read_csv_reads_latin_1_and_keeps_every_value_as_text():
    raw = read_csv(csv(["000022026", "7", "428400,9600", "01/02/2024"]))

    assert raw.columns == HEADER
    assert raw.row(0) == ("000022026", "7", "428400,9600", "01/02/2024")
    assert all(dtype == pl.String for dtype in raw.dtypes)


def test_to_bronze_renames_and_types_the_columns():
    rows = bronze(["000022026", "7", "428400,9600", "01/02/2024"])

    assert rows.select("codigo_item", "quantidade", "valor", "data").row(
        0
    ) == ("000022026", 7, Decimal("428400.9600"), date(2024, 2, 1))
    assert rows.schema["quantidade"] == pl.Int64
    assert rows.schema["valor"] == pl.Decimal(18, 4)
    assert rows.schema["data"] == pl.Date


def test_to_bronze_keeps_negative_and_short_decimals():
    rows = bronze(["1", "-2", "-3,5", "01/02/2024"], ["2", "0", "0,00", ""])

    assert rows["valor"].to_list() == [Decimal("-3.5"), Decimal("0")]


def test_to_bronze_turns_an_empty_value_into_null_in_every_type():
    rows = bronze(["", "", "", ""])

    assert rows.select("codigo_item", "quantidade", "valor", "data").row(
        0
    ) == (None, None, None, None)


def test_to_bronze_adds_the_audit_columns_last():
    rows = bronze(["1", "1", "1,00", "01/02/2024"])

    assert rows.columns == [c["bronze_name"] for c in TABLE["columns"]]
    assert rows.select(
        "_ingested_at", "_source_file", "_batch_id", "_ref"
    ).row(0) == (
        AUDIT.ingested_at,
        AUDIT.source_file,
        AUDIT.batch_id,
        AUDIT.ref,
    )
    assert rows.schema["_ingested_at"] == pl.Datetime("us", "UTC")


def test_to_bronze_matches_the_header_by_name_not_by_position():
    header = ["Valor", "Código Item", "Data Publicação", "Quantidade"]

    rows = bronze(["1,00", "000022026", "01/02/2024", "7"], header=header)

    assert rows.select("codigo_item", "quantidade").row(0) == (
        "000022026",
        7,
    )


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(HEADER[:-1], id="missing"),
        pytest.param([*HEADER, "Extra"], id="extra"),
    ],
)
def test_to_bronze_fails_on_another_header(header):
    row = ["1", "1", "1,00", "01/02/2024", "x"][: len(header)]

    with pytest.raises(SourceFormatError, match="header differs"):
        bronze(row, header=header)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("1,23456", id="more places than the scale"),
        pytest.param("1.234,56", id="thousands separator"),
        pytest.param("1.5", id="point decimal"),
        pytest.param("abc", id="text"),
    ],
)
def test_to_bronze_fails_on_a_decimal_it_would_change(value):
    with pytest.raises(SourceFormatError, match=r"'Valor'.*decimal\(18, 4\)"):
        bronze(["1", "1", value, "01/02/2024"])


def test_to_bronze_wraps_a_polars_error_naming_the_table():
    with pytest.raises(SourceFormatError, match=r"^item: "):
        bronze(["1", "1", "1,00", "2024-02-01"])


def test_to_bronze_keeps_a_file_with_only_the_header_empty():
    rows = bronze()

    assert rows.is_empty()
    assert rows.columns == [c["bronze_name"] for c in TABLE["columns"]]


def test_to_arrow_gives_the_arrow_schema_of_the_iceberg_table():
    arrow = to_arrow(bronze(["1", "1", "1,00", "01/02/2024"]), TABLE)

    assert arrow.schema == schema_to_pyarrow(to_iceberg_schema(TABLE))
    assert arrow.num_rows == 1


def test_read_zip_reads_the_csv_of_each_table(make_zip):
    tables = configs.LICITACOES_SCHEMAS
    data = make_zip("202402", tables)

    frames = read_zip(data, "202402", tables)

    assert list(frames) == [table["name"] for table in tables]
    assert "Número Licitação" in frames["item_licitacao"].columns


def test_read_zip_fails_when_a_table_has_no_csv(make_zip):
    tables = configs.COMPRAS_SCHEMAS
    data = make_zip("202402", tables[:-1])

    with pytest.raises(
        SourceFormatError, match=r"202402_Apostilamento\.csv is not in"
    ):
        read_zip(data, "202402", tables)


@pytest.mark.parametrize(
    "table",
    [
        pytest.param(table, id=table["name"])
        for tables in configs.SCHEMAS.values()
        for table in tables
    ],
)
def test_every_table_of_the_config_loads_from_its_csv(make_zip, table):
    """Each table of config.yaml reads a CSV with its source header."""
    frames = read_zip(make_zip("202402", [table]), "202402", [table])

    arrow = to_arrow(to_bronze(frames[table["name"]], table, AUDIT), table)

    assert arrow.schema == schema_to_pyarrow(to_iceberg_schema(table))
