"""
Modern Image Hosting — FastAPI backend.

Upload an image (file or URL), it is validated, stored on disk, recorded in
SQLite, and served publicly at BOTH of these direct-link formats:

    {MAIN_DOMAIN}/common/Local/IND/config/{filename}
    {MAIN_DOMAIN}/common/{VERSION}/CSH/{filename}      (VERSION default: OB56)

Configuration is via environment variables (see .env.example). The main
domain can also be changed at runtime from the dashboard's Main Domain
Settings card; that value is stored in the database and wins over the env
var. If neither is set, links are built from the incoming request's origin,
so the app works out of the box on localhost and behind a proxy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import json
import io
import ipaddress
import os
import re
import secrets
import socket
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Pillow format -> (canonical extension, media type)
ALLOWED_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

_lock = threading.Lock()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def sanitize_stem(name: str) -> str:
    """Turn any user-supplied name into a safe filename stem (no extension)."""
    name = unquote(name or "")
    name = name.replace("\\", "/").split("/")[-1]          # strip any path
    if "." in name:
        name = name.rsplit(".", 1)[0]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name)           # spaces etc. -> -
    name = re.sub(r"-{2,}", "-", name).strip("-._ ")
    return name[:120] or "image"


def sanitize_version(version: str | None) -> str:
    version = re.sub(r"[^A-Za-z0-9._-]+", "", (version or "").strip())
    return version[:32] or "OB56"


def normalize_domain(domain: str) -> str:
    domain = (domain or "").strip().rstrip("/")
    if not domain:
        return ""
    if "://" not in domain:
        domain = "https://" + domain
    parsed = urlparse(domain)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "Main domain must look like https://cdn.example.com")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise HTTPException(400, "Main domain must be scheme + host only, with no path.")
    return f"{parsed.scheme}://{parsed.netloc}"


def inspect_image(data: bytes) -> tuple[str, str, int, int]:
    """Validate real image content. Returns (extension, media_type, w, h)."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            img.verify()  # raises if the file is truncated / not really an image
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(400, "That file is not a valid image.")
    if fmt not in ALLOWED_FORMATS:
        raise HTTPException(
            400, f"Only JPG, JPEG, PNG and WEBP images are allowed (got {fmt or 'unknown'})."
        )
    ext, media_type = ALLOWED_FORMATS[fmt]
    return ext, media_type, width, height


def access_denied_response() -> Response:
    """S3-style XML error for links that don't exist / mistyped paths.

    Served as application/xml with no stylesheet, so browsers render it
    exactly like the reference screenshot ("This XML file does not appear
    to have any style information associated with it..."). RequestId and
    HostId are freshly random on every response, in the same formats:
    32 uppercase hex characters, and 64 base64 characters.
    """
    request_id = "0000" + secrets.token_hex(14).upper()
    host_id = base64.b64encode(secrets.token_bytes(48)).decode()
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Error>"
        "<Code>AccessDenied</Code>"
        "<Message>Access Denied</Message>"
        f"<RequestId>{request_id}</RequestId>"
        f"<HostId>{host_id}</HostId>"
        "</Error>"
    )
    return Response(
        content=body,
        status_code=403,
        media_type="application/xml",
        headers={"x-amz-request-id": request_id, "x-amz-id-2": host_id},
    )


