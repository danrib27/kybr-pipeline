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
