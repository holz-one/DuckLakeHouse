"""Admin sign-in tests: authenticator, recovery and emailed codes, lockout, sessions and transport rules."""

import stat
import time

import pytest

import auth
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)
from totp_qr import generate_totp, generate_totp_secret

EMAIL = "admin@example.com"


@pytest.fixture
def clock(monkeypatch):
    """Controllable time, so expiry and lockout can be tested without waiting."""
    class Clock:
        now = time.time()

        def advance(self, seconds):
            self.now += seconds

    c = Clock()
    monkeypatch.setattr(time, "time", lambda: c.now)
    return c


@pytest.fixture
def store(tmp_path, clock):
    return auth.AuthStore(tmp_path / "auth.sqlite3")


@pytest.fixture
def admin(store):
    secret = generate_totp_secret()
    return secret, store.save_admin(EMAIL.upper(), secret)


def _wrong(secret, clock):
    valid = {generate_totp(secret, for_time=clock.now + d) for d in (-30, 0, 30)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)


def test_totp_login_and_replay(store, admin, clock):
    code = generate_totp(admin[0], for_time=clock.now)
    token = store.login_with_code(" Admin@Example.com ", code)
    assert store.session_email(token) == EMAIL
    assert store.login_with_code(EMAIL, code) is None
    assert store.login_with_code("other@example.com", code) is None


def test_database_is_private_and_holds_no_raw_tokens(store, admin, clock):
    token = store.login_with_code(EMAIL, generate_totp(admin[0], for_time=clock.now))
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    raw = store.path.read_bytes()
    assert token.encode() not in raw
    assert admin[1][0].replace("-", "").encode() not in raw


def test_lockout_grows_and_recovery_code_still_works(store, admin, clock):
    secret, recovery = admin
    for _ in range(auth.MAX_FAILURES):
        assert store.login_with_code(EMAIL, _wrong(secret, clock)) is None
    assert store.login_with_code(EMAIL, generate_totp(secret, for_time=clock.now)) is None

    clock.advance(auth.LOCK_BASE_SECONDS + 1)
    assert store.login_with_code(EMAIL, _wrong(secret, clock)) is None
    clock.advance(auth.LOCK_BASE_SECONDS + 1)  # second lock is twice as long
    assert store.login_with_code(EMAIL, generate_totp(secret, for_time=clock.now)) is None

    assert store.login_with_code(EMAIL, recovery[0].lower())
    assert store.login_with_code(EMAIL, recovery[0]) is None  # single use
    assert store.login_with_code(EMAIL, generate_totp(secret, for_time=clock.now))


