"""Application API keys: creation, scope, transport rules and requiring them."""

import pytest
import yaml

import auth
from test_auth import EMAIL
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)

VIA_PROXY = {"X-Forwarded-Proto": "https", "X-Forwarded-For": OUTSIDE_IP}


@pytest.fixture
def server(load_app):  # noqa: F811
    app = load_app()
    client = app.app.test_client()

    def call(method, path, ip=ADMIN_IP, key=None, headers=None, **kwargs):
        headers = dict(headers or {})
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return client.open(path, method=method, headers=headers, environ_base={"REMOTE_ADDR": ip}, **kwargs)

    def make_key(name="MailData", **options):
        r = call("POST", "/api-keys", json={"app_name": name, **options})
        assert r.status_code == 201, r.get_json()
        return r.get_json()["api_key"]

    call.app, call.client, call.make_key = app, client, make_key
    return call


def _require_keys(server):
    """Enrolls an admin and turns the requirement on, leaving the client signed out."""
    codes = server.app.auth_store().save_admin(EMAIL, None)
    assert server("POST", "/auth/login", json={"email": EMAIL, "code": codes[0]}).status_code == 200
    assert server("PATCH", "/config", json={"auth": {"require_api_key": True}}).status_code == 200
    server("POST", "/auth/logout")
    return codes[1:]


def test_public_endpoints_exist(server):
    assert server.app.PUBLIC_ENDPOINTS <= set(server.app.app.view_functions)


def test_key_is_shown_once_and_stored_hashed(server):
    key = server.make_key()
    assert key.startswith(auth.API_KEY_PREFIX)
    listing = server("GET", "/api-keys")
    assert key not in listing.text
    assert listing.get_json()["keys"][0]["app_name"] == "MailData"
    assert key.encode() not in server.app.auth_store().path.read_bytes()


def test_names_are_checked_and_unique(server):
    server.make_key()
    for name in ("maildata", "", "<script>", None, "x" * 65):
        assert server("POST", "/api-keys", json={"app_name": name}).status_code == 400


def test_only_admins_manage_keys(server):
    assert server("POST", "/api-keys", ip=OUTSIDE_IP, json={"app_name": "x"}).status_code == 403
    key = server.make_key()
    server.app.auth_store().save_admin(EMAIL, None)
    assert server("POST", "/api-keys", key=key, json={"app_name": "x"}).status_code == 401
    assert server("DELETE", "/api-keys/1", key=key).status_code == 401


def test_use_and_revocation(server):
    key = server.make_key()
    assert server("GET", "/projects", key=key).status_code == 200
    assert server("GET", "/projects", headers={"X-API-Key": key}).status_code == 200
    assert server("GET", "/api-keys").get_json()["keys"][0]["last_used_ip"] == ADMIN_IP
    assert server("DELETE", "/api-keys/1").status_code == 200
    assert server("GET", "/projects", key=key).status_code == 401
    assert server("GET", "/projects", key="sk-some-other-service").status_code == 200  # not one of ours


def test_key_needs_https_outside_admin_networks(server):
    key = server.make_key()
    assert server("GET", "/projects", ip=OUTSIDE_IP, key=key).status_code == 403
    assert server("GET", "/projects", ip="127.0.0.1", key=key, headers=VIA_PROXY).status_code == 200


def test_keys_cannot_administer(server):
    key = server.make_key()
    for path in ("/config", "/api-keys", "/certs/status", "/local-ca/status", "/local-ca/certs/1/download"):
        assert server("GET", path, key=key).status_code == 403, path


def test_certificate_download_needs_permission(server):
    plain, allowed = server.make_key(), server.make_key("Proxy", can_pull_certs=True)
    assert server("GET", "/certs/pull", key=plain).status_code == 403
    assert server("GET", "/certs/pull", key=allowed).status_code == 404  # allowed, but no certificate in the test setup
    assert server("GET", "/certs/pull", ip="127.0.0.1", key=allowed, headers=VIA_PROXY).status_code == 403  # allowed_cidrs


def test_requiring_keys_needs_an_admin(server):
    assert server("PATCH", "/config", json={"auth": {"require_api_key": True}}).status_code == 409
    assert server("GET", "/projects").status_code == 200


def test_required_keys(server, tmp_path):
    key = server.make_key()
    codes = _require_keys(server)
    assert yaml.safe_load((tmp_path / "test_server.yaml").read_text())["auth"] == {"require_api_key": True}

    open_without_key = set()
    for rule in server.app.app.url_map.iter_rules():
        path = rule.rule
        for arg in rule.arguments:
            path = path.replace(next(p for p in path.split("/") if p.endswith(f"{arg}>") or p == f"<{arg}>"), "1")
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            if server(method, path).status_code != 401:
                open_without_key.add(rule.endpoint)
    # /certs/pull answers 503 here because no distribution token is set up
    assert open_without_key <= server.app.PUBLIC_ENDPOINTS

    assert server("GET", "/projects", key=key).status_code == 200
    assert server("POST", "/ducklake/query", key=key, json={"query": "SELECT 1"}).status_code == 200

    assert server("POST", "/auth/login", json={"email": EMAIL, "code": codes[0]}).status_code == 200
    assert server("GET", "/projects").status_code == 200
    query = {"json": {"query": "SELECT 1"}}
    assert server("POST", "/ducklake/query", **query).status_code == 200
    assert server("POST", "/ducklake/query", headers={"Origin": "https://evil.example"}, **query).status_code == 403
