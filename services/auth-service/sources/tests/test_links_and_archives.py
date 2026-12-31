"""
What auth-service hands out for people to open: share links, and the archive
VolView loads for a signed-in user.

auth_service is imported whole, as the container runs it, with fakeredis behind
it. Orthanc is replaced by plain functions: nothing goes out on the network.

Run:
    cd services/auth-service/sources
    python -m pytest tests/test_links_and_archives.py -v
"""

import html
import http.client
import io
import json
import re
import time
import urllib.error
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import fakeredis
import pytest
from fastapi.testclient import TestClient

import admin_module

try:
    import auth_service
except RuntimeError as err:  # /app/static, which only the image has
    pytest.skip(f"run it in the image, as CI does: {err}", allow_module_level=True)

STUDY_UID = "1.2.826.0.1.3680043.8.498.1"
NGINX = Path(__file__).resolve().parents[4] / "services" / "nginx" / "nginx.ssl.conf"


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


def share(client, host, viewer="ohif"):
    """Create a share as Orthanc Explorer 2 does, with the headers nginx sets."""
    r = client.put(
        f"/tokens/{viewer}-viewer-publication",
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


def nginx_asks_for_no_account(address):
    """Does VolView's page open at this address without signing in?"""
    condition = re.search(r'if \(\$arg_urls ~\* "([^"]+)"\) \{\s*return 418;',
                          NGINX.read_text(encoding="utf-8")).group(1)
    url = urlsplit(address)
    assert url.path == "/volview/index.html"
    # $arg_urls is the parameter as written, still encoded.
    urls = next(p[len("urls="):] for p in url.query.split("&") if p.startswith("urls="))
    return re.search(condition, urls, re.IGNORECASE) is not None


def test_a_volview_share_opens_without_an_account(client, env_file):
    """nginx knows it by its address: whoever receives it used to be asked to sign in."""
    env_file("PUBLIC_URL=https://pacs.example.org\n")
    token = share(client, "pacs.example.org", "volview").split("token=")[1]
    page = client.get("/share/", params={"token": token},
                      headers={"Host": "pacs.example.org", "X-Forwarded-Proto": "https"})
    address = html.unescape(re.search(r'href="([^"]*/volview/[^"]*)"', page.text).group(1))
    assert address.startswith("https://pacs.example.org/volview/index.html?") and token in address
    assert nginx_asks_for_no_account(address)
    for signed_in in ("[../studies/a/archive/volview]", "[../studies/a/archive]", "[../series/a/archive]",
                      "[../studies/a/archive?x=../share/archive?token=1]", "[https://example.org/share/archive?token=1]"):
        assert not nginx_asks_for_no_account(f"https://pacs.example.org/volview/index.html?urls={signed_in}")


@pytest.mark.parametrize("viewer", ["ohif", "stone", "meddream"])
def test_the_other_shares_open_in_ohif(client, env_file, viewer):
    """Explorer 2 creates "stone" ones by default, and Stone needs an account."""
    env_file("PUBLIC_URL=https://pacs.example.org\n")
    token = share(client, "pacs.example.org", viewer).split("token=")[1]
    page = client.get("/share/", params={"token": token},
                      headers={"Host": "pacs.example.org", "X-Forwarded-Proto": "https"})
    address = html.unescape(re.search(r'href="([^"]*StudyInstanceUIDs[^"]*)"', page.text).group(1))
    # app-config.js adds the token to OHIF's requests when it sees _cb.
    assert address.startswith(f"https://pacs.example.org/ohif/viewer?StudyInstanceUIDs={STUDY_UID}&token={token}&_cb=")


# ============================================================================
# The archive VolView loads
# ============================================================================

IMAGE, SCAN, ECG, PDF = (f"1.2.840.10008.5.1.4.1.1.{n}" for n in ("4", "7", "9.1.1", "104.1"))
RAW, SEGMENTATION, REGISTRATION = (f"1.2.840.10008.5.1.4.1.1.{n}" for n in ("66", "66.4", "66.1"))
OTHER_UID = "1.2.826.0.1.3680043.8.498.2"


class Orthanc:
    """Stands in for Orthanc: two studies, and the list of who asked for what."""

    STUDIES = {"study": STUDY_UID, "other": OTHER_UID}
    # series: (study, modality, SOP class of each object)
    SERIES = {
        "ct": ("study", "CT", [IMAGE]), "mr": ("study", "MR", [IMAGE, IMAGE]),
        "sr": ("study", "SR", []), "ko": ("study", "KO", []), "pr": ("study", "PR", []),
        "rs": ("study", "RTSTRUCT", []), "rp": ("study", "RTPLAN", []), "rd": ("study", "RTDOSE", []),
        # A PDF goes by several modalities, which a scanned page shares.
        "pdf": ("study", "DOC", [PDF]), "report": ("study", "OT", [PDF]), "page": ("study", "OT", [SCAN]),
        "ecg": ("study", "ECG", [ECG]), "reg": ("study", "REG", [REGISTRATION]),
        "raw": ("study", "MR", [RAW, RAW]), "seg": ("study", "SEG", [SEGMENTATION]),
        # Images that come after an object without one, and an object of unknown class.
        "mixed": ("study", "MR", [RAW, IMAGE]), "unknown": ("study", "XC", [None]),
        "us": ("other", "US", [IMAGE]),
    }
    IMAGES = ["ct", "mixed", "mr", "page", "seg", "unknown"]  # of "study"

    def __init__(self):
        self.groups = set()
        self.failures = {}  # path -> what happens there
        self.unreadable = set()  # objects whose file is lost

    def answer(self, path, body):
        if path in self.failures:
            raise self.failures[path]
        kind, name, *rest = path.split("?")[0].strip("/").split("/")
        if kind == "tools" and name == "lookup":
            # Everything that has this UID, as Orthanc does.
            uid = body.decode()
            return ([{"Type": "Study", "ID": s} for s, u in self.STUDIES.items() if u == uid]
                    + [{"Type": "Series", "ID": s} for s in self.SERIES if uid == f"uid-{s}"])
        if kind == "studies" and name in self.STUDIES and not rest:
            return {"Series": [s for s, (study, *_) in self.SERIES.items() if study == name]}
        if kind == "series" and name in self.SERIES:
            _, modality, classes = self.SERIES[name]
            if not rest:
                return {"MainDicomTags": {"Modality": modality},
                        "Instances": [f"{name}-{n}" for n in range(len(classes))]}
            if rest == ["archive"]:
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as z:
                    for n in range(len(classes)):
                        if f"{name}-{n}" not in self.unreadable:
                            z.writestr(f"{n}.dcm", b"DICM")
                return archive.getvalue()
        if kind == "instances" and rest == ["metadata"]:
            series, _, number = name.rpartition("-")
            sop_class = self.SERIES[series][2][int(number)]
            return {"SopClassUid": sop_class} if sop_class else {}
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)

    def urlopen(self, request, timeout=None):
        headers = {name.lower(): value for name, value in request.header_items()}
        self.groups.add(headers.get(auth_service.GROUP_HEADER.lower()))
        content = self.answer(request.full_url.removeprefix(auth_service.ORTHANC_API_URL), request.data)
        return io.BytesIO(content if isinstance(content, bytes) else json.dumps(content).encode())


