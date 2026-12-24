import asyncio
import datetime
import urllib.parse

import pytest

from darter.storage import (
    InvalidKey,
    LocalStorage,
    ObjectNotFound,
    ObjectTooLarge,
    S3Storage,
    UnsupportedContentType,
    validate_key,
)

SECRET = "storage-secret-16-chars"


@pytest.mark.parametrize("key", ["", "/etc/passwd", "../secret",
                                 "a/../../b", "a//b", "a/./b", "a\\b",
                                 "a\x00b", ".darter-meta/x", "x" * 2000])
def test_validate_key_rejects_traversal(key):
    with pytest.raises(InvalidKey):
        validate_key(key)


def test_validate_key_accepts_nested():
    assert validate_key("avatars/2026/u1.png") == "avatars/2026/u1.png"


async def test_local_put_get_info_list_delete(tmp_path):
    store = LocalStorage(tmp_path / "up", secret=SECRET)
    info = await store.put("a/b.txt", b"hello", content_type="text/plain")
    assert info.size == 5 and info.content_type == "text/plain"
    assert info.etag
    assert await store.get("a/b.txt") == b"hello"
    assert await store.exists("a/b.txt") is True
    assert (await store.info("a/b.txt")).content_type == "text/plain"

    await store.put("a/c.txt", [b"chunk1-", b"chunk2"])
    await store.put("z.txt", b"z")
    listed = await store.list("a/")
    assert [o.key for o in listed] == ["a/b.txt", "a/c.txt"]
    assert await store.get("a/c.txt") == b"chunk1-chunk2"
    assert [o.key for o in await store.list(limit=2)] == ["a/b.txt", "a/c.txt"]

    assert await store.delete("a/b.txt") is True
    assert await store.delete("a/b.txt") is False
    with pytest.raises(ObjectNotFound):
        await store.get("a/b.txt")
    assert store.metrics["puts"] == 3


async def test_local_streaming_put_and_get(tmp_path):
    store = LocalStorage(tmp_path, secret=SECRET)

    async def gen():
        for i in range(5):
            yield f"part{i};".encode()

    await store.put("big.bin", gen())
    chunks = [c async for c in await store.stream("big.bin", chunk_size=6)]
    assert b"".join(chunks) == b"part0;part1;part2;part3;part4;"
    assert len(chunks) > 1


async def test_local_size_and_content_type_limits(tmp_path):
    store = LocalStorage(tmp_path, max_size=10,
                         allowed_content_types=["image/png"])
    with pytest.raises(ObjectTooLarge):
        await store.put("a.png", b"x" * 11, content_type="image/png")
    assert await store.exists("a.png") is False   # no torn object left
    with pytest.raises(UnsupportedContentType):
        await store.put("a.txt", b"hi", content_type="text/plain")
    with pytest.raises(InvalidKey):
        await store.put("../escape.png", b"hi", content_type="image/png")


async def test_local_symlink_escape_blocked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    store = LocalStorage(root)
    with pytest.raises(InvalidKey):
        await store.get("link/secret.txt")
    with pytest.raises(InvalidKey):
        await store.put("link/evil.txt", b"x")


async def test_local_presigned_urls(tmp_path):
    store = LocalStorage(tmp_path, secret=SECRET, base_url="/files")
    await store.put("a/b.txt", b"hi")
    url = store.presign_get("a/b.txt", expires_in=600)
    parsed = urllib.parse.urlparse(url)
    query = dict(urllib.parse.parse_qsl(parsed.query))
    assert parsed.path == "/files/a/b.txt"
    assert store.verify_signed("a/b.txt", method="GET",
                               expires=int(query["expires"]),
                               signature=query["signature"]) is True
    # Wrong method / tampered / expired all fail.
    assert store.verify_signed("a/b.txt", method="PUT",
                               expires=int(query["expires"]),
                               signature=query["signature"]) is False
    assert store.verify_signed("a/b.txt", method="GET",
                               expires=int(query["expires"]),
                               signature="0" * 64) is False
    assert store.verify_signed(
        "a/b.txt", method="GET", expires=int(query["expires"]),
        signature=query["signature"],
        now=int(query["expires"]) + 1) is False
    with pytest.raises(ValueError):
        store.presign_get("a/b.txt", expires_in=8 * 86400)
    with pytest.raises(ValueError):
        LocalStorage(tmp_path).presign_get("a/b.txt")


async def test_local_concurrent_puts(tmp_path):
    store = LocalStorage(tmp_path)
    await asyncio.gather(*(
        store.put(f"k{i}.txt", f"v{i}".encode()) for i in range(30)))
    assert len(await store.list()) == 30
    assert await store.get("k7.txt") == b"v7"


