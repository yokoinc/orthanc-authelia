"""End-to-end run of a fresh installation, in Chromium.

Setup wizard -> Authelia sign-in -> admin panel (every tab, a write, per-browser
language) -> DICOM upload -> DICOMweb query and frame -> OHIF viewer -> study ZIP
and VolView -> the same for a doctor and an external account -> Orthanc Explorer 2
menu -> share page and links -> the links opened without an account. Prints one
line per check and exits non-zero if any failed.

Run by tests/e2e/run.sh inside the Playwright image, network host:
    python browser.py            (E2E_URL defaults to https://pacs.localhost:30443)
"""
import io
import os
import re
import secrets
import string
import sys
import zipfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import (EncapsulatedPDFStorage, ExplicitVRLittleEndian, KeyObjectSelectionDocumentStorage,
                         SecondaryCaptureImageStorage, generate_uid)

URL = os.environ.get("E2E_URL", "https://pacs.localhost:30443")
PASSWORD = os.environ.get("E2E_PASSWORD") or "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))
EMAIL = os.environ.get("E2E_EMAIL", "admin-e2e@example.org")
USERS_TAB = {"fr": "Utilisateurs", "en": "Users"}
MENU = {"fr": ("Partages", "Administration", "Déconnexion"), "en": ("Shares", "Administration", "Sign out")}
SHARES_TITLE = {"fr": "Partages", "en": "Shares"}
UNKNOWN_ACCOUNT = {"fr": "Compte inconnu.", "en": "Unknown account."}

failures = 0


def check(name, condition, extra=""):
    global failures
    failures += 0 if condition else 1
    print(f"  {'OK  ' if condition else 'FAIL'} {name} {extra}".rstrip(), flush=True)
    if not condition and os.environ.get("GITHUB_ACTIONS"):
        # Public on GitHub, unlike the job log.
        print(f"::error title=e2e check failed::{name} {extra}".replace("\n", " ")[:900], flush=True)


def dicom_bytes():
    """A small, valid Secondary Capture image: 64x64, 8 bits, a gradient."""
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = generate_uid(), generate_uid()
    ds.PatientName, ds.PatientID = "E2E^Test", "E2E0001"
    ds.StudyDate, ds.Modality, ds.StudyDescription = "20260919", "OT", "End-to-end test"
    ds.SeriesNumber, ds.InstanceNumber = 1, 1
    ds.Rows = ds.Columns = 64
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 8
    ds.HighBit, ds.PixelRepresentation = 7, 0
    ds.PixelData = bytes((x * 4) % 256 for x in range(64 * 64))
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue(), ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.SOPInstanceUID


def document_bytes(study, sop_class, modality, number):
    """A document in the same study: a series without pixels."""
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID = sop_class
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study, generate_uid()
    ds.PatientName, ds.PatientID = "E2E^Test", "E2E0001"
    ds.StudyDate, ds.Modality, ds.StudyDescription = "20260919", modality, "End-to-end test"
    ds.SeriesNumber, ds.InstanceNumber = number, 1
    if sop_class == EncapsulatedPDFStorage:
        ds.MIMETypeOfEncapsulatedDocument = "application/pdf"
        ds.EncapsulatedDocument = b"%PDF-1.4\n%%EOF\n "
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


def new_token(page, kind, study, orthanc_study):
    """What Orthanc Explorer 2 asks for before it opens, downloads or shares."""
    r = page.request.put(f"{URL}/auth/tokens/{kind}", data={
        "Id": "e2e", "ValidityDuration": 3600,
        "Resources": [{"DicomUid": study, "OrthancId": orthanc_study, "Level": "study"}]})
    return r.json() if r.ok else {"Token": f"HTTP {r.status}", "Url": f"HTTP {r.status}"}


def explorer2_link(orthanc_study, token):
    """Where Orthanc Explorer 2 sends someone who clicks on "Open in VolView"."""
    return (f"{URL}/volview/index.html?names=[archive.zip]"
            f"&urls=[../studies/{orthanc_study}/archive]&token={token}")


def volview_loads(tab, address, email=None):
    """Open VolView, signing in on the way if an account is given.

    Returns the status and the address of the archive it goes and loads.
    """
    try:
        with tab.expect_response(lambda r: urlsplit(r.url).path.endswith(("/archive/volview", "/share/archive")),
                                 timeout=60000) as loaded:
            tab.goto(address, wait_until="commit")  # a share redirects at once
            if email:
                sign_in(tab, email)
        return f"{loaded.value.status} {urlsplit(loaded.value.url).path}"
    except Exception as err:  # noqa: BLE001 -- reported as a failed check
        return str(err)[:200]


