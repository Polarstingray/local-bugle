"""Kavita, Calibre-Web and email destinations (HTTP via respx, SMTP via a fake)."""

from __future__ import annotations

import os
import smtplib
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from local_bugle.export import (
    CalibreExport,
    EmailExport,
    ExportDestinationConfigError,
    ExportError,
    KavitaExport,
    build_destination,
    build_destinations,
)
from local_bugle.models import DestinationType, ExportDestinationConfig, Paper

KAVITA = "http://kavita.local:5000"
CALIBRE = "http://calibre.local:8083"


# ---------------------------------------------------------------------------
# Kavita
# ---------------------------------------------------------------------------


def mock_kavita_api(router: respx.MockRouter):
    auth = router.post(f"{KAVITA}/api/Plugin/authenticate").mock(
        return_value=httpx.Response(200, json={"token": "jwt-123", "username": "admin"})
    )
    scan = router.post(f"{KAVITA}/api/Library/scan").mock(return_value=httpx.Response(200))
    return auth, scan


@respx.mock
def test_kavita_folder_upload_then_scan(tmp_path: Path, paper: Paper):
    library = tmp_path / "kavita-lib"
    library.mkdir()
    auth, scan = mock_kavita_api(respx.mock)
    dest = KavitaExport(
        "kav", base_url=KAVITA, api_key="secret-key", library_id=3, library_path=library
    )
    result = dest.deliver(paper)
    assert result.success and result.destination_type is DestinationType.KAVITA
    delivered = library / "The Local Bugle" / Path(paper.pdf_path).name
    assert delivered.read_bytes() == Path(paper.pdf_path).read_bytes()
    assert not (library / "The Local Bugle" / Path(paper.epub_path).name).exists()
    assert auth.called and scan.called
    auth_req = auth.calls.last.request
    assert auth_req.url.params["apiKey"] == "secret-key"
    assert auth_req.url.params["pluginName"] == "LocalBugle"
    scan_req = scan.calls.last.request
    assert scan_req.url.params["libraryId"] == "3"
    assert scan_req.headers["Authorization"] == "Bearer jwt-123"
    # Library listing has no temp leftovers.
    assert [p.name for p in (library / "The Local Bugle").iterdir()] == [delivered.name]


@respx.mock
def test_kavita_http_upload_put(paper: Paper):
    put = respx.put(url__regex=r"http://dav\.local/books/.*").mock(return_value=httpx.Response(201))
    mock_kavita_api(respx.mock)
    dest = KavitaExport(
        "kav",
        base_url=KAVITA,
        api_key="k",
        library_id=1,
        upload_url="http://dav.local/books/",
        upload_token="up-token",
        formats=["pdf", "epub"],
    )
    assert dest.deliver(paper).success
    assert put.call_count == 2
    req = put.calls[0].request
    assert req.url.path.endswith(Path(paper.pdf_path).name)
    assert req.headers["Authorization"] == "Bearer up-token"
    assert req.headers["Content-Type"] == "application/pdf"


@respx.mock
def test_kavita_http_upload_post_multipart(paper: Paper):
    post = respx.post("http://upload.local/api/upload").mock(return_value=httpx.Response(200))
    mock_kavita_api(respx.mock)
    dest = KavitaExport(
        "kav",
        base_url=KAVITA,
        api_key="k",
        library_id=1,
        upload_url="http://upload.local/api/upload",
        upload_method="post",
    )
    assert dest.deliver(paper).success
    body = post.calls.last.request.content
    assert b'name="file"' in body and b"%PDF" in body


@respx.mock
def test_kavita_scan_failure_is_delivery_failure(tmp_path: Path, paper: Paper):
    (tmp_path / "lib").mkdir()
    respx.post(f"{KAVITA}/api/Plugin/authenticate").mock(return_value=httpx.Response(401))
    dest = KavitaExport(
        "kav", base_url=KAVITA, api_key="bad", library_id=1, library_path=tmp_path / "lib"
    )
    with pytest.raises(ExportError, match="authentication failed: HTTP 401"):
        dest.deliver(paper)


