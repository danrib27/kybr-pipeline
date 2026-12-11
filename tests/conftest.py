import io
import logging
import os
import zipfile
from pathlib import Path

import pytest

# `kybr_pipeline.configs` reads the file on import, so this must be set
# before any test module imports the package. It makes the tests work
# from any directory, not only from the project root.
os.environ.setdefault(
    "KYBR_PIPELINE_CONFIG",
    str(Path(__file__).parents[1] / "config.yaml"),
)


class FakePipeline:
    """Stands in for `Pipeline` in `scripts`, recording its calls.

    An instance is also its own class: `Pipeline()` returns it, so the
    test reads the `ingest_portal_file` calls in `calls`, the
    `ingest_receita_release` calls in `releases`, and the `load` calls
    in `loads`, with the batch id of each in `batch_ids`. All raise the
    error set in `errors` for a reference.
    """

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.releases: list[tuple[str, str]] = []
        self.loads: list[tuple[str, str]] = []
        self.batch_ids: list[str | None] = []
        self.errors: dict[str, Exception] = {}

    def __call__(self):
        return self

    def ingest_portal_file(self, endpoint, ref):
        self.calls.append((endpoint, ref))
        if ref in self.errors:
            raise self.errors[ref]

    def ingest_receita_release(self, endpoint, ref):
        self.releases.append((endpoint, ref))
        if ref in self.errors:
            raise self.errors[ref]

    def load(self, endpoint, ref, batch_id=None):
        self.loads.append((endpoint, ref))
        self.batch_ids.append(batch_id)
        if ref in self.errors:
            raise self.errors[ref]


@pytest.fixture
def pipeline(monkeypatch):
    fake = FakePipeline()
    monkeypatch.setattr("kybr_pipeline.scripts.Pipeline", fake)
    return fake


@pytest.fixture
def package_logger(monkeypatch):
    """Give the `kybr_pipeline` logger, restoring its level afterwards.

    `LOG_LEVEL` is removed from the environment, so the default applies.
    """
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logger = logging.getLogger("kybr_pipeline")
    level = logger.level
    yield logger
    logger.setLevel(level)


def source_columns(table):
    """Give the columns of a table that come from its CSV."""
    return [
        c for c in table["columns"] if not c["bronze_name"].startswith("_")
    ]


def make_csv(header, rows):
    """Write a CSV in the portal's format: latin-1, `;`, all quoted."""
    lines = [
        ";".join(f'"{value}"' for value in line) for line in [header, *rows]
    ]
    return "\r\n".join(lines).encode("latin-1") + b"\r\n"


@pytest.fixture
def make_zip():
    """Give a function that builds the zip of one reference in memory.

    It takes the reference, the tables and, optionally, the rows of
    each CSV by table name, each row with the source columns of the
    table. A table with no rows gets a CSV with only the header.
    """

    def build(ref, tables, rows=None):
        rows = rows or {}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for table in tables:
                header = [c["name"] for c in source_columns(table)]
                archive.writestr(
                    f"{ref}_{table['file']}.csv",
                    make_csv(header, rows.get(table["name"], [])),
                )
        return buffer.getvalue()

    return build
