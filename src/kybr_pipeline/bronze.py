"""Turn the CSVs of a raw zip into the rows of the bronze tables.

Pure functions, Polars in and Polars out: they read only the bytes they
get, so they are tested in memory, with no AWS. The format of the CSVs
is the one in `docs/data/README.md`.
"""

import io
import zipfile
from dataclasses import dataclass
from datetime import datetime

import polars as pl
import pyarrow as pa
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.types import (
    DateType,
    DecimalType,
    IcebergType,
    LongType,
    StringType,
)

from kybr_pipeline.configs import Column, Table
from kybr_pipeline.utils import to_iceberg_schema

# The audit columns of ADR-001 and ADR-005, last in every table.
AUDIT_COLUMNS = ("_ingested_at", "_source_file", "_batch_id", "_ref")
ENCODING = "latin-1"
SEPARATOR = ";"
DATE_FORMAT = "%d/%m/%Y"


class SourceFormatError(ValueError):
    """A raw file that does not have the format of `config.yaml`."""


@dataclass(frozen=True)
class Audit:
    """The audit columns of the rows of one raw file.

    Attributes:
        ingested_at: When the raw file was downloaded into `raw/`,
            timezone-aware.
        source_file: The raw file, as its S3 URI.
        batch_id: The load the rows belong to.
        ref: The reference of the file, as 'YYYYMM' or 'YYYYMMDD'.
    """

    ingested_at: datetime
    source_file: str
    batch_id: str
    ref: str


def read_csv(data: bytes) -> pl.DataFrame:
    """Read a CSV of the portal, every value as text.

    Args:
        data: The CSV, in latin-1, separated by `;`.

    Returns:
        One text column per column of the header, with its source name.
    """
    return pl.read_csv(
        data.decode(ENCODING).encode(),
        separator=SEPARATOR,
        infer_schema=False,
    )


def read_zip(
    data: bytes, ref: str, tables: list[Table]
) -> dict[str, pl.DataFrame]:
    """Read the CSV of each table from a raw zip, every value as text.

    Args:
        data: The zip of one reference of a data set.
        ref: The reference, as 'YYYYMM' or 'YYYYMMDD'.
        tables: The tables of the data set, as in `config.yaml`. The
            CSV of each one is `<ref>_<file>.csv`.

    Returns:
        The CSV of each table, by table name, as `read_csv` reads it.

    Raises:
        SourceFormatError: If the zip lacks the CSV of a table.
    """
    frames: dict[str, pl.DataFrame] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for table in tables:
            member = f"{ref}_{table['file']}.csv"
            try:
                frames[table["name"]] = read_csv(archive.read(member))

            except KeyError as e:
                raise SourceFormatError(
                    f"{member} is not in the zip; found "
                    f"{', '.join(archive.namelist())}"
                ) from e

    return frames


def to_bronze(raw: pl.DataFrame, table: Table, audit: Audit) -> pl.DataFrame:
    """Type a CSV of the portal as its bronze table and add the audit.

    Each column gets its bronze name and type: an empty value becomes
    null, dates are parsed from `dd/mm/yyyy` and decimals from a comma
    decimal. The audit columns, the same in every row, come last, in
    the order of `config.yaml`.

    Args:
        raw: The CSV, as `read_csv` reads it.
        table: The table, as in `config.yaml`.
        audit: The audit columns of the rows.

    Returns:
        The rows, with the columns and Polars types of the table.

    Raises:
        SourceFormatError: If the header has other columns than
            `config.yaml`, or a value does not parse as its type, as a
            decimal with more places than the scale of its column.
    """
    source = [
        column
        for column in table["columns"]
        if column["bronze_name"] not in AUDIT_COLUMNS
    ]
    _check_header(raw.columns, source, table["name"])

    schema = to_iceberg_schema(table)
    for column in source:
        field_type = schema.find_type(column["bronze_name"])
        if isinstance(field_type, DecimalType):
            _check_decimals(raw, column, field_type, table["name"])

    try:
        typed = raw.select(
            _parse(
                column["name"], schema.find_type(column["bronze_name"])
            ).alias(column["bronze_name"])
            for column in source
        )

    except pl.exceptions.PolarsError as e:
        raise SourceFormatError(f"{table['name']}: {e}") from e

    return typed.with_columns(
        pl.lit(audit.ingested_at, dtype=pl.Datetime("us", "UTC")).alias(
            "_ingested_at"
        ),
        pl.lit(audit.source_file).alias("_source_file"),
        pl.lit(audit.batch_id).alias("_batch_id"),
        pl.lit(audit.ref).alias("_ref"),
    ).select(column["bronze_name"] for column in table["columns"])


def to_arrow(frame: pl.DataFrame, table: Table) -> pa.Table:
    """Convert the rows of a table to Arrow, as its Iceberg schema.

    Args:
        frame: The rows, as `to_bronze` gives them.
        table: The table, as in `config.yaml`.

    Returns:
        The rows, with the Arrow types and field ids PyIceberg writes.
    """
    return frame.to_arrow().cast(schema_to_pyarrow(to_iceberg_schema(table)))


def _check_header(header: list[str], source: list[Column], table: str) -> None:
    """Fail if a CSV header has other columns than `config.yaml`."""
    expected = [column["name"] for column in source]
    missing = [name for name in expected if name not in header]
    extra = [name for name in header if name not in expected]
    if missing or extra:
        raise SourceFormatError(
            f"{table}: the CSV header differs from config.yaml; "
            f"missing {missing}, not in config.yaml {extra}"
        )


def _check_decimals(
    raw: pl.DataFrame, column: Column, field_type: DecimalType, table: str
) -> None:
    """Fail on a value the cast to a decimal would change or reject.

    Polars rounds a value with more decimal places than the scale, so
    the format is checked before the cast.
    """
    pattern = rf"^-?\d+(,\d{{1,{field_type.scale}}})?$"
    text = pl.col(column["name"])
    invalid = raw.filter((text != "") & ~text.str.contains(pattern))
    if not invalid.is_empty():
        raise SourceFormatError(
            f"{table}: {invalid.height} value(s) of {column['name']!r} "
            f"are not a {field_type} with a comma decimal, as "
            f"{invalid[column['name']][0]!r}"
        )


def _parse(name: str, field_type: IcebergType) -> pl.Expr:
    """Build the expression that types a text column as `field_type`."""
    text = pl.col(name).replace("", None)
    match field_type:
        case StringType():
            return text
        case LongType():
            return text.cast(pl.Int64)
        case DateType():
            return text.str.to_date(DATE_FORMAT)
        case DecimalType(precision=precision, scale=scale):
            return text.str.replace(",", ".", literal=True).cast(
                pl.Decimal(precision, scale)
            )
    raise ValueError(f"no parser for the type {field_type}")
