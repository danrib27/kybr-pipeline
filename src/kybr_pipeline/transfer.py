import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import boto3
import requests
from botocore.exceptions import ClientError, NoCredentialsError
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

logger = logging.getLogger(__name__)

# Status of transient portal errors, worth another try.
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# Requests that only read, so safe to send again.
RETRY_METHODS = frozenset({"GET", "PROPFIND"})
# The WebDAV namespace of the elements of a PROPFIND answer.
DAV = "{DAV:}"


class RawFileNotFoundError(FileNotFoundError):
    """No raw file in S3 for a reference of a data set."""


@dataclass(frozen=True)
class RawFile:
    """A raw file read from S3.

    Attributes:
        key: The key of the object, as `raw/compras/202402_Compras.zip`.
        body: The content of the file.
        last_modified: When the object was uploaded, in UTC.
    """

    key: str
    body: bytes
    last_modified: datetime


def retry_session(retries: int, backoff_factor: float) -> requests.Session:
    """Build a session that retries transient errors with backoff.

    Connection errors, timeouts and the status in `RETRY_STATUS` are
    retried, waiting `backoff_factor * 2 ** (n - 1)` seconds before the
    n-th retry, or what the `Retry-After` header asks. Other errors,
    such as 403 and 404, are not retried.

    Args:
        retries: The number of retries after the first try.
        backoff_factor: The base, in seconds, of the exponential wait.

    Returns:
        A session that applies the retries to HTTP and HTTPS URLs.
    """
    retry = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=RETRY_STATUS,
        allowed_methods=RETRY_METHODS,
        # Give back the last response, so the caller gets an HTTPError.
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def download_file(
    url: str,
    output_dir: Path,
    chunk_size: int,
    timeout: float = 30,
    retries: int = 5,
    backoff_factor: float = 1,
) -> Path:
    """Download a file from a URL into a directory, keeping its name.

    The portal redirects the request to the zip file, and the name is the
    last part of that final URL. For example, a request to
    `.../download-de-dados/compras/202508` is redirected to
    `.../saida/compras/202508_Compras.zip`, which is saved as
    `202508_Compras.zip`.

    Transient errors are retried with exponential backoff (see
    `retry_session`), so a temporary portal failure doesn't stop a
    backfill. A 403 or 404 fails at once.

    Args:
        url: The URL of the file to download.
        output_dir: The directory where the file will be saved.
        chunk_size: The number of bytes written to disk at a time.
        timeout: Seconds to wait for the server before giving up.
        retries: The number of retries after the first try.
        backoff_factor: The base, in seconds, of the wait between
            retries.

    Returns:
        The path of the saved file.

    Raises:
        requests.HTTPError: If the server answers with an error status,
            at once or after the last retry.
        requests.ConnectionError: If the server can't be reached or
            keeps timing out after the last retry.
    """
    logger.debug("Downloading %s", url)
    with (
        retry_session(retries, backoff_factor) as session,
        session.get(url, stream=True, timeout=timeout) as response,
    ):
        response.raise_for_status()

        # File name from the final URL, after the redirect.
        output_path = output_dir / Path(urlparse(response.url).path).name
        with output_path.open("wb") as f:
            for chunk in response.iter_content(chunk_size=chunk_size):
                f.write(chunk)

    return output_path


def list_folder(
    url: str,
    timeout: float = 30,
    retries: int = 5,
    backoff_factor: float = 1,
) -> list[str]:
    """List a folder of a WebDAV server, as the Receita's public share.

    Unlike the portal, whose URLs name each file, the Receita publishes
    a release as a folder of a Nextcloud share, with files that can
    change from one release to the next, so the folder is listed before
    anything is downloaded.

    Nextcloud serves its folders over WebDAV, where listing a folder is
    an HTTP request of method `PROPFIND`. The header `Depth: 1` asks
    for the folder's direct children only (`0` would give the folder
    alone, `infinity` every descendant). The server answers
    `207 Multi-Status`, an XML with one `<d:response>` per item, the
    folder itself included, each with its path, quoted, in `<d:href>`:

        <d:multistatus xmlns:d="DAV:">
          <d:response><d:href>/dav/CNPJ/2026-11/</d:href>...
          <d:response><d:href>/dav/CNPJ/2026-11/Cnaes.zip</d:href>...
          <d:response><d:href>/dav/CNPJ/2026-11/Leia%20me.txt</d:href>...
        </d:multistatus>

    Only the paths are read: the folder's own is dropped, and each
    other one gives the name after the folder's path, unquoted. Other
    properties of the answer, as sizes and dates, are left out.

    Transient errors are retried as in `download_file`, since
    `PROPFIND` only reads (see `RETRY_METHODS`).

    Args:
        url: The URL of the folder, with or without a trailing `/`.
        timeout: Seconds to wait for the server before giving up.
        retries: The number of retries after the first try.
        backoff_factor: The base, in seconds, of the wait between
            retries.

    Returns:
        The names of the children, sorted, a folder ending in `/`, as
        `['2026-10/', '2026-11/', 'LICENCA.txt']`.

    Raises:
        requests.HTTPError: If the server answers with an error status,
            as 404 for a folder that does not exist.
        requests.ConnectionError: If the server can't be reached or
            keeps timing out after the last retry.
        ValueError: If a path of the answer is not inside the folder.
    """
    # WebDAV tells a folder by its trailing `/`.
    folder = url.rstrip("/") + "/"
    logger.debug("Listing %s", folder)
    with (
        retry_session(retries, backoff_factor) as session,
        session.request(
            "PROPFIND", folder, headers={"Depth": "1"}, timeout=timeout
        ) as response,
    ):
        response.raise_for_status()
        # The answer comes from the server the config names, and
        # ElementTree resolves no external entity.
        root = ET.fromstring(response.content)  # noqa: S314

    base = unquote(urlparse(folder).path)
    # ElementTree writes `d:href` as `{DAV:}href`, with its namespace.
    # Each href is a path, quoted; one is the folder itself.
    paths = [unquote(href.text or "") for href in root.iter(f"{DAV}href")]
    # A name is what follows the folder's path. An href elsewhere, as an
    # absolute URL, would give a whole path as a name, and so a wrong
    # key in S3.
    outside = [path for path in paths if not path.startswith(base)]
    if outside:
        raise ValueError(
            f"the listing of {folder} has paths outside it: {outside}"
        )

    return sorted(path.removeprefix(base) for path in paths if path != base)


