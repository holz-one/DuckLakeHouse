"""The machines reached over SSH. No SSH here: a machine's commands run in a shell on this computer, without sudo."""

import os
import shutil
import subprocess
import sys

import pytest
import yaml
from test_ducklake_conformity import _make_medallion_config

import machines

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFho1vTxtDLtZQe2mbIZAG0u1hNKFe7Q6GAZHfeAyWKx"
needs_ssh = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs OpenSSH")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(machines, "scan_host_key", lambda host, port: KEY)
    monkeypatch.setattr(machines, "is_this_machine", lambda host: host == "10.0.2.2")
    lab = machines.Machines(tmp_path / "db")
    for name, address, role, needed in (("hppsrv", "dietpi@10.0.2.2", "server", False), ("rv2", "orangepi@10.0.2.1", "server", True),
                                        ("zero2w", "dietpi@10.0.2.3", "worker", False)):
        lab.add(name, address, role, needed, lambda found: True)
    return lab


@pytest.fixture
def shell(lab, monkeypatch):
    """Commands that would go to a machine run here instead, and are remembered."""
    ran = []

    def run(m, command, data=b"", timeout=60, sudo=False, check=True):
        words = ["sh", "-c", command] if isinstance(command, str) else list(command)
        ran.append((m["name"], words, sudo))
        done = subprocess.run(words, input=data, capture_output=True, timeout=timeout)
        if check and done.returncode:
            raise machines.MachineError(done.stderr.decode())
        return done

    monkeypatch.setattr(lab, "run", run)
    return ran


@pytest.mark.parametrize("address", ["10.0.2.1", "-oProxyCommand=x@host", "root@-oProxyCommand=x", "a b@host", "u@h;id", "u@h:0", "u@h:70000", "", None])
def test_bad_addresses(address):
    with pytest.raises(machines.MachineError):
        machines.parse_address(address)


def test_addresses_and_names():
    assert machines.parse_address("dietpi@10.0.2.3") == ("dietpi", "10.0.2.3", 22)
    assert machines.parse_address("dietpi@Zero2W.lab:2222") == ("dietpi", "zero2w.lab", 2222)
    assert machines.check_name("Zero2W") == "zero2w"
    for name in ("", "a b", "-x", "a.b", "localhost", "a\nb"):
        with pytest.raises(machines.MachineError):
            machines.check_name(name)


def test_list_is_private_and_unique(lab):
    assert [m["name"] for m in lab.list()] == ["hppsrv", "rv2", "zero2w"]
    assert os.stat(lab.path).st_mode & 0o777 == 0o600
    assert (lab.ssh_dir / "known_hosts").read_text() == "".join(f"{n} {KEY}\n" for n in ("hppsrv", "rv2", "zero2w"))
    for name, address in (("rv2", "x@10.9.9.9"), ("other", "x@10.0.2.1")):
        with pytest.raises(machines.MachineError, match="already"):
            lab.add(name, address, "worker", False, lambda found: True)


def test_an_unconfirmed_key_adds_nothing(lab):
    with pytest.raises(machines.MachineError, match="not confirmed"):
        lab.add("new", "x@10.0.2.9", "worker", False, lambda found: found != machines.fingerprint(KEY))
    assert len(lab.list()) == 3


@needs_ssh
def test_key_and_ssh_options(lab):
    assert lab.public_key() == lab.public_key()
    assert os.stat(lab.key).st_mode & 0o777 == 0o600 and os.stat(lab.ssh_dir).st_mode & 0o777 == 0o700
    command = lab.ssh_command(lab.get("rv2"))
    assert "StrictHostKeyChecking=yes" in command and "BatchMode=yes" in command and command[-1] == "orangepi@10.0.2.1"
    assert "no-port-forwarding" in lab.key_line("10.0.2.1")


