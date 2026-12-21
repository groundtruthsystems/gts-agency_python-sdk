"""Offline protocol tests for AgencyFilesClient.

Every test asserts the exact wire contract (URL, query params, headers, body)
verified against gts-agency-control/src/handler/files.rs.
"""

import asyncio
import contextlib
import importlib
import inspect
import io
import json
import logging
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import urllib3

import agency_sdk.delegates.base_client as base_client_module
import agency_sdk.delegates.files_client as files_client_module
from agency_sdk.delegates.files_client import AgencyFilesClient, FilesUploadError
from agency_sdk.delegates.files_dto import FilesPagedResult
from agency_sdk.test.conftest import StubResponse
from agency_sdk.test.test_files_dto import FILE_ENTRY_JSON, FOLDER_ENTRY_JSON

PAGED_JSON = {
    "page": {"page": 0, "size": 50, "total": 2},
    "items": [FILE_ENTRY_JSON, FOLDER_ENTRY_JSON],
}

SIGNED_URL_JSON = {
    "signed_url": "https://storage.googleapis.com/files/abc?X-Goog-Signature=sig",
    "expires_at": "2026-06-10T12:15:00Z",
    "file": FILE_ENTRY_JSON,
}


@pytest.fixture
def client(fake_credentials):
    return AgencyFilesClient(token_supplier=fake_credentials, base_url="http://cp.test/", retry_base_delay=0)


def signed_url_for(content: bytes) -> dict:
    """A signed-url response whose file size_bytes matches the given content."""
    return {
        "signed_url": "https://storage.googleapis.com/files/abc?X-Goog-Signature=sig",
        "expires_at": "2026-06-10T12:15:00Z",
        "file": {**FILE_ENTRY_JSON, "size_bytes": len(content)},
    }


class TestDownload:
    def test_download_streams_signed_url_to_target(self, client, stub_requests, tmp_path):
        content = b"%PDF-1.7 fake content"
        stub_requests.queue(json_data=signed_url_for(content))
        stub_requests.queue(content_bytes=content)
        target = tmp_path / "nested" / "dir" / "out.pdf"

        entry = client.download(file_id="abc-123", organisation_id=2, target_path=target)

        signed_call, blob_call = stub_requests.calls
        assert signed_call.url == "http://cp.test/api/files/abc-123/_signed-url"
        assert blob_call.method == "GET"
        assert blob_call.kwargs["stream"] is True
        assert blob_call.kwargs["timeout"] == 300
        assert target.read_bytes() == content
        assert entry.name == "report.pdf"

    def test_download_accepts_string_target_path(self, client, stub_requests, tmp_path):
        content = b"x"
        stub_requests.queue(json_data=signed_url_for(content))
        stub_requests.queue(content_bytes=content)

        client.download(file_id="abc-123", organisation_id=2, target_path=str(tmp_path / "plain.bin"))

        assert (tmp_path / "plain.bin").read_bytes() == content

    def test_download_raises_on_truncated_stream(self, client, stub_requests, tmp_path):
        # signed URL advertises a larger size than the bytes actually streamed
        stub_requests.queue(json_data=signed_url_for(b"x" * 100))
        stub_requests.queue(content_bytes=b"x" * 40)

        with pytest.raises(IOError):
            client.download(file_id="abc-123", organisation_id=2, target_path=tmp_path / "short.bin")


class TestResolveGtsfUri:
    def test_resolves_valid_uri_via_signed_url_endpoint(self, client, stub_requests):
        stub_requests.queue(json_data=SIGNED_URL_JSON)

        result = client.resolve_gtsf_uri("gtsf://550e8400-e29b-41d4-a716-446655440000", organisation_id=2)

        call = stub_requests.calls[0]
        assert call.url == "http://cp.test/api/files/550e8400-e29b-41d4-a716-446655440000/_signed-url"
        assert call.kwargs["params"] == {"o": "2"}
        assert result.signed_url == SIGNED_URL_JSON["signed_url"]

    def test_resolve_forwards_expires(self, client, stub_requests):
        stub_requests.queue(json_data=SIGNED_URL_JSON)

        client.resolve_gtsf_uri("gtsf://abc-123", organisation_id=2, expires=120)

        assert stub_requests.calls[0].kwargs["params"] == {"o": "2", "expires": "120"}

    @pytest.mark.parametrize(
        "bad_uri",
        [
            "https://example.com/file",  # wrong scheme
            "gtsf://",  # empty id
            "gtsf://abc/123",  # embedded slash
            "GTSF://abc-123",  # uppercase scheme (strict lowercase)
            "abc-123",  # bare id, no scheme
            "",  # empty string
        ],
    )
    def test_rejects_malformed_uris_before_any_network_call(self, client, stub_requests, bad_uri):
        with pytest.raises(ValueError):
            client.resolve_gtsf_uri(bad_uri, organisation_id=2)

        assert stub_requests.calls == []


MIB = 1024 * 1024


def limits_json(threshold: int = MIB, maximum: int = 5 * 1024 * MIB, part_size: int = 64 * MIB) -> dict:
    return {"proxied_upload_max_bytes": threshold, "max_upload_bytes": maximum, "part_size": part_size}


def entry_json(name: str, size: int) -> dict:
    return {**FILE_ENTRY_JSON, "id": f"id-{name}", "name": name, "path": name, "size_bytes": size}


def part_url(number: int, tag: str = "") -> str:
    return f"https://bucket.test/obj?partNumber={number}&X-Amz-Signature=SECRET{tag}{number}"


SESSION_URI = "https://storage.googleapis.com/upload/obj?upload_id=SECRET-GCS"


