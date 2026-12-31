from minio import Minio
from minio.error import S3Error
from flask import Response, make_response, request, jsonify, send_file
import errno
import os
import os.path
import threading
import time

import urllib3

import auth
import map_metrics


S3_FILE_BUCKET = os.environ.get('AWS_S3_FILE_BUCKET')
S3_PRIVATE_BUCKET = os.environ.get('AWS_S3_PRIVATE_BUCKET')
S3_MODELS_BUCKET = os.environ.get('AWS_S3_MODELS_BUCKET')
S3_ENDPOINT_URL = os.environ.get('S3_ENDPOINT')
AWS_ACCESS_KEY_ID = os.environ.get('AWS_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = os.environ.get('AWS_SECRET_ACCESS_KEY')


# The prod endpoint is a bare host ("hel1.your-objectstorage.com") and TLS, which
# is what Minio() assumes. A local MinIO is plain HTTP, and pointing this at one
# used to fail as an SSLError swallowed into "file not found" -- so an explicit
# scheme on S3_ENDPOINT is honoured, and no scheme still means HTTPS.
_secure = not S3_ENDPOINT_URL.startswith("http://")
_endpoint = S3_ENDPOINT_URL.split("://", 1)[-1]

client = Minio(_endpoint,
    access_key=AWS_ACCESS_KEY_ID,
    secret_key=AWS_SECRET_ACCESS_KEY,
    secure=_secure,
)


FILE_PREFIX = "/file_cache/"

# The cache volume is an emptyDir with a size limit, and going over the limit
# gets the pod evicted. So the cache is trimmed to FILE_CACHE_MAX_BYTES (oldest
# use first), and an object above FILE_CACHE_MAX_OBJECT_BYTES is never written
# to it: it is streamed straight from object storage instead.
FILE_CACHE_MAX_BYTES = int(os.environ.get("FILE_CACHE_MAX_BYTES", str(3 * 1024 ** 3)))
FILE_CACHE_MAX_OBJECT_BYTES = int(
    os.environ.get("FILE_CACHE_MAX_OBJECT_BYTES", str(256 * 1024 ** 2)))
FILE_CACHE_TRIM_INTERVAL = int(os.environ.get("FILE_CACHE_TRIM_INTERVAL", "60"))
# How long a browser may reuse a private or model file without asking again.
# Never "public": these responses are for one logged-in member only.
PRIVATE_MAX_AGE = int(os.environ.get("PRIVATE_MAX_AGE", "300"))
STREAM_CHUNK = 256 * 1024


def resolveBucket(path):
    if path.startswith("private/"):
        return S3_PRIVATE_BUCKET, path[len("private/"):]
    if path.startswith("models/"):
        return S3_MODELS_BUCKET, path[len("models/"):]
    return S3_FILE_BUCKET, path


INDEX_HTML = (
    "<!doctype html>"
    "<html><head><meta charset=\"utf-8\">"
    "<title>maps.ollebo.com map server</title></head>"
    "<body><h1>maps.ollebo.com map server</h1></body></html>"
)


# Extension -> Content-Type. A file served with no type is guessed by the
# browser, which is how .geojson used to arrive as HTML and fail to parse in the
# viewer. dw writes layer data as .geojson; the vector-tile types are here so the
# same route works when layers grow past plain GeoJSON.
CONTENT_TYPES = {
    ".css": "text/css",
    ".csv": "text/csv",
    ".geojson": "application/geo+json",
    ".gif": "image/gif",
    ".html": "text/html",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript",
    ".json": "application/json",
    ".mvt": "application/vnd.mapbox-vector-tile",
    ".pbf": "application/vnd.mapbox-vector-tile",
    ".png": "image/png",
    ".pmtiles": "application/vnd.pmtiles",
    # 3D: glTF and 3D Tiles. A .glb served without a type is refused by some
    # loaders; the tile payloads have no registered type.
    ".b3dm": "application/octet-stream",
    ".bin": "application/octet-stream",
    ".cmpt": "application/octet-stream",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".i3dm": "application/octet-stream",
    ".ktx2": "image/ktx2",
    ".pnts": "application/octet-stream",
    ".subtree": "application/octet-stream",
    ".webp": "image/webp",
}


_TERRACOTTA_PREFIXES = ("rgb/", "singleband/", "metadata/", "keys", "colormap",
                        "datasets", "compute/")


def _blocked_public_key(key):
    lower = key.lower()
    if lower.startswith(_TERRACOTTA_PREFIXES):
        return True
    base = lower.rsplit("/", 1)[-1]
    if base == "detections.json" or base.endswith(".geojson") and "detect" in base:
        return True
    if lower.endswith((".tif", ".tiff")) and not lower.startswith("public/"):
        return True
    if "/cogs/" in "/" + lower:
        return True
    return False


def _space_of(key):
    """Space id that guards a private/ or models/ key.

    Layers and models put the space first (<space>/...); map outputs from
    map-maker/geo-detect use <realm>/cogs/<space>/<map>/..., where the first
    segment is the Keycloak realm. Reading the realm as the space 403'd every
    member, so the cogs layout is recognised explicitly.
    """
    parts = (key or "").split("/")
    if len(parts) >= 3 and parts[1] == "cogs":
        return parts[2]
    return parts[0] if parts else ""


def _kind_of(filename):
    if filename.startswith("private/"):
        return "private"
    if filename.startswith("models/"):
        return "model"
    return "public"


def _map_of(kind, key):
    """(space, map/model id) a key belongs to, or (None, None).

    Only for /stats/maps and logs -- these come straight from the path and are
    never used as a Prometheus label.
      private  <realm>/cogs/<space>/<map>/<file>
      public   public/<realm>/<space>/<map>/<file>
      model    <space>/<model>/<file>
    """
    parts = (key or "").split("/")
    if kind == "private" and len(parts) >= 5 and parts[1] == "cogs":
        return parts[2], parts[3]
    if kind == "public" and len(parts) >= 5 and parts[0] == "public":
        return parts[2], parts[3]
    if kind == "model" and len(parts) >= 3:
        return parts[0], parts[1]
    return None, None


# OSErrors that mean "this path cannot name an object" (a key that runs through
# an already cached file, a key that is a cached directory, an absurd name).
# Anything else from the filesystem -- a full cache volume above all -- is ours.
_PATH_ERRNOS = frozenset([
    errno.ENOTDIR, errno.EISDIR, errno.ENAMETOOLONG, errno.ENOENT, errno.EINVAL])


def _classify_fetch_error(error):
    """not_found | s3_error | cache_error for a failed download.

    Everything used to be a 404, so an object-storage outage looked exactly
    like a missing file. Only a failure we can positively pin on storage or on
    the cache volume is reported as one; anything unrecognised stays not_found.
    """
    if isinstance(error, S3Error):
        return "not_found" if error.code in ("NoSuchKey", "NoSuchBucket") else "s3_error"
    if isinstance(error, urllib3.exceptions.HTTPError):
        return "s3_error"
    if isinstance(error, OSError):
        return "not_found" if error.errno in _PATH_ERRNOS else "cache_error"
    return "not_found"


def getFile(filename):
    print(filename)
    if filename == "" or filename == "index.html":
        response = make_response(INDEX_HTML)
        response.headers.set("Content-Type", "text/html")
        return response

    bucket, key = resolveBucket(filename)
    kind = _kind_of(filename)
    map_space, map_id = _map_of(kind, key)

    def count(result, space=None):
        # `space` is passed only once the request has proved it exists.
        map_metrics.OBJECT_REQUESTS.labels(
            kind, map_metrics.space_label(space), result).inc()

    # spridningstillstand.md 5.3/5.6: the anonymous catch-all never serves
    # COGs or detections outside the coarse public/ prefix, nor the legacy
    # <realm>/cogs/... layout (pre-compliance public maps were too fine).
    if bucket == S3_FILE_BUCKET and _blocked_public_key(key):
        count("blocked")
        return jsonify({"error": "not found"}), 404

    # Membership has been checked for private/ and models/, so that space is
    # real. A public key's space is only trusted once the object turns up.
    known_space = None
    if kind != "public":
        space_id = _space_of(key)
        if not space_id:
            count("denied")
            return jsonify({"error": "missing space id"}), 400
        err = auth.check_space_access(request, space_id)
        if err is not None:
            status, body = err
            count("denied")
            return jsonify(body), status
        known_space = space_id

    _, file_extension = os.path.splitext(key)
    content_type = CONTENT_TYPES.get(file_extension.lower())

    FILE_DEST = FILE_PREFIX + bucket + "/" + key
    result = "hit"
    if not os.path.isfile(FILE_DEST):
        result = "miss"
        started = time.time()
        try:
            # Models can be far larger than the cache volume. Ask for the size
            # first and stream the big ones. Only for models: a HEAD in front of
            # every public tile miss would cost more than it saves.
            if kind == "model":
                stat = client.stat_object(bucket, key)
                if stat.size > FILE_CACHE_MAX_OBJECT_BYTES:
                    response = _stream_object(bucket, key, stat, content_type)
                    count("stream", known_space)
                    map_metrics.OBJECT_BYTES.labels(kind, "stream").inc(
                        _body_bytes(response))
                    if map_id:
                        map_metrics.record_map(map_space, map_id, kind + "_object", "stream")
                    return _private_headers(response)
            os.makedirs(os.path.dirname(FILE_DEST), exist_ok=True)
            #Get the file from the bucket
            fetched = client.fget_object(bucket, key, FILE_DEST)
            _stamp(FILE_DEST, fetched)
        except Exception as error:
            failure = _classify_fetch_error(error)
            count(failure, known_space)
            if map_id:
                map_metrics.record_map(map_space, map_id, kind + "_object", failure, error=True)
            if failure == "not_found":
                # A bare string is a 200 in Flask, which made every miss look like a
                # successful fetch of the body "File not found" -- fine for an <img>,
                # fatal for anything that parses the response (MVT, GeoJSON).
                return jsonify({"error": "not found"}), 404
            print("ERROR fetching {0}/{1}: {2!r}".format(bucket, key, error))
            if not map_id:
                map_metrics.log_error(kind + "_object", failure, key=key, error=repr(error))
            return jsonify({"error": "storage unavailable"}), 502
        map_metrics.OBJECT_FETCH_LATENCY.labels(kind).observe(time.time() - started)
        _trim_cache_soon()
    else:
        _touch(FILE_DEST)

    # send_file streams from disk (no whole-file read), answers Range with 206
    # and If-None-Match / If-Modified-Since with 304.
    # The ETag is mtime and size only. Werkzeug's own also hashes the local
    # path, and _stamp() makes mtime the object's own, so every pod agrees.
    cached = os.stat(FILE_DEST)
    response = send_file(
        FILE_DEST,
        mimetype=content_type or "application/octet-stream",
        conditional=True,
        etag="{0}-{1}".format(int(cached.st_mtime), cached.st_size),
        max_age=None,
    )
    response.headers.set("Accept-Ranges", "bytes")
    if not content_type:
        # Unknown extension: as before, send no type and let the client decide.
        response.headers.pop("Content-Type", None)

    count(result, known_space or map_space)
    map_metrics.OBJECT_BYTES.labels(kind, result).inc(_body_bytes(response))
    if map_id:
        map_metrics.record_map(map_space, map_id, kind + "_object", result)

    if kind != "public":
        _private_headers(response)
    return response


def _private_headers(response):
    """Private and model files may be kept by the member's own browser only."""
    response.headers.set(
        "Cache-Control", "private, max-age={0}".format(PRIVATE_MAX_AGE))
    return response


def _body_bytes(response):
    """Bytes this response will send (0 for a 304, the slice for a 206)."""
    if response.status_code not in (200, 206):
        return 0
    try:
        return int(response.headers.get("Content-Length") or 0)
    except ValueError:
        return 0


def _stamp(path, fetched):
    """Give the cached copy the object's own modification time.

    send_file builds the ETag from mtime and size. With the download time as
    mtime every pod would hand out a different ETag for the same object, and a
    browser that revalidates against another pod would download it again.
    """
    modified = getattr(fetched, "last_modified", None)
    if modified is None:
        return
    try:
        os.utime(path, (time.time(), modified.timestamp()))
    except OSError:
        pass


def _touch(path):
    """Record a cache hit in atime, at most once an hour per file.

    The trim removes the least recently used files first, and many mounts only
    update atime once a day by themselves.
    """
    try:
        st = os.stat(path)
        now = time.time()
        if now - st.st_atime > 3600:
            os.utime(path, (now, st.st_mtime))
    except OSError:
        pass


_trim_lock = threading.Lock()
_last_trim = 0.0


def _trim_cache_soon():
    """Start a trim in the background, at most once per interval per worker."""
    global _last_trim
    now = time.time()
    if now - _last_trim < FILE_CACHE_TRIM_INTERVAL:
        return
    if not _trim_lock.acquire(blocking=False):
        return
    _last_trim = now

    def run():
        try:
            trim_cache()
        except Exception as error:  # never let housekeeping break a request
            print("ERROR trimming file cache: {0!r}".format(error))
        finally:
            _trim_lock.release()

    threading.Thread(target=run, daemon=True).start()


def trim_cache(root=None, max_bytes=None):
    """Delete least recently used files until the cache is under 80% of its cap.

    Returns the number of files removed. Several workers may run this at once;
    a file that is already gone is skipped. Removing a file that is being sent
    is safe: the open handle keeps the data until the response ends.
    """
    root = root or FILE_PREFIX
    max_bytes = FILE_CACHE_MAX_BYTES if max_bytes is None else max_bytes
    files = []
    total = 0
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            files.append((st.st_atime, st.st_size, path))
            total += st.st_size
    if total <= max_bytes:
        return 0
    target = max_bytes * 0.8
    removed = 0
    for _atime, size, path in sorted(files):
        if total <= target:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
    return removed


def _stream_object(bucket, key, stat, content_type):
    """Send a large object straight from object storage, without caching it.

    Supports one byte range (206), If-None-Match (304) and an unsatisfiable
    range (416). Memory use is one chunk, whatever the object size.
    """
    size = stat.size
    tag = (stat.etag or "").strip('"')
    etag = '"{0}"'.format(tag)
    base = {"Accept-Ranges": "bytes", "ETag": etag}
    if stat.last_modified is not None:
        base["Last-Modified"] = stat.last_modified.strftime("%a, %d %b %Y %H:%M:%S GMT")

    if request.if_none_match.contains(tag):
        return Response(status=304, headers=base)

    start, stop, status = 0, size, 200
    rng = request.range
    if_range = request.headers.get("If-Range")
    if rng is not None and rng.units == "bytes" and len(rng.ranges) == 1 \
            and (if_range is None or if_range == etag):
        span = rng.range_for_length(size)
        if span is None:
            headers = dict(base)
            headers["Content-Range"] = "bytes */{0}".format(size)
            return Response(status=416, headers=headers)
        start, stop = span
        status = 206

    length = stop - start
    headers = dict(base)
    headers["Content-Length"] = str(length)
    if status == 206:
        headers["Content-Range"] = "bytes {0}-{1}/{2}".format(start, stop - 1, size)
    if content_type:
        headers["Content-Type"] = content_type

    if request.method == "HEAD" or length == 0:
        return Response(status=status, headers=headers)

    upstream = client.get_object(bucket, key, offset=start, length=length)

    def body():
        try:
            for chunk in upstream.stream(STREAM_CHUNK):
                yield chunk
        finally:
            upstream.close()
            upstream.release_conn()

    response = Response(body(), status=status, headers=headers, direct_passthrough=True)
    if not content_type:
        response.headers.pop("Content-Type", None)
    return response
