"""End-to-end tests: upload, then verify BOTH link formats return the image."""
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from main import create_app  # noqa: E402


def make_image(fmt="PNG", color=(124, 58, 237)):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path):
    app = create_app(storage_dir=tmp_path / "uploads", db_path=tmp_path / "images.db",
                     main_domain="https://cdn.example.com")
    return TestClient(app)


def test_upload_and_both_link_formats(client):
    png = make_image("PNG")
    res = client.post("/api/upload", files=[("files", ("Winterlands.png", png, "image/png"))],
                      data={"version": "OB56"})
    assert res.status_code == 200, res.text
    item = res.json()["uploaded"][0]
    assert item["filename"] == "Winterlands.png"
    assert item["links"]["local"] == "https://cdn.example.com/common/Local/IND/config/Winterlands.png"
    assert item["links"]["csh"] == "https://cdn.example.com/common/OB56/CSH/Winterlands.png"

    for path in ("/common/Local/IND/config/Winterlands.png",
                 "/common/OB56/CSH/Winterlands.png",
                 "/common/OB99/CSH/Winterlands.png"):  # any version still serves
        got = client.get(path)
        assert got.status_code == 200
        assert got.headers["content-type"] == "image/png"
        assert got.content == png


def test_custom_filename_and_duplicate_rename(client):
    jpg = make_image("JPEG")
    res = client.post("/api/upload", files=[("files", ("photo.jpg", jpg, "image/jpeg"))],
                      data={"custom_filename": "My Banner"})
    assert res.json()["uploaded"][0]["filename"] == "My-Banner.jpg"

    again = client.post("/api/upload", files=[("files", ("photo.jpg", jpg, "image/jpeg"))],
                        data={"custom_filename": "My Banner"})
    item = again.json()["uploaded"][0]
    assert item["filename"] == "My-Banner-1.jpg" and item["renamed"] is True


def test_extension_detected_from_content_not_name(client):
    webp = make_image("WEBP")
    res = client.post("/api/upload", files=[("files", ("lying.png", webp, "image/png"))])
    assert res.json()["uploaded"][0]["filename"] == "lying.webp"


def test_rejects_non_image_and_unsupported_format(client):
    res = client.post("/api/upload", files=[("files", ("evil.png", b"not an image", "image/png"))])
    assert res.status_code == 400
    gif = make_image("GIF")
    res = client.post("/api/upload", files=[("files", ("anim.gif", gif, "image/gif"))])
    assert res.status_code == 400


def test_multiple_upload_and_history(client):
    files = [("files", (f"pic{i}.png", make_image("PNG", (i * 40, 10, 10)), "image/png"))
             for i in range(3)]
    res = client.post("/api/upload", files=files)
    assert len(res.json()["uploaded"]) == 3
    history = client.get("/api/images").json()["images"]
    assert len(history) == 3
    assert all(h["links"]["local"].startswith("https://cdn.example.com/common/Local/") for h in history)


def test_settings_change_domain(client):
    res = client.put("/api/settings", json={"main_domain": "images.mysite.com",
                                            "default_version": "OB57"})
    assert res.status_code == 200
    assert res.json()["effective_domain"] == "https://images.mysite.com"
    up = client.post("/api/upload",
                     files=[("files", ("a.png", make_image("PNG"), "image/png"))])
    links = up.json()["uploaded"][0]["links"]
    assert links["local"] == "https://images.mysite.com/common/Local/IND/config/a.png"
    assert links["csh"] == "https://images.mysite.com/common/OB57/CSH/a.png"


def test_upload_from_url(client, monkeypatch):
    import httpx
    import main as main_module

    png = make_image("PNG", (37, 99, 235))

    def handler(request):
        if str(request.url) == "https://images.example.com/old.png":
            return httpx.Response(302, headers={"Location": "https://images.example.com/Sunset.png"})
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(main_module, "_host_is_public", lambda host: True)
    monkeypatch.setattr(
        main_module.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler),
                                 follow_redirects=False))
    res = client.post("/api/upload-url",
                      json={"url": "https://images.example.com/old.png", "version": "OB56"})
    assert res.status_code == 200, res.text
    item = res.json()["uploaded"][0]
    assert item["filename"] == "Sunset.png" and item["source"] == "url"
    assert client.get("/common/Local/IND/config/Sunset.png").content == png
    assert client.get("/common/OB56/CSH/Sunset.png").content == png


def test_upload_from_url_rejects_private_host(client):
    res = client.post("/api/upload-url", json={"url": "http://127.0.0.1:8000/secret.png"})
    assert res.status_code == 400


def test_path_traversal_blocked(client):
    assert client.get("/common/Local/IND/config/..%2F..%2Fmain.py").status_code == 403
    assert client.get("/common/OB56/CSH/nope.png").status_code == 403