@needs_ssh
def test_fingerprint_is_what_ssh_shows(tmp_path):
    (tmp_path / "k.pub").write_text(KEY + "\n")
    assert machines.fingerprint(KEY) in subprocess.run(["ssh-keygen", "-lf", tmp_path / "k.pub"], capture_output=True, text=True).stdout


def test_hosts_block(lab):
    before = "127.0.0.1 localhost\n127.0.1.1 rv2\n10.0.1.9 zero2w\n10.0.2.1 rv2 dns.lab # old\n10.0.2.50 printer\n"
    after = machines.hosts_with_machines(before, lab.list())
    assert after == ("127.0.0.1 localhost\n127.0.1.1 rv2\n10.0.2.1 dns.lab  # old\n10.0.2.50 printer\n\n"
                     f"{machines.HOSTS_BEGIN}\n10.0.2.2 hppsrv\n10.0.2.1 rv2\n10.0.2.3 zero2w\n{machines.HOSTS_END}\n")
    assert machines.hosts_with_machines(after, lab.list()) == after
    assert machines.HOSTS_BEGIN not in machines.hosts_with_machines(after, [])


def test_sharing_a_file(lab, shell, tmp_path, monkeypatch):
    hosts, conf, marker = tmp_path / "hosts", tmp_path / "etc" / "lab.conf", tmp_path / "reloaded"
    hosts.write_text("127.0.0.1 localhost\n")
    conf.parent.mkdir()
    conf.write_bytes("نص = 1\n".encode())
    conf.chmod(0o640)
    monkeypatch.setattr(machines, "HOSTS_FILE", str(hosts))
    lab.share(str(conf), "worker", f"echo x >> {marker}")
    owner = lab.files()[0]
    assert (owner["mode"], owner["role"]) == (0o640, "worker")
    worker, server, everyone = lab.get("zero2w"), lab.get("rv2"), lab.list()

    def changes(m):  # /etc/hosts belongs to root, which a test can't set
        return [c for c in lab.compare(m, everyone) if c["path"] != str(hosts)]

    assert changes(worker) == []
    conf.write_text("changed there\n")
    conf.chmod(0o600)
    assert changes(server) == []
    found = changes(worker)
    assert "-changed there" in found[0]["diff"] and "600" in found[0]["diff"]
    assert lab.send(worker, found) == [str(conf)]
    assert conf.read_bytes() == "نص = 1\n".encode() and conf.stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "etc" / "lab.conf.before-dlh").read_text() == "changed there\n"
    assert marker.read_text() == "x\n"
    assert lab.send(worker, found) == [] and marker.read_text() == "x\n"
    conf.unlink()
    assert changes(worker)[0]["new"]
    assert sorted(p.name for p in conf.parent.iterdir()) == ["lab.conf.before-dlh"]
    lab.share(str(tmp_path / "etc" / "lab.conf.before-dlh"))
    lab.unshare(str(conf))
    assert len(lab.files()) == 1


def test_a_link_is_left_alone(lab, shell, tmp_path, monkeypatch):
    monkeypatch.setattr(machines, "HOSTS_FILE", str(tmp_path / "hosts"))
    (tmp_path / "real").write_text("x")
    (tmp_path / "hosts").symlink_to(tmp_path / "real")
    with pytest.raises(machines.MachineError, match="is a link"):
        lab.compare(lab.get("rv2"), lab.list())


@pytest.mark.parametrize("path", ["/etc/shadow", "/etc/fstab", "/etc/sudoers.d/x", "/etc/ssh/ssh_host_ed25519_key", "/home/a/.ssh/id_ed25519",
                                  "/srv/DuckLakeHouse/.env", "/etc/hosts", "/etc/../etc/passwd", "/proc/cpuinfo", "/no/such/file"])
def test_files_that_are_not_shared(lab, path):
    with pytest.raises(machines.MachineError):
        lab.share(path)


