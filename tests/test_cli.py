import logging
from unittest.mock import create_autospec

import pytest

from kybr_pipeline import (
    MissingDatabaseError,
    MissingTableError,
    Pipeline,
    ReleaseNotFoundError,
    SchemaMismatchError,
    cli,
    scripts,
)
from kybr_pipeline.bronze import SourceFormatError
from kybr_pipeline.transfer import RawFileNotFoundError


@pytest.fixture
def pipeline_class(monkeypatch):
    """Replace `Pipeline` in `scripts` with a mock of the same API."""
    mock = create_autospec(Pipeline)
    monkeypatch.setattr("kybr_pipeline.scripts.Pipeline", mock)
    return mock


def run(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["kybr-pipeline", *argv])
    cli.main()


def test_ingest_monthly_runs_the_range(monkeypatch, pipeline):
    run(
        monkeypatch,
        "ingest",
        "monthly",
        "-l",
        "compras",
        "-i",
        "202501",
        "-f",
        "202502",
    )

    assert pipeline.calls == [("compras", "202501"), ("compras", "202502")]


def test_ingest_snapshot_runs(monkeypatch, pipeline):
    run(monkeypatch, "ingest", "snapshot", "-l", "cnep")

    assert len(pipeline.calls) == 1
    assert pipeline.calls[0][0] == "cnep"


def test_invalid_reference_is_a_usage_error(monkeypatch, pipeline, capsys):
    with pytest.raises(SystemExit) as excinfo:
        run(
            monkeypatch,
            "ingest",
            "monthly",
            "-l",
            "compras",
            "-i",
            "202413",
        )

    assert excinfo.value.code == 2
    assert "invalid reference '202413'" in capsys.readouterr().err
    assert pipeline.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["ingest", "monthly"], id="no label"),
        pytest.param(["ingest", "monthly", "-l", "ceis"], id="snapshot label"),
        pytest.param(
            ["ingest", "snapshot", "-l", "compras"], id="monthly label"
        ),
        pytest.param(
            ["ingest", "snapshot", "-l", "ceis", "-i", "202501"],
            id="snapshot reference",
        ),
    ],
)
def test_bad_arguments_are_usage_errors(monkeypatch, pipeline, argv):
    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, *argv)

    assert excinfo.value.code == 2
    assert pipeline.calls == []


@pytest.mark.usefixtures("pipeline")
def test_verbose_logs_at_debug(monkeypatch, package_logger):
    run(monkeypatch, "-v", "ingest", "snapshot", "-l", "ceis")

    assert package_logger.level == logging.DEBUG


@pytest.mark.usefixtures("package_logger")
def test_invalid_log_level_is_a_usage_error(monkeypatch, pipeline, capsys):
    monkeypatch.setenv("LOG_LEVEL", "LOUD")

    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, "ingest", "snapshot", "-l", "ceis")

    assert excinfo.value.code == 2
    assert "invalid LOG_LEVEL" in capsys.readouterr().err
    assert pipeline.calls == []


def test_setup_creates_the_tables(monkeypatch, pipeline_class):
    run(monkeypatch, "setup")

    pipeline_class.return_value.setup.assert_called_once_with()


def test_setup_missing_database_exits_with_its_message(
    monkeypatch, pipeline_class, capsys
):
    pipeline_class.return_value.setup.side_effect = MissingDatabaseError(
        "no bronze database"
    )

    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, "setup")

    assert excinfo.value.code == 1
    assert capsys.readouterr().err == (
        "kybr-pipeline: error: no bronze database\n"
    )


def test_load_monthly_runs_the_range(monkeypatch, pipeline):
    run(
        monkeypatch,
        "load",
        "monthly",
        "-l",
        "licitacoes",
        "-i",
        "202402",
        "-f",
        "202403",
    )

    assert pipeline.loads == [
        ("licitacoes", "202402"),
        ("licitacoes", "202403"),
    ]


def test_load_snapshot_runs_the_given_day(monkeypatch, pipeline):
    run(monkeypatch, "load", "snapshot", "-l", "cnep", "-r", "20261119")

    assert pipeline.loads == [("cnep", "20261119")]


def test_load_invalid_reference_is_a_usage_error(
    monkeypatch, pipeline, capsys
):
    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, "load", "snapshot", "-l", "ceis", "-r", "202611")

    assert excinfo.value.code == 2
    assert "invalid reference '202611': use YYYYMMDD" in (
        capsys.readouterr().err
    )


def test_ingest_release_runs(monkeypatch, pipeline):
    run(monkeypatch, "ingest", "release", "-l", "cnpj", "-r", "202404")

    assert pipeline.releases == [("cnpj", "202404")]


def test_ingest_release_without_a_release_exits_with_its_message(
    monkeypatch, capsys
):
    def latest_release(endpoint):
        raise ReleaseNotFoundError("no release folder")

    monkeypatch.setattr(scripts, "latest_release", latest_release)

    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, "ingest", "release", "-l", "cnpj")

    assert excinfo.value.code == 1
    assert capsys.readouterr().err == (
        "kybr-pipeline: error: no release folder\n"
    )


@pytest.mark.parametrize(
    "error",
    [
        MissingTableError("no bronze.ceis table"),
        RawFileNotFoundError("no raw file"),
        SourceFormatError("bad header"),
        SchemaMismatchError("bronze.ceis:\n  - extra: not in config.yaml"),
    ],
    ids=[
        "missing table",
        "missing raw file",
        "bad source file",
        "table differs",
    ],
)
def test_load_errors_exit_with_their_message(
    monkeypatch, pipeline, capsys, error
):
    pipeline.errors["20261119"] = error

    with pytest.raises(SystemExit) as excinfo:
        run(monkeypatch, "load", "snapshot", "-l", "ceis", "-r", "20261119")

    assert excinfo.value.code == 1
    assert capsys.readouterr().err.endswith(f"kybr-pipeline: error: {error}\n")


def test_load_passes_the_batch_id(monkeypatch, pipeline):
    run(
        monkeypatch,
        "load",
        "snapshot",
        "-l",
        "ceis",
        "-r",
        "20261119",
        "--batch-id",
        "run-1",
    )

    assert pipeline.batch_ids == ["run-1"]
