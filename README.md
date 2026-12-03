# Cinder Usenet Bridge

A single-container bridge for existing **Prowlarr + SABnzbd** installations on the **same Docker host**. It searches your configured sources, queues downloads in SABnzbd, and serves finished media directly to Cinder.

**No debrid, bundled services, or external Python packages required.**

## Features

- Ebooks, audiobooks, comics, manga/manhwa, and magazines.
- Multiple configured sources supported through Prowlarr.
- Real media format labels, not `nzb`.
- Optional multi-file selection and ordered audiobook downloads.
- Optional cleanup of bridge-created downloads.
- Secure, expiring file URLs and read-only downloads by default.

## Requirements

- Prowlarr and SABnzbd already running on the same Docker host.
- Sources configured and enabled in Prowlarr.
- Full API keys for both services.
- SABnzbd's completed downloads available as an absolute host path.

## 1. Configure SABnzbd

Create a category named **`cinder`**. Give it a dedicated output folder and enable **Repair + Unpack + Delete**. Use the same category in Prowlarr's SABnzbd download client if configured.

## 2. Configure the bridge

```sh
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Edit `.env` with:

| Setting | Value |
|---|---|
| `PROWLARR_URL` / `SABNZBD_URL` | Existing service URLs |
| `PROWLARR_API_KEY` / `SABNZBD_API_KEY` | Existing full API keys |
| `BRIDGE_API_KEY` | Newly generated key for Cinder |
| `DOWNLOADS_HOST_PATH` | Absolute host path containing SABnzbd downloads |
| `DOWNLOADS_MOUNT_MODE` | `ro` normally; `rw` only for cleanup |

The bridge discovers its completed category path from SABnzbd automatically. No separate container download path is needed.

For Docker Desktop, use `http://host.docker.internal:9696` and `http://host.docker.internal:8080` when those ports are published. On Linux, use the host LAN IP or the existing Docker network's service addresses.

## 3. Start the bridge

```sh
docker compose up -d --build
curl http://localhost:8787/health
```

Only the bridge is started. Your existing services remain unchanged.

## 4. Configure Cinder

In Cinder, open **Settings → Extensions → Add Repository** and add:

```text
https://raw.githubusercontent.com/4d111/cinder-usenet-bridge/main/extension/repo.json
```

Install **Usenet Bridge**. The GitHub repository includes the extension, manifest, bridge, and setup files, so no separate paste host is needed.

For a different deployment, publish `extension/usenet-bridge.js` at a raw HTTPS URL and point `extension/repo.json`'s `scriptUrl` to it, then host that repository JSON.

In **Usenet Bridge** settings:

- **Bridge URL:** your bridge's HTTPS or LAN URL.
- **Bridge API Key:** `.env` `BRIDGE_API_KEY`.
- **Search Content:** all media or one type.
- **Result Limit:** number of displayed results; mixed types are interleaved.
- **File Index:** optional for multi-file releases; blank chooses the preferred media automatically.
- **Acknowledge Download:** enable only if using delete-after-download cleanup.

For remote access, use authenticated HTTPS. Plain HTTP is intended for trusted LAN use only.

## Optional cleanup

**Disabled by default.** Only bridge-created completed job folders are eligible; unrelated SABnzbd downloads are never touched.

Enable both:

```dotenv
CLEANUP_ENABLED=true
DOWNLOADS_MOUNT_MODE=rw
```

Then choose either:

```dotenv
# Delete after a valid download result is acknowledged in Cinder
DELETE_AFTER_DOWNLOAD=true

# Or retain bridge-created completed jobs for a period
CLEANUP_AFTER_DAYS=7
```

Restart with `docker compose up -d --build`. SABnzbd history is retained.

## Verification

```sh
npm test
npm run check
docker compose --env-file .env.example config --quiet
docker compose build
```

Tests are mocked and require no service credentials or real downloads.

## Security

- Never commit `.env` or `data/`.
- Downloads are read-only unless cleanup is explicitly enabled.
- File access is restricted to bridge-created jobs beneath the configured category folder.
- Signed download URLs expire after 30 minutes.