def test_kavita_missing_library_folder(tmp_path: Path, paper: Paper):
    dest = KavitaExport(
        "kav",
        base_url=KAVITA,
        api_key="k",
        library_id=1,
        library_path=tmp_path / "nope",
        scan=False,
    )
    with pytest.raises(ExportError, match="library folder not found"):
        dest.deliver(paper)


def test_kavita_requires_exactly_one_upload_mode(tmp_path: Path):
    with pytest.raises(ValueError):
        KavitaExport("k", base_url=KAVITA, api_key="k", library_id=1)
    with pytest.raises(ValueError):
        KavitaExport(
            "k",
            base_url=KAVITA,
            api_key="k",
            library_id=1,
            library_path=tmp_path,
            upload_url="http://x",
        )
    with pytest.raises(ValueError):
        KavitaExport(
            "k",
            base_url=KAVITA,
            api_key="k",
            library_id=1,
            library_path=tmp_path,
            series_folder="../x",
        )


@respx.mock
def test_kavita_prune_removes_only_own_old_files(tmp_path: Path):
    library = tmp_path / "lib"
    series = library / "The Local Bugle"
    series.mkdir(parents=True)
    old_pdf = series / "local-bugle-2026-10-01-run1-aaaaaa.pdf"
    old_epub = series / "local-bugle-2026-10-01-run1-aaaaaa.epub"
    fresh = series / "local-bugle-2026-11-28-run2-bbbbbb.pdf"
    foreign = series / "someone-elses-book-2020-01-01.pdf"
    for f in (old_pdf, old_epub, fresh, foreign):
        f.write_bytes(b"x")
    outside = library / "local-bugle-2026-01-01-run0-cccccc.pdf"  # not in series folder
    outside.write_bytes(b"x")
    _, scan = mock_kavita_api(respx.mock)
    dest = KavitaExport(
        "kav", base_url=KAVITA, api_key="k", library_id=1, library_path=library, retention_days=14
    )
    removed = dest.prune(datetime(2026, 11, 15, tzinfo=UTC))
    assert removed == 2
    assert not old_pdf.exists() and not old_epub.exists()
    assert fresh.exists() and foreign.exists() and outside.exists()
    assert scan.called


def test_kavita_prune_http_mode_is_noop():
    dest = KavitaExport("k", base_url=KAVITA, api_key="k", library_id=1, upload_url="http://x")
    assert dest.prune(datetime(2030, 1, 1, tzinfo=UTC)) == 0


# ---------------------------------------------------------------------------
# Calibre-Web
# ---------------------------------------------------------------------------

LOGIN_PAGE = (
    '<form><input type="hidden" name="csrf_token" value="tok-login"/><input name="password"></form>'
)
INDEX_PAGE = (
    '<html><input type="hidden" name="csrf_token" value="tok-index"/><a href="/logout">x</a></html>'
)


def mock_calibre(router: respx.MockRouter, *, login_ok: bool = True):
    router.get(f"{CALIBRE}/login").mock(return_value=httpx.Response(200, text=LOGIN_PAGE))
    if login_ok:
        login = router.post(f"{CALIBRE}/login").mock(
            return_value=httpx.Response(302, headers={"Location": f"{CALIBRE}/"})
        )
    else:
        login = router.post(f"{CALIBRE}/login").mock(
            return_value=httpx.Response(200, text=LOGIN_PAGE)
        )
    router.get(f"{CALIBRE}/").mock(return_value=httpx.Response(200, text=INDEX_PAGE))
    upload = router.post(f"{CALIBRE}/upload").mock(
        return_value=httpx.Response(200, json={"location": "/book/12"})
    )
    return login, upload