def ohif_draws(tab, study, instance):
    """Open OHIF as Explorer 2 does, with a token that has run out.

    It lasts 200 seconds and reading a study takes longer: the session has to be
    enough. Returns what went wrong, nothing if all is well.
    """
    refused = []
    tab.on("response", lambda r: refused.append(f"{r.status} {urlsplit(r.url).path}") if r.status in (401, 403) else None)
    try:
        # The canvas is there before the image is: wait for that one too.
        with tab.expect_response(lambda r: f"/instances/{instance}/frames/" in r.url, timeout=60000) as image:
            tab.goto(f"{URL}/ohif/viewer?StudyInstanceUIDs={study}&token=expired")
        if image.value.status != 200:
            refused.append(f"image: HTTP {image.value.status}")
        tab.wait_for_selector("canvas", timeout=45000)
        tab.wait_for_timeout(3000)
    except Exception as err:  # noqa: BLE001 -- reported as a failed check
        refused.append(str(err)[:200])
    return " ".join(refused)


def reads(tab, path):
    """Does this account get what is at this address? A refusal is a web page."""
    r = tab.request.get(URL + path)
    return r.status == 200 and not r.headers.get("content-type", "").startswith("text/html")


def files_in_zip(response):
    """Number of files in the ZIP a request returned, 0 when it is not one."""
    try:
        with zipfile.ZipFile(io.BytesIO(response.body())) as archive:
            return sum(not i.is_dir() for i in archive.infolist())
    except zipfile.BadZipFile:
        return 0


def sign_in(page, email):
    page.wait_for_selector("#username-textfield", timeout=30000)
    page.fill("#username-textfield", email)
    page.fill("#password-textfield", PASSWORD)
    page.click("#sign-in-button")


def create_account(page, email, name, group):
    """From the form of the panel, already open. Returns whether it worked."""
    # Authelia ignores a change of its user file that comes less than half a
    # second after the one before, and does not come back to it: this account
    # would not exist for it. Nobody is that fast by hand.
    page.wait_for_timeout(1000)
    page.fill("#add-user-form [name=email]", email)
    page.fill("#add-user-form [name=displayname]", name)
    page.fill("#add-user-form [name=password]", PASSWORD)
    page.select_option("#add-user-form [name=groups]", group)
    with page.expect_response(lambda r: r.url.endswith("/api/admin/users") and r.request.method == "POST",
                              timeout=15000) as created:
        page.click("#add-user-form button[type=submit]")
    page.wait_for_function("email => document.querySelector('#users-table').innerText.includes(email)",
                           arg=email, timeout=10000)
    return created.value.ok


def watch_errors(page, allowed):
    """Collect JS errors and console errors, minus the ones a step expects."""
    errors = []
    page.on("pageerror", lambda e: errors.append(f"JS {page.url[:50]}: {e}"[:200]))
    page.on("console", lambda m: errors.append(f"console {page.url[:50]}: {m.text}"[:200])
            if m.type == "error" and not any(a(page.url, m.text) for a in allowed) else None)
    return errors


