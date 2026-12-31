"""
Who may see what in Orthanc: signed-in users, and visitors with a share link.

Orthanc's authorization plugin reads who is asking in the HTTP headers listed in
orthanc.json, then asks auth-service what that identity may do. Two things have
to hold: nginx decides each of those headers itself, and auth-service believes a
group name only when it comes from the one nginx fills in. A share link opens
one study, whatever address it is used with.

Run:
    cd services/auth-service/sources
    python -m pytest tests/test_access_rules.py -v
"""

import io
import json
import re
import time
from pathlib import Path

import fakeredis
import pytest
import yaml
from fastapi.testclient import TestClient

import admin_module

try:
    import auth_service
except RuntimeError as err:  # /app/static, which only the image has
    pytest.skip(f"run it in the image, as CI does: {err}", allow_module_level=True)

REPO = Path(__file__).resolve().parents[4]
NGINX = REPO / "services" / "nginx"

STUDY = "1.2.826.0.1.3680043.8.498.1"
OTHER = "1.2.826.0.1.3680043.8.498.2"
TOKEN = "a-share-token"


# ============================================================================
# nginx: the identity Orthanc is given
# ============================================================================

def orthanc_setting(name):
    """A list from the Authorization section of orthanc.json.example."""
    text = (REPO / "orthanc.json.example").read_text(encoding="utf-8")
    return json.loads(re.search(rf'"{name}":\s*(\[[^\]]*\])', text).group(1))


def without_comments(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(re.sub(r"(^|\s)#.*$", "", line) for line in lines)


def routes_to_orthanc():
    """(name, body) of each nginx location relaying to Orthanc, includes inlined."""
    text = without_comments(NGINX / "nginx.ssl.conf")
    for start in re.finditer(r"\blocation\s+([^{;]+?)\s*\{", text):
        depth, end = 1, start.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[end], 0)
            end += 1
        body = re.sub(r"include\s+/etc/nginx/conf\.d/([\w.-]+);",
                      lambda m: without_comments(NGINX / "conf.d" / m.group(1)),
                      text[start.end():end - 1])
        if re.search(r"proxy_pass\s+http://orthanc\b", body):
            yield start.group(1), body


ROUTES = list(routes_to_orthanc())


def test_the_routes_to_orthanc_are_found():
    """Otherwise the test below would pass without checking anything."""
    names = " ".join(name for name, _ in ROUTES)
    assert len(ROUTES) >= 11
    for expected in ("/ui/", "/dicom-web", "@dicomweb_partage", "/wado", "studies", "api-upload"):
        assert expected in names


@pytest.mark.parametrize("name, body", ROUTES, ids=[name for name, _ in ROUTES])
def test_nginx_decides_every_identity_header(name, body):
    """A header nginx does not set goes through as the browser wrote it."""
    signed_in = "auth_request_set $groups" in body
    shared = "auth_request /_verify-share;" in body
    # The plugin adds the last two by itself, for its StandardConfigurations.
    for header in orthanc_setting("TokenHttpHeaders") + ["token", "Authorization"]:
        expected = '""'
        if signed_in and header == auth_service.GROUP_HEADER:
            # The administrators' group or none, where only they may read.
            expected = "$groupe_admin" if "metrics" in name else "$groups"
        if shared and header == "auth-token":
            expected = "$arg_token"
        values = re.findall(rf'proxy_set_header\s+{re.escape(header)}\s+("[^"]*"|\S+);', body, re.I)
        assert values == [expected], header


@pytest.mark.parametrize("groups, told", [
    ("admin", "admin"), ("doctor,admin", "admin"), ("pacs-admins", "pacs-admins"),  # ADMIN_GROUP
    ("doctor", ""), ("external", ""), ("external,team", ""), ("", ""),
])
def test_the_group_told_where_only_administrators_read(groups, told):
    lines = re.search(r"map \$groups \$groupe_admin \{(.*?)\}", without_comments(NGINX / "nginx.ssl.conf"), re.S).group(1)
    rules = re.findall(r'("[^"]*"|default)\s+("[^"]*"|\$groups);', lines)
    value = next((v for k, v in rules if k != "default" and re.search(k.strip('"~'), groups)), dict(rules)["default"])
    assert (groups if value == "$groups" else value.strip('"')) == told


