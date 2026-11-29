import pytest

from kybr_pipeline import configs
from kybr_pipeline.utils import to_iceberg_schema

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
