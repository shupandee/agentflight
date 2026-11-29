"""Viewer sign-in: signed read-only sessions in a hardened cookie."""

from __future__ import annotations

import base64
import re
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from agentflight.server import create_app
from agentflight.server.settings import Permission, Settings, parse_api_keys
from agentflight.server.viewer.routes import CONTENT_SECURITY_POLICY
from agentflight.server.viewer.session import COOKIE_NAME, SessionSigner, derive_session_secret
from tests.conftest import TEST_KEY

READ_KEY = "viewer-read-key-0123456789abcdef0123456789"
SAME_ORIGIN = {"Origin": "http://testserver"}  # what a browser sends from the login page
INGEST_KEY = "viewer-ingest-key-0123456789abcdef0123456789"
SECRET = "s" * 40
TEMPLATES = Path(__file__).resolve().parents[1] / "src/agentflight/server/viewer/templates"


def settings(**kw: object) -> Settings:
    base: dict[str, object] = {
        "api_key": TEST_KEY,
        "scoped_keys": parse_api_keys(f"{READ_KEY}:read,{INGEST_KEY}:ingest"),
        "session_secret": SECRET,
    }
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.fixture
def ui(engine: Engine) -> TestClient:
    return TestClient(create_app(engine, settings()), follow_redirects=False)


def sign_in(c: TestClient, key: str = READ_KEY) -> str:
    resp = c.post("/ui/login", data={"key": key}, headers=SAME_ORIGIN)
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == "/ui"
    return resp.headers["set-cookie"]


def test_pages_need_a_session(ui: TestClient) -> None:
    resp = ui.get("/ui")
    assert (resp.status_code, resp.headers["location"]) == (303, "/ui/login")
    htmx = ui.get("/ui", headers={"HX-Request": "true"})
    assert (htmx.status_code, htmx.headers["hx-redirect"]) == (401, "/ui/login")
    assert ui.get("/ui/login").status_code == 200


def test_read_key_signs_in_with_a_hardened_cookie(ui: TestClient) -> None:
    cookie = sign_in(ui)
    parts = [p.strip().lower() for p in cookie.split(";")]
    assert "httponly" in parts
    assert "samesite=strict" in parts
    assert "path=/ui" in parts
    assert "secure" not in parts  # plain http
    assert any(p.startswith("max-age=") for p in parts)
    assert ui.get("/ui").status_code == 200


def test_cookie_holds_a_signed_session_not_the_key(ui: TestClient) -> None:
    sign_in(ui)
    token = ui.cookies[COOKIE_NAME]
    assert READ_KEY not in token
    body = token.split(".")[0]
    decoded = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
    assert READ_KEY not in decoded
    assert '"perms":["read"]' in decoded


@pytest.mark.parametrize("https", [True, False])
def test_cookie_is_secure_on_https_or_when_forced(engine: Engine, https: bool) -> None:
    app = create_app(engine, settings(cookie_secure=not https))
    base = "https://testserver" if https else "http://testserver"
    c = TestClient(app, base_url=base, follow_redirects=False)
    parts = [p.strip().lower() for p in sign_in(c).split(";")]
    assert "secure" in parts


@pytest.mark.parametrize(
    ("key", "message"),
    [("wrong", "is not valid"), (INGEST_KEY, "has no read permission"), ("", "is not valid")],
)
def test_bad_keys_are_refused(ui: TestClient, key: str, message: str) -> None:
    resp = ui.post("/ui/login", data={"key": key}, headers=SAME_ORIGIN)
    assert resp.status_code == 401
    assert message in resp.text
    assert "set-cookie" not in resp.headers
    assert key not in resp.text or key == ""


def test_full_key_session_is_still_read_only(ui: TestClient) -> None:
    sign_in(ui, TEST_KEY)
    # The cookie is never accepted by the API, so a viewer session can't ingest or delete.
    assert ui.get("/v1/runs").status_code == 401
    assert ui.delete(f"/v1/runs/{'a' * 32}").status_code == 401
    assert ui.post("/v1/spans", json={"spans": []}).status_code == 401


