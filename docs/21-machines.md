# Machines

One server can look after the others over SSH: it knows every machine, keeps their names in `/etc/hosts`, sends
them the settings files they share, and runs commands on all of them. This is separate from
[linked servers](12-linked-servers.md), which use the web API and an API key.

A machine is a **server** (runs DuckLakeHouse) or a **worker** (anything else). Worker is only a label for now:
it lets you choose machines, and nothing sends jobs to workers yet.

## Adding machines

On the server that looks after the others:

```bash
cd /srv/DuckLakeHouse
.venv/bin/python machines.py add hppsrv dietpi@10.0.2.2 --role server             # this machine itself
.venv/bin/python machines.py add rv2 orangepi@10.0.2.1 --role server --needed     # has PostgreSQL and DNS
.venv/bin/python machines.py add zero2w dietpi@10.0.2.3 --role worker
.venv/bin/python machines.py list
```

`add` shows the fingerprint of the machine's SSH key, so that you can compare it, and then installs this server's
own key there. It asks for the user's password if it has to. `--needed` marks a machine that the others need;
it is stopped after them. The user needs `sudo` without a password for shared files, reboot and shutdown.

**Settings > Machines** in the console can add machines too. It then shows the command to run on the new
machine. Changing the list there needs an enrolled admin, even on the wired network.

## Shared settings files

```bash
.venv/bin/python machines.py share /etc/sysctl.d/90-lab.conf --reload "sysctl --system"
.venv/bin/python machines.py share /etc/chrony/conf.d/lab.conf --role worker --reload "systemctl restart chrony"
.venv/bin/python machines.py push
```

`share` keeps a copy of the file as it is on this machine, with its mode and owner. Run it again after a change.
`push` shows every difference and asks before it sends anything; `--dry-run` only shows them. The version before
stays beside the file as `*.before-dlh`, and `--reload` only runs where the file changed. `unshare` stops sharing.

The names of all machines go into a marked block in `/etc/hosts`, without any `share`. Other lines stay, except
older ones for the same names.

Files that belong to one machine, such as `/etc/fstab`, `/etc/shadow`, network settings and `.env`, are refused, and
so are private keys, links and files over 1 MB.

## Commands

| Command | |
|---|---|
| `machines.py run -- uptime` | Run a command on all machines at once, this one included |
| `machines.py run --sudo --role worker "apt update && apt -y upgrade"` | One quoted text goes to the shell |
| `machines.py copy /srv/tools --on zero2w` | Copy a file or folder to the same place, with `rsync`. Nothing is deleted there. `--sudo` writes as root |
| `machines.py ssh rv2` | Open a shell |
| `machines.py reboot`, `machines.py shutdown` | Workers first, then servers, then the needed ones, and this one last |
| `machines.py remove zero2w` | Take the key off the machine and forget it |

`--on <name>` and `--role` choose machines. Before a reboot or shutdown, DuckLakeHouse is stopped on servers that need
another machine's PostgreSQL. You are shown the order and asked first.

## Safety

- **Whoever controls this server's account controls every machine in the list**, because its SSH key has no
  password. Only add machines for which that is acceptable.
- The key is in `<db_cache_dir>/ssh`, and the list in `<db_cache_dir>/machines.sqlite3`, both readable only by the
  server's account. In `authorized_keys` it is limited to this server's address, without forwarding. If the
  address changes, add the machines again.
- A machine whose own SSH key changed is refused until you remove it and add it again.
- The console can't run commands, choose shared files, reboot or shut down. API keys can't use any of this.

| Request (admins only) | |
|---|---|
| `GET /machines`, `POST /machines` `{"name", "address", "role", "needed", "fingerprint"}` | List or add; without `fingerprint` it only answers with the one it found |
| `GET /machines/<id>/status` | How it is doing, and what sending the shared files would change |
| `POST /machines/push` | Send the shared files to all machines |
| `DELETE /machines/<id>` | Remove a machine |