def test_no_cache_keeps_images():
    """Cloudflare keeps what ends in .zip, unless told otherwise, and serves it to anyone."""
    text = without_comments(NGINX / "nginx.ssl.conf")
    assert ".zip" not in text
    archive = next(body for name, body in ROUTES if "/series/" in name)
    assert 'add_header Cache-Control "no-store" always;' in archive


def test_the_group_header_is_one_orthanc_reads():
    assert auth_service.GROUP_HEADER in orthanc_setting("TokenHttpHeaders")
    assert auth_service.GROUP_HEADER not in orthanc_setting("TokenGetParameters")


# ============================================================================
# Authelia: who reaches what, before auth-service is asked
# ============================================================================

RULES = yaml.safe_load(
    (REPO / "authelia-configuration.yml.example").read_text(encoding="utf-8")
)["access_control"]["rules"]


def authelia(group, address):
    """The policy of the first rule that matches, as Authelia applies them."""
    for rule in RULES:
        if rule.get("subject", f"group:{group}") != f"group:{group}":
            continue
        if any(re.search(r, address) for r in rule.get("resources", [""])):
            return rule["policy"]
    return "deny"


def test_every_access_rule_is_about_this_installation():
    """bootstrap.sh fills the domain in: a rule on another name protects nothing."""
    assert {rule["domain"] for rule in RULES} == {"${AUTHELIA_DOMAIN}"}


@pytest.mark.parametrize("address, allowed", [
    ("/ui/app/", ["admin", "doctor", "external"]),
    # Asked for by Explorer 2 to open a viewer, to download, to share.
    ("/auth/tokens/viewer-instant-link", ["admin", "doctor", "external"]),
    ("/auth/tokens/download-instant-link", ["admin", "doctor", "external"]),
    ("/auth/tokens/ohif-viewer-publication", ["admin", "doctor"]),
    ("/auth/tokens/volview-viewer-publication", ["admin", "doctor"]),
    # The list of shares, the panel, Orthanc's metrics.
    ("/auth/tokens", ["admin"]),
    ("/auth/tokens?a=viewer-instant-link", ["admin"]),
    ("/auth/tokens/manage", ["admin"]),
    ("/auth/tokens/expired", ["admin"]),
    ("/auth/tokens/stats?type=a-publication", ["admin"]),
    ("/auth/admin", ["admin"]),
    ("/api/admin/users", ["admin"]),
    ("/tools/metrics-prometheus", ["admin"]),
    ("/tools/metrics-prometheus?a=1", ["admin"]),
])
def test_authelia_lets_each_group_do_its_work(address, allowed):
    groups = ["admin", "doctor", "external"]
    assert [g for g in groups if authelia(g, address) == "one_factor"] == allowed
    # "bypass" would let anyone in, without an account.
    assert all(authelia(g, address) == "deny" for g in groups if g not in allowed)


# ============================================================================
# auth-service: what an identity is worth
# ============================================================================

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth_service, "redis_client",
                        fakeredis.FakeStrictRedis(decode_responses=True))
    auth_service.store_token(TOKEN, {
        "type": "ohif-viewer-publication", "expires_at": time.time() + 3600,
        "max_uses": 50, "current_uses": 0,
        "resources": [{"DicomUid": STUDY, "OrthancId": "a", "Level": "study"}]})
    client = TestClient(auth_service.app)
    client.auth = next(iter(auth_service.VALID_USERS.items()))
    return client


def permissions(client, key, value):
    """What the plugin is told a visitor may do."""
    r = client.post("/user/get-profile", json={"token-key": key, "token-value": value})
    assert r.status_code == 200, r.text
    return r.json()["permissions"]


