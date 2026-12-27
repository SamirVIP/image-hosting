# Image Hosting — Direct Links

A real, self-hosted image-hosting website. Upload images from your device
(drag & drop, browse, or paste) or from an external image URL, and get direct
links that open the actual image in a browser.

Every hosted image works at **both** link formats:

```
https://YOUR-DOMAIN/common/Local/IND/config/Winterlands.png
https://YOUR-DOMAIN/common/OB56/CSH/Winterlands.png
```

`OB56` is the default version and can be changed (dropdown or custom text) in
the dashboard. Links keep working even if the version changes later.

## Features

- Upload JPG / JPEG / PNG / WEBP from phone or computer, multiple at once
- Drag & drop, paste-from-clipboard, preview before uploading, per-file
  custom filename, upload progress bars and clear error messages
- Upload from an external image URL (downloaded, validated, re-hosted;
  private/internal URLs are blocked)
- Real content validation — the extension is detected from the image itself,
  so a renamed non-image or a PNG-named WEBP is handled correctly
- Duplicate filenames are auto-renamed (`name.png`, `name-1.png`, …)
- One-click copy for each link format, format selector (Both / Local / CSH)
- Configurable main domain (dashboard setting or `MAIN_DOMAIN` env var) —
  never hardcoded; if unset, links use the domain the site is opened on
- Upload history with thumbnails, dimensions, size, copy and delete
- Metadata + settings stored in SQLite; images stored on the server disk
- Optional `ADMIN_TOKEN` to protect uploads, deletes and settings
- Missing or mistyped links return an S3-style XML `AccessDenied` error
  (HTTP 403) with a fresh random `RequestId` and `HostId` on every request —
  browsers render it as the plain XML document tree
- Dark purple/blue responsive dashboard, mobile-friendly

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 — upload an image and both generated links work
immediately. Copy `.env.example` to `.env` (or export the variables) to set
your domain, storage folder, size limit and admin token.

## Deploy

> **Important:** uploaded images are stored on disk, so the host needs a
> **persistent disk/volume**. Serverless hosts with ephemeral storage
> (e.g. Vercel functions) will lose uploads when instances restart — use a
> host with a disk instead.

### Docker (any VPS)

```bash
docker build -t image-hosting .
docker run -d --name image-hosting -p 8000:8000 \
  -v image-data:/app/data \
  -e MAIN_DOMAIN=https://cdn.example.com \
  -e ADMIN_TOKEN=change-me \
  image-hosting
```

Put nginx/Caddy in front for HTTPS on your domain, proxying to port 8000.

### Vercel

Import the GitHub repo in Vercel (framework preset: **FastAPI**); `vercel.json`
is included and `main.py` at the root is the entrypoint. Set
`MAX_UPLOAD_MB=4` (Vercel Functions reject request bodies over ~4.5 MB) and
`ADMIN_TOKEN` to a secret. **Storage:** add a **Vercel Blob** store to the
project (Storage tab → Create → Blob, public access) — it sets
`BLOB_READ_WRITE_TOKEN` automatically, and the app then stores images in
Blob permanently, shared across instances, so direct links keep working.
Without Blob, uploads fall back to ephemeral `/tmp` storage and links can
randomly break when a request lands on a different instance. Large phone
photos are compressed in the browser before upload to fit the 4.5 MB limit.

### Render

A `render.yaml` Blueprint is included. In Render: **New → Blueprint**, point
it at this repo, and set `MAIN_DOMAIN` to your public domain. The Blueprint
attaches a 5 GB persistent disk (requires a paid instance type; on a free
instance uploads are lost on restart).

### Railway / Fly.io / any Python host

- Build: `pip install -r requirements.txt`
- Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Attach a persistent volume and set `STORAGE_DIR` and `DB_PATH` to paths on
  it (e.g. `/data/uploads` and `/data/images.db`).
- Set `MAIN_DOMAIN` to your public domain and `ADMIN_TOKEN` to a secret.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MAIN_DOMAIN` | *(auto from request)* | Domain used in generated links, e.g. `https://cdn.example.com`. Can also be changed in the dashboard. |
| `STORAGE_DIR` | `./data/uploads` | Where image files are stored. |
| `DB_PATH` | `./data/images.db` | SQLite database (metadata, history, settings). |
| `MAX_UPLOAD_MB` | `20` | Maximum size per image. |
| `ADMIN_TOKEN` | *(empty = open)* | If set, uploads/deletes/settings require this token. |
| `PORT` | `8000` | Listen port. |

## API

| Endpoint | Description |
|---|---|
| `POST /api/upload` | Multipart upload. Fields: `files` (one or more), optional `custom_filename`, `version`. |
| `POST /api/upload-url` | JSON `{url, custom_filename?, version?}` — fetch and host an external image. |
| `GET /api/images` | Upload history with both links for each image. |
| `DELETE /api/images/{filename}` | Delete an image and its links. |
| `GET / PUT /api/settings` | Read / update main domain and default version. |
| `GET /common/Local/IND/config/{filename}` | **Format 1** direct image link. |
| `GET /common/{version}/CSH/{filename}` | **Format 2** direct image link. |

Example:

```bash
curl -F "files=@Winterlands.png" -F "version=OB56" https://YOUR-DOMAIN/api/upload
# -> links.local = https://YOUR-DOMAIN/common/Local/IND/config/Winterlands.png
# -> links.csh   = https://YOUR-DOMAIN/common/OB56/CSH/Winterlands.png
```

## Tests

```bash
pip install pytest
python -m pytest tests/ -q
```

The tests upload images and verify that **both** link formats return the
exact uploaded bytes, plus custom names, duplicate renaming, content-based
extension detection, URL upload, domain settings and path-traversal safety.

## Project layout

```
main.py            FastAPI backend (upload, URL fetch, storage, link serving)
static/index.html  Dashboard (single file, no build step)
requirements.txt   Python dependencies
.env.example       Configuration template
Dockerfile         Container deployment
render.yaml        Render Blueprint with persistent disk
tests/test_app.py  End-to-end tests
```
