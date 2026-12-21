from __future__ import annotations

import contextlib
import gzip
import http.client as httplib
import socket
import ssl
import sys
import typing
import zlib
from base64 import b64decode
from io import BufferedReader, BytesIO, TextIOWrapper
from test import onlyBrotli, onlyZstd
from unittest import mock

import pytest

from urllib3 import HTTPHeaderDict
from urllib3.backend import LowLevelResponse
from urllib3.backend._async import AsyncLowLevelResponse
from urllib3.exceptions import (
    DecodeError,
    IncompleteRead,
    InvalidHeader,
    ProtocolError,
    ReadTimeoutError,
    ResponseNotChunked,
    SSLError,
)
from urllib3.response import (  # type: ignore[attr-defined]
    BytesQueueBuffer,
    GzipDecoder,
    HTTPResponse,
    brotli,
    zstd,
)
from urllib3.util.response import is_fp_closed
from urllib3.util.retry import RequestHistory, Retry


class TestBytesQueueBuffer:
    def test_single_chunk(self) -> None:
        buffer = BytesQueueBuffer()
        assert len(buffer) == 0
        with pytest.raises(RuntimeError, match="buffer is empty"):
            assert buffer.get(10)

        assert buffer.get(0) == b""

        buffer.put(b"foo")
        with pytest.raises(ValueError, match="n should be > 0"):
            buffer.get(-1)

        assert buffer.get(1) == b"f"
        assert buffer.get(2) == b"oo"
        with pytest.raises(RuntimeError, match="buffer is empty"):
            assert buffer.get(10)

    def test_read_too_much(self) -> None:
        buffer = BytesQueueBuffer()
        buffer.put(b"foo")
        assert buffer.get(100) == b"foo"

    def test_multiple_chunks(self) -> None:
        buffer = BytesQueueBuffer()
        buffer.put(b"foo")
        buffer.put(b"bar")
        buffer.put(b"baz")
        assert len(buffer) == 9

        assert buffer.get(1) == b"f"
        assert len(buffer) == 8
        assert buffer.get(4) == b"ooba"
        assert len(buffer) == 4
        assert buffer.get(4) == b"rbaz"
        assert len(buffer) == 0

    @pytest.mark.skipif(
        sys.version_info < (3, 8), reason="pytest-memray requires Python 3.8+"
    )
    @pytest.mark.limit_memory("12.5 MB")  # assert that we're not doubling memory usage
    def test_memory_usage(self) -> None:
        # Allocate 10 1MiB chunks
        buffer = BytesQueueBuffer()
        for i in range(10):
            # This allocates 2MiB, putting the max at around 12MiB. Not sure why.
            buffer.put(bytes(2**20))

        assert len(buffer.get(10 * 2**20)) == 10 * 2**20


# A known random (i.e, not-too-compressible) payload generated with:
#    "".join(random.choice(string.printable) for i in range(512))
#    .encode("zlib").encode("base64")
# Randomness in tests == bad, and fixing a seed may not be sufficient.
ZLIB_PAYLOAD = b64decode(
    b"""\
eJwFweuaoQAAANDfineQhiKLUiaiCzvuTEmNNlJGiL5QhnGpZ99z8luQfe1AHoMioB+QSWHQu/L+
lzd7W5CipqYmeVTBjdgSATdg4l4Z2zhikbuF+EKn69Q0DTpdmNJz8S33odfJoVEexw/l2SS9nFdi
pis7KOwXzfSqarSo9uJYgbDGrs1VNnQpT9f8zAorhYCEZronZQF9DuDFfNK3Hecc+WHLnZLQptwk
nufw8S9I43sEwxsT71BiqedHo0QeIrFE01F/4atVFXuJs2yxIOak3bvtXjUKAA6OKnQJ/nNvDGKZ
Khe5TF36JbnKVjdcL1EUNpwrWVfQpFYJ/WWm2b74qNeSZeQv5/xBhRdOmKTJFYgO96PwrHBlsnLn
a3l0LwJsloWpMbzByU5WLbRE6X5INFqjQOtIwYz5BAlhkn+kVqJvWM5vBlfrwP42ifonM5yF4ciJ
auHVks62997mNGOsM7WXNG3P98dBHPo2NhbTvHleL0BI5dus2JY81MUOnK3SGWLH8HeWPa1t5KcW
S5moAj5HexY/g/F8TctpxwsvyZp38dXeLDjSQvEQIkF7XR3YXbeZgKk3V34KGCPOAeeuQDIgyVhV
nP4HF2uWHA=="""
)


@pytest.fixture
def sock() -> typing.Generator[socket.socket, None, None]:
    s = socket.socket()
    yield s
    s.close()