with sync_playwright() as p:
    browser = p.chromium.launch(args=["--host-resolver-rules=MAP *.localhost 127.0.0.1"])

    # A French browser: the wizard must open in French.
    ctx = browser.new_context(ignore_https_errors=True, locale="fr-FR")
    page = ctx.new_page()
    expected_404 = [False]
    errors = watch_errors(page, [
        lambda url, text: "/auth/setup" in url and re.search(r"status of (422|409)", text),
        lambda url, text: "/auth/admin" in url and "status of 404" in text and expected_404[0],
    ])

    print("-- setup wizard")
    page.goto(URL + "/auth/setup")
    check("opens in the browser's language (fr-FR)", page.inner_text("h1").strip() == "Configuration initiale")
    buttons = page.eval_on_selector_all("[data-langue]", "els => els.map(e => e.dataset.langue)")
    check("language buttons come from the translation files", sorted(buttons) == ["en", "fr"], str(buttons))
    page.click("button[data-langue=en]")
    check("switches to English", page.evaluate("document.documentElement.lang") == "en")
    page.fill("#email", "admin@" + re.sub(r"^https://([^:/]+).*", r"\1", URL))
    page.fill("#displayname", "Admin E2E")
    page.fill("#password", PASSWORD)
    page.fill("#password2", PASSWORD)
    page.click("#submit-btn")
    page.wait_for_selector(".msg--err", timeout=10000)
    check("a .localhost address is refused with a clear message", ".localhost" in page.inner_text("#msg"))
    page.fill("#email", EMAIL)
    page.click("#submit-btn")
    page.wait_for_selector(".msg--ok", timeout=20000)
    check("administrator created, setup finalised", True)

    print("-- Authelia sign-in")
    sign_in(page, EMAIL)
    page.wait_for_url(re.compile(r".*/auth/admin.*"), timeout=30000)
    page.wait_for_load_state("networkidle")
    check("sign-in with the e-mail address lands on the panel", "/auth/admin" in page.url)

    print("-- admin panel, in the browser's language (fr)")
    check("page language", page.evaluate("document.documentElement.lang") == "fr")
    check("users tab translated", USERS_TAB["fr"].upper() in page.inner_text(".admin-tabs").upper())
    content = page.content()
    check("no leftover [[token]] or {placeholder}", "[[" not in content and "{admin_" not in content)
    check("administrator listed, bootstrap account gone", EMAIL in content and "bootstrap@localhost" not in content)
    for tab in ("orthanc", "modalities", "cf", "session", "backups", "audit", "health", "users"):
        page.click(f".admin-tab[data-tab={tab}]")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(400)
        text = page.inner_text(f"#panel-{tab}")
        check(f"tab {tab}", page.locator(f"#panel-{tab}").is_visible()
              and "[[" not in text and "undefined" not in text and "[object Object]" not in text)
    page.click(".admin-tab[data-tab=backups]")
    page.wait_for_timeout(800)
    check("backups tab does not show the bootstrap account", "bootstrap@localhost" not in page.inner_text("#panel-backups"))
    page.click(".admin-tab[data-tab=cf]")
    page.wait_for_timeout(800)
    check("Cloudflare tab: not configured is shown as information, not as an alarm",
          page.locator("#cf-status .msg--info").count() == 1 and page.locator("#cf-status .msg--err").count() == 0)

    print("-- a write from the panel: create then delete an account")
    page.click(".admin-tab[data-tab=users]")
    page.click("#panel-users summary")
    page.fill("#add-user-form [name=email]", "doctor-e2e@example.org")
    page.fill("#add-user-form [name=displayname]", "Doctor E2E")
    page.fill("#add-user-form [name=password]", "ALongPasswordForE2E2026")
    page.click("#add-user-form button[type=submit]")
    page.wait_for_selector("#global-msg.msg--ok, #global-msg.msg--err", timeout=15000)
    check("account created from the form", page.locator("#global-msg.msg--ok").count() == 1,
          page.inner_text("#global-msg")[:90])
    page.wait_for_function("document.querySelector('#users-table').innerText.includes('doctor-e2e@example.org')",
                           timeout=10000)
    page.click("tr:has-text('doctor-e2e@example.org') button.oe2-btn--danger")
    page.wait_for_selector("#confirm-backdrop:not([hidden])", timeout=5000)
    page.click("#confirm-ok")
    page.wait_for_function("!document.querySelector('#users-table').innerText.includes('doctor-e2e@example.org')",
                           timeout=10000)
    check("account deleted after confirmation", True)
    for group in ("doctor", "external"):
        check(f"account created in the group {group}",
              create_account(page, f"{group}-e2e@example.org", f"{group} E2E", group))

    print("-- language chosen in the panel, for this browser only (en)")
    with page.expect_navigation(timeout=15000):
        page.select_option("#langue-select", "en")
    page.wait_for_load_state("networkidle")
    check("panel switches to English", page.evaluate("document.documentElement.lang") == "en"
          and USERS_TAB["en"].upper() in page.inner_text(".admin-tabs").upper())
    expected_404[0] = True
    status, detail = page.evaluate("""async () => {
        const r = await fetch('/api/admin/users/unknown@example.org', {method: 'DELETE',
            credentials: 'same-origin', headers: {'x-csrf-token': window.__CSRF__}});
        return [r.status, (await r.json()).detail]; }""")
    page.wait_for_timeout(300)
    expected_404[0] = False
    check("server messages follow the choice", detail == UNKNOWN_ACCOUNT["en"], f"{status} {detail}")

    print("-- DICOM: upload, DICOMweb, OHIF")
    data, study, series, instance = dicom_bytes()
    r = page.request.post(URL + "/instances", data=data, headers={"Content-Type": "application/dicom"})
    check("upload through the signed-in session", r.status == 200, f"HTTP {r.status}")
    orthanc_study = r.json().get("ParentStudy", "") if r.status == 200 else ""
    r = page.request.get(URL + "/dicom-web/studies?PatientID=E2E0001", headers={"Accept": "application/dicom+json"})
    found = r.status == 200 and study in r.text()
    check("the study is listed by DICOMweb (QIDO)", found, f"HTTP {r.status}")
    r = page.request.get(f"{URL}/dicom-web/studies/{study}/series/{series}/instances/{instance}/frames/1",
                         headers={"Accept": "multipart/related; type=application/octet-stream"})
    check("its pixels are served (WADO-RS frame)", r.status == 200 and len(r.body()) > 64 * 64, f"HTTP {r.status}")
    # Orthanc reads who is asking in these headers: nginx must not let the
    # browser's own values through. Were they to arrive, this would be a 403.
    r = page.request.get(URL + "/modalities", headers={"auth-token": "external", "X-Auth-User": "external"})
    check("Orthanc takes no identity from the browser", r.status == 200, f"HTTP {r.status}")
    viewer = ctx.new_page()
    viewer_errors = watch_errors(viewer, [])
    wrong = ohif_draws(viewer, study, instance)
    check("OHIF opens the study and draws it", not wrong, wrong)
    check("OHIF shows no error banner", "An error occurred" not in viewer.content())
    viewer.close()

    # The two used to share one address: the ZIP lost every series without
    # pixels, silently, because VolView cannot read them.
    print("-- study ZIP and VolView, with documents in the study")
    images_series = page.request.get(f"{URL}/studies/{orthanc_study}").json().get("Series", [""])[0]
    # A PDF says OT here, as a scanned page does: the modality is not enough.
    for number, (sop_class, modality) in enumerate(((KeyObjectSelectionDocumentStorage, "KO"),
                                                    (EncapsulatedPDFStorage, "OT")), start=2):
        r = page.request.post(URL + "/instances", data=document_bytes(study, sop_class, modality, number),
                              headers={"Content-Type": "application/dicom"})
        check(f"{sop_class.name} joins the study",
              r.status == 200 and r.json().get("ParentStudy") == orthanc_study, f"HTTP {r.status}")
    token = new_token(page, "download-instant-link", study, orthanc_study)["Token"]
    r = page.request.get(f"{URL}/studies/{orthanc_study}/archive?token={token}")
    check("Explorer 2's ZIP holds the whole study", r.status == 200 and files_in_zip(r) == 3,
          f"HTTP {r.status}, {files_in_zip(r)} file(s)")
    volview_archive = f"/studies/{orthanc_study}/archive/volview"
    r = page.request.get(URL + volview_archive)
    check("VolView's archive holds the images only", r.status == 200 and files_in_zip(r) == 1,
          f"HTTP {r.status}, {files_in_zip(r)} file(s)")
    r = page.request.get(f"{URL}/series/{images_series}/archive/volview")
    check("VolView's archive of a single series", r.status == 200 and files_in_zip(r) == 1,
          f"HTTP {r.status}, {files_in_zip(r)} file(s)")
    check("which no cache may keep", r.headers.get("cache-control") == "no-store", str(r.headers.get("cache-control")))
    # The link as Explorer 2 builds it, then the archive VolView goes and loads.
    token = new_token(page, "viewer-instant-link", study, orthanc_study)["Token"]
    volview = ctx.new_page()
    loaded = volview_loads(volview, explorer2_link(orthanc_study, token))
    check("Explorer 2's VolView link loads that archive", loaded == f"200 {volview_archive}", loaded)
    volview.close()
    check("Orthanc's metrics, for an administrator", reads(page, "/tools/metrics-prometheus"))

    # On a new installation, only administrators could do any of this: found on
    # 2026-12-31, when every check here was made as an administrator.
    print("-- the same as a doctor, then as an external account")
    for group in ("doctor", "external"):
        account = browser.new_context(ignore_https_errors=True, locale="en-US")
        tab = account.new_page()
        # The session expired while Explorer 2 was open.
        loaded = volview_loads(tab, explorer2_link(orthanc_study, "expired"), email=f"{group}-e2e@example.org")
        check(f"{group}: signing in leads to VolView, with the study", loaded == f"200 {volview_archive}", loaded)
        wrong = ohif_draws(tab, study, instance)
        check(f"{group}: OHIF opens the study and draws it", not wrong, wrong)
        opening = new_token(tab, "viewer-instant-link", study, orthanc_study)["Token"]
        token = new_token(tab, "download-instant-link", study, orthanc_study)["Token"]
        r = tab.request.get(f"{URL}/studies/{orthanc_study}/archive?token={token}")
        check(f"{group}: opens a viewer, downloads the study",
              not opening.startswith("HTTP") and r.status == 200 and files_in_zip(r) == 3,
              f"HTTP {r.status}, {files_in_zip(r)} file(s)")
        link = new_token(tab, "volview-viewer-publication", study, orthanc_study)["Url"]
        shares = link.startswith(URL + "/share/?token=")
        check(f"{group}: {'may' if group == 'doctor' else 'may not'} share", shares == (group == "doctor"),
              link.split("token=")[0])
        kept = [path for path in ("/auth/tokens", "/api/admin/users", "/tools/metrics-prometheus") if reads(tab, path)]
        check(f"{group}: nothing of what administrators keep", not kept, " ".join(kept))
        account.close()

    print("-- Orthanc Explorer 2 and shares (en, from the panel choice)")
    page.goto(URL + "/ui/app/")
    page.wait_for_selector("#admin-injected", timeout=30000)
    page.wait_for_timeout(1500)
    check("OE2 menu: shares", page.inner_text("#shares-injected").strip() == MENU["en"][0])
    check("OE2 menu: administration", page.inner_text("#admin-injected").strip() == MENU["en"][1])
    check("OE2 menu: sign out", page.inner_text("#logout-fixe").strip() == MENU["en"][2])
    # The settings entry must stay followed by its own submenu: Administration
    # once slid in between, and System/Monitoring opened under Administration.
    order = page.evaluate("""() => {
        const entry = document.querySelector('[data-bs-target="#settings-list"]');
        return entry ? [entry.nextElementSibling && entry.nextElementSibling.id,
                        document.getElementById('settings-list').nextElementSibling.id] : null; }""")
    check("OE2 menu: settings submenu under settings, then Administration",
          order == ["settings-list", "admin-injected"], str(order))
    page.goto(URL + "/auth/tokens/manage")
    page.wait_for_load_state("networkidle")
    check("share page", SHARES_TITLE["en"] in page.title(), page.title())
    link = new_token(page, "ohif-viewer-publication", study, orthanc_study)["Url"]
    check("a share link is on the public address, port included", link.startswith(URL + "/share/?token="),
          link.split("token=")[0])

    # Someone who received the link: no account, no session.
    guest = browser.new_context(ignore_https_errors=True, locale="fr-FR")
    visitor = guest.new_page()
    try:
        with visitor.expect_response(lambda resp: f"/instances/{instance}/frames/" in resp.url,
                                     timeout=60000) as loaded:
            visitor.goto(link, wait_until="commit")  # this page redirects at once
        status = loaded.value.status
    except Exception as err:  # noqa: BLE001 -- reported as a failed check
        status = str(err)[:200]
    check("the share link shows the images without an account", status == 200, f"HTTP {status}")
    r = guest.request.get(f"{URL}/dicom-web/studies?limit=10&token={link.split('token=')[-1]}",
                          headers={"Accept": "application/dicom+json"})
    check("the share link does not list the studies", r.status == 403, f"HTTP {r.status}")
    link = new_token(page, "volview-viewer-publication", study, orthanc_study)["Url"]
    loaded = volview_loads(guest.new_page(), link)
    check("a VolView share link opens the study without an account", loaded == "200 /share/archive", loaded)
    r = guest.request.get(f"{URL}/share/archive?token={link.split('token=')[-1]}")
    check("it holds the images only", r.status == 200 and files_in_zip(r) == 1,
          f"HTTP {r.status}, {files_in_zip(r)} file(s)")
    guest.close()

    check("no JavaScript or console error", not errors, " | ".join(errors[:4]))
    check("no JavaScript error in OHIF", not [e for e in viewer_errors if e.startswith("JS")],
          " | ".join(viewer_errors[:3]))

    # A German browser, no translation: the installation default applies,
    # English here because the wizard was completed in English.
    print("-- browser without a translation (de-DE)")
    other = browser.new_context(ignore_https_errors=True, locale="de-DE",
                                storage_state=ctx.storage_state())
    other.clear_cookies(name="orthanc_lang")
    other.clear_cookies(name="i18next")
    page2 = other.new_page()
    page2.goto(URL + "/auth/admin")
    page2.wait_for_load_state("networkidle")
    check("falls back to the installation default (en)", page2.evaluate("document.documentElement.lang") == "en")
    browser.close()

print(f"== {'ALL CHECKS PASSED' if not failures else str(failures) + ' FAILED'} ==")
sys.exit(1 if failures else 0)
