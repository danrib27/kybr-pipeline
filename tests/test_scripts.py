import argparse
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from types import SimpleNamespace

import pytest
import requests

from kybr_pipeline import ReleaseNotFoundError, configs, scripts
from kybr_pipeline.transfer import RawFileNotFoundError

# 2026-11-05 01:00 UTC is still 2026-11-04 in Belém (UTC-3).
NOW_UTC = datetime(2026, 11, 5, 1, 0, tzinfo=UTC)


class FrozenDatetime(datetime):
    """A `datetime` whose `now` always returns `NOW_UTC`."""

    @classmethod
    def now(cls, tz=None):
        return NOW_UTC.astimezone(tz)


def http_error(status=None):
    """Build the `HTTPError` that `raise_for_status` raises."""
    if status is None:
        return requests.HTTPError("no response")

    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status}", response=response)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(scripts, "datetime", FrozenDatetime)


def monthly_args(ref_ini=None, ref_fin=None, batch_id=None):
    return argparse.Namespace(
        endpoint="compras", ref_ini=ref_ini, ref_fin=ref_fin, batch_id=batch_id
    )


def snapshot_args():
    return argparse.Namespace(endpoint="ceis")


def test_validate_ref_accepts_a_real_month():
    scripts.validate_ref("202508")


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param("202413", id="month 13"),
        pytest.param("2025-08", id="separator"),
        pytest.param("20250801", id="a day"),
        pytest.param("20258", id="one digit month"),
    ],
)
def test_validate_ref_rejects_an_invalid_reference(ref):
    with pytest.raises(scripts.InvalidReferenceError, match="YYYYMM"):
        scripts.validate_ref(ref)


def test_ingest_monthly_defaults_to_the_current_month_in_belem(pipeline):
    scripts.ingest_monthly(monthly_args())

    assert pipeline.calls == [("compras", "202611")]


def test_ingest_monthly_ingests_every_month_in_the_range(pipeline):
    scripts.ingest_monthly(monthly_args("202511", "202602"))

    assert pipeline.calls == [
        ("compras", "202511"),
        ("compras", "202512"),
        ("compras", "202601"),
        ("compras", "202602"),
    ]


def test_ingest_monthly_rejects_ref_ini_after_ref_fin(pipeline):
    with pytest.raises(scripts.InvalidReferenceError):
        scripts.ingest_monthly(monthly_args("202603", "202601"))

    assert pipeline.calls == []


def test_ingest_monthly_rejects_an_invalid_reference(pipeline):
    with pytest.raises(scripts.InvalidReferenceError, match="202413"):
        scripts.ingest_monthly(monthly_args("202501", "202413"))

    assert pipeline.calls == []


def test_ingest_snapshot_downloads_today_in_belem(pipeline):
    scripts.ingest_snapshot(snapshot_args())

    assert pipeline.calls == [("ceis", "20261104")]


@pytest.mark.parametrize(
    "status", [HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND]
)
def test_ingest_snapshot_falls_back_to_yesterday(pipeline, status):
    pipeline.errors["20261104"] = http_error(status)

    scripts.ingest_snapshot(snapshot_args())

    assert pipeline.calls == [("ceis", "20261104"), ("ceis", "20261103")]


def test_ingest_snapshot_reraises_other_http_errors(pipeline):
    error = http_error(HTTPStatus.INTERNAL_SERVER_ERROR)
    pipeline.errors["20261104"] = error

    with pytest.raises(requests.HTTPError) as excinfo:
        scripts.ingest_snapshot(snapshot_args())

    assert excinfo.value is error
    assert pipeline.calls == [("ceis", "20261104")]


def test_ingest_snapshot_reraises_an_error_without_response(pipeline):
    pipeline.errors["20261104"] = http_error()

    with pytest.raises(requests.HTTPError, match="no response"):
        scripts.ingest_snapshot(snapshot_args())

    assert pipeline.calls == [("ceis", "20261104")]


def test_ingest_monthly_logs_the_range(pipeline, caplog):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")

    scripts.ingest_monthly(monthly_args("202511", "202602"))

    assert caplog.messages == [
        "Ingesting compras: 4 month(s), 202511 to 202602"
    ]


def test_ingest_monthly_logs_the_month_that_fails(pipeline, caplog):
    caplog.set_level(logging.INFO, logger="kybr_pipeline")
    error = http_error(HTTPStatus.INTERNAL_SERVER_ERROR)
    pipeline.errors["202512"] = error

    with pytest.raises(requests.HTTPError):
        scripts.ingest_monthly(monthly_args("202511", "202602"))

    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == f"compras 202512 failed: HTTPError: {error}"
    assert pipeline.calls == [("compras", "202511"), ("compras", "202512")]


def test_ingest_snapshot_logs_the_fallback_to_yesterday(pipeline, caplog):
    pipeline.errors["20261104"] = http_error(HTTPStatus.NOT_FOUND)

    scripts.ingest_snapshot(snapshot_args())

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "ceis 20261104 is not published (HTTP 404); falling back to 20261103"
    )


def test_ingest_snapshot_does_not_warn_without_a_fallback(pipeline, caplog):
    scripts.ingest_snapshot(snapshot_args())

    assert caplog.records == []


