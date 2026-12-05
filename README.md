# Vitodens Smart — companion app for ViCare

A mobile-friendly local web app for the Viessmann Vitodens 100-W, using the official Viessmann Cloud API. ViCare continues to work independently.

## Run

1. Install Python 3.10+ and run `pip install -r requirements.txt`.
2. Sign in at https://developer.viessmann-climatesolutions.com/ with your existing ViCare account.
3. Create an OAuth API client with redirect URI **`http://localhost:5000/callback`**. Copy the **Client ID** (not the password or secret). Some portal setups may require an HTTPS callback; if so, use an HTTPS reverse proxy and set REDIRECT_URI to its public callback URL.
4. Set environment variables:
   - macOS/Linux: `export VIESSMANN_CLIENT_ID='YOUR_CLIENT_ID'`
   - Windows PowerShell: `$env:VIESSMANN_CLIENT_ID='YOUR_CLIENT_ID'`
5. Run `python app.py`, open http://localhost:5000 and tap **Connect**.

For local OAuth, use `http://localhost:5000` and register `http://localhost:5000/callback` as the callback. If `REDIRECT_URI` uses `localhost` or `127.0.0.1`, the app redirects dashboard, login, and callback requests to that configured origin before processing OAuth; do not switch hostnames or ports during sign-in.
If `FLASK_SECRET_KEY` is unset, the app uses a stable key saved in its SQLite database. If you set the variable yourself, keep the same value across restarts. Changing the key invalidates the signed session; set the final key first, then start a fresh sign-in. A restart alone does not invalidate an attempt when the same database and key are retained.

To open it on your iPhone, deploy behind HTTPS with secure session cookies and a persistent server-side token store; `localhost` on the iPhone refers to the phone itself. This starter version is intended for local development on your computer, not internet-exposed production use.

## Notes

- OAuth authorization code + PKCE. Tokens are kept in the Python process memory, not in browser localStorage.
- Uses the current `/iot/v2/features` endpoint, not retired v1 feature endpoints.
- Discovers installation, gateway, and device IDs after login.
- Commands are shown only when the device reports `isExecutable: true`, and server checks again before executing.
- Only supports command parameters reported by the device; actual device availability depends on API subscription and firmware.
- Refreshes every 90 seconds to reduce API-limit risk; commands and device discovery add requests.
- For a production app, add HTTPS, persistent encrypted token storage, CSRF protection for POST endpoints, access controls, a durable session store, proper multi-device selection, and audited command whitelists.
- A Wi-Fi module label can include network credentials. Never publish that label or its QR code publicly.

References: https://developer.viessmann-climatesolutions.com/start.html and https://developer.viessmann-climatesolutions.com/start/news/important-updates-to-viessmann-api-effective-30-04-2025.html

## Smart programs (experimental)

The Smart programs section supports day/night DHW target changes, a timed DHW setpoint boost, and heating circuit 1 normal-program target changes at selected times. These controls are enabled only when the Viessmann API reports the matching command executable. All schedules default to every day and use `Europe/Bucharest`; set `APP_TIMEZONE` to another IANA timezone if necessary.

**Limitations:** This is an experimental local scheduler, not a boiler-native time program. The Flask process must remain running, with one scheduler worker, network access and a valid OAuth session. OAuth tokens are held in memory and are lost after a restart, so automatic actions cannot work until re-login. A failed restore is retained for retry, but a power outage or lost credentials can leave the boosted setpoint active. Verify changes in ViCare. Never expose the development server directly to the internet. The app does not yet reconcile edits made concurrently in ViCare. The heating schedule sets the *normal room-target program temperature*, not flow temperature, and may not affect an inactive operating mode. A proper production version needs persistent encrypted token storage, CSRF protection, retry/backoff, startup recovery, scheduler leadership, capability-aware UI and dedicated device testing.

Boost is not Viessmann's one-time DHW cylinder charge: it temporarily changes the target temperature and restores it later. Use a safe DHW temperature appropriate for your plumbing and follow the boiler manufacturer's hygiene recommendations.

## Gas-consumption history

The dashboard stores readings only from Viessmann's distinct `heating.gas.consumption.heating` and `heating.gas.consumption.dhw` features. The device may not expose either feature, and its reported unit is preserved as-is (for example, `cubicMeter` or `kilowattHour`); the app does not infer consumption from temperatures or convert units.

History is saved when an authenticated `/api/status` request successfully fetches device features. The dashboard makes this request every 90 seconds while open, so collection starts now, requires the app to remain running and connected, and has no backfill. Samples are stored in the existing SQLite database (`SCHEDULE_DB`, default `vitodens-schedules.sqlite3`) and remain available after restarting when the same browser session is used. If `FLASK_SECRET_KEY` is not set, a stable local session-signing key is created in that database; keep the database file with the app data. Clearing browser site data, changing `FLASK_SECRET_KEY`, or moving to a different database starts a new local owner context.

OAuth `state` and PKCE verifiers are stored in the local SQLite database, not in the browser cookie. Each attempt is bound to the initiating browser session, expires after 10 minutes, and is consumed once. Keep the database file and browser session intact through sign-in; changing the signing key or losing the database requires a new sign-in attempt.

Use the history date inputs to filter captured observations. The API returns period arrays (`day`, `week`, `month`, `year`) without an exposed calendar date for every array element. Charts therefore show the API's indexed values as returned, with one line per saved snapshot; the selected date range applies to snapshot capture dates. The UI does not label array positions as specific days or calculate per-day totals.