def _change(text: str, index: int) -> str:
    """``text`` with the character at ``index`` replaced by a different one."""
    i = index % len(text)
    return text[:i] + ("B" if text[i] == "A" else "A") + text[i + 1 :]


def test_tampering_always_changes_the_token() -> None:
    # The old test set the last two signature characters to "AA", which left the token
    # unchanged whenever the signature already ended in "AA" (about 1 in 1,000 tokens:
    # the last base64 character of a 32-byte HMAC takes only 16 values). Every
    # replacement above must change the token, whatever it was.
    for text in ["AAAA", "AAAB", "BAAA", "xyzAA"]:
        for index in (0, 2, -1):
            assert _change(text, index) != text


def test_non_ascii_cookies_are_refused_not_a_server_error(engine: Engine) -> None:
    app = create_app(engine, Settings(api_key=TEST_KEY))
    with TestClient(app, raise_server_exceptions=False, follow_redirects=False) as c:
        for cookie in ["abc.\xe9xyz", "\xe9.abc", "abc.\xff" * 3]:
            raw = f"{COOKIE_NAME}={cookie}".encode("latin-1")
            resp = c.get("/ui", headers={"Cookie": raw})  # type: ignore[dict-item]
            assert resp.status_code == 303, cookie


def test_tampered_or_expired_sessions_are_refused(ui: TestClient) -> None:
    sign_in(ui)
    token = ui.cookies[COOKIE_NAME]
    body, sig = token.split(".")
    tampered = [
        f"{body}.{_change(sig, 0)}",  # first, middle and last signature characters
        f"{body}.{_change(sig, len(sig) // 2)}",
        f"{body}.{_change(sig, -1)}",
        f"{body}.{sig[:-1]}",  # truncated signature
        f"{body}.{sig}A",  # extended signature
        f"{_change(body, 5)}.{sig}",  # changed payload
        f"{body}.",
        "garbage",
        "",
    ]
    assert token not in tampered
    for bad in tampered:
        ui.cookies.clear()
        ui.cookies.set(COOKIE_NAME, bad, path="/ui")
        assert ui.get("/ui").status_code == 303
    signer = SessionSigner(SECRET.encode(), max_age_seconds=60)
    ui.cookies.clear()
    ui.cookies.set(COOKIE_NAME, signer.issue(READ_KEY, now=0), path="/ui")
    assert ui.get("/ui").status_code == 303
    ui.cookies.clear()
    ui.cookies.set(COOKIE_NAME, signer.issue(READ_KEY), path="/ui")
    assert ui.get("/ui").status_code == 200


def test_removing_the_key_ends_its_sessions(engine: Engine) -> None:
    signer = SessionSigner(SECRET.encode(), max_age_seconds=3600)
    token = signer.issue(READ_KEY)
    still = TestClient(create_app(engine, settings()), follow_redirects=False)
    still.cookies.set(COOKIE_NAME, token, path="/ui")
    assert still.get("/ui").status_code == 200
    gone = TestClient(create_app(engine, settings(scoped_keys=())), follow_redirects=False)
    gone.cookies.set(COOKIE_NAME, token, path="/ui")
    assert gone.get("/ui").status_code == 303


def test_sessions_need_the_same_secret(engine: Engine) -> None:
    token = SessionSigner(b"x" * 40, max_age_seconds=3600).issue(READ_KEY)
    c = TestClient(create_app(engine, settings()), follow_redirects=False)
    c.cookies.set(COOKIE_NAME, token, path="/ui")
    assert c.get("/ui").status_code == 303