class BlobStore:
    """Vercel Blob storage via its REST API (used when BLOB_READ_WRITE_TOKEN
    is set, e.g. on Vercel where the local disk is ephemeral and each
    instance has its own /tmp — images stored there randomly 403 when a
    link lands on a different instance). Blob storage is permanent and
    shared, so direct links keep working."""

    def __init__(self, token: str, api_url: str = "https://blob.vercel-storage.com"):
        self.token = token
        self.api_url = api_url.rstrip("/")

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "x-api-version": "10"}
        headers.update(extra or {})
        return headers

    def put(self, pathname: str, data: bytes, content_type: str,
            overwrite: bool = False, cache_max_age: int = 31536000) -> dict:
        with httpx.Client(timeout=60, trust_env=False) as client:
            resp = client.put(
                f"{self.api_url}/",
                params={"pathname": pathname},
                content=data,
                headers=self._headers({
                    "x-vercel-blob-access": "public",
                    "x-add-random-suffix": "0",
                    "x-allow-overwrite": "1" if overwrite else "0",
                    "x-content-type": content_type,
                    "x-cache-control-max-age": str(cache_max_age),
                }),
            )
        if resp.status_code not in (200, 201):
            raise HTTPException(502, f"Storage upload failed (HTTP {resp.status_code}).")
        return resp.json()

    def list(self, prefix: str) -> list[dict]:
        blobs, cursor = [], None
        with httpx.Client(timeout=30, trust_env=False) as client:
            while True:
                params = {"prefix": prefix, "limit": "1000"}
                if cursor:
                    params["cursor"] = cursor
                resp = client.get(f"{self.api_url}/", params=params,
                                  headers=self._headers())
                if resp.status_code != 200:
                    raise HTTPException(502, f"Storage list failed (HTTP {resp.status_code}).")
                payload = resp.json()
                blobs.extend(payload.get("blobs", []))
                if not payload.get("hasMore"):
                    return blobs
                cursor = payload.get("cursor")

    def delete(self, urls: list[str]) -> None:
        if not urls:
            return
        with httpx.Client(timeout=30, trust_env=False) as client:
            resp = client.post(f"{self.api_url}/delete", json={"urls": urls},
                               headers=self._headers())
        if resp.status_code != 200:
            raise HTTPException(502, f"Storage delete failed (HTTP {resp.status_code}).")

    def get_bytes(self, url: str, etag: str = "") -> bytes:
        # Cache-bust with the etag so a deleted-then-reuploaded filename
        # never serves stale CDN bytes.
        fetch_url = f"{url}?etag={quote(etag)}" if etag else url
        with httpx.Client(timeout=60, trust_env=False, follow_redirects=True) as client:
            resp = client.get(fetch_url)
        if resp.status_code != 200:
            raise HTTPException(502, f"Storage read failed (HTTP {resp.status_code}).")
        return resp.content


