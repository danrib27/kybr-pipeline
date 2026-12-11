import argparse
from importlib.metadata import version

from kybr_pipeline import (
    MissingDatabaseError,
    MissingTableError,
    ReleaseNotFoundError,
    SchemaMismatchError,
    configs,
    scripts,
)
from kybr_pipeline.bronze import SourceFormatError
from kybr_pipeline.logs import configure_logging
from kybr_pipeline.transfer import RawFileNotFoundError

parser = argparse.ArgumentParser(
    prog="kybr-pipeline",
    description="Know-Your-Business Pipeline for Brazil.",
)
parser.add_argument(
    "-V",
    "--version",
    action="version",
    version=f"%(prog)s {version('kybr-pipeline')}",
)
parser.add_argument(
    "-v",
    "--verbose",
    action="store_true",
    help="log every step at DEBUG level; overrides LOG_LEVEL",
)

subparsers = parser.add_subparsers(dest="command", required=True)

ingest = subparsers.add_parser(
    "ingest",
    help="download an open data set and upload it to S3",
)
ingest_subparsers = ingest.add_subparsers(dest="kind", required=True)

monthly = ingest_subparsers.add_parser(
    "monthly",
    help="data sets with one file per month, such as compras",
)
monthly.add_argument(
    "-l",
    "--label",
    dest="endpoint",
    required=True,
    choices=configs.MONTHLY_ENDPOINTS,
    help="the open data set to download",
)
monthly.add_argument(
    "-i",
    "--ref-ini",
    help="the first month, as YYYYMM; defaults to the current month",
)
monthly.add_argument(
    "-f",
    "--ref-fin",
    help="the last month, as YYYYMM; defaults to the current month",
)
monthly.set_defaults(func=scripts.ingest_monthly)

snapshot = ingest_subparsers.add_parser(
    "snapshot",
    help="data sets with only the latest day's file, such as ceis",
)
snapshot.add_argument(
    "-l",
    "--label",
    dest="endpoint",
    required=True,
    choices=configs.SNAPSHOT_ENDPOINTS,
    help="the open data set to download",
)
snapshot.set_defaults(func=scripts.ingest_snapshot)

release = ingest_subparsers.add_parser(
    "release",
    help="data sets of the Receita, a whole release per month, such as cnpj",
)
release.add_argument(
    "-l",
    "--label",
    dest="endpoint",
    required=True,
    choices=configs.RELEASE_ENDPOINTS,
    help="the data set to download",
)
release.add_argument(
    "-r",
    "--ref",
    help="the month of the release, as YYYYMM; defaults to the latest one",
)
release.set_defaults(func=scripts.ingest_release)

load = subparsers.add_parser(
    "load",
    help="load a raw zip from S3 into the bronze tables of its data set",
)
load_subparsers = load.add_subparsers(dest="kind", required=True)

load_monthly = load_subparsers.add_parser(
    "monthly",
    help="data sets with one file per month, such as compras",
)
load_monthly.add_argument(
    "-l",
    "--label",
    dest="endpoint",
    required=True,
    choices=configs.MONTHLY_ENDPOINTS,
    help="the data set to load",
)
load_monthly.add_argument(
    "-i",
    "--ref-ini",
    help="the first month, as YYYYMM; defaults to the current month",
)
load_monthly.add_argument(
    "-f",
    "--ref-fin",
    help="the last month, as YYYYMM; defaults to the current month",
)
load_monthly.add_argument(
    "--batch-id",
    help="the id of this load, as an Airflow run_id; defaults to a new UUID",
)
load_monthly.set_defaults(func=scripts.load_monthly)

load_snapshot = load_subparsers.add_parser(
    "snapshot",
    help="data sets with only the latest day's file, such as ceis",
)
load_snapshot.add_argument(
    "-l",
    "--label",
    dest="endpoint",
    required=True,
    choices=configs.SNAPSHOT_ENDPOINTS,
    help="the data set to load",
)
load_snapshot.add_argument(
    "-r",
    "--ref",
    help="the day, as YYYYMMDD; defaults to the latest file in raw/",
)
load_snapshot.add_argument(
    "--batch-id",
    help="the id of this load, as an Airflow run_id; defaults to a new UUID",
)
load_snapshot.set_defaults(func=scripts.load_snapshot)

setup = subparsers.add_parser(
    "setup",
    help="create the bronze tables that don't exist yet",
)
setup.set_defaults(func=scripts.setup)


def main() -> None:
    """Run the `kybr-pipeline` command typed on the command line.

    Each subcommand calls its function in `kybr_pipeline.scripts`. An
    invalid reference ends with a usage error, like any other bad
    argument. A missing bronze database or table, a missing raw file,
    and a raw file or bronze table that does not match `config.yaml`
    end with their message and exit status 1.
    """
    args = parser.parse_args()
    try:
        configure_logging(args.verbose)

    except ValueError as e:
        parser.error(f"invalid LOG_LEVEL: {e}")

    try:
        args.func(args)

    except scripts.InvalidReferenceError as e:
        parser.error(str(e))

    except (
        MissingDatabaseError,
        MissingTableError,
        RawFileNotFoundError,
        ReleaseNotFoundError,
        SchemaMismatchError,
        SourceFormatError,
    ) as e:
        parser.exit(1, f"{parser.prog}: error: {e}\n")


if __name__ == "__main__":
    main()
