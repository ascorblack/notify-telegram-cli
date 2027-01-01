"""Shared offline planning primitives and Bot API transport (stdlib only)."""

from __future__ import annotations

import hashlib
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing, contextmanager

MB = 1024 * 1024
MAX_UPLOAD = 50 * MB
MAX_BATCH = 100 * MB
FILE_KEY = re.compile(r"[a-zA-Z0-9_]{1,64}")
SENSITIVE = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".config",
    ".netrc",
    ".npmrc",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secrets",
    "config.local.json",
    "delivery.sqlite3",
    "delivery.sqlite3-journal",
}


def redact(value):
    """Sanitize diagnostics only; never rewrite a user's outbound message."""
    if isinstance(value, (tuple, list)):
        return [redact(v) for v in value]
    if isinstance(value, dict):
        return {
            k: "<redacted>"
            if re.search(r"(?i)^(password|token|bot_token|secret|api_key|authorization|callback_data)$", k)
            else redact(v)
            for k, v in value.items()
        }
    if not isinstance(value, str):
        return value
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_PROXY_URL"):
        secret = os.environ.get(name)
        if secret and len(secret) >= 6:
            value = value.replace(secret, "<redacted>")
    value = re.sub(r"(?i)(://)[^/\s@]+@", r"\1<redacted>@", value)
    value = re.sub(r"(?i)(https?://[^?\s]+)\?[^\s)]+", r"\1?<redacted>", value)
    value = re.sub(r"\d{5,}:[\w-]{20,}", "<redacted>", value)
    return re.sub(
        r"(?i)\b(bearer |(?:token|secret|password|api[_-]?key)\s*[:=]\s*)[^\s,;]+", r"\1<redacted>", value
    )


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


class AssetError(ValueError):
    pass


