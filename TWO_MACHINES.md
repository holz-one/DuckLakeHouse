# Two machines

The plan: one machine has PostgreSQL, DNS and a Warehouse, and a faster one has the lake, AI and web apps.

| Orange Pi RV2 (`10.0.2.1`) | Orange Pi 5 Plus |
|---|---|
| Warehouse, PostgreSQL, AdGuard, DNS | DuckLake, Warehouse, AI, web apps |

**Not ready yet:** the Warehouse on the first machine still needs the lake server there. Until it can run
without one, don't move the lake: the first machine's files would no longer be served or listed.

## One owner

A lake belongs to one server. The first server that starts with a PostgreSQL database claims it, and any
other refuses to start with that database, because its scans and maintenance would remove records and
files of the first. `python ownership.py status` shows the owner and whether all lake files are there.

## Installing the second machine

```bash
./install.sh --remote-postgres 10.0.2.1 --db-user <user> --db-name <database> --memory 8GB --start-at-boot
```

This installs no PostgreSQL and changes no network settings. It asks for the password of the PostgreSQL
user and stops before setting anything up if it can't sign in. After a power cut the server waits until
PostgreSQL answers.

**Never run `setup_postgres_server.sh` on the second machine.** It sets the address `10.0.2.1`, which the
first one has.

Until the lake has moved, its server stops with "belongs to the server ..." in `journalctl -u aisrv`. That
is intended.

## Moving the lake

1. Back up on the first machine: `pg_dump`, the app folder and the lake folders. Keep a copy outside the box.
2. Stop the lake server on both: `sudo systemctl stop aisrv`
3. First machine: `.venv/bin/python ownership.py release`
4. Copy the lake folders to the **same paths** on the second, for example
   `rsync -a /srv/DuckLakeSilver/ <user>@<second>:/srv/DuckLakeSilver/`, and the same for `DuckLakeGold`.
5. Second machine: `.venv/bin/python ownership.py take`. It checks first that every lake file is there and complete.
6. Second machine: `sudo systemctl start aisrv`

To go back before anything has been written on the second machine, release it there and take it on the
first. Keep the old lake folders until you are sure.

API keys and admins are in `database/auth.sqlite3` of each machine and don't move with the lake.
