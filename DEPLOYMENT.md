# CAD2 Deployment

Flask + Flask-SocketIO app. `run_direct.py` boots a production server via
`socketio.run` (eventlet worker, shipped in requirements.txt). No gunicorn
needed; put nginx/Apache in front for TLS.

## Quick start

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
SECRET_KEY=<random-64-hex> FLASK_ENV=production PORT=5000 ./venv/bin/python run_direct.py
```

`SECRET_KEY` is mandatory in production (startup aborts without it).
The database is created and seeded (admin user, code sets) on first boot.

Back up an existing database before upgrading. On startup CAD2 adds the
shared-core incident columns and backfills incident identifiers and lifecycle
states. The first startup needs permission to alter the incidents table and
create indexes.

## Environment variables

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SECRET_KEY` | yes | — | Flask session/signing key |
| `DATABASE_URL` | no | `sqlite:///app.db` | e.g. `postgresql://user:pw@host/cad` |
| `FLASK_ENV` | no | `development` | set `production` |
| `PORT` | no | `5000` | listen port |
| `BASE_URL` | no | — | external URL for links in notifications |
| `CAD_MAP_ENABLED` | no | on | `0` hides the CAD Main map panel (pin entry by text still works) |
| `CAD_MAP_TILE_URL` | no | OpenStreetMap | Leaflet tile URL template, e.g. an internal/offline tile server |
| `CAD_MAP_TILE_ATTRIBUTION` | no | `© OpenStreetMap contributors` | tile attribution HTML |
| `CAD_MAP_DEFAULT_CENTER` | no | `0,0` | `lat,lon` shown before any incident pins exist |
| `CAD_MAP_DEFAULT_ZOOM` / `CAD_MAP_MAX_ZOOM` | no | `2` / `19` | initial and maximum zoom |
| `CAD_CONSOLE_RATELIMIT` | no | `900 per hour` | per-operator limit for each CAD Main polling endpoint |
| `PCR_ENABLED` | no | off | `1` enables PCR push integration |
| `PCR_CLIENT` | w/ PCR | — | `{client}` path segment at pcr.epcr.com.au |
| `PCR_API_KEY` | w/ PCR | — | `pcrk_<keyid>_<secret>` |
| `PCR_BASE_URL` | no | `https://pcr.epcr.com.au` | PCR API root |
| `PCR_USE_QUERY_FALLBACK` | no | off | `1` uses `/cad-api.php?c={client}&r=/v1/...` |
| `PCR_REQUIRE_SIGNING` | no | off | `1` sends HMAC-SHA256 body signature |
| `PCR_SIGNING_SECRET` | w/ signing | — | separate HMAC signing secret from PCR admin |
| `PCR_WEBHOOK_SECRET` | w/ webhooks | `PCR_SIGNING_SECRET` | HMAC secret verifying Phase 2 callbacks at `/api/core/integrations/pcr/webhook` |
| `PCR_STORE_CALLER` | no | off | `1` includes caller name/number in PCR jobs |
| `PCR_POLL_S` | no | `5` | outbox flush interval seconds |
| `PCR_TIMEOUT_S` | no | `15` | HTTP timeout per PCR call |
| `CREWLINK_ENABLED` | no | off | `1` enables CrewLink read-only event/roster sync |
| `CREWLINK_BASE_URL` | w/ CrewLink | — | CrewLink server root (e.g. `https://crewlink.example.com`) |
| `CREWLINK_EMPLOYER` | w/ CrewLink | — | employer/portal slug in CrewLink |
| `CREWLINK_API_TOKEN` | w/ CrewLink | — | `clk_...` read-only Platform API bearer token |
| `CREWLINK_TIMEOUT_S` | no | `15` | HTTP timeout per CrewLink call |
| `SMTP_SERVER`/`SMTP_PORT`/`SMTP_SENDER`/`SMTP_PASSWORD` | no | — | outbound mail |
| `SKIP_WEBSOCKET_INIT` | no | off | `1` disables Socket.IO (worker/CLI use) |

## Shared cPanel (Setup Python App / Phusion Passenger)

CAD2 ships with `passenger_wsgi.py` and a lean `requirements-cpanel.txt` (pure-Python/wheel-only dependencies, no WeasyPrint/matplotlib/pandas native builds) so it runs on shared cPanel without external APIs or WebSockets.

1. **Create a subdomain** (recommended, e.g. `cad.yourdomain.org`) in cPanel → **Domains**, and enable AutoSSL (HTTPS).
2. **Create the Python app** in cPanel → **Software** → **Setup Python App** → **Create Application**:
   - **Python version:** `3.10` or `3.11` (whichever is available)
   - **Application root:** `cad2` (creates `/home/<user>/cad2`)
   - **Application URL:** `cad.yourdomain.org` (leave URI blank)
   - **Application startup file:** `passenger_wsgi.py`
   - **Application Entry point:** `application`
   - Click **Create**, then copy the **"Enter to the virtual environment"** command shown at the top of the page.
3. **Clone the repo and install dependencies** in cPanel → **Advanced** → **Terminal**:
   ```bash
   cd ~/cad2
   rm -f passenger_wsgi.py
   git clone https://github.com/medrescuetech/CAD2.git .
   # Paste the "source /home/<user>/virtualenv/cad2/3.x/bin/activate" command from step 2, then:
   pip install --upgrade pip
   pip install -r requirements-cpanel.txt
   ```
   *(If the repo is private, upload a ZIP of `main` via File Manager or use a read-only GitHub PAT in the clone URL.)*
4. **Configure environment variables** — either in cPanel → **Setup Python App** → **Environment variables** or by creating `~/cad2/.env` (`chmod 600 .env`, see `.env.cpanel.example`):
   - `SECRET_KEY`: generate via `python -c "import secrets; print(secrets.token_hex(32))"`
   - `FLASK_ENV`: `production`
   - `SKIP_WEBSOCKET_INIT`: `1` (defaulted automatically by `passenger_wsgi.py`)
   - `BASE_URL`: `https://cad.yourdomain.org`
   - `DATABASE_URL` *(optional)*: omit to use SQLite at `~/cad2/instance/app.db`, or set `mysql+pymysql://<db_user>:<db_pass>@localhost/<db_name>` using a database created in cPanel → **MySQL Databases**.
5. **Restart the app** in cPanel → **Setup Python App** → **Restart**, then open `https://cad.yourdomain.org/auth/login`.
   - First boot creates the database, seeds the default `admin` account, 3 starter triage packs (Medical/Fire/Police), and all 483 MPDS v5 case types.
   - Change the default `admin` password immediately after first login.
   - To upgrade later: back up `instance/app.db` (or dump MySQL), run `git pull` + `pip install -r requirements-cpanel.txt` in Terminal, and click **Restart** in Setup Python App.

## systemd unit

```ini
[Unit]
Description=CAD2 dispatch system
After=network.target

[Service]
WorkingDirectory=/opt/cad2
Environment=SECRET_KEY=<random-64-hex>
Environment=FLASK_ENV=production
Environment=PORT=5000
Environment=DATABASE_URL=postgresql://cad:pw@localhost/cad
ExecStart=/opt/cad2/venv/bin/python run_direct.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## Tests

```bash
SECRET_KEY=test ./venv/bin/pytest -o addopts='-q'
```

## Screens

`/call-taker` intake & routing · `/event-cad` event workspaces, location packs,
response rules · `/cad-main` dispatch console (units board, transfers, map) ·
`/cad-reports` incident query + CSV exports.
