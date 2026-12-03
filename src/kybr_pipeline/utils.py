from datetime import datetime
from zoneinfo import ZoneInfo

from pyiceberg.schema import Schema
from pyiceberg.types import NestedField

from kybr_pipeline.configs import Table

TIMEZONE = ZoneInfo("America/Belem")


def calculate_refs(ref_ini: str, ref_fin: str) -> list[str]:
    """Calculate the references between ref_ini and ref_fin.

    Args:
        ref_ini: The initial reference in the format 'YYYYMM'.
        ref_fin: The final reference in the format 'YYYYMM'.

    Returns:
        A list of references between ref_ini and ref_fin.
    """
    start_date = datetime.strptime(ref_ini, "%Y%m").replace(tzinfo=TIMEZONE)
    end_date = datetime.strptime(ref_fin, "%Y%m").replace(tzinfo=TIMEZONE)

    if start_date > end_date:
        raise ValueError("ref_ini must be less than or equal to ref_fin.")

    references: list[str] = []
    current_date = start_date

    while current_date <= end_date:
        references.append(current_date.strftime("%Y%m"))
        # Move to the next month
        next_month = current_date.month % 12 + 1
        next_year = current_date.year + (current_date.month // 12)
        current_date = current_date.replace(year=next_year, month=next_month)

    return references


def to_iceberg_schema(table: Table) -> Schema:
    """Build the Iceberg schema of a bronze table from its config.

    Every column is optional, since an empty value becomes null in
    every type.

    Args:
        table: The table, as in `config.yaml`. Each column type is an
            Iceberg type, as `string` or `decimal(18,4)`.

    Returns:
        The schema, with field ids from 1 in the order of the columns.
    """
    return Schema(
        *(
            NestedField.model_validate(
                {
                    "id": field_id,
                    "name": column["bronze_name"],
                    "type": column["type"],
                    "required": False,
                }
            )
            for field_id, column in enumerate(table["columns"], start=1)
        )
    )


def compare_schemas(expected: Schema, actual: Schema) -> list[str]:
    """Compare a table's schema with the one it should have.

    Columns are matched by name. Field ids, nullability and the order
    of the columns are not compared: PyIceberg writes by name, so the
    order changes nothing in the data.

    Args:
        expected: The schema of `config.yaml`, from `to_iceberg_schema`.
        actual: The schema of the table in the catalog.

    Returns:
        One line per column that differs, saying how: missing in the
        table, not in `config.yaml`, or another type. Empty if the
        schemas match.
    """
    expected_types = {f.name: f.field_type for f in expected.fields}
    actual_types = {f.name: f.field_type for f in actual.fields}

    # In config.yaml, not in the table: a column added to config.yaml
    # but not to the table. PyIceberg would refuse the write.
    differences = [
        f"{name}: missing in the table"
        for name in expected_types
        if name not in actual_types
    ]
    # In the table, not in config.yaml: a column removed from
    # config.yaml but not from the table. PyIceberg would write it as
    # null, with no error. A rename shows up in both lists.
    differences += [
        f"{name}: not in config.yaml"
        for name in actual_types
        if name not in expected_types
    ]
    # In both, with another type.
    differences += [
        f"{name}: {actual_types[name]} in the table, {field_type} in "
        "config.yaml"
        for name, field_type in expected_types.items()
        if name in actual_types and actual_types[name] != field_type
    ]
    return differences
