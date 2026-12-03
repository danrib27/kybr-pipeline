import pytest

from kybr_pipeline import configs
from kybr_pipeline.utils import compare_schemas, to_iceberg_schema

TABLE: configs.Table = {
    "name": "item",
    "columns": [
        {
            "name": "Código Item",
            "bronze_name": "codigo_item",
            "type": "string",
        },
        {"name": "Quantidade", "bronze_name": "quantidade", "type": "long"},
        {"name": "Valor", "bronze_name": "valor", "type": "decimal(18,2)"},
    ],
}


def test_to_iceberg_schema_keeps_the_columns_in_order():
    schema = to_iceberg_schema(TABLE)

    assert [(f.field_id, f.name) for f in schema.fields] == [
        (1, "codigo_item"),
        (2, "quantidade"),
        (3, "valor"),
    ]


def test_to_iceberg_schema_takes_the_type_of_each_column():
    schema = to_iceberg_schema(TABLE)

    assert [str(f.field_type) for f in schema.fields] == [
        "string",
        "long",
        "decimal(18, 2)",
    ]


def test_to_iceberg_schema_makes_every_column_optional():
    schema = to_iceberg_schema(TABLE)

    assert not any(f.required for f in schema.fields)


@pytest.mark.parametrize(
    "table",
    [
        pytest.param(table, id=table["name"])
        for schemas in (
            configs.COMPRAS_SCHEMAS,
            configs.LICITACOES_SCHEMAS,
            configs.CEIS_SCHEMAS,
            configs.CNEP_SCHEMAS,
        )
        for table in schemas
    ],
)
def test_to_iceberg_schema_builds_every_table_of_the_config(table):
    """Each `type` in config.yaml must be an Iceberg type name."""
    schema = to_iceberg_schema(table)

    assert len(schema.fields) == len(table["columns"])


def with_columns(*columns: tuple[str, str]) -> configs.Table:
    """Give a copy of `TABLE` with these (bronze name, type) columns."""
    return {
        "name": TABLE["name"],
        "columns": [
            {"name": name, "bronze_name": name, "type": column_type}
            for name, column_type in columns
        ],
    }


EXPECTED = to_iceberg_schema(TABLE)


def test_compare_schemas_finds_nothing_when_they_match():
    assert compare_schemas(EXPECTED, to_iceberg_schema(TABLE)) == []


def test_compare_schemas_ignores_field_ids():
    reversed_ids = to_iceberg_schema(TABLE)
    actual = reversed_ids.model_copy(
        update={
            "fields": tuple(
                f.model_copy(update={"field_id": 10 - f.field_id})
                for f in reversed_ids.fields
            )
        }
    )

    assert compare_schemas(EXPECTED, actual) == []


def test_compare_schemas_finds_a_column_missing_in_the_table():
    actual = to_iceberg_schema(
        with_columns(("codigo_item", "string"), ("valor", "decimal(18,2)"))
    )

    assert compare_schemas(EXPECTED, actual) == [
        "quantidade: missing in the table"
    ]


def test_compare_schemas_finds_a_column_not_in_the_config():
    actual = to_iceberg_schema(
        with_columns(
            ("codigo_item", "string"),
            ("quantidade", "long"),
            ("valor", "decimal(18,2)"),
            ("extra", "string"),
        )
    )

    assert compare_schemas(EXPECTED, actual) == ["extra: not in config.yaml"]


def test_compare_schemas_finds_another_type():
    actual = to_iceberg_schema(
        with_columns(
            ("codigo_item", "string"),
            ("quantidade", "long"),
            ("valor", "decimal(18,4)"),
        )
    )

    assert compare_schemas(EXPECTED, actual) == [
        "valor: decimal(18, 4) in the table, decimal(18, 2) in config.yaml"
    ]


def test_compare_schemas_ignores_the_order_of_the_columns():
    actual = to_iceberg_schema(
        with_columns(
            ("valor", "decimal(18,2)"),
            ("codigo_item", "string"),
            ("quantidade", "long"),
        )
    )

    assert compare_schemas(EXPECTED, actual) == []
