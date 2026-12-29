"""
What auth-service hands out for people to open: share links, and the archive
VolView loads for a signed-in user.

auth_service is imported whole, as the container runs it, with fakeredis behind
it. Orthanc is replaced by plain functions: nothing goes out on the network.

Run:
    cd services/auth-service/sources
    python -m pytest tests/test_links_and_archives.py -v
"""

import io
import zipfile

import fakeredis
import pytest
from fastapi.testclient import TestClient

import admin_module

try:
    import auth_service
except RuntimeError as err:  # /app/static, which only the image has
    pytest.skip(f"run it in the image, as CI does: {err}", allow_module_level=True)

STUDY_UID = "1.2.826.0.1.3680043.8.498.1"


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """The .env mounted in the container. Returns the function that writes it."""
    path = tmp_path / ".env"
    monkeypatch.setattr(admin_module, "ENV_FILE", path)
    # What the compose file of 1.2.9 passed, and links must no longer follow.
    monkeypatch.setenv("HTTPS_PORT", "30443")
    return lambda text: path.write_text(text, encoding="utf-8")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth_service, "redis_client",
                        fakeredis.FakeStrictRedis(decode_responses=True))
    return TestClient(auth_service.app)


def share(client, host):
    """Create a share as Orthanc Explorer 2 does, with the headers nginx sets."""
    r = client.put(
        "/tokens/ohif-viewer-publication",
        json={"Id": "test", "ValidityDuration": 3600,
              "Resources": [{"DicomUid": STUDY_UID, "OrthancId": "a", "Level": "study"}]},
        headers={"Host": host, "X-Forwarded-Proto": "https",
                 "Remote-User": "j.dupont", "Remote-Groups": "doctor"},
    )
    assert r.status_code == 200, r.text
    return r.json()["Url"]


# ============================================================================
# Share links
# ============================================================================

@pytest.mark.parametrize("env, host, address", [
    # A Cloudflare tunnel or a reverse proxy: visitors come in on 443, the
    # machine still publishes 30443.
    ("PUBLIC_URL=https://pacs.example.org\nHTTPS_PORT=30443\n",
     "pacs.example.org", "https://pacs.example.org"),
    # A local install: the port belongs to the address.
    ("PUBLIC_URL=https://pacs.localhost:30443\nHTTPS_PORT=30443\n",
     "pacs.localhost", "https://pacs.localhost:30443"),
    # 443 written out changes nothing.
    ("PUBLIC_URL=https://pacs.example.org:443\n",
     "pacs.example.org", "https://pacs.example.org"),
    # No PUBLIC_URL, or one that makes no sense: the host alone.
    ("DOMAIN=pacs.example.org\n", "pacs.example.org", "https://pacs.example.org"),
    ("PUBLIC_URL=https://pacs.example.org:port\n",
     "pacs.example.org", "https://pacs.example.org"),
])
def test_share_link_is_on_the_public_address(client, env_file, env, host, address):
    env_file(env)
    assert share(client, host).startswith(f"{address}/share/?token=")


def test_share_link_without_the_env_file(client, env_file):
    """An older compose file does not mount .env."""
    assert share(client, "pacs.example.org").startswith("https://pacs.example.org/share/?token=")


@pytest.mark.parametrize("public, host", [
    ("https://pacs.example.org", "pacs.example.org"),
    ("https://pacs.localhost:30443", "pacs.localhost"),
])
def test_opening_a_share_stays_on_the_public_address(client, env_file, public, host):
    env_file(f"PUBLIC_URL={public}\nHTTPS_PORT=30443\n")
    token = share(client, host).split("token=")[1]
    page = client.get("/share/", params={"token": token},
                      headers={"Host": host, "X-Forwarded-Proto": "https"})
    assert page.status_code == 200
    assert f"{public}/ohif/viewer?StudyInstanceUIDs={STUDY_UID}" in page.text


# ============================================================================
# The archive VolView loads
# ============================================================================

@pytest.fixture
def orthanc(monkeypatch):
    """A study mixing images and series without pixels. Returns the reads made."""
    series = {"ct": "CT", "mr": "MR", "sr": "SR", "ko": "KO", "pr": "PR",
              "rs": "RTSTRUCT", "rp": "RTPLAN", "rd": "RTDOSE"}
    reads = []

    def read(path, group):
        reads.append((path, group))
        if path == "/studies/study":
            return {"Series": list(series)}
        return {"MainDicomTags": {"Modality": series[path.rsplit("/", 1)[1]]}}

    def archive(series_id, group, destination):
        reads.append((f"/series/{series_id}/archive", group))
        with zipfile.ZipFile(destination, "w") as z:
            z.writestr("image.dcm", b"DICM")

    monkeypatch.setattr(auth_service, "_orthanc_json_au_nom_de", read)
    monkeypatch.setattr(auth_service, "_archive_serie_au_nom_de", archive)
    return reads


def test_volview_archive_holds_the_image_series_only(client, orthanc):
    r = client.get("/api/images/studies/study/archive", headers={"Remote-Groups": "doctor"})
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert sorted(names) == ["ct/image.dcm", "mr/image.dcm"]
    # Orthanc applies the user's own rights: every read carries their group.
    assert {group for _, group in orthanc} == {"doctor"}


@pytest.mark.parametrize("headers", [{}, {"Remote-Groups": "nondoctor"}])
def test_volview_archive_refuses_a_request_without_a_group(client, orthanc, headers):
    r = client.get("/api/images/studies/study/archive", headers=headers)
    assert r.status_code == 403
    assert orthanc == []
