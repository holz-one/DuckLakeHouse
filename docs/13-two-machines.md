# Two machines

The plan: one machine has PostgreSQL, DNS and a Warehouse, and a faster one has the lake, AI and web apps.

| Orange Pi RV2 (`10.0.2.1`) | Orange Pi 5 Plus |
|---|---|
| Warehouse, PostgreSQL, AdGuard, DNS | DuckLake, Warehouse, AI, web apps |

The first machine runs the same server with `ducklake.enabled: false`. It then only has a Warehouse: files,
uploads, links, keys and sign-in work as before, and SQL and tables are refused.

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

1. Run this version on the first machine, so that it owns the lake (`ownership.py status`).
2. Back up on the first machine: `pg_dump`, the app folder and the lake folders. Keep a copy outside the box.
3. Stop the lake server on both: `sudo systemctl stop aisrv`
4. First machine: give its Warehouse a database of its own, with the file list, certificates and AI records
   it has now. With the lake's database, the lake server's scans would remove its files from the list.
   Do this before the next step.

   ```bash
   createdb warehouse
   pg_dump -n warehouse -n ca -n ai <database> | psql -q -d warehouse
   ```
5. First machine: `.venv/bin/python ownership.py release`
6. First machine: set `ducklake.enabled: false` and `postgres.dbname: warehouse` in `server.yaml`. If `.env`
   has `PG_DBNAME`, change it there, because it comes first.
7. Copy the lake folders to the **same paths** on the second, for example
   `rsync -a /srv/DuckLakeSilver/ <user>@<second>:/srv/DuckLakeSilver/`, and the same for `DuckLakeGold`.
8. Second machine: `.venv/bin/python ownership.py take`. It checks first that every lake file is there and complete.
9. Start both: `sudo systemctl start aisrv`

To go back before anything has been written on the second machine, stop both servers, release the lake there,
put the first machine's settings back and take it on the first. Keep the old lake folders until you are sure.

### Apps and names

- API keys and admins are in `database/auth.sqlite3` of each machine and don't move with the lake. Enroll an
  admin and make new keys for the apps on the second machine.
- Apps that use both tables and Warehouse files, such as MailData, send everything to one server. Copy
  their Warehouse folder to the second machine too.
- If Caddy stays on the first machine, point the lake's name to the second one (`10.0.2.x:5000`), and add
  `10.0.2.1/32` to `security.trusted_proxies` there. Otherwise every visitor seems to come from the first machine.

## Both Warehouses in one page

1. First machine: make an API key under **Settings**, with **Read-only**, **Warehouse files only** and the
   second machine's address as its network.
2. Second machine: add the first one under **Settings > Nodes** with that key.
3. Choose the server at the top of the **Warehouse** page. Searching, previews, Play, links and downloads work
   there; uploading and deleting only on the machine itself.

Files come straight from the machine that has them. If you open the page over `https://`, the first machine
needs `server.warehouse_url` with an `https://` address. Only administrators see linked servers.

## Updating

New versions can need new packages, so install them before the restart:

```bash
cd /srv/DuckLakeHouse && git pull && uv pip install --python .venv/bin/python -r requirements.txt \
  && sudo systemctl restart aisrv aisrv-warehouse
```