@pytest.fixture
def orthanc(monkeypatch):
    fake = Orthanc()
    monkeypatch.setattr(auth_service.urllib.request, "urlopen", fake.urlopen)
    return fake


def series_in(r):
    assert r.status_code == 200, r.text
    return sorted({name.split("/")[0] for name in zipfile.ZipFile(io.BytesIO(r.content)).namelist()})


def test_volview_archive_holds_the_image_series_only(client, orthanc):
    r = client.get("/api/images/studies/study/archive", headers={"Remote-Groups": "doctor"})
    assert series_in(r) == orthanc.IMAGES
    # Orthanc applies the user's own rights: every read carries their group.
    assert orthanc.groups == {"doctor"}


@pytest.mark.parametrize("headers", [{}, {"Remote-Groups": "nondoctor"}])
def test_volview_archive_refuses_a_request_without_a_group(client, orthanc, headers):
    r = client.get("/api/images/studies/study/archive", headers=headers)
    assert r.status_code == 403
    assert orthanc.groups == set()


def test_volview_archive_of_an_unknown_study(client, orthanc):
    r = client.get("/api/images/studies/nothing/archive", headers={"Remote-Groups": "doctor"})
    assert r.status_code == 404


def shared(client, *resources):
    """The archive VolView loads from a share link covering these resources."""
    auth_service.store_token("a-token", {
        "token_type": "volview-viewer-publication", "expires_at": time.time() + 3600,
        "resources": [{"DicomUid": uid, "OrthancId": "", "Level": level} for uid, level in resources]})
    return client.get("/share/archive", params={"token": "a-token"})