def s3_session(size: int, part_size: int, file_id: str = "fid-1") -> dict:
    count = -(-size // part_size)
    return {
        "file_id": file_id,
        "strategy": "s3_multipart",
        "part_size": part_size,
        "expires_at": "2026-11-25T12:00:00Z",
        "limits": limits_json(),
        "parts": [{"part_number": n, "url": part_url(n)} for n in range(1, count + 1)],
        "parts_expire_at": "2026-11-25T11:00:00Z",
    }


def gcs_session(part_size: int, file_id: str = "fid-1") -> dict:
    return {
        "file_id": file_id,
        "strategy": "gcs_resumable",
        "part_size": part_size,
        "expires_at": "2026-11-25T12:00:00Z",
        "limits": limits_json(),
        "session_uri": SESSION_URI,
    }


def error_json(code: str | None = None, error_type: str = "INVALID_PARAMS") -> dict:
    error: dict = {"type": error_type, "req_uuid": "r-1", "message": "refused"}
    if code is not None:
        error["details"] = {"code": code}
    return {"error": error}


def write_file(tmp_path, name: str, size: int):
    path = tmp_path / name
    path.write_bytes(bytes(i % 251 for i in range(size)))
    return path


def calls_to(recorder, suffix: str, method: str | None = None) -> list:
    return [c for c in recorder.calls if c.url.endswith(suffix) and (method is None or c.method == method)]


def bucket_puts(recorder) -> list:
    return [c for c in recorder.calls if c.method == "PUT"]


class TestLimits:
    def test_limits_reads_limits_endpoint(self, client, stub_requests):
        stub_requests.queue(json_data=limits_json())

        limits = client.limits(organisation_id=2)

        call = stub_requests.calls[0]
        assert call.method == "GET"
        assert call.url == "http://cp.test/api/files/_limits"
        assert call.kwargs["params"] == {"o": "2"}
        assert limits.proxied_upload_max_bytes == MIB


class TestUploadProxied:
    def test_upload_sends_repeated_file_multipart_fields(self, client, stub_requests, tmp_path):
        report = tmp_path / "report.txt"
        report.write_bytes(b"hello")
        blob = tmp_path / "data.unknownext"
        blob.write_bytes(b"\x00\x01")
        stub_requests.queue(json_data=limits_json())
        stub_requests.queue(json_data={"uploaded": [FILE_ENTRY_JSON, FOLDER_ENTRY_JSON]})

        result = client.upload(organisation_id=2, file_paths=[report, str(blob)], path="guidelines")

        call = stub_requests.calls[1]
        assert call.method == "POST"
        assert call.url == "http://cp.test/api/files/_upload"
        assert call.kwargs["params"] == {"o": "2", "path": "guidelines"}
        assert call.kwargs["timeout"] == 300

        files = call.kwargs["files"]
        assert [field for field, _ in files] == ["file", "file"]
        assert files[0][1][0] == "report.txt"
        assert files[0][1][2] == "text/plain"
        assert files[1][1][0] == "data.unknownext"
        assert files[1][1][2] is None
        assert len(result.uploaded) == 2

    def test_upload_has_no_json_content_type_header(self, client, stub_requests, tmp_path):
        f = tmp_path / "a.txt"
        f.write_bytes(b"x")
        stub_requests.queue(json_data=limits_json())
        stub_requests.queue(json_data={"uploaded": [FILE_ENTRY_JSON]})

        client.upload(organisation_id=2, file_paths=[f])

        headers = stub_requests.calls[1].kwargs["headers"]
        assert headers["Authorization"] == "Bearer test-token"
        assert "Content-Type" not in headers
        assert stub_requests.calls[1].kwargs["params"] == {"o": "2", "path": ""}

    def test_upload_rejects_empty_file_list_before_network(self, client, stub_requests):
        with pytest.raises(ValueError):
            client.upload(organisation_id=2, file_paths=[])

        assert stub_requests.calls == []

    def test_upload_rejects_missing_file_and_directory_before_network(self, client, stub_requests, tmp_path):
        with pytest.raises(ValueError, match="not found"):
            client.upload(organisation_id=2, file_paths=[tmp_path / "nope.txt"])
        with pytest.raises(ValueError, match="regular file"):
            client.upload(organisation_id=2, file_paths=[tmp_path])

        assert stub_requests.calls == []

    def test_file_at_threshold_goes_to_proxied_upload(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "edge.bin", MIB)
        stub_requests.queue(json_data=limits_json(threshold=MIB))
        stub_requests.queue(json_data={"uploaded": [entry_json("edge.bin", MIB)]})

        result = client.upload(organisation_id=2, file_paths=[f])

        assert [c.url.rsplit("/", 1)[-1] for c in stub_requests.calls] == ["_limits", "_upload"]
        assert result.uploaded[0].size_bytes == MIB

    def test_small_files_are_batched_within_threshold_in_order(self, client, stub_requests, tmp_path):
        names = [f"f{i}.bin" for i in range(5)]
        paths = [write_file(tmp_path, n, 300 * 1024) for n in names]
        stub_requests.queue(json_data=limits_json(threshold=MIB))
        stub_requests.queue(json_data={"uploaded": [entry_json(n, 300 * 1024) for n in names[:3]]})
        stub_requests.queue(json_data={"uploaded": [entry_json(n, 300 * 1024) for n in names[3:]]})

        result = client.upload(organisation_id=2, file_paths=paths)

        uploads = calls_to(stub_requests, "/_upload")
        assert [[f[1][0] for f in c.kwargs["files"]] for c in uploads] == [names[:3], names[3:]]
        assert [e.name for e in result.uploaded] == names


class TestUploadRouting:
    def test_file_over_threshold_opens_session(self, client, stub_requests, tmp_path):
        size = MIB + 1
        f = write_file(tmp_path, "big.pdf", size)
        stub_requests.queue(json_data=limits_json(threshold=MIB, part_size=MIB))
        stub_requests.queue(json_data=s3_session(size, MIB), status_code=201)
        stub_requests.queue()  # part 1
        stub_requests.queue()  # part 2
        stub_requests.queue(json_data=entry_json("big.pdf", size))

        result = client.upload(organisation_id=2, file_paths=[f], path="docs")

        initiate = stub_requests.calls[1]
        assert initiate.method == "POST"
        assert initiate.url == "http://cp.test/api/files/_upload-session"
        assert initiate.kwargs["params"] == {"o": "2"}
        assert initiate.kwargs["json"] == {
            "folder_path": "docs",
            "filename": "big.pdf",
            "size": size,
            "content_type": "application/pdf",
        }
        assert calls_to(stub_requests, "/_upload") == []
        assert len(bucket_puts(stub_requests)) == 2
        assert result.uploaded[0].size_bytes == size

    def test_mixed_sizes_keep_file_paths_order(self, client, stub_requests, tmp_path):
        small1 = write_file(tmp_path, "s1.txt", 10)
        big = write_file(tmp_path, "big.bin", 100)
        small2 = write_file(tmp_path, "s2.txt", 10)
        stub_requests.queue(json_data=limits_json(threshold=50, part_size=100))
        stub_requests.queue(json_data={"uploaded": [entry_json("s1.txt", 10)]})
        stub_requests.queue(json_data=s3_session(100, 100), status_code=201)
        stub_requests.queue()
        stub_requests.queue(json_data=entry_json("big.bin", 100))
        stub_requests.queue(json_data={"uploaded": [entry_json("s2.txt", 10)]})

        result = client.upload(organisation_id=2, file_paths=[small1, big, small2])

        assert [e.name for e in result.uploaded] == ["s1.txt", "big.bin", "s2.txt"]
        assert len(calls_to(stub_requests, "/_upload")) == 2

    def test_file_over_maximum_is_refused_before_any_write(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "huge.bin", 200)
        stub_requests.queue(json_data=limits_json(threshold=50, maximum=100))

        with pytest.raises(ValueError, match="huge.bin"):
            client.upload(organisation_id=2, file_paths=[f])

        assert [c.method for c in stub_requests.calls] == ["GET"]


class TestS3Session:
    def _start(self, stub_requests, tmp_path, size: int = 100, part_size: int = 40):
        f = write_file(tmp_path, "big.bin", size)
        stub_requests.queue(json_data=limits_json(threshold=50, part_size=part_size))
        stub_requests.queue(json_data=s3_session(size, part_size), status_code=201)
        return f

    def test_parts_carry_correct_byte_ranges_and_no_auth(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        content = f.read_bytes()
        for _ in range(3):
            stub_requests.queue()
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        result = client.upload(organisation_id=2, file_paths=[f])

        puts = bucket_puts(stub_requests)
        assert [c.url for c in puts] == [part_url(1), part_url(2), part_url(3)]
        assert [c.kwargs["data"] for c in puts] == [content[0:40], content[40:80], content[80:100]]
        for c in puts:
            assert "Authorization" not in c.kwargs["headers"]
            assert c.kwargs["timeout"] == (10, 300)
        complete = stub_requests.calls[-1]
        assert complete.method == "POST"
        assert complete.url == "http://cp.test/api/files/_upload-session/fid-1/_complete"
        assert complete.kwargs["params"] == {"o": "2"}
        assert calls_to(stub_requests, "/fid-1", "DELETE") == []
        assert result.uploaded[0].name == "big.bin"

    def test_403_re_signs_the_part_and_retries(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        stub_requests.queue()  # part 1
        stub_requests.queue(status_code=403)  # part 2: signature expired
        stub_requests.queue(
            json_data={"parts": [{"part_number": 2, "url": part_url(2, "NEW")}], "expires_at": "2026-11-25T13:00:00Z"}
        )
        stub_requests.queue()  # part 2 retry
        stub_requests.queue()  # part 3
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        client.upload(organisation_id=2, file_paths=[f])

        resign = calls_to(stub_requests, "/fid-1/_parts")
        assert len(resign) == 1
        assert resign[0].kwargs["json"] == {"part_numbers": [2]}
        assert resign[0].kwargs["params"] == {"o": "2"}
        assert [c.url for c in bucket_puts(stub_requests)] == [
            part_url(1),
            part_url(2),
            part_url(2, "NEW"),
            part_url(3),
        ]

    def test_exhausted_retries_raise_without_url_and_cancel(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        for _ in range(client.max_retries + 1):
            stub_requests.queue(status_code=503)
        stub_requests.queue(json_data={"status": "deleted"})  # cancel

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        err = excinfo.value
        assert isinstance(err, requests.HTTPError)
        assert "SECRET" not in str(err) and "SECRET" not in str(err.__cause__)
        assert "part 1" in str(err)
        assert err.uploaded == []
        assert len(bucket_puts(stub_requests)) == client.max_retries + 1
        cancel = stub_requests.calls[-1]
        assert cancel.method == "DELETE"
        assert cancel.url == "http://cp.test/api/files/_upload-session/fid-1"
        assert cancel.kwargs["params"] == {"o": "2"}

    def test_connection_errors_never_leak_the_url(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        for _ in range(client.max_retries + 1):
            stub_requests.queue_exception(requests.ConnectionError(f"Max retries exceeded with url: {part_url(1)}"))
        stub_requests.queue(json_data={"status": "deleted"})

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        assert "SECRET" not in str(excinfo.value)
        assert "SECRET" not in str(excinfo.value.__cause__)
        assert "ConnectionError" in str(excinfo.value)

    def test_cancel_errors_are_ignored(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        for _ in range(client.max_retries + 1):
            stub_requests.queue(status_code=500)
        stub_requests.queue(json_data=error_json("upload_already_complete"), status_code=409)

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        assert "part 1" in str(excinfo.value)  # the original error, not the cancel's

    def test_session_reads_one_part_at_a_time(self, client, stub_requests, tmp_path, monkeypatch):
        f = self._start(stub_requests, tmp_path)
        for _ in range(3):
            stub_requests.queue()
        stub_requests.queue(json_data=entry_json("big.bin", 100))
        reads: list[int] = []
        real_open = Path.open

        class SpyHandle:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._handle.close()

            def seek(self, offset, whence=0):
                return self._handle.seek(offset, whence)

            def read(self, size=-1):
                reads.append(size)
                return self._handle.read(size)

        monkeypatch.setattr(Path, "open", lambda self, *a, **kw: SpyHandle(real_open(self, *a, **kw)))

        client.upload(organisation_id=2, file_paths=[f])

        assert reads == [40, 40, 20]


class TestGcsSession:
    def _start(self, stub_requests, tmp_path, size: int = 100, part_size: int = 40):
        f = write_file(tmp_path, "big.bin", size)
        stub_requests.queue(json_data=limits_json(threshold=50, part_size=part_size))
        stub_requests.queue(json_data=gcs_session(part_size), status_code=201)
        return f

    def test_chunks_carry_content_range_and_follow_308(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        content = f.read_bytes()
        stub_requests.queue(status_code=308, headers={"Range": "bytes=0-39"})
        stub_requests.queue(status_code=308, headers={"Range": "bytes=0-79"})
        stub_requests.queue(status_code=200)
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        client.upload(organisation_id=2, file_paths=[f])

        puts = bucket_puts(stub_requests)
        assert [c.kwargs["headers"]["Content-Range"] for c in puts] == [
            "bytes 0-39/100",
            "bytes 40-79/100",
            "bytes 80-99/100",
        ]
        assert [c.kwargs["data"] for c in puts] == [content[0:40], content[40:80], content[80:100]]
        assert all(c.url == SESSION_URI and "Authorization" not in c.kwargs["headers"] for c in puts)
        assert stub_requests.calls[-1].url.endswith("/_upload-session/fid-1/_complete")

    def test_connection_error_resumes_from_status_query(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        content = f.read_bytes()
        stub_requests.queue(status_code=308, headers={"Range": "bytes=0-39"})
        stub_requests.queue_exception(requests.ConnectionError(SESSION_URI))  # chunk 2
        stub_requests.queue(status_code=308, headers={"Range": "bytes=0-59"})  # status query
        stub_requests.queue(status_code=201)  # resumed from byte 60
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        client.upload(organisation_id=2, file_paths=[f])

        puts = bucket_puts(stub_requests)
        status_query = puts[2]
        assert status_query.kwargs["headers"] == {"Content-Range": "bytes */100", "Content-Length": "0"}
        assert status_query.kwargs["data"] == b""
        assert puts[3].kwargs["headers"]["Content-Range"] == "bytes 60-99/100"
        assert puts[3].kwargs["data"] == content[60:100]

    def test_308_without_range_restarts_from_zero(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path, size=60, part_size=60)
        stub_requests.queue(status_code=308)  # nothing persisted
        stub_requests.queue(status_code=200)
        stub_requests.queue(json_data=entry_json("big.bin", 60))

        client.upload(organisation_id=2, file_paths=[f])

        assert [c.kwargs["headers"]["Content-Range"] for c in bucket_puts(stub_requests)] == [
            "bytes 0-59/60",
            "bytes 0-59/60",
        ]

    def test_no_progress_fails_after_max_retries_and_cancels(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path)
        stub_requests.queue(status_code=500)
        for _ in range(client.max_retries):
            stub_requests.queue(status_code=308)  # status query: nothing received (not counted)
            stub_requests.queue(status_code=500)
        stub_requests.queue(json_data={"status": "deleted"})

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        assert "byte offset 0" in str(excinfo.value)
        assert "SECRET" not in str(excinfo.value)
        sends = [c for c in bucket_puts(stub_requests) if c.kwargs["headers"]["Content-Range"] == "bytes 0-39/100"]
        assert len(sends) == client.max_retries + 1
        assert stub_requests.calls[-1].method == "DELETE"
        assert stub_requests._responses == []

    def test_all_bytes_sent_but_not_finalised_does_not_loop(self, client, stub_requests, tmp_path):
        f = self._start(stub_requests, tmp_path, size=60, part_size=60)
        # the chunk lands (progress), then every status query reports the same range without finalising
        for _ in range(client.max_retries + 2):
            stub_requests.queue(status_code=308, headers={"Range": "bytes=0-59"})
        stub_requests.queue(json_data={"status": "deleted"})

        with pytest.raises(FilesUploadError, match="no progress"):
            client.upload(organisation_id=2, file_paths=[f])

        assert stub_requests.calls[-1].method == "DELETE"

    def test_malformed_session_response_does_not_leak_the_uri(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50))
        broken = {k: v for k, v in gcs_session(40).items() if k != "file_id"}
        stub_requests.queue(json_data=broken, status_code=201)

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        assert "SECRET" not in str(excinfo.value)
        assert "SECRET" not in str(excinfo.value.__cause__)


class TestComplete:
    def _start_s3(self, stub_requests, tmp_path):
        f = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50, part_size=100))
        stub_requests.queue(json_data=s3_session(100, 100), status_code=201)
        stub_requests.queue()  # the single part
        return f

    def test_upload_incomplete_is_retried(self, client, stub_requests, tmp_path):
        f = self._start_s3(stub_requests, tmp_path)
        stub_requests.queue(json_data=error_json("upload_incomplete"), status_code=409)
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        result = client.upload(organisation_id=2, file_paths=[f])

        assert len(calls_to(stub_requests, "/_complete")) == 2
        assert result.uploaded[0].name == "big.bin"

    def test_conflict_retry_is_retried(self, client, stub_requests, tmp_path):
        f = self._start_s3(stub_requests, tmp_path)
        stub_requests.queue(json_data={"error": {"type": "CONFLICT_RETRY", "message": "busy"}}, status_code=409)
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        client.upload(organisation_id=2, file_paths=[f])

        assert len(calls_to(stub_requests, "/_complete")) == 2

    def test_other_409_is_not_retried(self, client, stub_requests, tmp_path):
        f = self._start_s3(stub_requests, tmp_path)
        stub_requests.queue(json_data=error_json("something_else"), status_code=409)
        stub_requests.queue(json_data={"status": "deleted"})

        with pytest.raises(FilesUploadError):
            client.upload(organisation_id=2, file_paths=[f])

        assert len(calls_to(stub_requests, "/_complete")) == 1

    def test_verification_failure_raises_without_cancel(self, client, stub_requests, tmp_path):
        f = self._start_s3(stub_requests, tmp_path)
        stub_requests.queue(json_data=error_json("upload_verification_failed"), status_code=422)

        with pytest.raises(FilesUploadError) as excinfo:
            client.upload(organisation_id=2, file_paths=[f])

        assert excinfo.value.response.status_code == 422
        assert [c for c in stub_requests.calls if c.method == "DELETE"] == []

    def test_gcs_upload_incomplete_resumes_before_retrying(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50, part_size=100))
        stub_requests.queue(json_data=gcs_session(100), status_code=201)
        stub_requests.queue(status_code=200)  # whole file in one chunk
        stub_requests.queue(json_data=error_json("upload_incomplete"), status_code=409)
        stub_requests.queue(status_code=308, headers={"Range": "bytes=0-59"})  # status query
        stub_requests.queue(status_code=200)  # bytes 60-99
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        client.upload(organisation_id=2, file_paths=[f])

        puts = bucket_puts(stub_requests)
        assert [c.kwargs["headers"]["Content-Range"] for c in puts] == [
            "bytes 0-99/100",
            "bytes */100",
            "bytes 60-99/100",
        ]
        assert len(calls_to(stub_requests, "/_complete")) == 2

    def test_unsupported_strategy_fails_and_cancels(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50))
        stub_requests.queue(json_data={**gcs_session(100), "strategy": "azure_blocks"}, status_code=201)
        stub_requests.queue(json_data={"status": "deleted"})

        with pytest.raises(FilesUploadError, match="unsupported upload strategy"):
            client.upload(organisation_id=2, file_paths=[f])

        assert stub_requests.calls[-1].method == "DELETE"


class TestFallbacks:
    def test_limits_failure_falls_back_to_proxied_then_session_on_413(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(status_code=500)  # _limits
        stub_requests.queue(
            json_data={
                "error": {
                    "type": "PAYLOAD_TOO_LARGE",
                    "message": "too large",
                    "details": {"code": "use_signed_upload", "limits": limits_json(threshold=50)},
                }
            },
            status_code=413,
        )
        stub_requests.queue(json_data=s3_session(100, 100), status_code=201)
        stub_requests.queue()
        stub_requests.queue(json_data=entry_json("big.bin", 100))

        result = client.upload(organisation_id=2, file_paths=[f])

        assert [c.url.rsplit("/api/files", 1)[-1] for c in stub_requests.calls if c.method != "PUT"] == [
            "/_limits",
            "/_upload",
            "/_upload-session",
            "/_upload-session/fid-1/_complete",
        ]
        assert result.uploaded[0].name == "big.bin"

    def test_limits_failure_uploads_each_small_file_alone(self, client, stub_requests, tmp_path):
        a = write_file(tmp_path, "a.txt", 5)
        b = write_file(tmp_path, "b.txt", 5)
        stub_requests.queue(status_code=503)
        stub_requests.queue(json_data={"uploaded": [entry_json("a.txt", 5)]})
        stub_requests.queue(json_data={"uploaded": [entry_json("b.txt", 5)]})

        result = client.upload(organisation_id=2, file_paths=[a, b])

        assert len(calls_to(stub_requests, "/_upload")) == 2
        assert [e.name for e in result.uploaded] == ["a.txt", "b.txt"]

    def test_use_proxied_upload_sends_the_file_to_upload(self, client, stub_requests, tmp_path):
        f = write_file(tmp_path, "mid.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50))  # stale threshold
        stub_requests.queue(json_data=error_json("use_proxied_upload"), status_code=400)
        stub_requests.queue(json_data={"uploaded": [entry_json("mid.bin", 100)]})

        result = client.upload(organisation_id=2, file_paths=[f])

        assert stub_requests.calls[-1].url == "http://cp.test/api/files/_upload"
        assert result.uploaded[0].name == "mid.bin"
        assert [c for c in stub_requests.calls if c.method == "DELETE"] == []


class TestPartialFailure:
    def test_first_file_kept_when_second_fails(self, client, stub_requests, tmp_path):
        small = write_file(tmp_path, "small.txt", 10)
        big = write_file(tmp_path, "big.bin", 100)
        stub_requests.queue(json_data=limits_json(threshold=50))
        stub_requests.queue(json_data={"uploaded": [entry_json("small.txt", 10)]})
        stub_requests.queue(json_data={"error": {"type": "TOO_MANY_REQUESTS", "message": "slow down"}}, status_code=429)

        with pytest.raises(requests.HTTPError) as excinfo:
            client.upload(organisation_id=2, file_paths=[small, big])

        err = excinfo.value
        assert isinstance(err, FilesUploadError)
        assert [e.name for e in err.uploaded] == ["small.txt"]
        assert isinstance(err.__cause__, requests.HTTPError)
        assert err.response.status_code == 429
        assert "big.bin" in str(err)
        assert [c for c in stub_requests.calls if c.method == "DELETE"] == []  # initiate never succeeded


class TestCreateFolder:
    def test_create_folder_posts_json_body(self, client, stub_requests):
        stub_requests.queue(json_data=FOLDER_ENTRY_JSON)

        result = client.create_folder(organisation_id=2, name="guidelines")

        call = stub_requests.calls[0]
        assert call.method == "POST"
        assert call.url == "http://cp.test/api/files/_folder"
        assert call.kwargs["params"] == {"o": "2"}
        assert call.kwargs["json"] == {"folder_path": "", "name": "guidelines"}
        assert result.is_folder is True
        assert result.name == "guidelines"

    def test_create_folder_under_parent_path(self, client, stub_requests):
        stub_requests.queue(json_data=FOLDER_ENTRY_JSON)

        client.create_folder(organisation_id=2, name="2026", folder_path="guidelines")

        assert stub_requests.calls[0].kwargs["json"] == {"folder_path": "guidelines", "name": "2026"}

    def test_create_folder_propagates_409_conflict(self, client, stub_requests):
        import requests

        stub_requests.queue(json_data={"message": "already exists"}, status_code=409)

        with pytest.raises(requests.HTTPError):
            client.create_folder(organisation_id=2, name="guidelines")


class TestDelete:
    def test_delete_file_hits_id_endpoint_and_returns_none(self, client, stub_requests):
        stub_requests.queue(json_data={"status": "deleted"})

        result = client.delete_file(file_id="abc-123", organisation_id=2)

        call = stub_requests.calls[0]
        assert call.method == "DELETE"
        assert call.url == "http://cp.test/api/files/abc-123"
        assert call.kwargs["params"] == {"o": "2"}
        assert result is None

    def test_delete_folder_requires_path_param(self, client, stub_requests):
        stub_requests.queue(json_data={"status": "deleted"})

        result = client.delete_folder(organisation_id=2, path="guidelines/2026")

        call = stub_requests.calls[0]
        assert call.method == "DELETE"
        assert call.url == "http://cp.test/api/files/_folder"
        assert call.kwargs["params"] == {"o": "2", "path": "guidelines/2026"}
        assert result is None

    def test_delete_file_propagates_400_for_folder_ids(self, client, stub_requests):
        import requests

        stub_requests.queue(json_data={"message": "Use folder delete for folders"}, status_code=400)

        with pytest.raises(requests.HTTPError):
            client.delete_file(file_id="folder-id", organisation_id=2)


class TestSignedUrl:
    def test_signed_url_without_expires(self, client, stub_requests):
        stub_requests.queue(json_data=SIGNED_URL_JSON)

        result = client.signed_url(file_id="abc-123", organisation_id=2)

        call = stub_requests.calls[0]
        assert call.method == "GET"
        assert call.url == "http://cp.test/api/files/abc-123/_signed-url"
        assert call.kwargs["params"] == {"o": "2"}
        assert result.signed_url == SIGNED_URL_JSON["signed_url"]
        assert result.file.name == "report.pdf"

    def test_signed_url_with_expires(self, client, stub_requests):
        stub_requests.queue(json_data=SIGNED_URL_JSON)

        client.signed_url(file_id="abc-123", organisation_id=2, expires=3600)

        assert stub_requests.calls[0].kwargs["params"] == {"o": "2", "expires": "3600"}

    def test_signed_url_propagates_http_errors(self, client, stub_requests):
        import requests

        stub_requests.queue(json_data={"message": "File not found"}, status_code=404)

        with pytest.raises(requests.HTTPError):
            client.signed_url(file_id="missing", organisation_id=2)


def _snapshot(o: str, path: str, p: str, s: str, query: str) -> dict:
    return {
        "method": "GET",
        "url": "http://cp.test/api/files",
        "kwargs": {
            "headers": {"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            "json": None,
            "params": {"o": o, "path": path, "p": p, "s": s},
            "timeout": 30,
        },
        "prepared_url": f"http://cp.test/api/files?{query}",
    }


# Recorded from the client BEFORE prefix/name were added; must stay byte-identical afterwards.
_DEFAULTS_SNAPSHOT = _snapshot("2", "", "0", "50", "o=2&path=&p=0&s=50")
_PATH_SNAPSHOT = _snapshot("2", "a/", "0", "50", "o=2&path=a%2F&p=0&s=50")
_PAGED_SNAPSHOT = _snapshot("2", "a/", "1", "10", "o=2&path=a%2F&p=1&s=10")

_UNFILTERED_FORMS = [
    pytest.param((2,), {}, _DEFAULTS_SNAPSHOT, id="positional-defaults"),
    pytest.param((), {"organisation_id": 2}, _DEFAULTS_SNAPSHOT, id="keyword-defaults"),
    pytest.param((2, "a/"), {}, _PATH_SNAPSHOT, id="positional-path"),
    pytest.param((), {"organisation_id": 2, "path": "a/"}, _PATH_SNAPSHOT, id="keyword-path"),
    pytest.param((2, "a/", 1, 10), {}, _PAGED_SNAPSHOT, id="positional-paged"),
    pytest.param((), {"organisation_id": 2, "path": "a/", "page": 1, "size": 10}, _PAGED_SNAPSHOT, id="keyword-paged"),
]


class TestListCompatibilitySnapshot:
    """TS-01: an unfiltered list() sends exactly the request it sent before the filters existed."""

    @pytest.mark.parametrize("args, kwargs, expected", _UNFILTERED_FORMS)
    def test_unfiltered_request_matches_recorded_snapshot(self, client, stub_requests, args, kwargs, expected):
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(*args, **kwargs)

        (call,) = stub_requests.calls
        prepared_url = requests.Request("GET", call.url, params=call.kwargs["params"]).prepare().url
        actual = {"method": call.method, "url": call.url, "kwargs": call.kwargs, "prepared_url": prepared_url}
        assert actual == expected


class TestList:
    def test_list_hits_files_endpoint_with_defaults(self, client, stub_requests):
        stub_requests.queue(json_data=PAGED_JSON)

        result = client.list(organisation_id=2)

        call = stub_requests.calls[0]
        assert call.method == "GET"
        assert call.url == "http://cp.test/api/files"
        assert call.kwargs["params"] == {"o": "2", "path": "", "p": "0", "s": "50"}
        assert call.kwargs["headers"]["Authorization"] == "Bearer test-token"
        assert result.page.total == 2
        assert result.items[0].name == "report.pdf"
        assert result.items[1].is_folder is True

    def test_list_passes_path_and_pagination(self, client, stub_requests):
        stub_requests.queue(json_data={"page": {"page": 3, "size": 5, "total": 0}, "items": []})

        client.list(organisation_id=9, path="guidelines/2026", page=3, size=5)

        params = stub_requests.calls[0].kwargs["params"]
        assert params == {"o": "9", "path": "guidelines/2026", "p": "3", "s": "5"}


_OMITTED = object()
_FILTER_STATES = [pytest.param(_OMITTED, id="omitted"), pytest.param("", id="empty"), pytest.param("set*", id="set")]
_BASE_PARAMS = {"o": "2", "path": "", "p": "0", "s": "50"}
# An alphanumeric marker survives requests' percent-encoding unchanged, so a scan for it cannot pass vacuously.
_MARKER = "ZZMARK7Q"


def _query(call) -> dict[str, list[str]]:
    prepared = requests.Request("GET", call.url, params=call.kwargs["params"]).prepare().url
    return parse_qs(urlsplit(prepared).query, keep_blank_values=True)


def _filter_kwargs(prefix=_OMITTED, name=_OMITTED) -> dict:
    return {k: v for k, v in (("prefix", prefix), ("name", name)) if v is not _OMITTED}


class TestListFilters:
    """prefix/name are passed through to GET /api/files unchanged (contract C1, comand owns matching)."""

    def test_signature_keeps_existing_params_and_appends_filters(self):
        """TS-02."""
        params = list(inspect.signature(AgencyFilesClient.list).parameters.values())

        assert [(p.name, p.default) for p in params] == [
            ("self", inspect.Parameter.empty),
            ("organisation_id", inspect.Parameter.empty),
            ("path", ""),
            ("page", 0),
            ("size", 50),
            ("prefix", None),
            ("name", None),
        ]

    @pytest.mark.parametrize("prefix", _FILTER_STATES)
    @pytest.mark.parametrize("name", _FILTER_STATES)
    def test_each_filter_is_sent_only_when_not_none(self, client, stub_requests, prefix, name):
        """TS-03: omitted -> key absent, "" -> key present and empty, value -> key present and exact."""
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(2, **_filter_kwargs(prefix, name))

        call = stub_requests.calls[0]
        expected = {**_BASE_PARAMS, **_filter_kwargs(prefix, name)}
        assert call.kwargs["params"] == expected
        assert _query(call) == {k: [v] for k, v in expected.items()}

    def test_explicit_none_is_the_same_as_omitted(self, client, stub_requests):
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(2, prefix=None, name=None)

        assert stub_requests.calls[0].kwargs["params"] == _BASE_PARAMS

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"prefix": "a/b/"}, id="prefix"),
            pytest.param({"name": "*.json"}, id="name-suffix-wildcard"),
            pytest.param({"name": "hello*.json"}, id="name-infix-wildcard"),
            pytest.param({"name": "hello.json"}, id="name-exact"),
            pytest.param({"prefix": "a/b/", "name": "*.json"}, id="both"),
        ],
    )
    def test_acceptance_examples_are_sent_verbatim(self, client, stub_requests, kwargs):
        """TS-04: the note's examples; matching itself is comand's (C1) and proven server-side."""
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(2, **kwargs)

        assert stub_requests.calls[0].kwargs["params"] == {**_BASE_PARAMS, **kwargs}

    @pytest.mark.parametrize(
        "value",
        ["*", "?", "[", ".", "+", "!", "%", "_", "/", "..", "%41", "/leading", "has space", " both ", "MiXeD.Case"],
    )
    def test_special_characters_round_trip_literally(self, client, stub_requests, value):
        """TS-05: no trimming, case folding, escaping or double decoding."""
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(2, prefix=value, name=value)

        call = stub_requests.calls[0]
        assert call.kwargs["params"]["prefix"] is value
        assert call.kwargs["params"]["name"] is value
        query = _query(call)
        assert query["prefix"] == [value]
        assert query["name"] == [value]

    def test_paging_keeps_filters_and_returns_each_page_unmodified(self, client, stub_requests):
        """TS-06."""
        pages = [
            {"page": {"page": n, "size": 1, "total": 3}, "items": [item]}
            for n, item in enumerate([FILE_ENTRY_JSON, FOLDER_ENTRY_JSON, FILE_ENTRY_JSON])
        ]
        for body in pages:
            stub_requests.queue(json_data=body)

        results = [client.list(2, "docs/", page=n, size=1, prefix="r", name="*.pdf") for n in range(3)]

        for n, (call, result) in enumerate(zip(stub_requests.calls, results)):
            assert call.kwargs["params"] == {
                "o": "2",
                "path": "docs/",
                "p": str(n),
                "s": "1",
                "prefix": "r",
                "name": "*.pdf",
            }
            assert result == FilesPagedResult(**pages[n])

    def test_no_match_returns_empty_page(self, client, stub_requests):
        """TS-07."""
        stub_requests.queue(json_data={"page": {"page": 0, "size": 50, "total": 0}, "items": []})

        result = client.list(2, prefix="nothing/", name="*.none")

        assert result.items == []
        assert result.page.total == 0

    @pytest.mark.parametrize("status", [400, 403])
    def test_rejection_raises_http_error_without_filter_values(self, client, stub_requests, caplog, status):
        """TS-08: the existing error path; SDK-created text and records never carry a filter value."""
        stub_requests.queue(json_data={"message": "rejected"}, status_code=status)
        caplog.set_level(logging.DEBUG)

        with pytest.raises(requests.HTTPError) as excinfo:
            client.list(2, prefix=f"{_MARKER}/", name=f"{_MARKER}*")

        assert excinfo.value.response.status_code == status
        assert _MARKER not in str(excinfo.value)
        assert _MARKER not in repr(excinfo.value.args)
        sdk_records = [r for r in caplog.records if r.name.startswith("agency_sdk")]
        assert all(_MARKER not in r.getMessage() for r in sdk_records)

    def test_empty_strings_are_sent_as_present_empty_keys(self, client, stub_requests):
        """TS-10: "" is a filter, not an omission (no truthiness test)."""
        stub_requests.queue(json_data=PAGED_JSON)

        client.list(2, prefix="", name="")

        call = stub_requests.calls[0]
        assert call.kwargs["params"]["prefix"] == ""
        assert call.kwargs["params"]["name"] == ""
        assert _query(call)["prefix"] == [""]
        assert _query(call)["name"] == [""]


# --- Query redaction in urllib3's logs (TS-09, TS-11, TS-12) -------------------------------------------------------

_URLLIB3_LOGGERS = ("urllib3.connectionpool", "urllib3.util.retry", "urllib3.poolmanager")


class _FakeSocket:
    """Enough of a socket for http.client: swallows the request, replays one canned response."""

    def __init__(self, response: bytes):
        self._response = response

    def sendall(self, data: bytes) -> None:
        pass

    def makefile(self, mode: str, *args, **kwargs) -> io.BytesIO:
        return io.BytesIO(self._response)

    def settimeout(self, timeout) -> None:
        pass

    def setsockopt(self, *args) -> None:
        pass

    def close(self) -> None:
        pass


def _http_response(status: int, body: dict) -> bytes:
    payload = json.dumps(body).encode()
    head = f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
    return head.encode() + payload


class _RootCapture(logging.Handler):
    """Formats every record that reaches the root logger, as a caller's handler would."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        self.lines: list[str] = []
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append(self.format(record))


@pytest.fixture
def root_capture():
    handler = _RootCapture()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield handler
    root.removeHandler(handler)
    root.setLevel(old_level)


@pytest.fixture
def real_transport(monkeypatch):
    """Real requests + urllib3 over a fake socket: urllib3 logs exactly what it would on the wire."""
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(base_client_module.time, "sleep", lambda _: None)
    state: dict = {"response": _http_response(200, PAGED_JSON), "error": None}

    def new_conn(conn):
        if state["error"] is not None:
            raise state["error"](conn, "connection refused")
        return _FakeSocket(state["response"])

    monkeypatch.setattr(urllib3.connection.HTTPConnection, "_new_conn", new_conn)
    return state


def _assert_no_marker(capture: _RootCapture) -> None:
    for line, record in zip(capture.lines, capture.records):
        assert _MARKER not in line
        assert _MARKER not in record.getMessage()
        assert _MARKER not in str(record.msg)
        assert _MARKER not in repr(record.args)


def _urllib3_records(capture: _RootCapture) -> list[logging.LogRecord]:
    return [r for r in capture.records if r.name in _URLLIB3_LOGGERS]


class TestListQueryRedaction:
    """TS-09: with real requests/urllib3 at DEBUG, no filter value reaches any log output."""

    def test_filtered_success_logs_request_line_with_query_redacted(self, client, real_transport, root_capture):
        client.list(2, prefix=f"{_MARKER}/", name=f"{_MARKER}*")

        _assert_no_marker(root_capture)
        request_lines = [r for r in _urllib3_records(root_capture) if "/api/files" in r.getMessage()]
        assert request_lines, "urllib3 request line not captured; the scan would pass vacuously"
        assert all("?<redacted>" in r.getMessage() and r.args == () for r in request_lines)

    def test_filtered_rejection_logs_no_filter_value(self, client, real_transport, root_capture):
        real_transport["response"] = _http_response(400, {"message": "bad filter"})

        with pytest.raises(requests.HTTPError):
            client.list(2, prefix=f"{_MARKER}/", name=f"{_MARKER}*")

        assert _urllib3_records(root_capture)
        _assert_no_marker(root_capture)

    def test_filtered_connection_error_logs_no_filter_value(self, client, real_transport, root_capture):
        real_transport["error"] = urllib3.exceptions.NewConnectionError

        with pytest.raises(requests.ConnectionError):
            client.list(2, prefix=f"{_MARKER}/", name=f"{_MARKER}*")

        # With requests' default max_retries=0, urllib3 raises before its retry log line; the URL then lives only in
        # the exception text (the documented residual), so assert on the records that were emitted.
        assert _urllib3_records(root_capture)
        _assert_no_marker(root_capture)

    def test_unfiltered_call_logs_are_untouched(self, client, real_transport, root_capture):
        client.list(2, path=_MARKER)

        request_lines = [r for r in _urllib3_records(root_capture) if "/api/files" in r.getMessage()]
        assert request_lines
        assert all(f"path={_MARKER}" in r.getMessage() for r in request_lines)


class TestListSourceGuard:
    """TS-11: list() and the shared transport never log or print, so no future edit adds a URL or filter to logs."""

    _LOG_CALL = re.compile(r"\.(debug|info|warning|error|exception|critical|log)\(|\bprint\(")

    def test_list_has_no_log_or_print_call(self):
        assert not self._LOG_CALL.search(inspect.getsource(AgencyFilesClient.list))

    def test_base_client_has_no_log_or_print_call(self):
        assert not self._LOG_CALL.search(inspect.getsource(base_client_module))


def _urllib3_record(
    msg="%s", args=("http://cp.test/api/files?o=2&prefix=ZZMARK7Q",), name="urllib3.connectionpool"
) -> logging.LogRecord:
    return logging.getLogger(name).makeRecord(name, logging.DEBUG, __file__, 1, msg, args, None)


def _handle(record: logging.LogRecord) -> logging.LogRecord:
    logging.getLogger(record.name).handle(record)
    return record


class TestQueryRedactionScope:
    """TS-12 and the operator's conditions: inert outside filtered calls, no leaks, installed once, fail-closed."""

    def test_records_outside_filtered_calls_are_untouched_by_identity(self, root_capture):
        record = _urllib3_record()
        msg, args = record.msg, record.args

        _handle(record)

        assert root_capture.records[-1] is record
        assert record.msg is msg
        assert record.args is args

    @pytest.mark.parametrize("logger_name", _URLLIB3_LOGGERS)
    def test_active_redaction_freezes_message_and_clears_args(self, root_capture, logger_name):
        with files_client_module._query_redaction(True):
            record = _handle(_urllib3_record(name=logger_name))

        assert root_capture.records[-1] is record
        assert record.msg == "http://cp.test/api/files?<redacted>"
        assert record.args == ()
        assert record.getMessage() == "http://cp.test/api/files?<redacted>"

    def test_inactive_context_manager_does_not_redact(self, root_capture):
        with files_client_module._query_redaction(False):
            record = _handle(_urllib3_record())

        assert _MARKER in record.getMessage()

    def test_unformattable_record_fails_closed(self, root_capture):
        with files_client_module._query_redaction(True):
            record = _handle(_urllib3_record(msg="%d", args=("not-a-number",)))

        assert record.getMessage() == "<redacted>"

    @pytest.mark.parametrize("status", [200, 400])
    def test_depth_returns_to_zero_after_success_and_error(self, client, stub_requests, root_capture, status):
        stub_requests.queue(json_data=PAGED_JSON, status_code=status)

        with contextlib.suppress(requests.HTTPError):
            client.list(2, prefix="p")

        assert files_client_module._QUERY_REDACTION_DEPTH.get() == 0
        record = _handle(_urllib3_record())
        assert _MARKER in record.getMessage()

    def test_depth_returns_to_zero_after_transport_exception(self, client, stub_requests):
        stub_requests.queue_exception(requests.ReadTimeout("slow"))

        with pytest.raises(requests.ReadTimeout):
            client.list(2, name="n")

        assert files_client_module._QUERY_REDACTION_DEPTH.get() == 0

    def test_concurrent_threads_do_not_change_each_others_redaction(self, client, monkeypatch, root_capture):
        a_inside, b_done, c_done, a_may_finish = (threading.Event() for _ in range(4))
        results: dict[str, logging.LogRecord] = {}

        def fake_request(method, url, params=None, **kwargs):
            who = params.get("path")
            if who == "a":
                a_inside.set()
                b_done.wait(5)
                c_done.wait(5)
            results[who] = _handle(_urllib3_record())
            return StubResponse(json_data=PAGED_JSON)

        monkeypatch.setattr(requests, "request", fake_request)
        thread_a = threading.Thread(target=lambda: client.list(2, "a", prefix="p"))
        thread_a.start()
        assert a_inside.wait(5)
        client_b = threading.Thread(target=lambda: client.list(2, "b", name="n"))
        client_b.start()
        client_b.join(5)
        b_done.set()
        thread_c = threading.Thread(target=lambda: client.list(2, "c"))
        thread_c.start()
        thread_c.join(5)
        c_done.set()
        thread_a.join(5)

        assert results["a"].getMessage().endswith("?<redacted>")
        assert results["b"].getMessage().endswith("?<redacted>")
        assert _MARKER in results["c"].getMessage()

    def test_concurrent_asyncio_tasks_do_not_change_each_others_redaction(self, root_capture):
        async def scenario():
            inside = asyncio.Event()
            release = asyncio.Event()

            async def filtered():
                with files_client_module._query_redaction(True):
                    inside.set()
                    await release.wait()
                    return _handle(_urllib3_record())

            async def unfiltered():
                await inside.wait()
                record = _handle(_urllib3_record())
                release.set()
                return record

            return await asyncio.gather(filtered(), unfiltered())

        filtered_record, unfiltered_record = asyncio.run(scenario())

        assert filtered_record.getMessage().endswith("?<redacted>")
        assert _MARKER in unfiltered_record.getMessage()

    def test_filter_is_installed_once(self, fake_credentials):
        importlib.import_module("agency_sdk.delegates.files_client")
        importlib.import_module("agency_sdk")
        AgencyFilesClient(token_supplier=fake_credentials, base_url="http://cp.test/")
        AgencyFilesClient(token_supplier=fake_credentials, base_url="http://cp.test/")
        files_client_module._install_query_redaction()
        files_client_module._install_query_redaction()

        for name in _URLLIB3_LOGGERS:
            installed = [
                f for f in logging.getLogger(name).filters if isinstance(f, files_client_module._QueryRedactionFilter)
            ]
            assert len(installed) == 1, name