@respx.mock
def test_calibre_login_and_upload(paper: Paper):
    login, upload = mock_calibre(respx.mock)
    dest = CalibreExport("cal", base_url=CALIBRE, username="reader", password="pw")
    result = dest.deliver(paper)
    assert result.success and result.destination_type is DestinationType.CALIBRE
    login_body = login.calls.last.request.content.decode()
    assert "username=reader" in login_body and "password=pw" in login_body
    assert "csrf_token=tok-login" in login_body
    req = upload.calls.last.request
    assert req.headers["X-CSRFToken"] == "tok-index"
    assert b'name="btn-upload"' in req.content
    assert Path(paper.epub_path).name.encode() in req.content  # default format: epub


@respx.mock
def test_calibre_rejected_login(paper: Paper):
    mock_calibre(respx.mock, login_ok=False)
    dest = CalibreExport("cal", base_url=CALIBRE, username="reader", password="wrong")
    with pytest.raises(ExportError, match="login rejected"):
        dest.deliver(paper)


@respx.mock
def test_calibre_upload_http_error(paper: Paper):
    mock_calibre(respx.mock)
    respx.post(f"{CALIBRE}/upload").mock(return_value=httpx.Response(403))
    dest = CalibreExport("cal", base_url=CALIBRE, username="u", password="p", formats=["pdf"])
    with pytest.raises(ExportError, match="HTTP 403"):
        dest.deliver(paper)


OPDS_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><title>The Local Bugle — Sunday, October 4, 2026</title>
    <author><name>The Local Bugle</name></author><updated>2026-10-04T06:00:00+00:00</updated>
    <link rel="http://opds-spec.org/acquisition" href="/opds/download/7/epub/"/></entry>
  <entry><title>The Local Bugle — Saturday, November 28, 2026</title>
    <author><name>The Local Bugle</name></author><updated>2026-11-28T06:00:00+00:00</updated>
    <link rel="http://opds-spec.org/acquisition" href="/opds/download/9/epub/"/></entry>
  <entry><title>The Local Bugle Stories</title>
    <author><name>Somebody Else</name></author><updated>2001-01-01T00:00:00Z</updated>
    <link rel="http://opds-spec.org/acquisition" href="/opds/download/3/epub/"/></entry>