def test_validate_ref_accepts_a_real_day():
    scripts.validate_ref("20261119", "%Y%m%d")


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param("202611", id="a month"),
        pytest.param("2026-11-19", id="separator"),
    ],
)
def test_validate_ref_rejects_an_invalid_day(ref):
    with pytest.raises(scripts.InvalidReferenceError, match="YYYYMMDD"):
        scripts.validate_ref(ref, "%Y%m%d")


def test_load_monthly_loads_every_month_in_the_range(pipeline):
    scripts.load_monthly(monthly_args("202512", "202602"))

    assert pipeline.loads == [
        ("compras", "202512"),
        ("compras", "202601"),
        ("compras", "202602"),
    ]
    assert pipeline.calls == []


def test_load_monthly_defaults_to_the_current_month_in_belem(pipeline):
    scripts.load_monthly(monthly_args())

    assert pipeline.loads == [("compras", "202611")]


def test_load_monthly_rejects_an_invalid_reference(pipeline):
    with pytest.raises(scripts.InvalidReferenceError):
        scripts.load_monthly(monthly_args("202413"))

    assert pipeline.loads == []


def test_load_monthly_logs_the_failed_month_and_stops(pipeline, caplog):
    pipeline.errors["202601"] = RuntimeError("boom:\n  - detail")

    with pytest.raises(RuntimeError, match="boom"):
        scripts.load_monthly(monthly_args("202512", "202602"))

    assert pipeline.loads == [("compras", "202512"), ("compras", "202601")]
    assert (
        "compras 202601 failed: RuntimeError: boom:\n  - detail"
        in caplog.messages
    )


@pytest.fixture
def raw_keys(monkeypatch):
    """Stand in for `list_keys`, giving the keys in the list it returns."""
    keys: list[str] = []
    calls: list[tuple[str, str]] = []

    def list_keys(bucket_name, prefix):
        calls.append((bucket_name, prefix))
        return sorted(keys)

    monkeypatch.setattr(scripts, "list_keys", list_keys)
    return SimpleNamespace(keys=keys, calls=calls)


def load_snapshot_args(ref=None, batch_id=None):
    return argparse.Namespace(endpoint="ceis", ref=ref, batch_id=batch_id)


def test_load_snapshot_loads_the_given_day(pipeline, raw_keys):
    scripts.load_snapshot(load_snapshot_args("20261118"))

    assert pipeline.loads == [("ceis", "20261118")]
    assert raw_keys.calls == []


def test_load_snapshot_defaults_to_the_latest_raw_file(pipeline, raw_keys):
    raw_keys.keys.extend(
        ["raw/ceis/20261120_CEIS.zip", "raw/ceis/20261119_CEIS.zip"]
    )

    scripts.load_snapshot(load_snapshot_args())

    assert pipeline.loads == [("ceis", "20261120")]
    assert raw_keys.calls == [(configs.BUCKET_NAME, "raw/ceis/")]


def test_load_snapshot_fails_without_a_raw_file(pipeline, raw_keys):
    with pytest.raises(RawFileNotFoundError, match=r"raw/ceis/;.*ingest"):
        scripts.load_snapshot(load_snapshot_args())

    assert pipeline.loads == []


def test_load_snapshot_rejects_an_invalid_day(pipeline, raw_keys):
    with pytest.raises(scripts.InvalidReferenceError, match="YYYYMMDD"):
        scripts.load_snapshot(load_snapshot_args("202611"))

    assert pipeline.loads == []


def test_load_monthly_gives_every_month_the_batch_id(pipeline):
    scripts.load_monthly(monthly_args("202512", "202601", batch_id="run-1"))

    assert pipeline.batch_ids == ["run-1", "run-1"]


def test_load_snapshot_passes_the_batch_id(pipeline, raw_keys):
    scripts.load_snapshot(load_snapshot_args("20261118", batch_id="run-1"))

    assert pipeline.batch_ids == ["run-1"]


@pytest.fixture
def share(monkeypatch):
    """Give the Receita's share these folders in `CNPJ/`."""
    listing = ["2026-09/", "2026-11/", "2026-10/", "LEIA-ME.txt", "temp/"]
    listed = []

    def list_folder(url):
        listed.append(url)
        return listing

    monkeypatch.setattr(scripts, "list_folder", list_folder)
    return SimpleNamespace(listing=listing, listed=listed)


def release_args(ref=None):
    return argparse.Namespace(endpoint="cnpj", ref=ref)


def test_ingest_release_defaults_to_the_latest_release(pipeline, share):
    scripts.ingest_release(release_args())

    assert share.listed == [f"{configs.RECEITA_URL}/CNPJ"]
    assert pipeline.releases == [("cnpj", "202611")]


def test_ingest_release_ingests_the_given_release(pipeline, share):
    scripts.ingest_release(release_args("202404"))

    assert share.listed == []
    assert pipeline.releases == [("cnpj", "202404")]


def test_ingest_release_rejects_an_invalid_reference(pipeline, share):
    with pytest.raises(scripts.InvalidReferenceError):
        scripts.ingest_release(release_args("2026-11"))

    assert pipeline.releases == []


def test_ingest_release_fails_without_a_release_folder(pipeline, share):
    share.listing[:] = ["LEIA-ME.txt", "temp/"]

    with pytest.raises(ReleaseNotFoundError, match="2026-11/"):
        scripts.ingest_release(release_args())

    assert pipeline.releases == []