def _open_windows(path):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # Reject junctions, alternate data streams, device names and links. Resolve the
    # opened handle too: validating the pathname alone is racy during an upload.
    if (
        path.anchor
        or (os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved())
        or any(":" in part or part.endswith((" ", ".")) for part in path.parts)
    ):
        raise AssetError("Invalid Windows attachment path.")
    expected = Path.cwd().resolve()
    for part in path.parts:
        expected /= part
        if expected.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise AssetError("Reparse points are not permitted in attachment paths.")
    fd = os.open(expected, os.O_RDONLY | os.O_BINARY)
    try:
        get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
        get_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
        get_path.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(32768)
        n = get_path(msvcrt.get_osfhandle(fd), buf, len(buf), 0)
        if not 0 < n < len(buf) or Path(buf.value.removeprefix("\\\\?\\")) != expected:
            raise AssetError("The opened attachment does not match the workspace path.")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def local_file(source, limit):
    """Open beneath cwd, without following links, including intermediate components."""
    if not isinstance(source, str) or not source or re.search(r'[\x00-\x1f"]', source):
        raise AssetError("Invalid local filename.")
    if "\\" in source:
        if os.name != "nt":
            raise AssetError("Invalid local filename.")
        source = source.replace("\\", "/")
    path = Path(source)
    if path.is_absolute():
        try:
            path = path.relative_to(Path.cwd())
        except ValueError:
            raise AssetError("Local file does not exist inside the working directory.") from None
    config = Path(os.environ.get("NOTIFY_INSTALL_CONFIG_DIR") or Path.home() / ".config/notify-telegram-cli")
    if (
        not path.parts
        or ".." in path.parts
        or any(
            p.lower() in SENSITIVE
            or p.lower().startswith(".env")
            or p.lower().endswith((".key", ".pem", ".p12", ".pfx"))
            for p in path.parts
        )
        or path.absolute().is_relative_to(config.resolve())
    ):
        raise AssetError("Refusing a sensitive or out-of-workspace path.")
    try:
        if os.name == "nt":
            fd = _open_windows(path)
        else:
            directory = os.open(".", os.O_DIRECTORY | os.O_RDONLY)
            try:
                for segment in path.parts[:-1]:
                    child = os.open(segment, os.O_NOFOLLOW | os.O_DIRECTORY | os.O_RDONLY, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            finally:
                os.close(directory)
    except OSError:
        raise AssetError("Local file does not exist, is a symlink or cannot be read.") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise AssetError("Only regular workspace files are allowed.")
    with os.fdopen(fd, "rb") as stream:
        attrs = os.fstat(fd)
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_nlink != 1:
            raise AssetError("Only regular workspace files without hard links are allowed.")
        if attrs.st_size > limit:
            raise AssetError(f"File exceeds the {limit // MB} MB limit.")
        yield stream


def read_text(source):
    with local_file(source, 4 * MB) as stream:
        data = stream.read(4 * MB + 1)
        if len(data) > 4 * MB:
            raise AssetError("Input exceeds 4 MB.")
        return data.decode("utf-8")


def _image_refs(obj, thumb=False):
    if isinstance(obj, list):
        for item in obj:
            yield from _image_refs(item, thumb)
    if isinstance(obj, dict):
        for key, item in obj.items():
            photo = key in {"photo", "cover"} or (
                key == "media" and obj.get("type") in {"photo", "live_photo"}
            )
            if (thumb and key == "thumbnail") or (not thumb and photo):
                if isinstance(item, str) and item.startswith("attach://"):
                    yield item[9:]
            yield from _image_refs(item, thumb)


def image_size(stream):
    """Read PNG, GIF and JPEG dimensions without a decoder or image allocation."""
    head = stream.read(24)
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) == 24:
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head.startswith((b"GIF87a", b"GIF89a")) and len(head) >= 10:
        return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    if head.startswith(b"\xff\xd8"):
        stream.seek(2)
        for _ in range(512):
            marker = stream.read(2)
            if len(marker) != 2 or marker[0] != 255 or marker[1] in (217, 218):
                break
            length = int.from_bytes(stream.read(2), "big")
            if length < 2:
                break
            if 192 <= marker[1] <= 207 and marker[1] not in (196, 200, 204):
                data = stream.read(5)
                return int.from_bytes(data[3:5], "big"), int.from_bytes(data[1:3], "big")
            stream.seek(length - 2, 1)
    return None


def _copy(stream, limit, target=None):
    fingerprint = hashlib.sha256()
    size = 0
    while chunk := stream.read(128 * 1024):
        size += len(chunk)
        if size > limit:
            raise AssetError("Attachment exceeds size limit.")
        fingerprint.update(chunk)
        if target is not None:
            target.write(chunk)
    if not size:
        raise AssetError("Cannot upload an empty attachment.")
    return {"bytes": size, "digest": fingerprint.hexdigest()}


def prepare(steps):
    """Fingerprint the same declared assets for preview, deduplication and upload."""
    total = 0
    for step in steps:
        payload = step["payload"]
        photos = set(_image_refs(payload))
        thumbnails = set(_image_refs(payload, True))
        assets = step["assets"] = {}
        for key, path in step.get("files", {}).items():
            if not FILE_KEY.fullmatch(key) or key == "chat_id" or key in payload:
                raise AssetError("Use a distinct multipart key such as file0.")
            limit = 10 * MB if key in photos else MAX_UPLOAD
            with local_file(path, limit) as stream:
                if key in photos or key in thumbnails:
                    size = image_size(stream)
                    stream.seek(0)
                    if key in thumbnails:
                        if (
                            not size
                            or stream.read(2) != b"\xff\xd8"
                            or max(size) > 320
                            or os.fstat(stream.fileno()).st_size >= 200_000
                        ):
                            raise AssetError("Use a JPEG thumbnail below 200 kB and at most 320 px per side.")
                        stream.seek(0)
                    if size and (not min(size) or sum(size) > 10000 or max(size) > 20 * min(size)):
                        raise AssetError("Photo dimensions exceed Telegram limits. Use a document instead.")
                assets[key] = _copy(stream, limit)
            total += assets[key]["bytes"]
            if total > MAX_BATCH:
                raise AssetError("Attachments exceed 100 MB in one request plan.")
    return steps


