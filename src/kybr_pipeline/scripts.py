import argparse
import functools
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from http import HTTPStatus

import requests

from kybr_pipeline import Pipeline, configs
from kybr_pipeline.transfer import RawFileNotFoundError, list_folder, list_keys
from kybr_pipeline.utils import TIMEZONE, calculate_refs

logger = logging.getLogger(__name__)

# Status the portal returns for a daily file that is not published.
MISSING_FILE_STATUS = {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}


class InvalidReferenceError(ValueError):
    """A reference that is not a real YYYYMM month or YYYYMMDD day."""


class ReleaseNotFoundError(LookupError):
    """The Receita's share has no release of a data set."""


def validate_ref(ref: str, fmt: str = "%Y%m") -> None:
    """Check that a reference is a real month, or a real day.

    Args:
        ref: The reference, as 'YYYYMM', or as `fmt` gives it.
        fmt: The `strptime` format of the reference: '%Y%m' for a month,
            '%Y%m%d' for a day.

    Raises:
        InvalidReferenceError: If the reference has another format, such
            as '20258', or is not a real month or day, such as '202413'.
    """
    label = fmt.replace("%Y", "YYYY").replace("%m", "MM").replace("%d", "DD")
    message = f"invalid reference {ref!r}: use {label}"
    try:
        parsed = datetime.strptime(ref, fmt).replace(tzinfo=TIMEZONE)

    except ValueError as e:
        raise InvalidReferenceError(message) from e

    # strptime's %m also takes one digit, so '20258' would pass.
    if parsed.strftime(fmt) != ref:
        raise InvalidReferenceError(message)


def month_range(args: argparse.Namespace) -> list[str]:
    """Give the months of `--ref-ini` to `--ref-fin`, both included.

    A missing reference defaults to the current month in Belém.

    Args:
        args: The parsed command line, with `ref_ini` and `ref_fin`.

    Returns:
        The months, as 'YYYYMM', in order.

    Raises:
        InvalidReferenceError: If a reference is invalid or ref_ini comes
            after ref_fin.
    """
    current_ref = datetime.now(TIMEZONE).strftime("%Y%m")
    ref_ini = args.ref_ini or current_ref
    ref_fin = args.ref_fin or current_ref

    for ref in (ref_ini, ref_fin):
        validate_ref(ref)

    try:
        return calculate_refs(ref_ini, ref_fin)

    except ValueError as e:
        raise InvalidReferenceError(str(e)) from e


def run_months(
    step: Callable[[str, str], object], endpoint: str, refs: list[str]
) -> None:
    """Run a step of the pipeline for each month, stopping at a failure.

    A failed month is logged before its error stops the run.

    Args:
        step: The step, as `Pipeline().ingest_portal_file`, called with
            the endpoint and each month.
        endpoint: The data set.
        refs: The months, as 'YYYYMM'.
    """
    for ref in refs:
        try:
            step(endpoint, ref)

        except Exception as e:
            # The error is re-raised with its traceback, so only name
            # it here instead of logging the traceback twice. Its text,
            # not its repr, so a message of many lines keeps them.
            logger.error(  # noqa: TRY400
                "%s %s failed: %s: %s", endpoint, ref, type(e).__name__, e
            )
            raise


def ingest_monthly(args: argparse.Namespace) -> None:
    """Run `ingest monthly`: download every month in the range.

    A missing reference defaults to the current month in Belém. Each
    month logs one line with its result, and a failed month is logged
    before its error stops the backfill.

    Args:
        args: The parsed command line, with `endpoint`, `ref_ini` and
            `ref_fin`.

    Raises:
        InvalidReferenceError: If a reference is invalid or ref_ini comes
            after ref_fin.
    """
    references = month_range(args)
    logger.info(
        "Ingesting %s: %d month(s), %s to %s",
        args.endpoint,
        len(references),
        references[0],
        references[-1],
    )
    run_months(Pipeline().ingest_portal_file, args.endpoint, references)