def _host_is_public(hostname: str) -> bool:
    """SSRF guard: refuse URLs that resolve to private/loopback addresses."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------

class UrlUpload(BaseModel):
    url: str
    custom_filename: str | None = None
    version: str | None = None


class LoginRequest(BaseModel):
    password: str


class SettingsUpdate(BaseModel):
    main_domain: str = ""
    default_version: str = Field(default="OB56")


# --------------------------------------------------------------------------
# App factory (so tests can point it at a temp directory)
# --------------------------------------------------------------------------

def create_app(
    storage_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    main_domain: str | None = None,
    max_upload_mb: float | None = None,
    admin_token: str | None = None,
    blob_store: BlobStore | None = None,
    site_password: str | None = None,
    session_secret: str | None = None,
) -> FastAPI:
    # On Vercel the project filesystem is read-only except /tmp, and /tmp is
    # ephemeral: uploads survive only while the instance lives. Point
    # STORAGE_DIR/DB_PATH at a persistent disk for permanent hosting.
    default_data = Path("/tmp/image-hosting") if os.getenv("VERCEL") else BASE_DIR / "data"
    storage = Path(storage_dir or os.getenv("STORAGE_DIR", default_data / "uploads"))
    db_file = Path(db_path or os.getenv("DB_PATH", default_data / "images.db"))
    env_domain = normalize_domain(
        main_domain if main_domain is not None else os.getenv("MAIN_DOMAIN", "")
    )
    max_bytes = int((max_upload_mb or float(os.getenv("MAX_UPLOAD_MB", "20"))) * 1024 * 1024)
    token = (admin_token if admin_token is not None else os.getenv("ADMIN_TOKEN", "")).strip()
    # Password gate for the dashboard/APIs (direct image links stay public).
    password = (site_password if site_password is not None
                else os.getenv("SITE_PASSWORD", "")).strip()
    secret = (session_secret or os.getenv("SESSION_SECRET")
              or f"image-hosting:{password}").encode()
    SESSION_COOKIE = "imghost_session"
    SESSION_SECONDS = 24 * 60 * 60  # remember login for 24 hours
    _login_failures: dict[str, list[float]] = {}
    # Permanent shared storage when a Vercel Blob token is available.
    blob = blob_store
    if blob is None and os.getenv("BLOB_READ_WRITE_TOKEN"):
        blob = BlobStore(os.environ["BLOB_READ_WRITE_TOKEN"])

    storage.mkdir(parents=True, exist_ok=True)
    db_file.parent.mkdir(parents=True, exist_ok=True)

    def db() -> sqlite3.Connection:
        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        return conn

    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT UNIQUE NOT NULL,
                original_name TEXT NOT NULL,
                extension TEXT NOT NULL,
                media_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                width INTEGER,
                height INTEGER,
                sha256 TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'upload',
                version TEXT NOT NULL DEFAULT 'OB56',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

    app = FastAPI(title="Image Hosting", version="1.0.0")

    # -- settings + metadata index -----------------------------------------
    # With Blob storage, metadata (dimensions, original name, settings)
    # lives in meta/index.json inside the blob store so it is shared by
    # every instance. The blob listing itself is the source of truth for
    # which images exist, so history is correct even if the index lags.
    _index_cache: dict = {"data": None}

    def read_index() -> dict:
        if blob is None:
            return {"images": [], "settings": {}}
        try:
            found = [b for b in blob.list("meta/index.json")
                     if b.get("pathname") == "meta/index.json"]
            if not found:
                return {"images": [], "settings": {}}
            data = json.loads(blob.get_bytes(found[0]["url"], found[0].get("etag", "")))
            _index_cache["data"] = data
            return data
        except Exception:
            return _index_cache["data"] or {"images": [], "settings": {}}

    def write_index(index: dict) -> None:
        _index_cache["data"] = index
        if blob is not None:
            blob.put("meta/index.json", json.dumps(index).encode(),
                     "application/json", overwrite=True, cache_max_age=60)

    def get_setting(key: str, default: str = "") -> str:
        if blob is not None:
            return read_index().get("settings", {}).get(key, default)
        with db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(key: str, value: str) -> None:
        if blob is not None:
            index = read_index()
            index.setdefault("settings", {})[key] = value
            write_index(index)
            return
        with db() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def effective_domain(request: Request) -> str:
        configured = get_setting("main_domain") or env_domain
        if configured:
            return configured
        # Behind a proxy (Vercel, nginx) the public origin arrives in the
        # forwarded headers; request.base_url may show the internal one.
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if host:
            proto = request.headers.get("x-forwarded-proto", request.url.scheme)
            return f"{proto}://{host.split(',')[0].strip()}"
        return str(request.base_url).rstrip("/")

    def links_for(request: Request, filename: str, version: str) -> dict:
        domain = effective_domain(request)
        safe = quote(filename)
        return {
            "local": f"{domain}/common/Local/IND/config/{safe}",
            "csh": f"{domain}/common/{sanitize_version(version)}/CSH/{safe}",
        }

    def require_token(x_admin_token: str | None) -> None:
        if token and x_admin_token != token:
            raise HTTPException(401, "A valid admin token is required for this action.")

    # -- password gate ------------------------------------------------------
    def make_session() -> str:
        expires = int(time.time()) + SESSION_SECONDS
        sig = hmac.new(secret, str(expires).encode(), hashlib.sha256).hexdigest()
        return f"{expires}.{sig}"

    def is_authed(request: Request) -> bool:
        if not password:
            return True
        cookie = request.cookies.get(SESSION_COOKIE, "")
        expires, _, sig = cookie.partition(".")
        if not expires.isdigit() or int(expires) < time.time():
            return False
        expected = hmac.new(secret, expires.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def require_auth(request: Request) -> None:
        if not is_authed(request):
            raise HTTPException(401, "Password required. Please sign in.")

    # -- core save ---------------------------------------------------------
    def save_image(
        request: Request,
        data: bytes,
        original_name: str,
        custom_filename: str | None,
        version: str | None,
        source: str,
    ) -> dict:
        if not data:
            raise HTTPException(400, "The uploaded file is empty.")
        if len(data) > max_bytes:
            raise HTTPException(413, f"Image is larger than the {max_bytes // (1024*1024)} MB limit.")

        ext, media_type, width, height = inspect_image(data)

        # Keep .jpeg if the user/original name used it; otherwise canonical ext.
        wanted = (custom_filename or original_name or "").lower()
        if ext == "jpg" and wanted.endswith(".jpeg"):
            ext = "jpeg"

        stem = sanitize_stem(custom_filename or original_name or "image")
        version = sanitize_version(version or get_setting("default_version", "OB56"))

        with _lock:  # make the duplicate-name check + write atomic
            filename = f"{stem}.{ext}"
            counter = 1
            if blob is not None:
                existing = {b["pathname"].split("/", 1)[-1]
                            for b in blob.list(f"images/{stem}")}
                while filename in existing:
                    filename = f"{stem}-{counter}.{ext}"
                    counter += 1
            else:
                while (storage / filename).exists():
                    filename = f"{stem}-{counter}.{ext}"
                    counter += 1
            record = {
                "filename": filename,
                "original_name": original_name or filename,
                "extension": ext,
                "media_type": media_type,
                "size_bytes": len(data),
                "width": width,
                "height": height,
                "sha256": hashlib.sha256(data).hexdigest(),
                "source": source,
                "version": version,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if blob is not None:
                blob.put(f"images/{filename}", data, media_type)
                index = read_index()
                index["images"] = [r for r in index.get("images", [])
                                    if r.get("filename") != filename] + [record]
                try:
                    write_index(index)
                except Exception:
                    pass  # image itself is stored; history derives from listing
            else:
                (storage / filename).write_bytes(data)
                try:
                    with db() as conn:
                        cur = conn.execute(
                            "INSERT INTO images (filename, original_name, extension, media_type,"
                            " size_bytes, width, height, sha256, source, version, created_at)"
                            " VALUES (:filename, :original_name, :extension, :media_type,"
                            " :size_bytes, :width, :height, :sha256, :source, :version, :created_at)",
                            record,
                        )
                        record["id"] = cur.lastrowid
                except Exception:
                    (storage / filename).unlink(missing_ok=True)
                    raise

        record["links"] = links_for(request, filename, version)
        record["renamed"] = filename != f"{stem}.{ext}"
        return record

    # -- routes ------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index(request: Request):
        page = "index.html" if is_authed(request) else "login.html"
        return FileResponse(STATIC_DIR / page, media_type="text/html",
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/login")
    def login(payload: LoginRequest, request: Request):
        if not password:
            return {"ok": True}
        ip = request.client.host if request.client else "unknown"
        now = time.time()
        failures = [t for t in _login_failures.get(ip, []) if now - t < 300]
        if len(failures) >= 10:
            raise HTTPException(429, "Too many wrong attempts. Wait a few minutes.")
        if not hmac.compare_digest(payload.password.strip(), password):
            failures.append(now)
            _login_failures[ip] = failures
            raise HTTPException(401, "Wrong password. Try again.")
        _login_failures.pop(ip, None)
        response = JSONResponse({"ok": True})
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        response.set_cookie(
            SESSION_COOKIE, make_session(), max_age=SESSION_SECONDS, path="/",
            httponly=True, samesite="lax", secure=(proto == "https"),
        )
        return response

    @app.post("/api/logout")
    def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/settings")
    def read_settings(request: Request):
        require_auth(request)
        return {
            "main_domain": get_setting("main_domain") or env_domain,
            "effective_domain": effective_domain(request),
            "default_version": get_setting("default_version", "OB56"),
            "max_upload_mb": max_bytes // (1024 * 1024),
            "token_required": bool(token),
        }

    @app.put("/api/settings")
    def update_settings(
        payload: SettingsUpdate,
        request: Request,
        x_admin_token: str | None = Header(default=None),
    ):
        require_auth(request)
        require_token(x_admin_token)
        set_setting("main_domain", normalize_domain(payload.main_domain))
        set_setting("default_version", sanitize_version(payload.default_version))
        return read_settings(request)

    @app.post("/api/upload")
    async def upload_files(
        request: Request,
        files: list[UploadFile] = File(...),
        custom_filename: str | None = Form(default=None),
        version: str | None = Form(default=None),
        x_admin_token: str | None = Header(default=None),
    ):
        require_auth(request)
        require_token(x_admin_token)
        if not files:
            raise HTTPException(400, "No files were uploaded.")
        results, errors = [], []
        for i, upload in enumerate(files):
            try:
                data = await upload.read()
                # A single custom name applies to one file; with several
                # files it becomes a prefix (name, name-1, name-2, ...).
                custom = custom_filename
                if custom and len(files) > 1 and i > 0:
                    custom = f"{sanitize_stem(custom)}-{i}"
                results.append(
                    save_image(request, data, upload.filename or "image", custom, version, "upload")
                )
            except HTTPException as exc:
                errors.append({"file": upload.filename, "error": exc.detail})
        if not results:
            return JSONResponse(status_code=400, content={"uploaded": [], "errors": errors})
        return {"uploaded": results, "errors": errors}

    @app.post("/api/upload-url")
    async def upload_from_url(
        payload: UrlUpload,
        request: Request,
        x_admin_token: str | None = Header(default=None),
    ):
        require_auth(request)
        require_token(x_admin_token)
        url = payload.url.strip()
        data, final_url = b"", url
        try:
            # trust_env=False: ignore proxy env vars so fetches (and the SSRF
            # check above) always apply to the real destination.
            async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
                for _ in range(6):  # manual redirects, re-validating each hop
                    parsed = urlparse(url)
                    if parsed.scheme not in ("http", "https") or not parsed.hostname:
                        raise HTTPException(400, "Enter a valid http(s) image URL.")
                    if not _host_is_public(parsed.hostname):
                        raise HTTPException(400, "That URL points to a private or unreachable host.")
                    async with client.stream("GET", url, headers={"User-Agent": "ImageHosting/1.0"}) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location")
                            if not location:
                                raise HTTPException(502, "The image URL redirected without a target.")
                            url = str(httpx.URL(url).join(location))
                            continue
                        if resp.status_code != 200:
                            raise HTTPException(502, f"Could not fetch that URL (HTTP {resp.status_code}).")
                        chunks, total = [], 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise HTTPException(413, "That image is larger than the upload limit.")
                            chunks.append(chunk)
                        data, final_url = b"".join(chunks), url
                        break
                else:
                    raise HTTPException(502, "That URL redirected too many times.")
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Could not fetch that URL: {exc.__class__.__name__}")

        original = Path(urlparse(final_url).path).name or "image"
        if "." not in original:
            original += ".png"  # real extension is detected from content anyway
        record = save_image(request, data, original, payload.custom_filename, payload.version, "url")
        return {"uploaded": [record], "errors": []}

    @app.get("/api/images")
    def list_images(request: Request, limit: int = 100):
        require_auth(request)
        if blob is not None:
            meta = {r["filename"]: r for r in read_index().get("images", [])}
            items = []
            for entry in blob.list("images/"):
                filename = entry["pathname"].split("/", 1)[-1]
                if not filename:
                    continue
                item = dict(meta.get(filename, {}))
                item.update({
                    "filename": filename,
                    "original_name": item.get("original_name", filename),
                    "extension": Path(filename).suffix.lstrip("."),
                    "size_bytes": entry.get("size", item.get("size_bytes", 0)),
                    "width": item.get("width"), "height": item.get("height"),
                    "version": item.get("version", "OB56"),
                    "created_at": item.get("created_at", entry.get("uploadedAt", "")),
                })
                item["links"] = links_for(request, filename, item["version"])
                items.append(item)
            items.sort(key=lambda i: i["created_at"], reverse=True)
            return {"images": items[:min(max(limit, 1), 500)]}
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM images ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 500),)
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["links"] = links_for(request, item["filename"], item["version"])
            items.append(item)
        return {"images": items}

    @app.delete("/api/images/{filename}")
    def delete_image(filename: str, request: Request,
                     x_admin_token: str | None = Header(default=None)):
        require_auth(request)
        require_token(x_admin_token)
        safe = Path(unquote(filename)).name
        if blob is not None:
            found = [b for b in blob.list(f"images/{safe}")
                     if b.get("pathname") == f"images/{safe}"]
            if not found:
                raise HTTPException(404, "Image not found.")
            blob.delete([found[0]["url"]])
            index = read_index()
            index["images"] = [r for r in index.get("images", [])
                                if r.get("filename") != safe]
            try:
                write_index(index)
            except Exception:
                pass
            return {"deleted": safe}
        with db() as conn:
            cur = conn.execute("DELETE FROM images WHERE filename = ?", (safe,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Image not found.")
        (storage / safe).unlink(missing_ok=True)
        return {"deleted": safe}

    # -- the two public direct-link formats --------------------------------
    def serve(filename: str) -> Response:
        safe = Path(unquote(filename)).name
        if Path(safe).suffix.lower().lstrip(".") not in ALLOWED_EXTENSIONS:
            return access_denied_response()
        media = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "png": "image/png", "webp": "image/webp"}[Path(safe).suffix.lower().lstrip(".")]
        headers = {"Cache-Control": "public, max-age=31536000, immutable",
                   "Content-Disposition": f'inline; filename="{safe}"'}
        if blob is not None:
            found = [b for b in blob.list(f"images/{safe}")
                     if b.get("pathname") == f"images/{safe}"]
            if not found:
                return access_denied_response()
            return Response(content=blob.get_bytes(found[0]["url"],
                                                   found[0].get("etag", "")),
                            media_type=media, headers=headers)
        path = storage / safe
        if not path.is_file():
            return access_denied_response()
        return FileResponse(path, media_type=media, headers=headers)

    @app.get("/common/Local/IND/config/{filename}", include_in_schema=False)
    def serve_local(filename: str):
        return serve(filename)

    @app.get("/common/{version}/CSH/{filename}", include_in_schema=False)
    def serve_csh(version: str, filename: str):
        # Any version segment serves the file, so links keep working if the
        # configured version changes later.
        return serve(filename)

    # Any other path on the domain — a mistyped word anywhere in the link,
    # e.g. /common/Local/IND/confg/Winterlands.png or /wrong — gets the
    # same XML AccessDenied error. Unknown /api/ paths stay JSON.
    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"],
                   include_in_schema=False)
    def unknown_path(path: str):
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not found."})
        return access_denied_response()

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