def test_sign_out_clears_the_cookie(ui: TestClient) -> None:
    sign_in(ui)
    resp = ui.post("/ui/logout", headers=SAME_ORIGIN)
    assert (resp.status_code, resp.headers["location"]) == (303, "/ui/login")
    assert f'{COOKIE_NAME}=""' in resp.headers["set-cookie"]
    assert ui.get("/ui").status_code == 303


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no Origin at all: fail closed
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": "http://testserver.evil.test"},
        {"Origin": "file://testserver"},
        {"Referer": "http://testserver/ui/login"},  # Referer alone isn't enough
    ],
)
def test_sign_in_without_a_matching_origin_is_refused(
    ui: TestClient, headers: dict[str, str]
) -> None:
    resp = ui.post("/ui/login", data={"key": READ_KEY}, headers=headers)
    assert resp.status_code == 403
    assert "set-cookie" not in resp.headers


def test_https_origin_behind_a_tls_proxy_is_accepted(ui: TestClient) -> None:
    # TLS ends at the proxy, so the app sees http while the browser's Origin says https.
    resp = ui.post("/ui/login", data={"key": READ_KEY}, headers={"Origin": "https://testserver"})
    assert resp.status_code == 303


def test_sign_out_without_origin_is_refused(ui: TestClient) -> None:
    sign_in(ui)
    assert ui.post("/ui/logout").status_code == 403
    assert ui.get("/ui").status_code == 200


def test_cross_origin_sign_in_is_refused(ui: TestClient) -> None:
    resp = ui.post("/ui/login", data={"key": READ_KEY}, headers={"Origin": "https://evil.test"})
    assert resp.status_code == 403
    assert "set-cookie" not in resp.headers
    ok = ui.post("/ui/login", data={"key": READ_KEY}, headers={"Origin": "http://testserver"})
    assert ok.status_code == 303


def test_auth_disabled_skips_sign_in(engine: Engine) -> None:
    c = TestClient(create_app(engine, Settings(auth_disabled=True)), follow_redirects=False)
    assert c.get("/ui").status_code == 200
    assert c.get("/ui/login").headers["location"] == "/ui"
    assert c.post("/ui/login", data={"key": "x"}).headers["location"] == "/ui"
    assert "Sign out" not in c.get("/ui").text


def test_security_headers_on_viewer_responses(ui: TestClient) -> None:
    for path in ["/ui/login", "/ui", "/ui/static/viewer.css"]:
        resp = ui.get(path)
        assert resp.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
    assert ui.get("/ui/login").headers["cache-control"] == "no-store"
    assert "unsafe-inline" not in CONTENT_SECURITY_POLICY
    assert "unsafe-eval" not in CONTENT_SECURITY_POLICY
    assert "content-security-policy" not in ui.get("/health").headers


def _assert_security_headers(resp: httpx.Response, *, page: bool = True) -> None:
    assert resp.headers["content-security-policy"] == CONTENT_SECURITY_POLICY, resp.url
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "same-origin"
    if page:
        assert resp.headers["cache-control"] == "no-store"


