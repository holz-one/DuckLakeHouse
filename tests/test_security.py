WLAN = "192.168.18.50"


def _ip(app_module, headers, peer):
    with app_module.app.test_request_context("/", headers=headers, environ_base={"REMOTE_ADDR": peer}):
        return app_module.get_client_ip()


def test_forwarded_for_ignored_from_untrusted_peer(server_app):
    assert _ip(server_app, {"X-Forwarded-For": "10.0.2.5"}, WLAN) == WLAN


def test_forwarded_for_used_from_trusted_proxy(server_app):
    assert _ip(server_app, {"X-Forwarded-For": "10.0.2.7"}, "127.0.0.1") == "10.0.2.7"


def test_forwarded_for_takes_rightmost_untrusted_hop(server_app):
    # A client behind Caddy prepends a fake address; Caddy appends the real one.
    assert _ip(server_app, {"X-Forwarded-For": f"10.0.2.5, {WLAN}"}, "127.0.0.1") == WLAN


def test_admin_routes_blocked_outside_admin_cidrs(server_app):
    c = server_app.app.test_client()
    env = {"REMOTE_ADDR": WLAN}
    assert c.patch("/config", json={"security": {"allow_remote_ai": True}}, environ_base=env).status_code == 403
    assert c.post("/services/remote-ai", json={"action": "start"}, environ_base=env).status_code == 403
    assert c.post("/certs/tokens", json={}, environ_base=env).status_code == 403
    assert server_app.CONFIG["security"].get("allow_remote_ai") is False


def test_reads_still_allowed_outside_admin_cidrs(server_app):
    c = server_app.app.test_client()
    assert c.get("/config", environ_base={"REMOTE_ADDR": WLAN}).status_code == 200


def test_cors_only_for_configured_origins(server_app):
    c = server_app.app.test_client()
    r = c.get("/status", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in r.headers
    server_app.CONFIG["server"]["cors_origins"] = ["https://lab.example.com"]
    try:
        r = c.get("/status", headers={"Origin": "https://lab.example.com"})
        assert r.headers["Access-Control-Allow-Origin"] == "https://lab.example.com"
    finally:
        server_app.CONFIG["server"]["cors_origins"] = []


def test_secret_key_is_not_the_old_default(server_app):
    assert server_app.app.secret_key != "opi-rv2-ducklake-secret-key-2026"


def test_sql_sandbox_blocks_files_outside_lake(server_app):
    engine = server_app.ducklake_engine
    assert engine.execute_query("SELECT * FROM read_text('/etc/passwd')")["status"] == "error"
    target = engine.ducklake_dir / "sandbox_ok.parquet"
    assert engine.execute_query(f"COPY (SELECT 1 AS a) TO '{target}' (FORMAT PARQUET)")["status"] == "success"
    res = engine.execute_query(f"SELECT * FROM parquet_scan('{target}')")
    assert res["status"] == "success" and res["rows"] == [[1]]


def test_csv_ingest_uses_staging_dir(server_app):
    class Upload:
        def save(self, path):
            assert path.startswith(str(server_app.ducklake_engine.staging_dir))
            with open(path, "wb") as f:
                f.write(b"a,b\n1,2\n")

    res = server_app.ducklake_engine.ingest_file_to_ducklake(Upload(), "t.csv", "t", "replace")
    assert res["status"] == "success"