def test_session_expiry_logout_and_removal(store, admin, clock):
    recovery = admin[1]
    token = store.login_with_code(EMAIL, recovery[0])
    clock.advance(store.idle_seconds + 1)
    assert store.session_email(token) is None

    token = store.login_with_code(EMAIL, recovery[1])
    for _ in range(store.max_seconds // 1200 + 1):
        clock.advance(1200)  # active, but the overall limit still applies
        store.session_email(token)
    assert store.session_email(token) is None

    token = store.login_with_code(EMAIL, recovery[2])
    store.logout(token)
    assert store.session_email(token) is None

    token = store.login_with_code(EMAIL, recovery[3])
    store.remove_admin(EMAIL)
    assert store.session_email(token) is None
    assert store.login_with_code(EMAIL, recovery[4]) is None


def test_email_codes(store, admin, clock):
    challenge, code = store.create_email_code(EMAIL)
    assert store.login_with_email_code("wrong-challenge", code) is None
    assert store.login_with_email_code(challenge, code)
    assert store.login_with_email_code(challenge, code) is None  # single use

    challenge, code = store.create_email_code(EMAIL)
    wrong = "00000000" if code != "00000000" else "11111111"
    for _ in range(auth.EMAIL_CODE_ATTEMPTS):
        assert store.login_with_email_code(challenge, wrong) is None
    assert store.login_with_email_code(challenge, code) is None

    challenge, code = store.create_email_code(EMAIL)
    clock.advance(auth.EMAIL_CODE_TTL + 1)
    assert store.login_with_email_code(challenge, code) is None


def test_email_codes_are_rate_limited_and_only_for_admins(store, admin, clock):
    challenge, code = store.create_email_code("stranger@example.com")
    assert challenge and code is None
    sent = [store.create_email_code(EMAIL)[1] for _ in range(auth.EMAIL_CODES_PER_HOUR + 1)]
    assert all(sent[:-1]) and sent[-1] is None
    clock.advance(3601)
    assert store.create_email_code(EMAIL)[1]


# -- HTTP ----------------------------------------------------------------------
@pytest.fixture
def server(load_app):  # noqa: F811
    app = load_app(certificates={"allowed_cidrs": []})
    recovery = app.auth_store().save_admin(EMAIL, generate_totp_secret())
    return app, app.app.test_client(), recovery


def _via(ip):
    return {"environ_base": {"REMOTE_ADDR": ip}}


def _https_proxy(ip):
    return {"environ_base": {"REMOTE_ADDR": "127.0.0.1"}, "headers": {"X-Forwarded-For": ip, "X-Forwarded-Proto": "https"}}


def test_admin_network_alone_is_not_enough_once_enrolled(server):
    _, client, recovery = server
    assert client.patch("/config", json={}, **_via(ADMIN_IP)).get_json()["type"] == "admin_login_required"

    assert client.post("/auth/login", json={"email": EMAIL, "code": "nope"}, **_via(ADMIN_IP)).status_code == 401
    res = client.post("/auth/login", json={"email": EMAIL, "code": recovery[0]}, **_via(ADMIN_IP))
    cookie = res.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Secure" not in cookie

    assert client.patch("/config", json={}, **_via(ADMIN_IP)).status_code == 400  # reaches the handler
    assert client.get("/auth/status", **_via(ADMIN_IP)).get_json()["email"] == EMAIL
    client.post("/auth/logout", **_via(ADMIN_IP))
    assert client.patch("/config", json={}, **_via(ADMIN_IP)).status_code == 401


def test_other_networks_need_https(server):
    _, client, recovery = server
    login = {"email": EMAIL, "code": recovery[0]}
    assert client.post("/auth/login", json=login, **_via(OUTSIDE_IP)).get_json()["type"] == "admin_https_required"
    # The forwarded scheme is only believed from a trusted proxy
    spoofed = client.post("/auth/login", json=login, headers={"X-Forwarded-Proto": "https"}, **_via(OUTSIDE_IP))
    assert spoofed.status_code == 403
    res = client.post("/auth/login", json=login, **_https_proxy(OUTSIDE_IP))
    assert res.status_code == 200 and "Secure" in res.headers["Set-Cookie"]


def test_cross_site_admin_request_rejected(server):
    _, client, recovery = server
    client.post("/auth/login", json={"email": EMAIL, "code": recovery[0]}, **_via(ADMIN_IP))
    res = client.patch("/config", json={}, headers={"Origin": "https://evil.test"}, **_via(ADMIN_IP))
    assert res.get_json()["type"] == "cross_site_denied"
    assert client.patch("/config", json={}, headers={"Origin": "http://localhost"}, **_via(ADMIN_IP)).status_code == 400


def test_email_code_endpoint(server, monkeypatch):
    app, client, _ = server
    sent = []
    monkeypatch.setattr(app.auth, "send_login_code", lambda email, code: sent.append((email, code)))
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert client.post("/auth/email-code", json={"email": EMAIL}).status_code == 400

    monkeypatch.setenv("SMTP_HOST", "mail.example.com")
    stranger = client.post("/auth/email-code", json={"email": "stranger@example.com"})
    known = client.post("/auth/email-code", json={"email": EMAIL})
    assert stranger.status_code == known.status_code == 200
    assert stranger.get_json().keys() == known.get_json().keys()
    assert [s[0] for s in sent] == [EMAIL]
    res = client.post("/auth/login", json={"challenge": known.get_json()["challenge"], "code": sent[0][1]})
    assert res.status_code == 200


def test_auth_can_be_disabled(load_app):  # noqa: F811
    app = load_app(auth={"enabled": False})
    app.auth_store().save_admin(EMAIL, generate_totp_secret())
    assert app.app.test_client().patch("/config", json={}, **_via(ADMIN_IP)).status_code == 400