def test_private_keys_and_large_files_are_not_shared(lab, tmp_path):
    (tmp_path / "k").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    (tmp_path / "big").write_bytes(b"x" * (machines.MAX_FILE_BYTES + 1))
    for name in ("k", "big"):
        with pytest.raises(machines.MachineError):
            lab.share(str(tmp_path / name))


def test_shutdown_order(lab, monkeypatch):
    ran = []
    monkeypatch.setattr(lab, "run", lambda m, command, **kw: ran.append((m["name"], command[-1] if isinstance(command, list) else "stop aisrv")))
    lab.power(lab.list(), "poweroff", lambda text: None)
    assert ran == [("hppsrv", "stop aisrv"), ("zero2w", "poweroff"), ("rv2", "poweroff"), ("hppsrv", "poweroff")]


def test_one_machine_that_fails_does_not_stop_the_others(lab):
    def work(m):
        if m["name"] == "rv2":
            raise machines.MachineError("off")
        return "ok"
    assert [str(r) for _, r in lab.each(lab.list(), work)] == ["ok", "off", "ok"]


@needs_ssh
def test_remove_takes_the_key_off(lab, shell, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.write_text(f"ssh-ed25519 AAAAother me\n{lab.key_line('10.0.2.3')}\n")
    assert lab.remove("zero2w")
    assert keys.read_text() == "ssh-ed25519 AAAAother me\n" and len(lab.list()) == 2


@pytest.fixture
def web(tmp_path, monkeypatch):
    cfg = _make_medallion_config(tmp_path)
    cfg.update(ai={"enabled": False}, certificates={"enabled": False, "local_ca_dir": str(tmp_path / "ca")})
    path = tmp_path / "server.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("SERVER_CONFIG", str(path))
    monkeypatch.setattr(machines, "scan_host_key", lambda host, port: KEY)
    sys.modules.pop("app", None)
    import app
    yield app
    sys.modules.pop("app", None)


def sign_in(app, client):
    store = app.auth_store()
    monkey_email = "admin@example.com"
    store.session_email = lambda token: monkey_email if token == "test" else None
    store.has_admins = lambda: True
    client.set_cookie(app.SESSION_COOKIE, "test")


def test_web_needs_an_enrolled_admin(web, monkeypatch):
    client = web.app.test_client()
    new = {"name": "zero2w", "address": "dietpi@10.0.2.3", "role": "worker"}
    assert client.get("/machines").get_json()["can_change"] is False
    for method, path in (("post", "/machines"), ("post", "/machines/push"), ("delete", "/machines/1")):
        r = getattr(client, method)(path, json=new)
        assert r.status_code == 403 and "admin" in r.get_json()["error"]
    key = web.auth_store().create_api_key("app")
    for method, path in (("get", "/machines"), ("post", "/machines"), ("get", "/machines/1/status"), ("post", "/machines/push")):
        assert getattr(client, method)(path, headers={"Authorization": f"Bearer {key}"}).status_code == 403


@needs_ssh
def test_web_adds_only_the_confirmed_machine(web, monkeypatch):
    client = web.app.test_client()
    store = web.auth_store()
    monkeypatch.setattr(web, "auth_store", lambda: store)
    sign_in(web, client)
    new = {"name": "zero2w", "address": "dietpi@10.0.2.3", "role": "worker"}
    first = client.post("/machines", json=new).get_json()
    assert first["added"] is False and first["fingerprint"] == machines.fingerprint(KEY)
    assert client.get("/machines").get_json()["machines"] == []
    assert client.post("/machines", json={**new, "fingerprint": "SHA256:other"}).status_code == 409
    added = client.post("/machines", json={**new, "fingerprint": first["fingerprint"]})
    assert added.status_code == 201 and "authorized_keys" in added.get_json()["key_command"]
    listed = client.get("/machines").get_json()
    assert listed["machines"][0]["name"] == "zero2w" and "host_key" not in listed["machines"][0]
    client.delete_cookie(web.SESSION_COOKIE)
    assert client.get("/machines").status_code == 401