class FakeS3:
    """In-memory transport: records signed requests, serves objects."""

    def __init__(self):
        self.objects = {}
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        parsed = urllib.parse.urlparse(url)
        key = urllib.parse.unquote(parsed.path.lstrip("/").split("/", 1)[-1]
                                   if parsed.path.count("/") > 1
                                   else parsed.path.lstrip("/"))
        if method == "PUT":
            self.objects[key] = (body, headers.get("content-type"))
            return 200, {"etag": '"abc123"'}, b""
        if method == "GET" and "list-type" in parsed.query:
            items = "".join(
                f"<Contents><Key>{k}</Key><Size>{len(v[0])}</Size>"
                f"<ETag>\"e\"</ETag></Contents>"
                for k, v in sorted(self.objects.items()))
            return 200, {}, f"<ListBucketResult>{items}</ListBucketResult>".encode()
        if key not in self.objects:
            return 404, {}, b"<Error><Code>NoSuchKey</Code></Error>"
        data, ctype = self.objects[key]
        if method == "GET":
            return 200, {"content-type": ctype}, data
        if method == "HEAD":
            return 200, {"content-length": str(len(data)),
                         "content-type": ctype, "etag": '"abc123"'}, b""
        if method == "DELETE":
            del self.objects[key]
            return 204, {}, b""
        return 405, {}, b""


def s3(transport, **kw):
    return S3Storage("mybucket", region="eu-west-1",
                     access_key="AKID", secret_key="secret",
                     endpoint="https://s3.example.com",
                     transport=transport, **kw)


async def test_s3_api_via_fake_transport():
    fake = FakeS3()
    store = s3(fake, allowed_content_types=["text/plain"])
    info = await store.put("a/b.txt", b"hello", content_type="text/plain")
    assert info.etag == "abc123" and info.size == 5
    method, url, headers, body = fake.requests[0]
    assert method == "PUT" and body == b"hello"
    assert headers["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKID/")
    assert "SignedHeaders=" in headers["Authorization"]
    assert headers["x-amz-content-sha256"]

    assert await store.get("a/b.txt") == b"hello"
    assert await store.exists("a/b.txt") is True
    assert (await store.info("a/b.txt")).size == 5
    assert [o.key for o in await store.list()] == ["a/b.txt"]
    chunks = [c async for c in await store.stream("a/b.txt", chunk_size=2)]
    assert b"".join(chunks) == b"hello"
    assert await store.delete("a/b.txt") is True
    assert await store.delete("a/b.txt") is False
    with pytest.raises(ObjectNotFound):
        await store.get("a/b.txt")
    with pytest.raises(UnsupportedContentType):
        await store.put("a.png", b"x", content_type="image/png")
    with pytest.raises(InvalidKey):
        await store.put("../x.txt", b"x", content_type="text/plain")


async def test_s3_error_surfaces():
    store = s3(lambda m, u, h, b: (500, {}, b"boom"))
    from darter.storage import StorageError
    with pytest.raises(StorageError, match="500"):
        await store.put("a.txt", b"x")


def test_s3_presign_matches_aws_documented_vector():
    # AWS docs example: examplebucket/test.txt, 2013-05-24T00:00:00Z,
    # 86400s expiry -> signature aeeed9bb...  Host overridden to the
    # docs' virtual-host form (ours adds the region by default).
    ts = datetime.datetime(2013, 5, 24,
                           tzinfo=datetime.timezone.utc).timestamp()

    class DocsHost(S3Storage):
        def _url(self, key=""):
            return "https://examplebucket.s3.amazonaws.com/" + key

    store = DocsHost("examplebucket", region="us-east-1",
                     access_key="AKIAIOSFODNN7EXAMPLE",
                     secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                     clock=lambda: ts)
    url = store.presign_get("test.txt", expires_in=86400)
    assert url.endswith(
        "X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c"
        "265957d157751f604d404")


def test_s3_presign_put_and_bounds():
    store = S3Storage("b", region="us-east-1", access_key="AKID",
                      secret_key="secret")
    url = store.presign_put("a/b.png", expires_in=900,
                            content_type="image/png")
    assert url.startswith("https://b.s3.us-east-1.amazonaws.com/a/b.png?")
    assert "X-Amz-Expires=900" in url
    assert "X-Amz-SignedHeaders=content-type%3Bhost" in url
    with pytest.raises(ValueError):
        store.presign_get("a.png", expires_in=8 * 86400)
    with pytest.raises(InvalidKey):
        store.presign_get("../a.png")


async def test_local_put_through_symlinked_parent_creates_nothing(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    store = LocalStorage(root)
    with pytest.raises(InvalidKey):
        await store.put("link/sub/evil.txt", b"x")
    assert not (outside / "sub").exists()