def may_read(client, key, value, study):
    r = client.post("/tokens/validate", json={
        "token-key": key, "token-value": value, "method": "get", "level": "study",
        "dicom-uid": study, "orthanc-id": "", "uri": f"/dicom-web/studies/{study}"})
    assert r.status_code == 200, r.text
    return r.json()["granted"]


@pytest.mark.parametrize("group, right, not_right", [
    ("admin", "admin-permissions", None),
    ("doctor", "share", "admin-permissions"),
    ("external", "view", "share"),
    # Several groups: the highest one counts.
    ("doctor,admin", "admin-permissions", None),
    ("external,doctor", "share", "admin-permissions"),
])
def test_signed_in_users_have_the_rights_of_their_group(client, group, right, not_right):
    # The plugin sends the header's name as orthanc.json spells it.
    for key in ("Remote-User", "remote-user"):
        rights = permissions(client, key, group)
        assert right in rights and not_right not in rights
        assert may_read(client, key, group, STUDY)


@pytest.mark.parametrize("key", ["auth-token", "X-Auth-User", "Authorization", "token", "", None])
@pytest.mark.parametrize("group", ["admin", "doctor", "external", "Bearer admin", "admin-token"])
def test_a_group_name_counts_only_in_the_header_nginx_fills(client, key, group):
    assert permissions(client, key, group) == ["upload"]
    assert not may_read(client, key, group, STUDY)


@pytest.mark.parametrize("group", ["administratif", "non-admin", "doctors", "Admin", ""])
def test_group_names_are_compared_whole(client, group):
    assert permissions(client, "Remote-User", group) == ["upload"]
    assert not may_read(client, "Remote-User", group, STUDY)


@pytest.mark.parametrize("key, prefix", [
    ("auth-token", ""), ("token", ""), ("Authorization", "Bearer ")])
def test_a_share_token_reads_its_study_and_nothing_else(client, key, prefix):
    assert permissions(client, key, prefix + TOKEN) == ["view", "download"]
    assert may_read(client, key, prefix + TOKEN, STUDY)
    assert not may_read(client, key, prefix + TOKEN, OTHER)


def test_nobody_in_particular_may_only_upload(client):
    """/api-upload/ relies on it: scripted imports have no session."""
    r = client.post("/user/get-profile", json={"server-id": None})
    assert r.json()["permissions"] == ["upload"] and r.json()["authorized-labels"] == []


def test_the_services_own_identity_has_administrator_rights(client):
    """The panel reloads Orthanc, auth-service looks up patients and series."""
    (key, value), = admin_module.ORTHANC_AUTH_HEADERS.items()
    assert key == auth_service.GROUP_HEADER
    assert "admin-permissions" in permissions(client, key, value)
    assert "admin-permissions" in permissions(
        client, auth_service.GROUP_HEADER, auth_service.ORTHANC_INTERNAL_TOKEN)


@pytest.mark.parametrize("call, group", [
    (lambda: auth_service._orthanc_get("/x"), auth_service.ADMIN_GROUP),
    (lambda: auth_service._orthanc_post("/x", "y"), auth_service.ADMIN_GROUP),
    (lambda: auth_service._orthanc_json_au_nom_de("/x", "doctor"), "doctor"),
    (lambda: auth_service._archive_serie_au_nom_de("x", "doctor", io.BytesIO()), "doctor"),
], ids=["read", "search", "read for a user", "series archive for a user"])
def test_every_call_to_orthanc_says_who_is_asking(monkeypatch, call, group):
    """Without it Orthanc refuses, and patient names or VolView shares go missing."""
    sent = []

    def orthanc(request, timeout=None):
        sent.append({name.lower(): value for name, value in request.header_items()})
        return io.BytesIO(b'{"MainDicomTags": {"Modality": "MR"}}')

    monkeypatch.setattr(auth_service.urllib.request, "urlopen", orthanc)
    call()
    assert sent
    for headers in sent:
        assert headers[auth_service.GROUP_HEADER.lower()] == group


