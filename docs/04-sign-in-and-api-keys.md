# Admin sign-in and API keys

## Admin Sign-In
Enroll the first administrator on the server, as the user that runs the service:

```bash
cd /cluster && .venv/bin/python auth.py add you@example.com
```

Scan the QR code with any authenticator app and store the recovery codes. From then on, changes to configuration, certificates, the Local CA, SSH apps, API keys and services need sign-in. Data endpoints (queries, tables, uploads, projects) stay open to the network until you require API keys (see [Application API keys](#application-api-keys)).

- **Offline / air-gapped:** authenticator and recovery codes need no network. Authenticator codes depend on the clock, so keep the server within about 30 seconds of your phone; recovery codes do not.
- **Emailed codes (optional):** set `SMTP_*` in `.env`, restart, then check with `python auth.py test-email you@example.com`. Use `add --email-only` for admins without an authenticator app.
- **Other commands:** `list`, `reset` (lost phone), `unlock` (after repeated wrong codes), `remove`.
- **Scripts:** sign in once and reuse the cookie:
  ```bash
  curl -c jar -H 'Content-Type: application/json' -d '{"email": "you@example.com", "code": "123456"}' http://10.0.2.1:5000/auth/login
  curl -b jar -X POST -H 'Content-Type: application/json' -d '{"action": "stop"}' http://10.0.2.1:5000/services/ai
  ```

## Application API keys
Give each app its own key instead of relying on the network it connects from:

1. In **Settings → Application API Keys**, type the app's name and click **Generate key**. Copy it then; the server keeps only a hash, so it can't be shown again.
2. Put the key in the app's environment. The Python client reads it automatically:
   ```bash
   DUCKLAKE_API_KEY=dlh_...
   ```
   Other clients send `Authorization: Bearer dlh_...` or `X-API-Key: dlh_...`.
3. When every app has a key (check **Last used**), turn on **Require a key or admin sign-in for all data access** (`auth.require_api_key`). This needs an enrolled admin, so you can't lock yourself out of the console.

- Keys can read and write all data and use AI from allowed networks, unless you limit them. They can't change settings, certificates or other keys.
- The same key works for AI: chat, completions and embeddings, at the OpenAI addresses (`/v1/`) and at Ollama's (`/api/`), which pass requests on to the HomeLabAIsrv hub with this server's own hub key ([AI models](11-ai-models.md)). This is only while AI is on, which an administrator decides. When it is off, these requests get a 503 error. Read-only and Warehouse-only keys can't use AI.
- **Limit a key to one or more projects** to keep an app away from the others. See [Keys for some projects](#keys-for-some-projects).
- A **Read-only** key can view and download tables and files. It can't change data or run SQL, because some DuckDB functions change data even inside a `SELECT`.
- A key can be limited to one network, such as `10.0.2.0/24`.
- A **Warehouse files only** key can't reach tables or run SQL. Use it for media players and similar apps.
- Outside `security.admin_cidrs` a key is only accepted over `https://`.
- A key made with **Can download the SSL certificate and private key** can fetch them. `certificates.allowed_cidrs` still applies:
  ```bash
  curl -H "Authorization: Bearer $DUCKLAKE_API_KEY" https://ducklake.lab.<your-domain>/certs/pull -o ssl-bundle.tar.gz
  ```

### Keys for some projects
Keys made with [a new project](05-projects.md#set-up-a-project-for-an-app-post-projectssetup) only work for that project. Other keys work for all projects until you limit them:

- **In the console:** **Settings → Application API Keys → Change**, in the **Projects** column. For a new key, enter the project IDs, separated by commas.
- **From a script,** signed in as an administrator:
  ```bash
  curl -b jar http://10.0.2.1:5000/api-keys                       # the keys and their ids
  curl -b jar -X PATCH -H 'Content-Type: application/json' -d '{"projects": ["mailboxdata", "maildata_db"]}' http://10.0.2.1:5000/api-keys/2
  curl -b jar -X PATCH -H 'Content-Type: application/json' -d '{"projects": null}' http://10.0.2.1:5000/api-keys/2   # all projects again
  ```

A change works at once. The key itself stays the same, so the app's `.env` file doesn't change. For an app that works with files of every project, such as the Android app, leave the key at **All**.

| With a limited key | |
| :--- | :--- |
| **Works, for its projects** | Tables, SQL, files, uploads of any size, file lists, and the lists of projects and tables, which leave out the others |
| **SQL** | `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `MERGE`, transactions, `CREATE TABLE`, `ALTER TABLE`, and `DROP TABLE` or `DROP VIEW`. `duckdb_tables()` and similar only show its own tables |
| **Refused in SQL** | Other projects and the shared `default` project, reading files directly (`read_parquet(...)`), automatic `raw_*` views, `CREATE VIEW`, older versions of a table (`AT`), settings, and everything else |
| **Refused** | Deleting projects, and what concerns the whole server: `/manifest`, query history, scans, snapshots, `/ducklake/promote` and `/ducklake/convert` |

- **Turn on "Require a key or admin sign-in for all data access".** Otherwise an app can leave out its key and reach everything.
- **To share a table with another project,** make a view of it there as an administrator: `CREATE VIEW silver.recipes.cities AS SELECT * FROM silver.maps.cities`. Limited keys can read such a view.
- **How SQL is checked:** DuckDB first plans each statement on an empty copy of the lake that only has the tables of the key's projects. Anything else doesn't exist there. This takes about a millisecond.