def upload_2_s3(file_path: Path, bucket_name: str, object_name: str) -> None:
    """Upload a file to an S3 bucket.

    The credentials come from the environment (`AWS_ACCESS_KEY_ID` and
    `AWS_SECRET_ACCESS_KEY`) or from `~/.aws/credentials`, and the
    region from `AWS_REGION`.

    Args:
        file_path: The local path of the file to upload.
        bucket_name: The name of the S3 bucket.
        object_name: The name of the object in the S3 bucket.

    Raises:
        RuntimeError: If the credentials are missing or S3 rejects the
            upload.
    """
    logger.debug(
        "Uploading %s to s3://%s/%s", file_path, bucket_name, object_name
    )
    s3_client = boto3.client(service_name="s3")
    try:
        s3_client.upload_file(str(file_path), bucket_name, object_name)
    except (NoCredentialsError, ClientError) as e:
        raise RuntimeError(
            f"Failed to upload {file_path} to s3://{bucket_name}/{object_name}"
        ) from e


def list_keys(bucket_name: str, prefix: str) -> list[str]:
    """List the keys of the objects under a prefix, sorted.

    Args:
        bucket_name: The name of the S3 bucket.
        prefix: The start of the keys, as `raw/compras/202402_`.

    Returns:
        The keys, in ascending order, from every page of the listing.

    Raises:
        RuntimeError: If the credentials are missing or S3 rejects the
            listing.
    """
    s3_client = boto3.client(service_name="s3")
    pages = s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket_name, Prefix=prefix
    )
    try:
        # Each turn of `for page in pages` is one list_objects_v2 call,
        # of up to 1,000 objects; the paginator passes the continuation
        # token on until the last page. Nothing is requested before the
        # loop, so S3 errors raise here. A page with no objects has no
        # "Contents" key, so an empty prefix gives an empty list.
        return sorted(
            item["Key"] for page in pages for item in page.get("Contents", [])
        )

    except (NoCredentialsError, ClientError) as e:
        raise RuntimeError(
            f"Failed to list s3://{bucket_name}/{prefix}"
        ) from e


def read_raw_file(bucket_name: str, prefix: str) -> RawFile:
    """Read the one object under a prefix of the raw zone.

    Args:
        bucket_name: The name of the S3 bucket.
        prefix: The start of the key, as `raw/compras/202402_`.

    Returns:
        The object, with its key and upload time.

    Raises:
        RawFileNotFoundError: If no object, or more than one, starts
            with the prefix.
        RuntimeError: If the credentials are missing or S3 rejects the
            listing or the download.
    """
    keys = list_keys(bucket_name, prefix)
    if len(keys) != 1:
        found = f"found {keys}" if keys else "found none"
        raise RawFileNotFoundError(
            f"expected one raw file at s3://{bucket_name}/{prefix}*, "
            f"{found}; download it with `kybr-pipeline ingest`"
        )

    logger.debug("Reading s3://%s/%s", bucket_name, keys[0])
    s3_client = boto3.client(service_name="s3")
    try:
        response = s3_client.get_object(Bucket=bucket_name, Key=keys[0])
        return RawFile(
            keys[0], response["Body"].read(), response["LastModified"]
        )

    except (NoCredentialsError, ClientError) as e:
        raise RuntimeError(
            f"Failed to read s3://{bucket_name}/{keys[0]}"
        ) from e