def ingest_snapshot(args: argparse.Namespace) -> None:
    """Run `ingest snapshot`: download the latest daily file.

    The portal keeps only the file of the latest published day, and
    today's file may not be out yet, so it tries today first and falls
    back to yesterday, with a warning.

    Args:
        args: The parsed command line, with `endpoint`.
    """
    today = datetime.now(TIMEZONE)
    pipeline = Pipeline()

    try:
        pipeline.ingest_portal_file(args.endpoint, today.strftime("%Y%m%d"))

    except requests.HTTPError as e:
        response = e.response
        if response is None or response.status_code not in MISSING_FILE_STATUS:
            raise

        yesterday = today - timedelta(days=1)
        logger.warning(
            "%s %s is not published (HTTP %d); falling back to %s",
            args.endpoint,
            today.strftime("%Y%m%d"),
            response.status_code,
            yesterday.strftime("%Y%m%d"),
        )
        pipeline.ingest_portal_file(
            args.endpoint, yesterday.strftime("%Y%m%d")
        )


def latest_release(endpoint: str) -> str:
    """Find the latest release of a data set in the Receita's share.

    Args:
        endpoint: The data set, one of `configs.RELEASE_ENDPOINTS`.

    Returns:
        The month of the latest release folder, as 'YYYYMM'.

    Raises:
        ReleaseNotFoundError: If the share has no release folder.
    """
    folder = f"{configs.RECEITA_URL}/{endpoint.upper()}"
    releases = [
        name
        for name in list_folder(folder)
        if re.fullmatch(r"\d{4}-\d{2}/", name)
    ]
    if not releases:
        raise ReleaseNotFoundError(
            f"no release folder, as 2026-11/, in {folder}"
        )

    return max(releases).replace("-", "").removesuffix("/")


def ingest_release(args: argparse.Namespace) -> None:
    """Run `ingest release`: download one release of the Receita.

    Without `--ref`, it downloads the latest release in the share.

    Args:
        args: The parsed command line, with `endpoint` and `ref`.

    Raises:
        InvalidReferenceError: If the reference is not a real month.
        ReleaseNotFoundError: If `--ref` is not given and the share has
            no release.
    """
    ref = args.ref or latest_release(args.endpoint)
    validate_ref(ref)
    Pipeline().ingest_receita_release(args.endpoint, ref)


def setup(args: argparse.Namespace) -> None:
    """Run `setup`: create the bronze tables that don't exist yet.

    Args:
        args: The parsed command line; `setup` takes no arguments.
    """
    Pipeline().setup()


def load_monthly(args: argparse.Namespace) -> None:
    """Run `load monthly`: load every month in the range into bronze.

    A missing reference defaults to the current month in Belém. A
    failed month is logged before its error stops the backfill. Every
    month gets the batch id given, or a new one of its own.

    Args:
        args: The parsed command line, with `endpoint`, `ref_ini`,
            `ref_fin` and `batch_id`.

    Raises:
        InvalidReferenceError: If a reference is invalid or ref_ini comes
            after ref_fin.
    """
    references = month_range(args)
    logger.info(
        "Loading %s: %d month(s), %s to %s",
        args.endpoint,
        len(references),
        references[0],
        references[-1],
    )
    load = functools.partial(Pipeline().load, batch_id=args.batch_id)
    run_months(load, args.endpoint, references)


def load_snapshot(args: argparse.Namespace) -> None:
    """Run `load snapshot`: load one day's file into bronze.

    Without `--ref`, it loads the latest file in the raw zone.

    Args:
        args: The parsed command line, with `endpoint`, `ref` and
            `batch_id`.

    Raises:
        InvalidReferenceError: If the reference is not a real day.
        RawFileNotFoundError: If the raw zone has no file of the data
            set.
    """
    ref = args.ref
    if ref is None:
        prefix = f"raw/{args.endpoint}/"
        keys = list_keys(configs.BUCKET_NAME, prefix)
        if not keys:
            raise RawFileNotFoundError(
                f"no raw file at s3://{configs.BUCKET_NAME}/{prefix}; "
                "download one with `kybr-pipeline ingest`"
            )
        # The keys start with the day, as raw/ceis/20261119_CEIS.zip.
        ref = keys[-1].removeprefix(prefix).split("_")[0]

    validate_ref(ref, "%Y%m%d")
    Pipeline().load(args.endpoint, ref, batch_id=args.batch_id)
