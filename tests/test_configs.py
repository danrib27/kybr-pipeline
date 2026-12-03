import pytest

from kybr_pipeline import configs

TABLES: list[configs.Table] = [
    table
    for schemas in (
        configs.COMPRAS_SCHEMAS,
        configs.LICITACOES_SCHEMAS,
        configs.CEIS_SCHEMAS,
        configs.CNEP_SCHEMAS,
    )
    for table in schemas
]
TABLE_NAMES = [table["name"] for table in TABLES]

# ADR-001, plus `_ref` from ADR-005.
AUDIT_COLUMNS = ["_ingested_at", "_source_file", "_batch_id", "_ref"]


@pytest.mark.parametrize("table", TABLES, ids=TABLE_NAMES)
def test_every_table_ends_with_the_audit_columns(table):
    names = [column["bronze_name"] for column in table["columns"]]

    assert names[-len(AUDIT_COLUMNS) :] == AUDIT_COLUMNS


@pytest.mark.parametrize("table", TABLES, ids=TABLE_NAMES)
def test_bronze_names_are_unique_within_a_table(table):
    names = [column["bronze_name"] for column in table["columns"]]

    assert len(names) == len(set(names))


def test_table_names_are_unique_across_data_sets():
    names = TABLE_NAMES

    assert len(names) == len(set(names))


def test_every_endpoint_has_its_schemas():
    assert sorted(configs.SCHEMAS) == sorted(
        configs.MONTHLY_ENDPOINTS + configs.SNAPSHOT_ENDPOINTS
    )


def test_file_names_are_unique_within_a_data_set():
    for tables in configs.SCHEMAS.values():
        files = [table["file"] for table in tables]

        assert len(files) == len(set(files))