def build_json_request(token, method, payload):
    return urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def build_multipart_request(token, method, fields, files, assets=None):
    """Bound memory usage; the caller closes a spooled request after the last retry."""
    boundary = "----notifycli" + uuid.uuid4().hex
    spool = tempfile.SpooledTemporaryFile(max_size=MB)

    def line(s=""):
        spool.write(s.encode() + b"\r\n")

    try:
        for key, value in fields.items():
            if not FILE_KEY.fullmatch(key):
                raise ValueError("Invalid multipart parameter.")
            line("--" + boundary)
            line(f'Content-Disposition: form-data; name="{key}"')
            line()
            line(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False))
        for key, path in files.items():
            if not FILE_KEY.fullmatch(key):
                raise AssetError("Invalid attachment name.")
            filename = Path(path).name
            with local_file(path, MAX_UPLOAD) as stream:
                line("--" + boundary)
                line(f'Content-Disposition: form-data; name="{key}"; filename="{filename}"')
                line("Content-Type: " + (mimetypes.guess_type(filename)[0] or "application/octet-stream"))
                line()
                info = _copy(stream, MAX_UPLOAD, spool)
                if assets is not None and info != assets[key]:
                    raise AssetError("Attachment changed after validation. Preview again.")
                line()
        line("--" + boundary + "--")
        size = spool.tell()
        spool.seek(0)
        body = spool if size > MB else spool.read()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(size),
            },
            method="POST",
        )
        if body is not spool:
            spool.close()
        return request
    except BaseException:
        spool.close()
        raise


class Rejection(Exception):
    def __init__(self, code, detail="", delay=0):
        self.code = code
        self.delay = delay
        self.state = "unknown" if not code or code >= 500 else "deferred" if code == 429 else "rejected"
        self.detail = redact(detail)[:300]
        super().__init__(f"Telegram {code or 'transport'}: {self.detail}")


def _response(opener, request, timeout):
    status = header = 0
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        with closing(exc):
            status = exc.code
            header = (exc.headers or {}).get("Retry-After", "0")
            raw = exc.read()
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        body = None
    if not isinstance(body, dict):
        body = {}
    if (
        not status
        and body.get("ok") is True
        and (isinstance(body.get("result"), (dict, list)) or body.get("result") is True)
    ):
        return body
    code = status or body.get("error_code") or (400 if body.get("ok") is False else 0)
    if type(code) is not int:
        code = 0
    params = body.get("parameters") or {}
    delay = max(
        (int(v) for v in (header, params.get("retry_after")) if str(v).isdigit() and len(str(v)) < 12),
        default=0,
    )
    raise Rejection(code, str(body.get("description") or "Invalid or incomplete API response."), delay)


def perform(opener, request, timeout, retries):
    """Only a definite rate rejection is replayable. Never guess after a timeout."""
    try:
        for attempt in range(retries + 1):
            if hasattr(request.data, "seek"):
                request.data.seek(0)
            try:
                return _response(opener, request, timeout)
            except Rejection as exc:
                if exc.code != 429 or attempt == retries or exc.delay > 5:
                    raise
                time.sleep(exc.delay or min(2**attempt, 5))
            except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
                raise Rejection(0, "No reliable response. Inspect the chat before retrying.") from None
    finally:
        if hasattr(request.data, "close"):
            request.data.close()


def call_telegram_json_method(token, method, payload, opener, timeout=20, retries=2):
    return perform(opener, build_json_request(token, method, payload), timeout, retries)


def send_message(token, payload, opener, timeout=20, retries=2):
    return call_telegram_json_method(token, "sendMessage", payload, opener, timeout, retries)


def compute_upload_timeout(args, size_bytes):
    return args.upload_timeout or max(args.timeout, 30 + size_bytes // (64 * 1024))
