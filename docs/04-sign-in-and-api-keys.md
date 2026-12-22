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

- Keys can read and write all data and use AI chat from allowed networks. They can't change settings, certificates or other keys.
- A **Read-only** key can view and download tables and files. It can't change data or run SQL, because some DuckDB functions change data even inside a `SELECT`.
- A key can be limited to one network, such as `10.0.2.0/24`.
- A **Warehouse files only** key can't reach tables or run SQL. Use it for media players and similar apps.
- Outside `security.admin_cidrs` a key is only accepted over `https://`.
- A key made with **Can download the SSL certificate and private key** can fetch them. `certificates.allowed_cidrs` still applies:
  ```bash
  curl -H "Authorization: Bearer $DUCKLAKE_API_KEY" https://ducklake.lab.<your-domain>/certs/pull -o ssl-bundle.tar.gz
  ```
