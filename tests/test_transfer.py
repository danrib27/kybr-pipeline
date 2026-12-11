import io
import logging
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock
from urllib.parse import quote

import pytest
import requests
from botocore.exceptions import ClientError, NoCredentialsError

from kybr_pipeline import transfer

# Larger than the chunk size the tests use, so it takes many chunks.
CONTENT = bytes(range(256)) * 40
SLOW_SECONDS = 0.5
# Failures of a `/flaky/<status>` route before it answers.
FLAKY_FAILURES = 2
# The children of a folder in the fake WebDAV share, as their names.
LISTING = ["Empresas0.zip", "Leia me.txt", "sub/"]


def multistatus(folder, names):
    """Write the answer of a WebDAV share to a `PROPFIND` of depth 1.

    The folder comes first, then each child, with its path quoted.
    """
    hrefs = [folder] + [folder + quote(name) for name in names]
    responses = "".join(
        f"<d:response><d:href>{href}</d:href></d:response>" for href in hrefs
    )
    return (
        '<?xml version="1.0"?>'
        f'<d:multistatus xmlns:d="DAV:">{responses}</d:multistatus>'
    ).encode()


class PortalHandler(BaseHTTPRequestHandler):
    """Serves the routes of a small fake portal.

    - `/download-de-dados/compras/202508` redirects to the zip file.
    - `/saida/compras/202508_Compras.zip` serves `CONTENT`.
    - `/slow` waits `SLOW_SECONDS` before it answers.
    - `/flaky/<status>` answers `<status>` `FLAKY_FAILURES` times, then
      serves `CONTENT` as `flaky.zip`.
    - `/down/<status>` always answers `<status>`.
    - any other path answers 404.

    To `PROPFIND`, it answers as a WebDAV share:

    - `/dav/CNPJ/2026-11/` lists `LISTING`, files and a folder.
    - `/dav/flaky/` answers 503 `FLAKY_FAILURES` times, then lists it.
    - `/dav/elsewhere/` lists it too, but one child by an absolute URL.
    - any other path answers 404.

    `depths` keeps the `Depth` header of each `PROPFIND`.

    `hits` counts the requests to each path, across the whole module.
    """

    hits: ClassVar[Counter[str]] = Counter()
    depths: ClassVar[list[str | None]] = []

    def do_GET(self):
        self.hits[self.path] += 1
        route, _, status = self.path[1:].partition("/")

        if self.path == "/download-de-dados/compras/202508":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/saida/compras/202508_Compras.zip")
            self.end_headers()

        elif self.path == "/saida/compras/202508_Compras.zip":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)

        elif self.path == "/slow":
            time.sleep(SLOW_SECONDS)
            self.send_response(HTTPStatus.OK)
            self.end_headers()

        elif route == "flaky" and self.hits[self.path] <= FLAKY_FAILURES:
            self.send_error(int(status))

        elif route == "flaky":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/saida/flaky.zip")
            self.end_headers()

        elif self.path == "/saida/flaky.zip":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)

        elif route == "down":
            self.send_error(int(status))

        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_PROPFIND(self):
        self.hits[self.path] += 1
        self.depths.append(self.headers["Depth"])
        flaky = self.path == "/dav/flaky/"

        if flaky and self.hits[self.path] <= FLAKY_FAILURES:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)

        elif flaky or self.path == "/dav/CNPJ/2026-11/":
            body = multistatus(self.path, LISTING)
            self.send_response(HTTPStatus.MULTI_STATUS)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path == "/dav/elsewhere/":
            body = multistatus(self.path, LISTING).replace(
                b"<d:href>/dav/elsewhere/Empresas0.zip",
                b"<d:href>http://other/dav/elsewhere/Empresas0.zip",
            )
            self.send_response(HTTPStatus.MULTI_STATUS)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def log_message(self, format, *args):  # noqa: A002
        """Keep the test output clean."""