def test_volview_share_of_a_study_opens_its_images(client, orthanc):
    """The only level Explorer 2 shares at."""
    assert series_in(shared(client, (STUDY_UID, "study"))) == orthanc.IMAGES
    # No account here: auth-service reads for the visitor.
    assert orthanc.groups == {auth_service.ADMIN_GROUP}


def test_volview_share_of_several_studies_opens_them_all(client, orthanc):
    r = shared(client, (STUDY_UID, "study"), (OTHER_UID, "study"), (STUDY_UID, "study"))
    assert series_in(r) == sorted(orthanc.IMAGES + ["us"])


def test_volview_share_of_a_series_opens_that_series(client, orthanc):
    assert series_in(shared(client, ("uid-ct", "series"))) == ["ct"]


@pytest.mark.parametrize("resources", [
    [], [("", "study")], [("1.2.3", "study")],
    [("uid-pdf", "series")],  # nothing to show
    [("uid-ct", "study")], [(STUDY_UID, "series")],  # the UID of something else
    [(STUDY_UID, "patient")], [(STUDY_UID, "system")],
])
def test_volview_share_opens_nothing_else(client, orthanc, resources):
    assert shared(client, *resources).status_code == 404


def http_error(status):
    return urllib.error.HTTPError("", status, "", {}, None)


def archives(client):
    """The same study, for someone signed in and for a share."""
    return (client.get("/api/images/studies/study/archive", headers={"Remote-Groups": "doctor"}),
            shared(client, (STUDY_UID, "study")))


@pytest.mark.parametrize("path", ["/series/ct", "/series/ct/archive"])
@pytest.mark.parametrize("failure, status", [
    (http_error(404), 200),  # deleted since
    # Whoever reads a study reads its series: a refusal is a failure too.
    (http_error(403), 502), (http_error(500), 502), (http_error(503), 502),
    (TimeoutError(), 502), (ConnectionResetError(), 502), (urllib.error.URLError("refused"), 502),
    (http.client.IncompleteRead(b""), 502), (ValueError(), 502),
], ids=repr)
def test_volview_archive_is_whole_or_is_an_error(client, orthanc, path, failure, status):
    """An exam with a series missing looks complete to whoever reads it."""
    orthanc.failures[path] = failure
    for r in archives(client):
        assert r.status_code == status
        if status == 200:
            assert series_in(r) == [s for s in orthanc.IMAGES if s != "ct"]


@pytest.mark.parametrize("lost", ["mr-1", "ct-0"])  # one image of a series, a whole series
def test_volview_archive_with_a_lost_image_is_an_error(client, orthanc, lost):
    """Orthanc answers 200 all the same, with a ZIP that lacks it (measured on 26.11.1)."""
    orthanc.unreadable.add(lost)
    assert [r.status_code for r in archives(client)] == [502, 502]


@pytest.mark.parametrize("path", ["/tools/lookup", "/studies/other"])
def test_volview_share_is_whole_or_is_an_error(client, orthanc, path):
    orthanc.failures[path] = TimeoutError()
    assert shared(client, (STUDY_UID, "study"), (OTHER_UID, "study")).status_code == 502


def test_volview_share_needs_a_token_in_force(client, orthanc):
    assert client.get("/share/archive").status_code == 403
    assert client.get("/share/archive", params={"token": "anything"}).status_code == 403
    assert shared(client, (STUDY_UID, "study")).status_code == 200
    # Expired, and not deleted by Redis yet.
    token = {**auth_service.get_token("a-token"), "expires_at": time.time() - 1}
    auth_service.redis_client.set("token:a-token", json.dumps(token))
    assert client.get("/share/archive", params={"token": "a-token"}).status_code == 403


def test_health_gives_the_version_in_service(client, monkeypatch):
    monkeypatch.setattr(auth_service, "IMAGE_VERSION", "1.2.3")
    assert client.get("/health").json()["version"] == "1.2.3"