def test_missing_or_mistyped_link_shows_xml_access_denied(client):
    import re

    for path in ("/common/Local/IND/config/DoesNotExist.png",   # missing file
                 "/common/OB56/CSH/DoesNotExist.png",          # missing file, format 2
                 "/common/Local/IND/confg/Winterlands.png",    # wrong word in path
                 "/common/OB56/XXX/Winterlands.png",           # wrong word in path
                 "/totally-wrong-link"):                       # wrong path entirely
        res = client.get(path)
        assert res.status_code == 403, path
        assert res.headers["content-type"].startswith("application/xml")
        assert "<Code>AccessDenied</Code>" in res.text
        assert "<Message>Access Denied</Message>" in res.text
        request_id = re.search(r"<RequestId>([0-9A-F]{32})</RequestId>", res.text)
        host_id = re.search(r"<HostId>([A-Za-z0-9+/]{64})</HostId>", res.text)
        assert request_id and host_id, res.text

    # IDs are random: two requests must not share them.
    first = client.get("/common/OB56/CSH/nope.png").text
    second = client.get("/common/OB56/CSH/nope.png").text
    assert first != second


class FakeBlobStore:
    """In-memory stand-in with the same interface as BlobStore."""

    def __init__(self):
        self.objects = {}  # pathname -> (data, content_type)

    def put(self, pathname, data, content_type, overwrite=False, **kwargs):
        if pathname in self.objects and not overwrite:
            raise Exception("already exists")
        self.objects[pathname] = (data, content_type)
        return {"url": f"https://blob.example/{pathname}", "pathname": pathname}

    def list(self, prefix):
        return [{"pathname": p, "url": f"https://blob.example/{p}",
                 "size": len(d), "uploadedAt": "2026-12-27T00:00:00Z", "etag": "e1"}
                for p, (d, _c) in sorted(self.objects.items()) if p.startswith(prefix)]

    def delete(self, urls):
        for url in urls:
            self.objects.pop(url.replace("https://blob.example/", ""), None)

    def get_bytes(self, url, etag=""):
        return self.objects[url.replace("https://blob.example/", "")][0]


def test_blob_storage_mode(tmp_path):
    fake = FakeBlobStore()
    app = create_app(storage_dir=tmp_path / "up", db_path=tmp_path / "db.sqlite",
                     main_domain="https://leaksofff-img.vercel.app", blob_store=fake)
    c = TestClient(app)
    png = make_image("PNG")
    res = c.post("/api/upload", files=[("files", ("Winterlands.png", png, "image/png"))])
    assert res.status_code == 200, res.text
    assert "images/Winterlands.png" in fake.objects
    assert c.get("/common/Local/IND/config/Winterlands.png").content == png
    assert c.get("/common/OB56/CSH/Winterlands.png").content == png
    assert c.get("/common/OB56/CSH/nope.png").status_code == 403
    history = c.get("/api/images").json()["images"]
    assert [h["filename"] for h in history] == ["Winterlands.png"]
    assert history[0]["width"] == 64
    # duplicate gets renamed, settings persist in the blob index
    again = c.post("/api/upload", files=[("files", ("Winterlands.png", png, "image/png"))])
    assert again.json()["uploaded"][0]["filename"] == "Winterlands-1.png"
    c.put("/api/settings", json={"main_domain": "https://leaksofff-img.vercel.app",
                                 "default_version": "OB57"})
    assert c.get("/api/settings").json()["default_version"] == "OB57"
    assert c.delete("/api/images/Winterlands.png").status_code == 200
    assert c.get("/common/OB56/CSH/Winterlands.png").status_code == 403


def test_password_gate(tmp_path):
    app = create_app(storage_dir=tmp_path / "up", db_path=tmp_path / "db.sqlite",
                     site_password="2511", session_secret="test-secret")
    c = TestClient(app)
    # Without login: login page only, dashboard/APIs hidden.
    home = c.get("/")
    assert "Enter the password" in home.text
    assert "Upload images" not in home.text
    png = make_image("PNG")
    assert c.post("/api/upload", files=[("files", ("a.png", png, "image/png"))]).status_code == 401
    assert c.get("/api/images").status_code == 401
    assert c.get("/api/settings").status_code == 401
    # Wrong password rejected, correct one sets a 24h cookie.
    assert c.post("/api/login", json={"password": "0000"}).status_code == 401
    res = c.post("/api/login", json={"password": "2511"})
    assert res.status_code == 200
    assert "max-age=86400" in res.headers["set-cookie"].lower()
    assert "Upload images" in c.get("/").text
    up = c.post("/api/upload", files=[("files", ("a.png", png, "image/png"))])
    assert up.status_code == 200
    # Direct links stay public (no cookie needed).
    assert TestClient(app).get("/common/OB56/CSH/a.png").status_code == 200
    # Logout locks it again.
    c.post("/api/logout")
    assert "Enter the password" in c.get("/").text