@pytest.fixture(scope="module")
def portal_url():
    """Start the fake portal on a free local port and give its base URL.

    The server runs in a thread for the whole module and is shut down
    after the last test.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), PortalHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def test_download_file_follows_the_redirect_and_keeps_its_name(
    portal_url, tmp_path
):
    """The file is saved under the name of the URL it redirects to.

    Checks that:
    - the name comes from the final URL (`202508_Compras.zip`), not
      from the requested one (`202508`);
    - the content, larger than the chunk size, arrives intact;
    - nothing else is written to the directory.
    """
    url = f"{portal_url}/download-de-dados/compras/202508"

    output_path = transfer.download_file(url, tmp_path, chunk_size=100)

    assert output_path == tmp_path / "202508_Compras.zip"
    assert output_path.read_bytes() == CONTENT
    assert list(tmp_path.iterdir()) == [output_path]


@pytest.mark.parametrize("status", [403, 404])
def test_download_file_fails_at_once_on_a_missing_file(
    portal_url, tmp_path, status
):
    """A file the portal doesn't have fails at once, without retries.

    Checks that:
    - `requests.HTTPError` is raised, carrying the 403 or 404 response
      that `scripts.ingest_snapshot` reads to fall back to yesterday;
    - the portal got a single request;
    - no partial file is left in the directory.
    """
    path = f"/down/{status}"

    with pytest.raises(requests.HTTPError) as excinfo:
        transfer.download_file(f"{portal_url}{path}", tmp_path, 100)

    response = excinfo.value.response
    assert response is not None
    assert response.status_code == status
    assert PortalHandler.hits[path] == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status", sorted(transfer.RETRY_STATUS))
def test_download_file_retries_a_transient_error(portal_url, tmp_path, status):
    """A route that fails twice, then answers, is downloaded.

    Checks that:
    - the file is saved, with its content intact;
    - the portal got the two failed requests and the good one.
    """
    path = f"/flaky/{status}"

    output_path = transfer.download_file(
        f"{portal_url}{path}", tmp_path, chunk_size=100, backoff_factor=0
    )

    assert output_path == tmp_path / "flaky.zip"
    assert output_path.read_bytes() == CONTENT
    assert PortalHandler.hits[path] == FLAKY_FAILURES + 1


def test_download_file_raises_after_the_last_retry(portal_url, tmp_path):
    """A transient error that doesn't go away fails after the retries.

    Checks that:
    - `requests.HTTPError` is raised with the last 503 response;
    - the portal got the first try and every retry;
    - no partial file is left in the directory.
    """
    path = "/down/503"

    with pytest.raises(requests.HTTPError) as excinfo:
        transfer.download_file(
            f"{portal_url}{path}",
            tmp_path,
            chunk_size=100,
            retries=2,
            backoff_factor=0,
        )

    response = excinfo.value.response
    assert response is not None
    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert PortalHandler.hits[path] == 3
    assert list(tmp_path.iterdir()) == []


def test_download_file_gives_up_after_the_timeout(portal_url, tmp_path):
    """A server slower than `timeout` makes the download give up.

    Checks that:
    - the `timeout` argument reaches `requests`;
    - the timeout is retried, and once the retries run out
      `requests.ConnectionError` is raised;
    - no file is left in the directory.
    """
    before = PortalHandler.hits["/slow"]

    with pytest.raises(requests.ConnectionError):
        transfer.download_file(
            f"{portal_url}/slow",
            tmp_path,
            chunk_size=100,
            timeout=0.05,
            retries=1,
            backoff_factor=0,
        )

    assert PortalHandler.hits["/slow"] - before == 2
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def boto3_client(monkeypatch):
    """Replace `boto3.client` with a mock.

    Its `return_value` is the S3 client that `upload_2_s3` uses.
    """
    mock = MagicMock()
    monkeypatch.setattr(transfer.boto3, "client", mock)
    return mock


def test_upload_2_s3_uploads_the_file(boto3_client):
    """The file goes to the given bucket under the given name.

    Checks that:
    - the S3 client is created without a fixed region, so boto3 reads
      it from `AWS_REGION`;
    - `upload_file` gets the path as a string, the bucket and the key.
    """
    transfer.upload_2_s3(Path("/data/a.zip"), "bucket", "key.zip")

    boto3_client.assert_called_once_with(service_name="s3")
    boto3_client.return_value.upload_file.assert_called_once_with(
        "/data/a.zip", "bucket", "key.zip"
    )


@pytest.mark.parametrize(
    "error",
    [
        NoCredentialsError(),
        ClientError(
            {"Error": {"Code": "NoSuchBucket", "Message": "no bucket"}},
            "PutObject",
        ),
    ],
    ids=["no credentials", "client error"],
)
def test_upload_2_s3_wraps_credential_and_s3_errors(boto3_client, error):
    """Missing credentials and S3 errors become a `RuntimeError`.

    Checks that:
    - the message names the file and its `s3://` destination;
    - the original error is kept as the cause, for debugging.
    """
    boto3_client.return_value.upload_file.side_effect = error

    with pytest.raises(RuntimeError) as excinfo:
        transfer.upload_2_s3(Path("/data/a.zip"), "bucket", "key.zip")

    assert str(excinfo.value) == (
        "Failed to upload /data/a.zip to s3://bucket/key.zip"
    )
    assert excinfo.value.__cause__ is error


def test_upload_2_s3_lets_other_errors_through(boto3_client):
    """Errors other than credentials or S3 ones are not wrapped.

    Checks that a `FileNotFoundError` reaches the caller as it is, so
    `upload_2_s3` doesn't hide unexpected errors behind a generic
    `RuntimeError`.
    """
    boto3_client.return_value.upload_file.side_effect = FileNotFoundError(
        "/data/a.zip"
    )

    with pytest.raises(FileNotFoundError):
        transfer.upload_2_s3(Path("/data/a.zip"), "bucket", "key.zip")


def test_download_file_logs_the_url_at_debug(portal_url, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")
    url = f"{portal_url}/download-de-dados/compras/202508"

    transfer.download_file(url, tmp_path, chunk_size=100)

    assert f"Downloading {url}" in caplog.messages


@pytest.mark.usefixtures("boto3_client")
def test_upload_2_s3_logs_the_destination_at_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="kybr_pipeline")

    transfer.upload_2_s3(Path("/data/a.zip"), "bucket", "key.zip")

    assert caplog.messages == ["Uploading /data/a.zip to s3://bucket/key.zip"]


def list_pages(boto3_client, *pages):
    """Make the S3 listing give these pages of keys."""
    paginator = boto3_client.return_value.get_paginator.return_value
    paginator.paginate.return_value = [
        {"Contents": [{"Key": key} for key in page]} if page else {}
        for page in pages
    ]
    return paginator


def test_list_keys_sorts_the_keys_of_every_page(boto3_client):
    paginator = list_pages(
        boto3_client, ["raw/ceis/20261120_CEIS.zip"], [], ["raw/ceis/a"]
    )

    keys = transfer.list_keys("bucket", "raw/ceis/")

    assert keys == ["raw/ceis/20261120_CEIS.zip", "raw/ceis/a"]
    boto3_client.return_value.get_paginator.assert_called_once_with(
        "list_objects_v2"
    )
    paginator.paginate.assert_called_once_with(
        Bucket="bucket", Prefix="raw/ceis/"
    )


def test_list_keys_wraps_credential_errors(boto3_client):
    paginator = boto3_client.return_value.get_paginator.return_value
    paginator.paginate.return_value.__iter__.side_effect = NoCredentialsError()

    with pytest.raises(RuntimeError, match=r"list s3://bucket/raw/"):
        transfer.list_keys("bucket", "raw/")


def test_read_raw_file_reads_the_one_object_of_the_prefix(boto3_client):
    key = "raw/compras/202402_Compras.zip"
    list_pages(boto3_client, [key])
    uploaded = datetime(2026, 11, 19, 16, 24, tzinfo=UTC)
    s3 = boto3_client.return_value
    s3.get_object.return_value = {
        "Body": io.BytesIO(b"zip"),
        "LastModified": uploaded,
    }

    raw = transfer.read_raw_file("bucket", "raw/compras/202402_")

    assert raw == transfer.RawFile(key, b"zip", uploaded)
    s3.get_object.assert_called_once_with(Bucket="bucket", Key=key)


@pytest.mark.parametrize(
    ("keys", "found"),
    [
        pytest.param([], "found none", id="none"),
        pytest.param(["a.zip", "b.zip"], "found ['a.zip', 'b.zip']", id="two"),
    ],
)
def test_read_raw_file_fails_without_exactly_one_object(
    boto3_client, keys, found
):
    list_pages(boto3_client, keys)

    with pytest.raises(transfer.RawFileNotFoundError) as excinfo:
        transfer.read_raw_file("bucket", "raw/compras/202402_")

    assert str(excinfo.value) == (
        "expected one raw file at s3://bucket/raw/compras/202402_*, "
        f"{found}; download it with `kybr-pipeline ingest`"
    )
    boto3_client.return_value.get_object.assert_not_called()


def test_read_raw_file_wraps_s3_errors(boto3_client):
    list_pages(boto3_client, ["raw/a.zip"])
    boto3_client.return_value.get_object.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject"
    )

    with pytest.raises(RuntimeError, match=r"read s3://bucket/raw/a\.zip"):
        transfer.read_raw_file("bucket", "raw/")


def test_list_folder_gives_the_children_of_the_folder(portal_url):
    """The folder itself is left out, and each name is unquoted.

    Checks that one `PROPFIND` of depth 1 is sent, and that the URL
    may come without its trailing `/`.
    """
    PortalHandler.depths.clear()

    names = transfer.list_folder(f"{portal_url}/dav/CNPJ/2026-11")

    assert names == sorted(LISTING)
    assert PortalHandler.depths == ["1"]


def test_list_folder_retries_a_transient_error(portal_url):
    names = transfer.list_folder(f"{portal_url}/dav/flaky/", backoff_factor=0)

    assert names == sorted(LISTING)
    assert PortalHandler.hits["/dav/flaky/"] == FLAKY_FAILURES + 1


def test_list_folder_fails_on_a_missing_folder(portal_url):
    """A release not published yet is a 404, at once."""
    with pytest.raises(requests.HTTPError) as excinfo:
        transfer.list_folder(f"{portal_url}/dav/CNPJ/2026-12/")

    assert excinfo.value.response.status_code == HTTPStatus.NOT_FOUND
    assert PortalHandler.hits["/dav/CNPJ/2026-12/"] == 1


def test_list_folder_fails_on_a_path_outside_the_folder(portal_url):
    """Rather than give a whole URL as a name, and so a wrong S3 key."""
    with pytest.raises(ValueError, match=r"other/dav/\w+/Empresas0\.zip"):
        transfer.list_folder(f"{portal_url}/dav/elsewhere/")