@pytest.mark.parametrize("groups, answer", [
    ("pacs-admins", 200), ("staff,doctor", 200), ("admin", 403), ("external", 403), ("nondoctor", 403)])
def test_administrators_and_doctors_may_share(client, monkeypatch, groups, answer):
    """Administrators are the group ADMIN_GROUP names, whatever its name."""
    monkeypatch.setattr(auth_service, "ADMIN_GROUP", "pacs-admins")
    r = client.put("/tokens/ohif-viewer-publication",
                   json={"Resources": [{"DicomUid": STUDY, "OrthancId": "a", "Level": "study"}]},
                   headers={"Remote-User": "j.dupont", "Remote-Groups": groups})
    assert r.status_code == answer, r.text


# ============================================================================
# Share links: one study, whatever the address
# ============================================================================

def share_answer(client, address, token=f"token={TOKEN}"):
    """What nginx gets when it asks whether a share link covers this address."""
    address = address.format(study=STUDY, other=OTHER)
    address += ("&" if "?" in address else "?") + token
    return client.get("/api/internal/verify-share",
                      headers={"X-Original-URI": address}).status_code


@pytest.mark.parametrize("address", [
    # What OHIF asks for when it opens a share.
    "/dicom-web/studies?limit=101&offset=0&fuzzymatching=false"
    "&includefield=00081030%2C00080060&StudyInstanceUID={study}",
    "/dicom-web/studies?0020000D={study}",
    "/dicom-web/studies/{study}/series?includefield=0008103E%2C00080021",
    "/dicom-web/studies/{study}/metadata",
    "/dicom-web/studies/{study}/series/1.2.3/metadata",
    "/dicom-web/studies/{study}/series/1.2.3/instances/1.2.3.4/frames/1",
    "/dicom-web/studies/{study}/series/1.2.3/instances/1.2.3.4/frames/1,2",
    "/dicom-web/studies/{study}/series/1.2.3/instances/1.2.3.4/rendered?quality=50",
    "/dicom-web/studies/{study}/series/1.2.3/thumbnail?accept=image%2Fjpeg",
    "/dicom-web/studies/{study}/series/1.2.3/instances/1.2.3.4/bulk/00420011",
    "/wado?requestType=WADO&studyUID={study}&seriesUID=1.2.3&objectUID=1.2.3.4"
    "&contentType=application/dicom&transferSyntax=*",
])
def test_a_share_opens_its_study(client, address):
    assert share_answer(client, address) == 204