class TestResponse:
    @pytest.mark.parametrize("auto_close", [False, True])
    def test_finalizer_closes_file_body(self, auto_close: bool) -> None:
        import gc
        from weakref import ref

        body = BytesIO(b"unread body")
        response = HTTPResponse(body, preload_content=False, auto_close=auto_close)
        reference = ref(response)
        del response
        gc.collect()
        assert reference() is None
        assert body.closed

    def test_empty_response_stream_and_trailers(self) -> None:
        response = HTTPResponse()
        assert response.trailers is None
        assert list(response.stream()) == []

    def test_file_body_metadata_and_extensions(self) -> None:
        from urllib3.contrib.webextensions.raw import RawExtensionFromHTTP
        from urllib3.exceptions import BodyNotHttplibCompatible, ResponseNotReady

        body = BytesIO(b"body")
        with HTTPResponse(
            body, headers={"Transfer-Encoding": "chunked"}, preload_content=False
        ) as response:
            assert response.trailers is None
            response.flush()
            assert body.tell() == 0
            with pytest.raises(ResponseNotReady):
                response.start_extension(RawExtensionFromHTTP())
            with pytest.raises(BodyNotHttplibCompatible):
                list(response.read_chunked())
            assert response.read() == b"body"
        assert body.closed

    @pytest.mark.parametrize("content_encoding", (None, "gzip"))
    def test_content_encoding_is_inspected_once(
        self, content_encoding: str | None
    ) -> None:
        headers = {"content-encoding": content_encoding} if content_encoding else None
        response = HTTPResponse(BytesIO(), headers=headers, preload_content=False)

        with mock.patch.object(
            response.headers, "get", wraps=response.headers.get
        ) as get_header:
            response._init_decoder()
            response._init_decoder()

        assert get_header.call_count == 1
        assert (response._decoder is not None) is (content_encoding is not None)

    def test_decoder_initialization_is_retried_after_failure(self) -> None:
        response = HTTPResponse(
            BytesIO(), headers={"content-encoding": "gzip"}, preload_content=False
        )
        decoder = mock.Mock()

        with mock.patch(
            "urllib3.response._get_decoder", side_effect=(RuntimeError, decoder)
        ) as get_decoder:
            with pytest.raises(RuntimeError):
                response._init_decoder()
            response._init_decoder()
            response._init_decoder()

        assert response._decoder is decoder
        assert get_decoder.call_count == 2

    def test_cache_content(self) -> None:
        r = HTTPResponse(b"foo")
        assert r._body == b"foo"
        assert r.data == b"foo"
        assert r._body == b"foo"

    def test_non_integer_status_falls_back_to_zero(self) -> None:
        # Covers HTTPResponse.__init__ ValueError fallback when the status
        # cannot be cast to int. See src/urllib3/response.py.
        r = HTTPResponse(status="not-a-number")  # type: ignore[arg-type]
        assert r.status == 0

    def test_cache_content_preload_false(self) -> None:
        fp = BytesIO(b"foo")
        r = HTTPResponse(fp, preload_content=False)

        assert not r._body
        assert r.data == b"foo"
        # mypy bug?
        assert r._body == b"foo"  # type: ignore[comparison-overlap]
        assert r.data == b"foo"

    @pytest.mark.parametrize("read_args", ((), (None,), (-1,), (-2,)))
    def test_cache_content_with_explicit_read_call(
        self, read_args: tuple[typing.Any, ...]
    ) -> None:
        fp = BytesIO(b"foo")
        r = HTTPResponse(fp, preload_content=False)
        assert r.read(*read_args, cache_content=True) == b"foo"  # type: ignore[misc]
        assert r._body == b"foo"
        assert r.data == b"foo"

    @pytest.mark.parametrize("initial_read_method", ("read", "read1"))
    def test_cache_content_ignored_during_and_after_partial_read(
        self, initial_read_method: str
    ) -> None:
        data = b"foo"
        initial_limit = 1

        fp = BytesIO(data)
        r = HTTPResponse(fp, preload_content=False)
        # Partial read.
        if initial_read_method == "read":
            r.read(initial_limit, cache_content=True)
        else:
            getattr(r, initial_read_method)(initial_limit)
        assert r._body is None
        # Full read (remaining content).
        r.read(cache_content=True)
        assert r._body is None
        assert r.data == b""

    def test_default(self) -> None:
        r = HTTPResponse()
        assert r.data is None

    def test_none(self) -> None:
        r = HTTPResponse(None)  # type: ignore[arg-type]
        assert r.data is None

    def test_preload(self) -> None:
        fp = BytesIO(b"foo")

        r = HTTPResponse(fp, preload_content=True)

        assert fp.closed is True
        assert r.data == b"foo"

    def test_no_preload(self) -> None:
        fp = BytesIO(b"foo")

        r = HTTPResponse(fp, preload_content=False)

        assert fp.tell() == 0
        assert r.data == b"foo"
        assert fp.closed is True

    def test_decode_bad_data(self) -> None:
        fp = BytesIO(b"\x00" * 10)
        with pytest.raises(DecodeError):
            HTTPResponse(fp, headers={"content-encoding": "deflate"})

    @pytest.mark.parametrize("compressed", [False, True])
    @pytest.mark.parametrize("partial_read", [False, True])
    def test_zero_sized_read1_preserves_body(
        self, compressed: bool, partial_read: bool
    ) -> None:
        payload = b"foobar"
        fp = BytesIO(zlib.compress(payload) if compressed else payload)
        headers = {"content-encoding": "deflate"} if compressed else None
        with HTTPResponse(fp, headers=headers, preload_content=False) as response:
            if partial_read:
                assert response.read1(1) == payload[:1]
            position = fp.tell()
            assert response.read1(0) == b""
            assert fp.tell() == position
            assert response.read() == payload[1 if partial_read else 0 :]

    def test_reference_read(self) -> None:
        fp = BytesIO(b"foo")
        r = HTTPResponse(fp, preload_content=False)

        assert r.read(0) == b""
        assert r.read(1) == b"f"
        assert r.read(2) == b"oo"
        assert r.read() == b""
        assert r.read() == b""

    def test_decode_deflate(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "deflate"})

        assert r.data == b"foo"

    def test_decode_deflate_case_insensitve(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "DeFlAtE"})

        assert r.data == b"foo"

    def test_chunked_decoding_deflate(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )

        assert r.read(1) == b"f"
        assert r.read(2) == b"oo"
        assert r.read() == b""
        assert r.read() == b""

    def test_chunked_decoding_deflate2(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )

        assert r.read(1) == b"f"
        assert r.read(2) == b"oo"
        assert r.read() == b""
        assert r.read() == b""

    def test_chunked_decoding_gzip(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )

        assert r.read(1) == b"f"
        assert r.read(2) == b"oo"
        assert r.read() == b""
        assert r.read() == b""

    def test_decode_gzip_multi_member(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()
        data = data * 3

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "gzip"})

        assert r.data == b"foofoofoo"

    def test_gzip_read_at_member_boundary(self) -> None:
        first, second = b"a" * 128, b"second"
        data = gzip.compress(first) + gzip.compress(second)
        response = HTTPResponse(
            BytesIO(data), headers={"content-encoding": "gzip"}, preload_content=False
        )
        assert response.read(len(first)) == first
        assert response.read(len(first)) == second
        assert response.read() == b""

    def test_decode_gzip_error(self) -> None:
        fp = BytesIO(b"foo")
        with pytest.raises(DecodeError):
            HTTPResponse(fp, headers={"content-encoding": "gzip"})

    def test_decode_gzip_swallow_garbage(self) -> None:
        # When data comes from multiple calls to read(), data after
        # the first zlib error (here triggered by garbage) should be
        # ignored.
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()
        data = data * 3 + b"foo"

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )
        ret = b""
        for _ in range(100):
            ret += r.read(1)
            if r.closed:
                break

        assert ret == b"foofoofoo"

    def test_chunked_decoding_gzip_swallow_garbage(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()
        data = data * 3 + b"foo"

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "gzip"})

        assert r.data == b"foofoofoo"

    def test_decode_gzip_flush_after_trailing_garbage(self) -> None:
        decoder = GzipDecoder()
        assert decoder.decompress(gzip.compress(b"foo") + b"garbage") == b"foo"

        # Older Python versions silently ignore this error in zlib.flush().
        with mock.patch.object(decoder, "_obj") as decompressor:
            decompressor.flush.side_effect = zlib.error("invalid trailing data")
            assert decoder.flush() == b""

    def test_decode_gzip_flush_error_is_not_swallowed(self) -> None:
        decoder = GzipDecoder()
        with mock.patch.object(decoder, "_obj") as decompressor:
            decompressor.flush.side_effect = zlib.error("invalid compressed data")
            with pytest.raises(zlib.error, match="invalid compressed data"):
                decoder.flush()

    @onlyBrotli()
    def test_decode_brotli(self) -> None:
        data = brotli.compress(b"foo")

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "br"})
        assert r.data == b"foo"

    @onlyBrotli()
    def test_chunked_decoding_brotli(self) -> None:
        data = brotli.compress(b"foobarbaz")

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "br"}, preload_content=False)

        ret = b""
        for _ in range(100):
            ret += r.read(1)
            if r.closed:
                break
        assert ret == b"foobarbaz"

    @onlyBrotli()
    def test_decode_brotli_error(self) -> None:
        fp = BytesIO(b"foo")
        with pytest.raises(DecodeError):
            HTTPResponse(fp, headers={"content-encoding": "br"})

    @onlyBrotli()
    def test_brotli_stream_amt_negative_one_not_truncated(self) -> None:
        # issue #385: google brotli truncated stream(amt=-1) on large bodies.
        # Payload must exceed the decoder's ~32 KiB internal buffer.
        uncompressed = b"".join(
            f'{{"id": {i}, "name": "row-{i}-padding"}}\n'.encode() for i in range(50000)
        )
        assert len(uncompressed) > 1_000_000
        data = brotli.compress(uncompressed)

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "br"}, preload_content=False)

        chunks = list(r.stream(amt=-1))
        assert b"".join(chunks) == uncompressed

    @onlyZstd()
    def test_decode_zstd(self) -> None:
        data = zstd.compress(b"foo")

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "zstd"})
        assert r.data == b"foo"

    def test_decode_zstd_with_stdlib_decompressor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stdlib_zstd = pytest.importorskip("compression.zstd")
        from urllib3 import response

        monkeypatch.setattr(response, "_zstd_native", True)

        decoder = response.ZstdDecoder()
        decoder._obj = stdlib_zstd.ZstdDecompressor()

        assert decoder.decompress(stdlib_zstd.compress(b"foo")) == b"foo"
        assert decoder.flush() == b""

        decoder = response.ZstdDecoder()
        decoder._obj = stdlib_zstd.ZstdDecompressor()
        decoder.decompress(stdlib_zstd.compress(b"foo")[:-1])

        with pytest.raises(DecodeError, match="Zstandard data is incomplete"):
            decoder.flush()

    @onlyZstd()
    def test_decode_multiframe_zstd(self) -> None:
        data = (
            # Zstandard frame
            zstd.compress(b"foo")
            # skippable frame (must be ignored)
            + bytes.fromhex(
                "50 2A 4D 18"  # Magic_Number (little-endian)
                "07 00 00 00"  # Frame_Size (little-endian)
                "00 00 00 00 00 00 00"  # User_Data
            )
            # Zstandard frame
            + zstd.compress(b"bar")
        )

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "zstd"})
        assert r.data == b"foobar"

    @onlyZstd()
    def test_chunked_decoding_zstd(self) -> None:
        data = zstd.compress(b"foobarbaz")

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "zstd"}, preload_content=False
        )

        ret = b""

        for _ in range(100):
            ret += r.read(1)
            if r.closed:
                break
        assert ret == b"foobarbaz"

    @onlyZstd()
    @pytest.mark.parametrize("data", [b"foo", b"x" * 100])
    def test_decode_zstd_error(self, data: bytes) -> None:
        fp = BytesIO(data)

        with pytest.raises(DecodeError):
            HTTPResponse(fp, headers={"content-encoding": "zstd"})

    @pytest.mark.skipif(zstd is None, reason="Zstandard is not available")
    @pytest.mark.parametrize("data", [b"foo", b"x" * 100])
    @pytest.mark.parametrize("bounded", [False, True])
    def test_decode_zstd_incomplete(self, data: bytes, bounded: bool) -> None:
        data = zstd.compress(data)
        fp = BytesIO(data[:-1])

        with pytest.raises(DecodeError):
            response = HTTPResponse(
                fp, headers={"content-encoding": "zstd"}, preload_content=not bounded
            )
            if bounded:
                response.read(1024)

    @pytest.mark.skipif(zstd is None, reason="Zstandard is not available")
    @pytest.mark.parametrize("amt", [8, -1])
    def test_stream_validates_zstd_at_native_eof(self, amt: int) -> None:
        data = zstd.compress(b"zstandard body")[:-1]

        def body_reader(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return [data], True, None

        fp = LowLevelResponse("GET", 200, 20, "OK", HTTPHeaderDict(), body_reader)
        response = HTTPResponse(
            fp, headers={"content-encoding": "zstd"}, preload_content=False
        )
        with pytest.raises(DecodeError):
            for _ in response.stream(amt):
                pass

    @pytest.mark.parametrize("encoding", ["deflate", "deflate, gzip"])
    def test_bounded_read_flushes_raw_deflate(self, encoding: str) -> None:
        payload = b"abc" * 10
        compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        data = compressor.compress(payload) + compressor.flush()
        if encoding.endswith("gzip"):
            data = gzip.compress(data)
        response = HTTPResponse(
            BytesIO(data), headers={"content-encoding": encoding}, preload_content=False
        )
        chunks = [response.read(4) for _ in range(2)]
        with pytest.raises(RuntimeError, match="decode_content=False"):
            response.read(1, decode_content=False)
        chunks += [response.read(4) for _ in range(6)]
        assert all(0 < len(chunk) <= 4 for chunk in chunks)
        assert b"".join(chunks) == payload
        assert response.read(4) == b""

    def test_multi_decoding_deflate_deflate(self) -> None:
        data = zlib.compress(zlib.compress(b"foo"))

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "deflate, deflate"})

        assert r.data == b"foo"

    def test_multi_decoding_deflate_gzip(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(zlib.compress(b"foo"))
        data += compress.flush()

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "deflate, gzip"})

        assert r.data == b"foo"

    def test_multi_decoding_gzip_gzip(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()

        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(data)
        data += compress.flush()

        fp = BytesIO(data)
        r = HTTPResponse(fp, headers={"content-encoding": "gzip, gzip"})

        assert r.data == b"foo"

    def test_read_multi_decoding_deflate_deflate(self) -> None:
        msg = b"foobarbaz" * 42
        data = zlib.compress(zlib.compress(msg))

        fp = BytesIO(data)
        r = HTTPResponse(
            fp, headers={"content-encoding": "deflate, deflate"}, preload_content=False
        )

        assert r.read(3) == b"foo"
        assert r.read(3) == b"bar"
        assert r.read(3) == b"baz"
        assert r.read(9) == b"foobarbaz"
        assert r.read(9 * 3) == b"foobarbaz" * 3
        assert r.read(9 * 37) == b"foobarbaz" * 37
        assert r.read() == b""

    def test_read_multi_decoding_too_many_links(self) -> None:
        fp = BytesIO(b"foo")

        with pytest.raises(
            DecodeError, match="Too many content encodings in the chain: 6 > 5"
        ):
            HTTPResponse(
                fp,
                headers={
                    "content-encoding": "gzip, deflate, gzip, deflate, gzip, deflate"
                },
            )

    def test_body_blob(self) -> None:
        resp = HTTPResponse(b"foo")
        assert resp.data == b"foo"
        assert resp.closed

    def test_io(self, sock: socket.socket) -> None:
        fp = BytesIO(b"foo")
        resp = HTTPResponse(fp, preload_content=False)

        assert not resp.closed
        assert resp.readable()
        assert not resp.writable()
        with pytest.raises(IOError):
            resp.fileno()

        resp.close()
        assert resp.closed

        # Try closing with an `httplib.HTTPResponse`, because it has an
        # `isclosed` method.
        try:
            hlr = httplib.HTTPResponse(sock)
            resp2 = HTTPResponse(hlr, preload_content=False)
            assert not resp2.closed
            resp2.close()
            assert resp2.closed
        finally:
            hlr.close()

        # also try when only data is present.
        resp3 = HTTPResponse("foodata")
        with pytest.raises(IOError):
            resp3.fileno()

        resp3._fp = 2
        # A corner case where _fp is present but doesn't have `closed`,
        # `isclosed`, or `fileno`.  Unlikely, but possible.
        assert resp3.closed
        with pytest.raises(IOError):
            resp3.fileno()

    def test_io_closed_consistently(self, sock: socket.socket) -> None:
        try:
            hlr = httplib.HTTPResponse(sock)
            hlr.fp = BytesIO(b"foo")  # type: ignore[assignment]
            hlr.chunked = 0  # type: ignore[assignment]
            hlr.length = 3
            with HTTPResponse(hlr, preload_content=False) as resp:
                assert not resp.closed
                assert resp._fp is not None
                assert not resp._fp.isclosed()  # type: ignore[union-attr]
                assert not is_fp_closed(resp._fp)
                assert not resp.isclosed()
                resp.read()
                assert resp.closed
                assert resp._fp.isclosed()
                assert is_fp_closed(resp._fp)
                assert resp.isclosed()
        finally:
            hlr.close()

    def test_io_bufferedreader(self) -> None:
        fp = BytesIO(b"foo")
        resp = HTTPResponse(fp, preload_content=False)
        br = BufferedReader(resp)  # type: ignore[type-var]

        assert br.read() == b"foo"

        br.close()
        assert resp.closed

        # HTTPResponse.read() by default closes the response
        # https://github.com/urllib3/urllib3/issues/1305
        fp = BytesIO(b"hello\nworld")
        resp = HTTPResponse(fp, preload_content=False)
        with pytest.raises(ValueError, match="readline of closed file"):
            list(BufferedReader(resp))  # type: ignore[type-var]

        b = b"fooandahalf"
        fp = BytesIO(b)
        resp = HTTPResponse(fp, preload_content=False)
        br = BufferedReader(resp, 5)  # type: ignore[type-var]

        br.read(1)  # sets up the buffer, reading 5
        assert len(fp.read()) == (len(b) - 5)

        # This is necessary to make sure the "no bytes left" part of `readinto`
        # gets tested.
        while not br.closed:
            br.read(5)

    def test_io_not_autoclose_bufferedreader(self) -> None:
        fp = BytesIO(b"hello\nworld")
        resp = HTTPResponse(fp, preload_content=False, auto_close=False)
        reader = BufferedReader(resp)  # type: ignore[type-var]
        assert list(reader) == [b"hello\n", b"world"]

        assert not reader.closed
        assert not resp.closed
        with pytest.raises(StopIteration):
            next(reader)

        reader.close()
        assert reader.closed
        assert resp.closed
        with pytest.raises(ValueError, match="readline of closed file"):
            next(reader)

    def test_io_textiowrapper(self) -> None:
        fp = BytesIO(b"\xc3\xa4\xc3\xb6\xc3\xbc\xc3\x9f")
        resp = HTTPResponse(fp, preload_content=False)
        br = TextIOWrapper(resp, encoding="utf8")  # type: ignore[type-var]

        assert br.read() == "äöüß"

        br.close()
        assert resp.closed

        # HTTPResponse.read() by default closes the response
        # https://github.com/urllib3/urllib3/issues/1305
        fp = BytesIO(
            b"\xc3\xa4\xc3\xb6\xc3\xbc\xc3\x9f\n\xce\xb1\xce\xb2\xce\xb3\xce\xb4"
        )
        resp = HTTPResponse(fp, preload_content=False)
        with pytest.raises(ValueError, match="I/O operation on closed file.?"):
            list(TextIOWrapper(resp))  # type: ignore[type-var]

    def test_io_not_autoclose_textiowrapper(self) -> None:
        fp = BytesIO(
            b"\xc3\xa4\xc3\xb6\xc3\xbc\xc3\x9f\n\xce\xb1\xce\xb2\xce\xb3\xce\xb4"
        )
        resp = HTTPResponse(fp, preload_content=False, auto_close=False)
        reader = TextIOWrapper(resp, encoding="utf8")  # type: ignore[type-var]
        assert list(reader) == ["äöüß\n", "αβγδ"]

        assert not reader.closed
        assert not resp.closed
        with pytest.raises(StopIteration):
            next(reader)

        reader.close()
        assert reader.closed
        assert resp.closed
        with pytest.raises(ValueError, match="I/O operation on closed file.?"):
            next(reader)

    def test_read_with_illegal_mix_decode_toggle(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)

        resp = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )

        assert resp.read(1) == b"f"

        position = resp.tell()
        assert resp.read(0, decode_content=False) == b""
        with pytest.raises(
            RuntimeError,
            match=(
                r"Calling read\(decode_content=False\) is not supported after "
                r"read\(decode_content=True\) was called"
            ),
        ):
            resp.read(1, decode_content=False)

        with pytest.raises(
            RuntimeError,
            match=(
                r"Calling read\(decode_content=False\) is not supported after "
                r"read\(decode_content=True\) was called"
            ),
        ):
            resp.read(decode_content=False)

        assert resp.tell() == position
        assert resp.read() == b"oo"

    def test_read_with_mix_decode_toggle(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)

        resp = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )
        assert resp.read(2, decode_content=False) is not None
        assert resp.read(1, decode_content=True) == b"f"

    def test_streaming(self) -> None:
        fp = BytesIO(b"foo")
        resp = HTTPResponse(fp, preload_content=False)
        stream = resp.stream(2, decode_content=False)

        assert next(stream) == b"fo"
        assert next(stream) == b"o"
        with pytest.raises(StopIteration):
            next(stream)

    def test_streaming_tell(self) -> None:
        fp = BytesIO(b"foo")
        resp = HTTPResponse(fp, preload_content=False)
        stream = resp.stream(2, decode_content=False)

        position = 0

        position += len(next(stream))
        assert 2 == position
        assert position == resp.tell()

        position += len(next(stream))
        assert 3 == position
        assert position == resp.tell()

        with pytest.raises(StopIteration):
            next(stream)

    def test_gzipped_streaming(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )
        stream = resp.stream(2)

        assert next(stream) == b"fo"
        assert next(stream) == b"o"
        with pytest.raises(StopIteration):
            next(stream)

    def test_gzipped_streaming_amt_negative_one_does_not_hang(self) -> None:
        # Regression test for https://github.com/jawah/urllib3.future/issues/364
        # ``stream(amt=-1)`` used to loop forever when the gzip decoder still
        # had unconsumed tail bytes (which always happens when the bomb-safe
        # ``max_length`` cap was reached on the first decode call). The
        # iterator must terminate and yield the full payload.
        uncompressed = b"abcdefghij" * 4096  # 40 KiB, very compressible
        compressor = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compressor.compress(uncompressed) + compressor.flush()

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )

        chunks = list(resp.stream(amt=-1))
        # Joined payload must equal original uncompressed bytes.
        assert b"".join(chunks) == uncompressed
        # Must terminate in a bounded number of iterations.
        assert 0 < len(chunks) < 64

    def test_gzipped_stream_amt_negative_one_bounds_decoded_chunk(self) -> None:
        # Bomb-safety regression: even when raw input is tiny, a single
        # ``read(amt=-1)`` must not return an unbounded amount of decoded
        # bytes. We craft a payload that compresses extremely well and
        # verify the first decoded chunk size is bounded by the configured
        # growth factor relative to the most recent raw read size.
        from urllib3._constant import (
            DECODE_GROWTH_FACTOR,
            DECODE_MIN_RAW_REFERENCE,
        )

        uncompressed = b"\x00" * (DECODE_MIN_RAW_REFERENCE * DECODE_GROWTH_FACTOR * 4)
        compressor = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        data = compressor.compress(uncompressed) + compressor.flush()
        # Sanity: ratio is high enough for the test to be meaningful.
        assert len(uncompressed) > len(data) * DECODE_GROWTH_FACTOR

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )

        stream = resp.stream(amt=-1)
        first_chunk = next(stream)
        # First chunk is bounded by raw_size * growth_factor (raw_size here
        # is at least DECODE_MIN_RAW_REFERENCE due to the floor applied).
        assert (
            len(first_chunk)
            <= max(len(data), DECODE_MIN_RAW_REFERENCE) * DECODE_GROWTH_FACTOR
        )
        # And the iterator still terminates with the full payload.
        rest = b"".join(stream)
        assert first_chunk + rest == uncompressed

    def test_gzipped_streaming_tell(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        uncompressed_data = b"foo"
        data = compress.compress(uncompressed_data)
        data += compress.flush()

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "gzip"}, preload_content=False
        )
        stream = resp.stream()

        # Read everything
        payload = next(stream)
        assert payload == uncompressed_data

        assert len(data) == resp.tell()

        with pytest.raises(StopIteration):
            next(stream)

    def test_deflate_streaming_tell_intermediate_point(self) -> None:
        # Ensure that ``tell()`` returns the correct number of bytes when
        # part-way through streaming compressed content.
        NUMBER_OF_READS = 10
        PART_SIZE = 64

        class MockCompressedDataReading(BytesIO):
            """
            A BytesIO-like reader returning ``payload`` in ``NUMBER_OF_READS``
            calls to ``read``.
            """

            def __init__(self, payload: bytes, payload_part_size: int) -> None:
                self.payloads = [
                    payload[i * payload_part_size : (i + 1) * payload_part_size]
                    for i in range(NUMBER_OF_READS + 1)
                ]

                assert b"".join(self.payloads) == payload

            def read(self, _: int) -> bytes:  # type: ignore[override]
                # Amount is unused.
                if len(self.payloads) > 0:
                    return self.payloads.pop(0)
                return b""

        uncompressed_data = zlib.decompress(ZLIB_PAYLOAD)

        payload_part_size = len(ZLIB_PAYLOAD) // NUMBER_OF_READS
        fp = MockCompressedDataReading(ZLIB_PAYLOAD, payload_part_size)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )
        stream = resp.stream(PART_SIZE)

        parts_positions = [(part, resp.tell()) for part in stream]
        end_of_stream = resp.tell()

        with pytest.raises(StopIteration):
            next(stream)

        parts, positions = zip(*parts_positions)

        # Check that the payload is equal to the uncompressed data
        payload = b"".join(parts)
        assert uncompressed_data == payload

        # Check that the positions in the stream are correct
        # It is difficult to determine programmatically what the positions
        # returned by `tell` will be because the `HTTPResponse.read` method may
        # call socket `read` a couple of times if it doesn't have enough data
        # in the buffer or not call socket `read` at all if it has enough. All
        # this depends on the message, how it was compressed, what is
        # `PART_SIZE` and `payload_part_size`.
        # So for simplicity the expected values are hardcoded.
        expected = (92, 184, 230, 276, 322, 368, 414, 460)
        assert expected == positions

        # Check that the end of the stream is in the correct place
        assert len(ZLIB_PAYLOAD) == end_of_stream

        # Check that all parts have expected length
        expected_last_part_size = len(uncompressed_data) % PART_SIZE
        whole_parts = len(uncompressed_data) // PART_SIZE
        if expected_last_part_size == 0:
            expected_lengths = [PART_SIZE] * whole_parts
        else:
            expected_lengths = [PART_SIZE] * whole_parts + [expected_last_part_size]
        assert expected_lengths == [len(part) for part in parts]

    def test_deflate_streaming(self) -> None:
        data = zlib.compress(b"foo")

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )
        stream = resp.stream(2)

        assert next(stream) == b"fo"
        assert next(stream) == b"o"
        with pytest.raises(StopIteration):
            next(stream)

    def test_deflate2_streaming(self) -> None:
        compress = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
        data = compress.compress(b"foo")
        data += compress.flush()

        fp = BytesIO(data)
        resp = HTTPResponse(
            fp, headers={"content-encoding": "deflate"}, preload_content=False
        )
        stream = resp.stream(2)

        assert next(stream) == b"fo"
        assert next(stream) == b"o"
        with pytest.raises(StopIteration):
            next(stream)

    @pytest.mark.timeout(5)
    @pytest.mark.parametrize("wbits", (zlib.MAX_WBITS, -zlib.MAX_WBITS))
    @pytest.mark.parametrize("read_method", ("read", "read1", "stream", "read_chunked"))
    def test_deflate_trailing_data(self, wbits: int, read_method: str) -> None:
        payload = b"A" * 100
        compressor = zlib.compressobj(wbits=wbits)
        encoded = compressor.compress(payload) + compressor.flush() + b"tail"

        def body_reader(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return [encoded], True, None

        headers = HTTPHeaderDict(
            {"transfer-encoding": "chunked", "content-encoding": "deflate"}
        )
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, body_reader)
        response = HTTPResponse(raw, headers=headers, preload_content=False)

        assert response.read(0) == b""
        if read_method in ("stream", "read_chunked"):
            chunks = list(getattr(response, read_method)(50))
        else:
            chunks = list(iter(lambda: getattr(response, read_method)(50), b""))

        assert b"".join(chunks) == payload
        assert all(0 < len(chunk) <= 50 for chunk in chunks)

    def test_empty_stream(self) -> None:
        fp = BytesIO(b"")
        resp = HTTPResponse(fp, preload_content=False)
        stream = resp.stream(2, decode_content=False)

        with pytest.raises(StopIteration):
            next(stream)

    @pytest.mark.parametrize(
        "preload_content, amt",
        [(True, None), (False, None), (False, 10 * 2**20)],
    )
    @pytest.mark.limit_memory("25 MB")
    def test_buffer_memory_usage_decode_one_chunk(
        self, preload_content: bool, amt: int
    ) -> None:
        content_length = 10 * 2**20  # 10 MiB
        fp = BytesIO(zlib.compress(bytes(content_length)))
        resp = HTTPResponse(
            fp,
            preload_content=preload_content,
            headers={"content-encoding": "deflate"},
        )
        data = resp.data if preload_content else resp.read(amt)
        assert len(data) == content_length

    @pytest.mark.parametrize(
        "preload_content, amt",
        [(True, None), (False, None), (False, 10 * 2**20)],
    )
    @pytest.mark.limit_memory("10.5 MB")
    def test_buffer_memory_usage_no_decoding(
        self, preload_content: bool, amt: int
    ) -> None:
        content_length = 10 * 2**20  # 10 MiB
        fp = BytesIO(bytes(content_length))
        resp = HTTPResponse(fp, preload_content=preload_content, decode_content=False)
        data = resp.data if preload_content else resp.read(amt)
        assert len(data) == content_length

    # GHSA-mf9v-mfxr-j63j: ensure decoders honor `max_length` and that
    # streaming reads do not trigger full decompression of the response.
    _ghsa_mf9v_compressors: list[
        tuple[str, tuple[str, typing.Callable[[bytes], bytes]] | None]
    ] = [
        ("deflate1", ("deflate", zlib.compress)),
        (
            "deflate2",
            (
                "deflate",
                lambda data: (
                    zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS).compress(data)
                    + zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS).flush()
                ),
            ),
        ),
        ("gzip", ("gzip", gzip.compress)),
    ]
    if brotli is not None:
        _ghsa_mf9v_compressors.append(("brotli", ("br", brotli.compress)))
    else:
        _ghsa_mf9v_compressors.append(("brotli", None))
    if zstd is not None:
        _ghsa_mf9v_compressors.append(
            (
                "zstd",
                (
                    "zstd",
                    lambda data: (
                        zstd.ZstdCompressor().compress(data)
                        if hasattr(zstd, "ZstdCompressor")
                        else zstd.compress(data)
                    ),
                ),
            )
        )
    else:
        _ghsa_mf9v_compressors.append(("zstd", None))

    @pytest.mark.parametrize("read_method", ("read", "read1", "stream"))
    @pytest.mark.parametrize(
        "data",
        [d[1] for d in _ghsa_mf9v_compressors],
        ids=[d[0] for d in _ghsa_mf9v_compressors],
    )
    @pytest.mark.limit_memory("12 MB", current_thread_only=True)
    def test_memory_usage_decode_with_max_length(
        self,
        request: pytest.FixtureRequest,
        read_method: str,
        data: tuple[str, typing.Callable[[bytes], bytes]] | None,
    ) -> None:
        """
        GHSA-mf9v-mfxr-j63j: a single small read of a highly-compressed
        body must not trigger full decompression. We only check that the
        ``_decoded_buffer`` does not hold the fully decoded payload.
        Brotli (the official C library) does not respect the buffer
        limit fully; we still ensure the buffer is bounded.
        """
        if data is None:
            pytest.skip(f"Proper {request.node.callspec.id} decoder is not available")
        name, compress_func = data
        if name == "br":
            # Older Brotli/brotlicffi releases (notably brotlicffi 1.x and
            # Brotli < 1.2.0) silently ignore ``output_buffer_limit`` and
            # decompress the entire payload, which defeats the bomb
            # protection this test asserts on. Probe support and skip when
            # it's missing.
            from urllib3.response import BrotliDecoder

            try:
                BrotliDecoder()._decompress(b"", output_buffer_limit=1)
            except TypeError:
                pytest.skip(
                    "installed Brotli library does not support "
                    "output_buffer_limit; bomb-prevention requires "
                    "Brotli >= 1.2.0 (and not brotlicffi)"
                )
            except Exception:
                # Any decoder-side error other than TypeError means the
                # parameter was accepted; that is enough for our probe.
                pass
        if name == "zstd":
            from urllib3.response import _zstd_native

            if not _zstd_native:
                pytest.skip(
                    "third-party `zstandard` decompressobj does not support "
                    "max_length; bomb-prevention requires stdlib `compression.zstd`"
                )
        original = b"A" * (50 * 2**20)  # 50 MiB
        compressed = compress_func(original)
        limit = 1024 * 1024  # 1 MiB
        fp = BytesIO(compressed)
        r = HTTPResponse(fp, headers={"content-encoding": name}, preload_content=False)
        if read_method == "stream":
            chunk = next(r.stream(amt=limit, decode_content=True))
        else:
            chunk = getattr(r, read_method)(amt=limit, decode_content=True)
        assert chunk
        # Brotli (google) and brotlipy do not respect output_buffer_limit,
        # so we cannot enforce an empty buffer there. For all other
        # decoders the buffer must not contain the full payload.
        if name != "br" or (brotli is not None and brotli.__name__ == "brotlicffi"):
            assert len(r._decoded_buffer) < len(original) // 2

    @pytest.mark.parametrize(
        "data",
        [d[1] for d in _ghsa_mf9v_compressors],
        ids=[d[0] for d in _ghsa_mf9v_compressors],
    )
    def test_drain_conn_skips_decompression(
        self,
        request: pytest.FixtureRequest,
        data: tuple[str, typing.Callable[[bytes], bytes]] | None,
    ) -> None:
        """
        GHSA-mf9v-mfxr-j63j: ``drain_conn`` must not trigger
        decompression of the remaining body when partial decoding has
        already started.
        """
        if data is None:
            pytest.skip(f"Proper {request.node.callspec.id} decoder is not available")
        name, compress_func = data
        original = b"B" * (10 * 2**20)  # 10 MiB
        compressed = compress_func(original)
        fp = BytesIO(compressed)
        r = HTTPResponse(fp, headers={"content-encoding": name}, preload_content=False)
        # Start decoding so `_has_decoded_content` becomes True.
        first = r.read(1024, decode_content=True)
        assert first
        assert r._has_decoded_content is True
        r.drain_conn()
        assert r._decoder is None
        assert len(r._decoded_buffer) == 0

    @pytest.mark.parametrize("body_size", [0, 2**16, 2**16 + 1, 200_000])
    @pytest.mark.parametrize("partial_read", [False, True])
    def test_drain_conn_reads_in_bounded_chunks(
        self, body_size: int, partial_read: bool
    ) -> None:
        fp = BytesIO(b"x" * body_size)
        response = HTTPResponse(
            fp, headers={"content-length": str(body_size)}, preload_content=False
        )
        if partial_read:
            response.read(1)
        with mock.patch.object(fp, "read", wraps=fp.read) as read:
            response.drain_conn()
        assert fp.closed
        assert response.tell() == body_size
        assert response.length_remaining == 0
        for args, _ in read.call_args_list:
            assert args and isinstance(args[0], int) and 0 < args[0] <= 2**16

    @pytest.mark.parametrize(
        "method, status, version", [("GET", 101, 11), ("CONNECT", 200, 20)]
    )
    def test_drain_conn_preserves_upgraded_stream(
        self, method: str, status: int, version: int
    ) -> None:
        dsa = mock.Mock()
        fp = LowLevelResponse(
            method, status, version, "", HTTPHeaderDict(), None, dsa=dsa
        )
        response = HTTPResponse(fp, original_response=fp, preload_content=False)
        closed = fp.closed
        response.drain_conn()
        assert fp._dsa is dsa
        assert fp.closed is closed

    def test_length_no_header(self) -> None:
        fp = BytesIO(b"12345")
        resp = HTTPResponse(fp, preload_content=False)
        assert resp.length_remaining is None

    def test_length_w_valid_header(self) -> None:
        headers = {"content-length": "5"}
        fp = BytesIO(b"12345")

        resp = HTTPResponse(fp, headers=headers, preload_content=False)
        assert resp.length_remaining == 5

    def test_length_w_bad_header(self) -> None:
        garbage = {"content-length": "foo"}
        fp = BytesIO(b"12345")

        resp = HTTPResponse(fp, headers=garbage, preload_content=False)
        assert resp.length_remaining is None

        garbage["content-length"] = "-10"
        resp = HTTPResponse(fp, headers=garbage, preload_content=False)
        assert resp.length_remaining is None

    def test_length_when_chunked(self) -> None:
        # This is expressly forbidden in RFC 7230 sec 3.3.2
        # We fall back to chunked in this case and try to
        # handle response ignoring content length.
        headers = {"content-length": "5", "transfer-encoding": "chunked"}
        fp = BytesIO(b"12345")

        resp = HTTPResponse(fp, headers=headers, preload_content=False)
        assert resp.length_remaining is None

    @pytest.mark.parametrize("response", [LowLevelResponse, AsyncLowLevelResponse])
    def test_repeated_content_length(
        self, response: type[LowLevelResponse] | type[AsyncLowLevelResponse]
    ) -> None:
        headers = HTTPHeaderDict()
        headers.add("content-length", "3")
        headers.add("content-length", "3")
        assert response("GET", 200, 20, "OK", headers, None).length == 3

        for value in ("3, 4", "3, ", "3, +3", "invalid"):
            headers["content-length"] = value
            with pytest.raises(InvalidHeader, match="Content-Length"):
                response("GET", 200, 20, "OK", headers, None)

    def test_length_with_multiple_content_lengths(self) -> None:
        headers = {"content-length": "5, 5, 5"}
        garbage = {"content-length": "5, 42"}
        fp = BytesIO(b"abcde")

        resp = HTTPResponse(fp, headers=headers, preload_content=False)
        assert resp.length_remaining == 5

        with pytest.raises(InvalidHeader):
            HTTPResponse(fp, headers=garbage, preload_content=False)

    def test_length_after_read(self) -> None:
        headers = {"content-length": "5"}

        # Test no defined length
        fp = BytesIO(b"12345")
        resp = HTTPResponse(fp, preload_content=False)
        resp.read()
        assert resp.length_remaining is None

        # Test our update from content-length
        fp = BytesIO(b"12345")
        resp = HTTPResponse(fp, headers=headers, preload_content=False)
        resp.read()
        assert resp.length_remaining == 0

        # Test partial read
        fp = BytesIO(b"12345")
        resp = HTTPResponse(fp, headers=headers, preload_content=False)
        data = resp.stream(2)
        next(data)
        assert resp.length_remaining == 3

    def test_mock_httpresponse_stream(self) -> None:
        # Mock out a HTTP Request that does enough to make it through urllib3's
        # read() and close() calls, and also exhausts and underlying file
        # object.
        class MockHTTPRequest:
            def __init__(self) -> None:
                self.fp: BytesIO | None = None

            def read(self, amt: int) -> bytes:
                assert self.fp is not None
                data = self.fp.read(amt)
                if not data:
                    self.fp = None

                return data

            def close(self) -> None:
                self.fp = None

        bio = BytesIO(b"foo")
        fp = MockHTTPRequest()
        fp.fp = bio
        resp = HTTPResponse(fp, preload_content=False)  # type: ignore[arg-type]
        stream = resp.stream(2)

        assert next(stream) == b"fo"
        assert next(stream) == b"o"
        with pytest.raises(StopIteration):
            next(stream)

    def test_buggy_incomplete_read(self) -> None:
        # Simulate buggy versions of Python (<2.7.4)
        # See http://bugs.python.org/issue16298
        content_length = 1337
        fp = BytesIO(b"")
        resp = HTTPResponse(
            fp,
            headers={"content-length": str(content_length)},
            preload_content=False,
            enforce_content_length=True,
        )
        with pytest.raises(ProtocolError) as ctx:
            resp.read(3)

        assert isinstance(ctx.value, IncompleteRead)
        assert ctx.value.partial == 0
        assert ctx.value.expected == content_length

    def test_foreign_fp_unbounded_read_ignores_stale_content_length(self) -> None:
        # CacheControl, Betamax, and VCR.py replay materialized bodies while
        # retaining the original wire headers. An unbounded replay read must
        # not reinterpret stale Content-Length metadata as network truncation.
        fp = BytesIO(b"abc")
        resp = HTTPResponse(
            fp,
            headers={"content-length": "5"},
            preload_content=False,
            enforce_content_length=True,
        )

        assert resp.read() == b"abc"
        assert resp.length_remaining == 2
        assert fp.closed

    def test_read_chunked_uses_protocol_segments(self) -> None:
        chunks = [b"foo", b"bar"]

        def mock_sock(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            chunk = chunks.pop(0)
            return [chunk], not chunks, None

        headers = HTTPHeaderDict({"transfer-encoding": "chunked"})
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, mock_sock)
        resp = HTTPResponse(raw, headers=headers, preload_content=False)

        with mock.patch.object(
            resp, "_handle_chunk", wraps=resp._handle_chunk
        ) as handle_chunk:
            assert list(resp.read_chunked()) == [b"foo", b"bar"]
        assert handle_chunk.call_count == 2

        with pytest.raises(ResponseNotChunked):
            list(HTTPResponse(BytesIO(b"foo")).read_chunked())

        chunks.append(b"foo")
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, mock_sock)
        resp = HTTPResponse(raw, headers=headers, preload_content=False)
        with mock.patch.object(resp, "_handle_chunk", side_effect=socket.timeout):
            with pytest.raises(ReadTimeoutError):
                list(resp.read_chunked())

    def test_read_chunked_drains_decoder_tail(self) -> None:
        payload = b"foo bar baz" * 100
        encoded = gzip.compress(payload)
        chunks = [encoded[:5], encoded[5:]]

        def mock_sock(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            chunk = chunks.pop(0)
            return [chunk], not chunks, None

        headers = HTTPHeaderDict(
            {"transfer-encoding": "chunked", "content-encoding": "gzip"}
        )
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, mock_sock)
        resp = HTTPResponse(raw, headers=headers, preload_content=False)

        assert list(resp.read_chunked(0)) == []
        assert b"".join(resp.read_chunked(7)) == payload

    def test_chunked_head_response(self) -> None:
        def mock_sock(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return [], True, None

        r = LowLevelResponse("HEAD", 200, 11, "OK", HTTPHeaderDict(), mock_sock)
        resp = HTTPResponse(
            r,
            preload_content=False,
            headers={"transfer-encoding": "chunked"},
            original_response=r,
        )
        assert resp.chunked is True

        setattr(resp, "release_conn", mock.Mock())
        for _ in resp.stream():
            continue
        resp.release_conn.assert_called_once_with()  # type: ignore[attr-defined]

    def test_get_case_insensitive_headers(self) -> None:
        headers = {"host": "example.com"}
        r = HTTPResponse(headers=headers)
        assert r.headers.get("host") == "example.com"
        assert r.headers.get("Host") == "example.com"

    def test_retries(self) -> None:
        fp = BytesIO(b"")
        resp = HTTPResponse(fp)
        assert resp.retries is None
        retry = Retry()
        resp = HTTPResponse(fp, retries=retry)
        assert resp.retries == retry

    def test_geturl(self) -> None:
        fp = BytesIO(b"")
        request_url = "https://example.com"
        resp = HTTPResponse(fp, request_url=request_url)
        assert resp.geturl() == request_url

    def test_url(self) -> None:
        fp = BytesIO(b"")
        request_url = "https://example.com"
        resp = HTTPResponse(fp, request_url=request_url)
        assert resp.url == request_url
        resp.url = "https://anotherurl.com"
        assert resp.url == "https://anotherurl.com"

    def test_geturl_retries(self) -> None:
        fp = BytesIO(b"")
        resp = HTTPResponse(fp, request_url="http://example.com")
        request_histories = (
            RequestHistory(
                method="GET",
                url="http://example.com",
                error=None,
                status=301,
                redirect_location="https://example.com/",
            ),
            RequestHistory(
                method="GET",
                url="https://example.com/",
                error=None,
                status=301,
                redirect_location="https://www.example.com",
            ),
        )
        retry = Retry(history=request_histories)
        resp = HTTPResponse(fp, retries=retry)
        assert resp.geturl() == "https://www.example.com"

    @pytest.mark.parametrize(
        ["payload", "expected_stream"],
        [
            (b"", []),
            (b"\n", [b"\n"]),
            (b"\n\n\n", [b"\n", b"\n", b"\n"]),
            (b"abc\ndef", [b"abc\n", b"def"]),
            (b"Hello\nworld\n\n\n!", [b"Hello\n", b"world\n", b"\n", b"\n", b"!"]),
        ],
    )
    def test__iter__(self, payload: bytes, expected_stream: list[bytes]) -> None:
        actual_stream = []
        for chunk in HTTPResponse(BytesIO(payload), preload_content=False):
            actual_stream.append(chunk)

        assert actual_stream == expected_stream

    def test__iter__decode_content(self) -> None:
        def stream() -> typing.Generator[bytes, None, None]:
            # Set up a generator to chunk the gzipped body
            compress = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
            data = compress.compress(b"foo\nbar")
            data += compress.flush()
            for i in range(0, len(data), 2):
                yield data[i : i + 2]

        chunks = list(stream())
        idx = 0

        def mock_sock(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            nonlocal chunks, idx
            if idx >= len(chunks):
                return [], True, None
            d = chunks[idx]
            idx += 1
            return [d], False, None

        r = LowLevelResponse("GET", 200, 11, "OK", HTTPHeaderDict(), mock_sock)

        headers = {"transfer-encoding": "chunked", "content-encoding": "gzip"}
        resp = HTTPResponse(r, preload_content=False, headers=headers)

        data = b""
        for c in resp:
            data += c

        assert b"foo\nbar" == data

    @pytest.mark.parametrize(
        "http_version, headers",
        [
            # HTTP/1.1 chunked Transfer-Encoding
            (11, {"transfer-encoding": "chunked"}),
            # HTTP/2 framed stream with no declared length (e.g. SSE)
            (20, {}),
            # HTTP/3 framed stream with no declared length (e.g. SSE)
            (30, {}),
        ],
    )
    def test_stream_yields_per_frame_without_blocking(
        self, http_version: int, headers: dict[str, str]
    ) -> None:
        # Regression test for issue #379: stream(amt) must surface each
        # frame/chunk as it arrives instead of blocking until ``amt`` decoded
        # bytes accumulate. This is not specific to chunked Transfer-Encoding;
        # HTTP/2 and HTTP/3 deliver framed bodies the same way.
        chunks = [b"data: hello\n\n"]
        idx = 0

        def mock_sock(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            nonlocal idx
            if idx >= len(chunks):
                # Simulate an idle-but-open connection: a second raw read
                # would block on the socket here. Raising instead lets us
                # assert that stream() never attempts it before yielding the
                # already-available frame.
                raise AssertionError(
                    "stream() blocked waiting to fill amt instead of "
                    "yielding the available frame"
                )
            d = chunks[idx]
            idx += 1
            return [d], False, None

        r = LowLevelResponse(
            "GET", 200, http_version, "OK", HTTPHeaderDict(), mock_sock
        )

        resp = HTTPResponse(r, preload_content=False, headers=headers)

        gen = resp.stream(10000)
        assert next(gen) == b"data: hello\n\n"

    @pytest.mark.parametrize("http_version", [11, 20, 30])
    @pytest.mark.parametrize("compressed", [False, True])
    def test_fixed_length_stream_fills_blocks_and_yields_tail_before_eof(
        self, http_version: int, compressed: bool
    ) -> None:
        body = b"x" * 1025 if compressed else b"abcdef"
        amt = 256 if compressed else 4
        chunks = (
            [gzip.compress(body[:amt]), gzip.compress(body[amt:])]
            if compressed
            else [b"a", b"bc", b"de", b"f"]
        )
        first_yielded = False
        frames = iter([*chunks, b""])
        allow_eof = False

        def receive(
            amt: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            data = next(frames)
            if compressed and data == chunks[1]:
                assert first_yielded, (
                    "Waited for more wire bytes before decoding a full block"
                )
            if not data:
                assert allow_eof, "Waited for EOF before yielding the final body bytes"
            return [data], not data, None

        headers = HTTPHeaderDict({"content-length": str(sum(map(len, chunks)))})
        if compressed:
            headers["content-encoding"] = "gzip"
        raw = LowLevelResponse("GET", 200, http_version, "OK", headers, receive)
        response = HTTPResponse(
            raw, headers=headers, original_response=raw, preload_content=False
        )
        stream = response.stream(amt)
        received = next(stream)
        assert received == body[:amt]
        first_yielded = True
        while len(received) < len(body):
            received += next(stream)
        assert received == body
        allow_eof = True
        assert list(stream) == []

    @pytest.mark.parametrize("refill_available", [False, True])
    def test_stream_yields_prefix_when_refill_unavailable(
        self, refill_available: bool
    ) -> None:
        frames = iter([([b"ab"], False, None), ([b"cd"], True, None)])

        def receive(
            size: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return next(frames)

        def yield_to_other_stream(
            size: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return [], False, None

        headers = HTTPHeaderDict({"content-length": "4"})
        raw = LowLevelResponse("GET", 200, 20, "OK", headers, receive)
        raw._stream_refill = yield_to_other_stream if refill_available else None
        response = HTTPResponse(
            raw, headers=headers, original_response=raw, preload_content=False
        )
        stream = response.stream(4)
        assert list(stream) == [b"ab", b"cd"]
        assert response.tell() == 4

    def test_large_fixed_length_stream_block_size(self) -> None:
        from urllib3._constant import CHUNK_AMT_MAX, C_INT_MAX

        length = C_INT_MAX + 1
        headers = HTTPHeaderDict({"Content-Length": str(length)})
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, mock.Mock())
        response = HTTPResponse(
            raw, headers=headers, original_response=raw, preload_content=False
        )
        expected = CHUNK_AMT_MAX if sys.version_info < (3, 10) else length
        assert response._stream_block_size(raw, length, False) == expected

    def test_oversized_read_consumes_separate_end_of_message(self) -> None:
        frames = iter([([b"ab"], False, None), ([], True, None)])

        def receive(
            size: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return next(frames)

        headers = HTTPHeaderDict({"content-length": "2"})
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, receive)
        response = HTTPResponse(
            raw, headers=headers, original_response=raw, preload_content=False
        )
        assert response.read(8) == b"ab"
        assert response.closed

    def test_fixed_length_stream_uses_overridden_read1(self) -> None:
        class CustomResponse(HTTPResponse):
            def read1(
                self, amt: int | None = None, decode_content: bool | None = None
            ) -> bytes:
                return (super().read1(amt, decode_content)).upper()

        frames = iter([([b"a"], False, None), ([b"b"], True, None)])

        def receive(
            size: int | None, stream_id: int | None
        ) -> tuple[list[bytes], bool, HTTPHeaderDict | None]:
            return next(frames)

        headers = HTTPHeaderDict({"content-length": "2"})
        raw = LowLevelResponse("GET", 200, 11, "OK", headers, receive)
        response = CustomResponse(
            raw, headers=headers, original_response=raw, preload_content=False
        )
        assert list(response.stream(2)) == [b"A", b"B"]

    def test_non_timeout_ssl_error_on_read(self) -> None:
        mac_error = ssl.SSLError(
            "SSL routines", "ssl3_get_record", "decryption failed or bad record mac"
        )

        @contextlib.contextmanager
        def make_bad_mac_fp() -> typing.Generator[BytesIO, None, None]:
            fp = BytesIO(b"")
            with mock.patch.object(fp, "read") as fp_read:
                # mac/decryption error
                fp_read.side_effect = mac_error
                yield fp

        with make_bad_mac_fp() as fp:
            with pytest.raises(SSLError) as e:
                HTTPResponse(fp)
            assert e.value.args[0] == mac_error

        with make_bad_mac_fp() as fp:
            resp = HTTPResponse(fp, preload_content=False)
            with pytest.raises(SSLError) as e:
                resp.read()
            assert e.value.args[0] == mac_error

    def test_timeout_ssl_error_on_read(self) -> None:
        timeout_error = ssl.SSLError("The read operation timed out")

        fp = BytesIO(b"")
        with mock.patch.object(fp, "read", side_effect=timeout_error):
            resp = HTTPResponse(fp, preload_content=False)
            with pytest.raises(ReadTimeoutError) as e:
                resp.read()

        assert e.value.__cause__ is timeout_error


class MockChunkedEncodingResponse:
    def __init__(self, content: list[bytes]) -> None:
        """
        content: collection of str, each str is a chunk in response
        """
        self.content = content
        self.index = 0  # This class iterates over self.content.
        self.closed = False
        self.cur_chunk = b""
        self.chunks_exhausted = False

    def _encode_chunk(self, chunk: bytes) -> bytes:
        # In the general case, we can't decode the chunk to unicode
        length = f"{len(chunk):X}\r\n"
        return length.encode() + chunk + b"\r\n"

    def _pop_new_chunk(self) -> bytes:
        if self.chunks_exhausted:
            return b""
        try:
            chunk = self.content[self.index]
        except IndexError:
            chunk = b""
            self.chunks_exhausted = True
        else:
            self.index += 1
        chunk = self._encode_chunk(chunk)
        if not isinstance(chunk, bytes):
            chunk = chunk.encode()
        assert isinstance(chunk, bytes)
        return chunk

    def pop_current_chunk(self, amt: int = -1, till_crlf: bool = False) -> bytes:
        if amt > 0 and till_crlf:
            raise ValueError("Can't specify amt and till_crlf.")
        if len(self.cur_chunk) <= 0:
            self.cur_chunk = self._pop_new_chunk()
        if till_crlf:
            try:
                i = self.cur_chunk.index(b"\r\n")
            except ValueError:
                # No CRLF in current chunk -- probably caused by encoder.
                self.cur_chunk = b""
                return b""
            else:
                chunk_part = self.cur_chunk[: i + 2]
                self.cur_chunk = self.cur_chunk[i + 2 :]
                return chunk_part
        elif amt <= -1:
            chunk_part = self.cur_chunk
            self.cur_chunk = b""
            return chunk_part
        else:
            try:
                chunk_part = self.cur_chunk[:amt]
            except IndexError:
                chunk_part = self.cur_chunk
                self.cur_chunk = b""
            else:
                self.cur_chunk = self.cur_chunk[amt:]
            return chunk_part

    def readline(self) -> bytes:
        return self.pop_current_chunk(till_crlf=True)

    def read(self, amt: int = -1) -> bytes:
        return self.pop_current_chunk(amt)

    def flush(self) -> None:
        # Python 3 wants this method.
        pass

    def close(self) -> None:
        self.closed = True


class MockChunkedIncompleteRead(MockChunkedEncodingResponse):
    def _encode_chunk(self, chunk: bytes) -> bytes:
        return f"9999\r\n{chunk.decode()}\r\n".encode()


class MockChunkedInvalidChunkLength(MockChunkedEncodingResponse):
    BAD_LENGTH_LINE = "ZZZ\r\n"

    def _encode_chunk(self, chunk: bytes) -> bytes:
        return f"{self.BAD_LENGTH_LINE}{chunk.decode()}\r\n".encode()


class MockChunkedEncodingWithoutCRLFOnEnd(MockChunkedEncodingResponse):
    def _encode_chunk(self, chunk: bytes) -> bytes:
        return "{:X}\r\n{}{}".format(
            len(chunk),
            chunk.decode(),
            "\r\n" if len(chunk) > 0 else "",
        ).encode()


class MockChunkedEncodingWithExtensions(MockChunkedEncodingResponse):
    def _encode_chunk(self, chunk: bytes) -> bytes:
        return f"{len(chunk):X};asd=qwe\r\n{chunk.decode()}\r\n".encode()


class MockSock:
    @classmethod
    def makefile(cls, *args: typing.Any, **kwargs: typing.Any) -> None:
        return