</feed>"""


@respx.mock
def test_calibre_prune_deletes_only_own_old_issues():
    mock_calibre(respx.mock)
    search = respx.get(url__regex=rf"{CALIBRE}/opds/search/.*").mock(
        return_value=httpx.Response(200, text=OPDS_FEED)
    )
    delete7 = respx.post(f"{CALIBRE}/delete/7").mock(return_value=httpx.Response(200))
    delete_other = respx.post(url__regex=rf"{CALIBRE}/delete/(3|9)").mock(
        return_value=httpx.Response(200)
    )
    dest = CalibreExport("cal", base_url=CALIBRE, username="u", password="p", retention_days=30)
    assert dest.prune(datetime(2026, 11, 1, tzinfo=UTC)) == 1
    assert delete7.called and not delete_other.called
    assert search.calls.last.request.headers["Authorization"].startswith("Basic ")


# ---------------------------------------------------------------------------
# Email (fake SMTP)
# ---------------------------------------------------------------------------


class FakeSMTP:
    instances: list[FakeSMTP] = []
    fail_with: Exception | None = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls: list[str] = []
        self.sent = []
        FakeSMTP.instances.append(self)
        if FakeSMTP.fail_with is not None:
            raise FakeSMTP.fail_with

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(f"login:{user}:{password}")

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((msg, from_addr, to_addrs))
        return {}


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_with = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    yield FakeSMTP
    FakeSMTP.fail_with = None


def test_email_starttls_sends_pdf_attachment(fake_smtp, paper: Paper):
    dest = EmailExport(
        "mail",
        smtp_host="smtp.example",
        from_addr="bugle@example.org",
        to_addrs=["me@example.org"],
        username="bugle",
        password="app-pw",
    )
    assert dest.deliver(paper).success
    smtp = fake_smtp.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example", 587)
    assert smtp.calls[:4] == ["ehlo", "starttls", "ehlo", "login:bugle:app-pw"]
    msg, from_addr, to_addrs = smtp.sent[0]
    assert from_addr == "bugle@example.org" and to_addrs == ["me@example.org"]
    assert msg["Subject"].startswith("The Local Bugle")
    attachments = list(msg.iter_attachments())
    assert len(attachments) == 1
    att = attachments[0]
    assert att.get_content_type() == "application/pdf"
    assert att.get_filename() == Path(paper.pdf_path).name
    assert att.get_content() == Path(paper.pdf_path).read_bytes()


def test_email_ssl_mode_and_epub(fake_smtp, paper: Paper):
    dest = EmailExport(
        "mail",
        smtp_host="smtp.example",
        from_addr="a@x",
        to_addrs="b@x",
        security="ssl",
        attach_epub=True,
    )
    dest.deliver(paper)
    smtp = fake_smtp.instances[0]
    assert isinstance(smtp, FakeSMTPSSL) and smtp.port == 465
    assert "starttls" not in smtp.calls and not any(c.startswith("login") for c in smtp.calls)
    msg = smtp.sent[0][0]
    types = sorted(a.get_content_type() for a in msg.iter_attachments())
    assert types == ["application/epub+zip", "application/pdf"]


def test_email_failure_raises_export_error(fake_smtp, paper: Paper):
    fake_smtp.fail_with = TimeoutError("timed out")
    dest = EmailExport("mail", smtp_host="smtp.example", from_addr="a@x", to_addrs=["b@x"])
    with pytest.raises(ExportError, match="SMTP delivery failed"):
        dest.deliver(paper)


def test_email_never_prunes(paper: Paper):
    dest = EmailExport("mail", smtp_host="h", from_addr="a@x", to_addrs=["b@x"])
    assert dest.prune(datetime(2100, 1, 1, tzinfo=UTC)) == 0
    assert dest.supports_pruning is False


def test_email_validation():
    with pytest.raises(ValueError):
        EmailExport("m", smtp_host="h", from_addr="a@x", to_addrs=[], security="starttls")
    with pytest.raises(ValueError):
        EmailExport("m", smtp_host="h", from_addr="a@x", to_addrs=["b"], security="tls13")
    with pytest.raises(ValueError):
        EmailExport("m", smtp_host="h", from_addr="a@x", to_addrs=["b"], username="u")


def test_missing_paper_file_fails(tmp_path: Path, fake_smtp):
    paper = Paper(run_id="r", pdf_path=str(tmp_path / "gone.pdf"))
    dest = EmailExport("m", smtp_host="h", from_addr="a@x", to_addrs=["b@x"])
    with pytest.raises(ExportError, match="not found"):
        dest.deliver(paper)


# ---------------------------------------------------------------------------
# Factory: secrets from env only, scoped per destination
# ---------------------------------------------------------------------------


def test_factory_builds_each_type_with_scoped_secrets(tmp_path: Path):
    env = {"KAVITA_KEY": "kav-secret", "CW_PASS": "cw-secret", "SMTP_PASS": "smtp-secret"}
    rows = [
        ExportDestinationConfig(
            DestinationType.KAVITA,
            {
                "base_url": KAVITA,
                "api_key_env": "KAVITA_KEY",
                "library_id": 2,
                "library_path": str(tmp_path),
                "formats": ["pdf", "epub"],
            },
            per_destination_retention_days=14,
            destination_id="k",
        ),
        ExportDestinationConfig(
            DestinationType.CALIBRE,
            {"base_url": CALIBRE, "username": "u", "password_env": "CW_PASS"},
            destination_id="c",
        ),
        ExportDestinationConfig(
            DestinationType.EMAIL,
            {
                "smtp_host": "smtp.example",
                "from_addr": "a@x",
                "to_addrs": ["b@x"],
                "username": "u",
                "password_env": "SMTP_PASS",
                "security": "ssl",
            },
            destination_id="e",
        ),
    ]
    kav, cal, mail = build_destinations(rows, secret_resolver=env.get)
    assert isinstance(kav, KavitaExport) and kav._api_key == "kav-secret"
    assert kav.retention_days == 14 and kav.formats == ("pdf", "epub")
    assert isinstance(cal, CalibreExport) and cal._password == "cw-secret"
    assert isinstance(mail, EmailExport) and mail._password == "smtp-secret"
    assert mail.retention_days is None and mail.smtp_port == 465
    # No destination holds another's secret.
    for d, own in ((kav, "kav-secret"), (cal, "cw-secret"), (mail, "smtp-secret")):
        values = {v for v in vars(d).values() if isinstance(v, str)}
        assert own in values
        assert not (values & (set(env.values()) - {own}))


def test_factory_rejects_inline_secrets_unknown_keys_and_missing_env(tmp_path: Path):
    inline = ExportDestinationConfig(
        DestinationType.CALIBRE, {"base_url": CALIBRE, "username": "u", "password": "plain"}
    )
    with pytest.raises(ExportDestinationConfigError, match="inline secrets"):
        build_destination(inline, secret_resolver={}.get)
    unknown = ExportDestinationConfig(DestinationType.EMAIL, {"smtp_host": "h", "bogus": 1})
    with pytest.raises(ExportDestinationConfigError, match="unknown email config keys"):
        build_destination(unknown, secret_resolver={}.get)
    missing = ExportDestinationConfig(
        DestinationType.CALIBRE, {"base_url": CALIBRE, "username": "u", "password_env": "NOPE"}
    )
    with pytest.raises(ExportDestinationConfigError, match="'NOPE' is not set"):
        build_destination(missing, secret_resolver={}.get)
    email_retention = ExportDestinationConfig(
        DestinationType.EMAIL,
        {"smtp_host": "h", "from_addr": "a@x", "to_addrs": ["b@x"]},
        per_destination_retention_days=7,
    )
    with pytest.raises(ExportDestinationConfigError, match="cannot be pruned"):
        build_destination(email_retention, secret_resolver={}.get)
    both_modes = ExportDestinationConfig(
        DestinationType.KAVITA,
        {
            "base_url": KAVITA,
            "api_key_env": "K",
            "library_id": 1,
            "library_path": str(tmp_path),
            "upload_url": "http://x",
        },
    )
    with pytest.raises(ExportDestinationConfigError, match="exactly one"):
        build_destination(both_modes, secret_resolver={"K": "v"}.get)
    bad_formats = ExportDestinationConfig(
        DestinationType.CALIBRE,
        {"base_url": CALIBRE, "username": "u", "password_env": "P", "formats": ["mobi"]},
    )
    with pytest.raises(ExportDestinationConfigError, match="formats"):
        build_destination(bad_formats, secret_resolver={"P": "v"}.get)


def test_factory_on_error_skips_bad_rows():
    errors = []
    rows = [ExportDestinationConfig(DestinationType.EMAIL, {"smtp_host": "h"})]
    assert (
        build_destinations(rows, secret_resolver={}.get, on_error=lambda r, e: errors.append(e))
        == []
    )
    assert len(errors) == 1


def test_factory_uses_process_env_by_default(monkeypatch):
    monkeypatch.setenv("LB_TEST_CW_PASS", "from-env")
    row = ExportDestinationConfig(
        DestinationType.CALIBRE,
        {"base_url": CALIBRE, "username": "u", "password_env": "LB_TEST_CW_PASS"},
    )
    dest = build_destination(row)
    assert dest._password == os.environ["LB_TEST_CW_PASS"]
