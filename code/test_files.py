"""Behaviour of the catch-all file route. Run: python3 -m pytest code/test_files.py

Covers what 3D models need from it: streaming instead of a whole-file read,
byte ranges, ETag revalidation, the 3D content types, a bounded disk cache, and
the space check that must stay in front of all of it.
"""
import datetime
import os
import sys
import types

import pytest
from minio.error import S3Error

os.environ.setdefault("S3_ENDPOINT", "localhost:9000")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_S3_FILE_BUCKET", "ollebo-maps")
os.environ.setdefault("AWS_S3_PRIVATE_BUCKET", "ollebo-private")
os.environ.setdefault("AWS_S3_MODELS_BUCKET", "map-storage")
os.environ["GUNICORN_WORKERS"] = "1"
# Same value as test_ext.py: ext reads it at import, and both files share a run.
os.environ["EXT_TOKEN_WAIT"] = "0.2"

_auth_stub = types.ModuleType("auth")
_auth_stub.check_space_access = lambda request, space_id: None
sys.modules.setdefault("auth", _auth_stub)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as app_module  # noqa: E402
import minioBackend  # noqa: E402

MODIFIED = datetime.datetime(2026, 12, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
SPACE = "11111111-1111-1111-1111-111111111111"


class FakeStat:
    def __init__(self, data):
        self.size = len(data)
        self.etag = "abc123"
        self.last_modified = MODIFIED


class FakeUpstream:
    def __init__(self, data):
        self._data = data
        self.closed = False

    def stream(self, amt):
        for i in range(0, len(self._data), amt):
            yield self._data[i:i + amt]

    def close(self):
        self.closed = True

    def release_conn(self):
        pass


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.calls = []

    def _get(self, bucket, key):
        if (bucket, key) not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", key, "req", "host")
        return self.objects[(bucket, key)]

    def stat_object(self, bucket, key):
        self.calls.append(("stat", key))
        return FakeStat(self._get(bucket, key))

    def fget_object(self, bucket, key, dest):
        self.calls.append(("fget", key))
        data = self._get(bucket, key)
        with open(dest, "wb") as f:
            f.write(data)
        return FakeStat(data)

    def get_object(self, bucket, key, offset=0, length=0):
        self.calls.append(("get", key, offset, length))
        data = self._get(bucket, key)
        return FakeUpstream(data[offset:offset + length] if length else data[offset:])


@pytest.fixture
def env(tmp_path, monkeypatch):
    s3 = FakeS3()
    monkeypatch.setattr(minioBackend, "client", s3)
    monkeypatch.setattr(minioBackend, "FILE_PREFIX", str(tmp_path) + "/")
    monkeypatch.setattr(minioBackend, "FILE_CACHE_MAX_OBJECT_BYTES", 1000)
    monkeypatch.setattr(minioBackend, "_last_trim", 0.0)
    monkeypatch.setattr(sys.modules["auth"], "check_space_access", lambda request, space_id: None)
    return types.SimpleNamespace(s3=s3, client=app_module.app.test_client(), tmp=tmp_path)


def put(env, key, data, bucket="map-storage"):
    env.s3.objects[(bucket, key)] = data


def test_small_model_is_cached_and_typed(env):
    put(env, SPACE + "/m1/v1/model.glb", b"glTF" + b"x" * 96)
    r = env.client.get("/models/" + SPACE + "/m1/v1/model.glb")
    assert r.status_code == 200
    assert r.data == b"glTF" + b"x" * 96
    assert r.headers["Content-Type"] == "model/gltf-binary"
    assert r.headers["Accept-Ranges"] == "bytes"
    assert r.headers["Cache-Control"].startswith("private")
    assert "public" not in r.headers["Cache-Control"]
    assert r.headers["ETag"]
    # Second request is served from disk: no new download.
    env.client.get("/models/" + SPACE + "/m1/v1/model.glb")
    assert [c[0] for c in env.s3.calls].count("fget") == 1


def test_response_is_streamed_not_read_into_memory(env):
    put(env, SPACE + "/m1/v1/model.glb", b"y" * 500)
    r = env.client.get("/models/" + SPACE + "/m1/v1/model.glb")
    assert r.direct_passthrough or r.is_streamed


def test_range_on_cached_file(env):
    put(env, SPACE + "/m1/v1/model.glb", bytes(range(200)))
    r = env.client.get("/models/" + SPACE + "/m1/v1/model.glb", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206
    assert r.data == bytes(range(10, 20))
    assert r.headers["Content-Range"] == "bytes 10-19/200"


def test_etag_revalidation_gives_304(env):
    put(env, SPACE + "/m1/v1/model.glb", b"z" * 300)
    etag = env.client.get("/models/" + SPACE + "/m1/v1/model.glb").headers["ETag"]
    again = env.client.get("/models/" + SPACE + "/m1/v1/model.glb", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.data == b""


def test_etag_is_the_same_on_another_pod(env, tmp_path, monkeypatch):
    put(env, SPACE + "/m1/v1/model.glb", b"z" * 300)
    first = env.client.get("/models/" + SPACE + "/m1/v1/model.glb").headers["ETag"]
    other = tmp_path / "pod2"
    other.mkdir()
    monkeypatch.setattr(minioBackend, "FILE_PREFIX", str(other) + "/")
    second = env.client.get("/models/" + SPACE + "/m1/v1/model.glb").headers["ETag"]
    assert first == second


def test_large_model_is_streamed_from_storage_and_not_cached(env):
    data = bytes(i % 251 for i in range(5000))
    put(env, SPACE + "/m2/v1/model.glb", data)
    r = env.client.get("/models/" + SPACE + "/m2/v1/model.glb")
    assert r.status_code == 200
    assert r.data == data
    assert r.headers["Content-Length"] == "5000"
    assert r.headers["ETag"] == '"abc123"'
    assert r.headers["Cache-Control"].startswith("private")
    assert "fget" not in [c[0] for c in env.s3.calls]
    assert not any(p.is_file() for p in env.tmp.rglob("*"))


def test_large_model_range_304_and_416(env):
    data = bytes(i % 251 for i in range(5000))
    put(env, SPACE + "/m2/v1/model.glb", data)
    url = "/models/" + SPACE + "/m2/v1/model.glb"
    part = env.client.get(url, headers={"Range": "bytes=1000-1999"})
    assert part.status_code == 206
    assert part.data == data[1000:2000]
    assert part.headers["Content-Range"] == "bytes 1000-1999/5000"
    assert ("get", SPACE + "/m2/v1/model.glb", 1000, 1000) in env.s3.calls
    tail = env.client.get(url, headers={"Range": "bytes=-100"})
    assert tail.status_code == 206 and tail.data == data[-100:]
    assert env.client.get(url, headers={"If-None-Match": '"abc123"'}).status_code == 304
    bad = env.client.get(url, headers={"Range": "bytes=9000-"})
    assert bad.status_code == 416
    assert bad.headers["Content-Range"] == "bytes */5000"


@pytest.mark.parametrize("name,expected", [
    ("tileset.json", "application/json"),
    ("tiles/0/0.b3dm", "application/octet-stream"),
    ("tiles/0/0.pnts", "application/octet-stream"),
    ("tiles/0.subtree", "application/octet-stream"),
    ("tex.ktx2", "image/ktx2"),
    ("scene.gltf", "model/gltf+json"),
    ("scene.bin", "application/octet-stream"),
])
def test_3d_content_types(env, name, expected):
    put(env, SPACE + "/m3/v1/" + name, b"data")
    r = env.client.get("/models/" + SPACE + "/m3/v1/" + name)
    assert r.status_code == 200
    assert r.headers["Content-Type"].split(";")[0] == expected


def test_non_member_is_refused_before_storage_is_touched(env, monkeypatch):
    put(env, SPACE + "/m1/v1/model.glb", b"secret")
    monkeypatch.setattr(sys.modules["auth"], "check_space_access",
                        lambda request, space_id: (403, {"error": "forbidden"}))
    r = env.client.get("/models/" + SPACE + "/m1/v1/model.glb")
    assert r.status_code == 403
    assert env.s3.calls == []
    # Also when the file is already in the cache from a member's request.
    monkeypatch.setattr(sys.modules["auth"], "check_space_access", lambda request, space_id: None)
    assert env.client.get("/models/" + SPACE + "/m1/v1/model.glb").status_code == 200
    monkeypatch.setattr(sys.modules["auth"], "check_space_access",
                        lambda request, space_id: (401, {"error": "unauthenticated"}))
    assert env.client.get("/models/" + SPACE + "/m1/v1/model.glb").status_code == 401


def test_missing_model_is_404(env):
    r = env.client.get("/models/" + SPACE + "/nope/model.glb")
    assert r.status_code == 404


def test_public_file_has_no_private_cache_header_and_no_stat(env):
    put(env, "public/master/s/m/thumb.png", b"png", bucket="ollebo-maps")
    r = env.client.get("/public/master/s/m/thumb.png")
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "image/png"
    assert "private" not in (r.headers.get("Cache-Control") or "")
    assert "stat" not in [c[0] for c in env.s3.calls]


def test_trim_removes_least_recently_used_first(tmp_path):
    now = 1_800_000_000
    for i, name in enumerate(["old", "mid", "new"]):
        f = tmp_path / name
        f.write_bytes(b"x" * 400)
        os.utime(f, (now + i * 100, now))
    removed = minioBackend.trim_cache(root=str(tmp_path), max_bytes=1000)
    assert removed == 1
    assert not (tmp_path / "old").exists()
    assert (tmp_path / "mid").exists() and (tmp_path / "new").exists()
    assert minioBackend.trim_cache(root=str(tmp_path), max_bytes=1000) == 0