@pytest.mark.parametrize("address", [
    # No study named, or another one.
    "/dicom-web/studies",
    "/dicom-web/studies/",
    "/dicom-web/studies?limit=101",
    "/dicom-web/studies?StudyInstanceUID=",
    "/dicom-web/studies?StudyInstanceUID={other}",
    "/dicom-web/studies/{other}/series",
    "/dicom-web/series?StudyInstanceUID={study}",
    "/dicom-web/servers",
    "/wado?requestType=WADO&objectUID=1.2.3.4",
    "/wado?requestType=WADO&studyUID={other}&objectUID=1.2.3.4",
    "/wado?requestType=WADO&StudyInstanceUID={study}&objectUID=1.2.3.4",
    "/studies/{study}",
    # The shared study, with something else next to it.
    "/dicom-web/studies?StudyInstanceUID={study}&StudyInstanceUID={other}",
    "/dicom-web/studies?StudyInstanceUID={study}&0020000D={other}",
    "/dicom-web/studies?StudyInstanceUID={study}&0020000d=*",
    "/dicom-web/studies?StudyInstanceUID={study}&StudyInstanceUID=",
    "/dicom-web/studies?StudyInstanceUID={study}%2C{other}",
    "/dicom-web/studies?StudyInstanceUID={study}*",
    "/dicom-web/studies/{study}/series?StudyInstanceUID={other}",
    "/wado?requestType=WADO&studyUID={study}&studyUID={other}&objectUID=1.2.3.4",
    # A parameter written in a way Orthanc ignores, or reads as another one.
    "/dicom-web/studies?studyinstanceuid={study}",
    "/dicom-web/studies?0020%2C000D={study}",
    "/dicom-web/studies?StudyInstanceUID={study}&0020%2C000D={other}",
    "/dicom-web/studies?StudyInstanceUID={study}&0020-000D={other}",
    "/dicom-web/studies?StudyInstanceUID={study}&StudyInstanceUID%00={other}",
    # "#" ends an address for some readers and not for others.
    "/dicom-web/studies?limit=101#&StudyInstanceUID={study}",
    "/wado?requestType=WADO#&studyUID={study}&objectUID=1.2.3.4",
    # A path that is not in its plain form.
    "/dicom-web/studies/{study}/..",
    "/dicom-web/studies/{study}/../{other}/series",
    "/dicom-web/studies/{study}/%2E%2E/{other}/series",
    "/dicom-web/studies/{study}/./series",
    "/dicom-web/studies//{study}/series",
    "/dicom-web/studies/{study}//series",
    "/dicom-web/studies/{study};a/series",
    "/dicom-web/studies/{study}/series#",
    "/dicom-web//studies/{study}/series",
    "//dicom-web/studies/{study}/series",
    "/dicom-web/../dicom-web/studies/{study}/series",
])
def test_a_share_opens_nothing_but_its_study(client, address):
    assert share_answer(client, address) == 403


@pytest.mark.parametrize("token, answer", [
    (f"token={TOKEN}", 204),
    ("token=unknown", 403),
    ("token=", 403),
    ("", 403),
    # One token: the one checked here must be the one Orthanc is given.
    (f"token={TOKEN}&token=unknown", 403),
    (f"token=unknown&token={TOKEN}", 403),
    (f"TOKEN=unknown&token={TOKEN}", 403),
])
def test_a_share_needs_its_token(client, token, answer):
    assert share_answer(client, "/dicom-web/studies/{study}/series", token) == answer


def test_an_expired_share_opens_nothing(client):
    late = auth_service.get_token(TOKEN) | {"expires_at": time.time() - 1}
    auth_service.redis_client.set(f"token:{TOKEN}", json.dumps(late))
    assert share_answer(client, "/dicom-web/studies/{study}/series") == 403


INSTANT_LINKS = ["viewer-instant-link", "download-instant-link", "meddream-instant-link"]


def ask_for_a_token(client, kind, groups, duration=200):
    """What Explorer 2 sends, with the headers nginx adds."""
    return client.put(f"/tokens/{kind}",
                      json={"ValidityDuration": duration,
                            "Resources": [{"DicomUid": STUDY, "OrthancId": "a", "Level": "study"}]},
                      headers={"Remote-User": "j.dupont", "Remote-Groups": groups})


@pytest.mark.parametrize("kind", INSTANT_LINKS)
@pytest.mark.parametrize("groups, answer", [
    ("admin", 200), ("doctor", 200), ("external", 200), ("staff,external", 200),
    ("staff", 403), ("nonexternal", 403)])
def test_every_account_may_open_and_download(client, kind, groups, answer):
    """Explorer 2 asks for one of these tokens before it opens a viewer or a ZIP."""
    assert ask_for_a_token(client, kind, groups).status_code == answer


@pytest.mark.parametrize("groups, duration, lasts", [
    ("external", 200, 200),
    ("external", 0, 3600),  # 0: no limit
    ("external", 30 * 86400, 3600),
    ("doctor", 30 * 86400, 30 * 86400),
])
def test_an_account_that_may_not_share_gets_a_short_token(client, groups, duration, lasts):
    r = ask_for_a_token(client, "viewer-instant-link", groups, duration)
    token = auth_service.get_token(r.json()["Token"])
    assert token["expires_at"] - time.time() == pytest.approx(lasts, abs=5)