def test_security_headers_on_every_kind_of_viewer_response(engine: Engine) -> None:
    """The ASGI header middleware covers pages, 4xx and 5xx (unhandled errors included),
    redirects, and streamed bodies."""
    app = create_app(engine, settings())

    def streamed() -> StreamingResponse:
        return StreamingResponse(iter([b"one ", b"two ", b"three"]), media_type="text/plain")

    def http_500() -> None:
        raise HTTPException(status_code=500, detail="handled")

    def unhandled() -> None:
        raise RuntimeError("boom (unhandled)")

    app.add_api_route("/ui/test-stream", streamed)
    app.add_api_route("/ui/test-500", http_500)
    app.add_api_route("/ui/test-crash", unhandled)
    c = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    cases: list[tuple[str, int]] = [
        ("/ui/login", 200),  # a page, signed out
        ("/ui", 303),  # redirect to sign in
    ]
    for path, status in cases:
        resp = c.get(path)
        assert resp.status_code == status, path
        _assert_security_headers(resp)
    login = c.post("/ui/login", data={"key": READ_KEY}, headers=SAME_ORIGIN)  # redirect
    assert login.status_code == 303
    _assert_security_headers(login)
    bad = c.post("/ui/login", data={"key": "wrong"}, headers=SAME_ORIGIN)  # 4xx page
    assert 400 <= bad.status_code < 500
    _assert_security_headers(bad)
    c.cookies.set(COOKIE_NAME, login.cookies[COOKIE_NAME])
    signed_in = [
        ("/ui", 200),
        ("/ui/runs/" + "f" * 32, 404),
        ("/ui/runs/not-a-run", 404),
        ("/ui/nowhere", 404),
        ("/ui/test-500", 500),
        ("/ui/test-crash", 500),
    ]
    for path, status in signed_in:
        resp = c.get(path)
        assert resp.status_code == status, path
        _assert_security_headers(resp)
    assert c.get("/ui/test-crash").text == "Internal Server Error"  # no traceback
    with c.stream("GET", "/ui/test-stream") as resp:
        _assert_security_headers(resp)
        assert b"".join(resp.iter_raw()) == b"one two three"
    static = c.get("/ui/static/viewer.css")  # a file response: headers, but cacheable
    _assert_security_headers(static, page=False)
    assert static.headers.get("cache-control") != "no-store"
    plain = c.get(f"/v1/runs/{'f' * 32}", headers={"Authorization": f"Bearer {TEST_KEY}"})
    assert plain.status_code == 404 and "content-security-policy" not in plain.headers


def test_session_secret_validation() -> None:
    with pytest.raises(RuntimeError, match="32 characters"):
        settings(session_secret="short").validate()


def test_templates_have_no_inline_script_style_or_safe_filter() -> None:
    templates = list(TEMPLATES.glob("*.html"))
    assert templates
    for path in templates:
        text = path.read_text()
        assert "|safe" not in text.replace(" ", ""), path.name
        assert "autoescape false" not in text, path.name
        assert not re.search(r"<script(?![^>]*\bsrc=)", text), path.name
        assert not re.search(r"<style", text), path.name
        assert not re.search(r"\sstyle=", text), path.name
        assert not re.search(r"\son[a-z]+=", text), path.name
        assert "hx-on" not in text, path.name


def test_default_secret_is_shared_by_workers_with_the_same_keys(engine: Engine) -> None:
    first = TestClient(create_app(engine, settings(session_secret=None)), follow_redirects=False)
    sign_in(first)
    token = first.cookies[COOKIE_NAME]
    # A second worker (another app instance) with the same keys accepts the session.
    second = TestClient(create_app(engine, settings(session_secret=None)), follow_redirects=False)
    second.cookies.set(COOKIE_NAME, token, path="/ui")
    assert second.get("/ui").status_code == 200


def test_changing_any_key_ends_sessions_with_the_default_secret(engine: Engine) -> None:
    first = TestClient(create_app(engine, settings(session_secret=None)), follow_redirects=False)
    sign_in(first)
    token = first.cookies[COOKIE_NAME]
    rotated = settings(session_secret=None, api_key="r" * 40)  # read key unchanged
    other = TestClient(create_app(engine, rotated), follow_redirects=False)
    other.cookies.set(COOKIE_NAME, token, path="/ui")
    assert other.get("/ui").status_code == 303


def test_session_secret_override_survives_key_changes(engine: Engine) -> None:
    first = TestClient(create_app(engine, settings()), follow_redirects=False)
    sign_in(first)
    token = first.cookies[COOKIE_NAME]
    rotated = TestClient(create_app(engine, settings(api_key="r" * 40)), follow_redirects=False)
    rotated.cookies.set(COOKIE_NAME, token, path="/ui")
    assert rotated.get("/ui").status_code == 200


def test_derived_secret_depends_only_on_the_key_set() -> None:
    a = {"k1": frozenset({Permission.READ}), "k2": frozenset(Permission)}
    b = dict(reversed(list(a.items())))
    assert derive_session_secret(a) == derive_session_secret(b)
    assert derive_session_secret(a) != derive_session_secret({"k1": frozenset(Permission)})
    assert b"k1" not in derive_session_secret(a)
