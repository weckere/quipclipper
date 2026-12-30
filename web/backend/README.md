# quipclipper-web

The web backend for [QuipClipper](../../README.md): a small FastAPI app that wraps
the QuipClipper engine so clips can be found and cut from a browser. See
[`docs/WEBAPP_PLAN.md`](../../docs/WEBAPP_PLAN.md) for the full design.

The backend serves the API and (in dev) the static frontend; in a real
deployment nginx fronts it. Two deployment paths are supported: Docker Compose
and a NixOS module.

## Deploy with Docker

See the [Docker Compose guide](../../docs/DEPLOY.md#docker-compose)
for a ready-to-edit `docker-compose.yml` using the prebuilt
GHCR images (a build-from-source variant is shown there too). For local development,
[`../docker-compose.yml`](../docker-compose.yml) builds from the working tree and
bind-mounts the frontend/nginx config so edits show up without a rebuild.

## Run locally (dev)

```bash
pip install -e ../..     # install the quipclipper engine (repo root)
pip install -e ".[dev]"  # install this backend + test deps
quipclipper-web          # serves on QC_BIND:QC_PORT (default 127.0.0.1:8000)
```

Then open the API directly, e.g. <http://127.0.0.1:8000/api/health>. In a real
deployment nginx serves the frontend and proxies `/api` to this process.

External tools on PATH: `ffmpeg`/`ffprobe` (required), `mkvmerge` (optional —
the preferred lossless cutting backend), and `yt-dlp` (optional — required for
YouTube sources). `/api/health` reports which are present.

## Configuration

Environment variables (mirrored by the NixOS module options):

| Var | Default | Purpose |
|---|---|---|
| `QC_MEDIA_ROOTS` | (empty) | `:`-separated whitelist of media dirs |
| `QC_CLIPS_DIR` | `./clips` | where finished clips are written |
| `QC_CLIPS_URL_PREFIX` | (empty) | URL prefix where a front proxy serves the clips dir directly; empty = download via the backend API |
| `QC_STATE_DIR` | `./state` | bookmark store, subtitle cache, etc. |
| `QC_BIND` | `127.0.0.1` | backend listen address |
| `QC_PORT` | `8000` | backend listen port |
| `QC_MAX_CONCURRENT_JOBS` | `2` | ffmpeg job cap |
| `QC_PASSWORD` | (unset) | when set on the **nginx** service, gates the whole site with HTTP basic auth (`/api/config` reports it as `auth_required` only when the **app** service has it too) |
| `QC_USERNAME` | `quip` | basic-auth username (used only when `QC_PASSWORD` is set) |
| `QC_SUBTITLE_LANGS` | `en` | ordered subtitle-language auto-select preference (comma-separated, e.g. `eng,spa`); the web app's **Subtitle languages** setting overrides it per browser |
| `QC_YTDLP_ARGS` | `--socket-timeout 10 --extractor-retries 1` | extra args prepended to every `yt-dlp` call (fail-fast so a hung YouTube endpoint doesn't stall a fetch for ~80s). Override to tune; set empty for yt-dlp's defaults |
| `QC_YOUTUBE_DIR` | (unset) | where downloaded YouTube videos are written. Unset = private in the state dir. Set to a real folder (ideally under a media root) and a download lands as `<Title> [<id>].mp4` with a `.vtt` sidecar — a browsable, dialogue-searchable library item |
| `QC_PUBLIC_URL` | (unset) | this server's base URL as other machines reach it (e.g. `https://quip.example`, a path prefix is fine). "Send to LeadStinger" puts it in the `leadstinger://quip` link LeadStinger downloads the clip from, and deep links need it. Unset = Send to LeadStinger links name the advertised URL (`state_dir/advertise.json`), else the base URL the request reached the app at |
| `QC_PAIRING` | `1` | pairing (`/api/pair`): apps ask for access, a person allows them, and they get their own client token. `0` = every `/api/pair` route answers 404 |
| `QC_SERVER_NAME` | (host name) | the name apps show for this server (`/api/config`'s `server_name`), at most 63 characters |
| `QC_ADVERTISE` / `QC_ADVERTISE_PORT` | (off) | for `quipclipper-web advertise` only: `1` announces the server over mDNS (`_quipclipper._tcp`), on the port browsers use. Tailnet-only installs: leave it off |
| `QC_JELLYFIN_URL` | (unset) | Jellyfin's base URL, for Now playing (`GET /api/jellyfin/sessions`). Off unless an API key is set too |
| `QC_JELLYFIN_API_KEY` / `QC_JELLYFIN_API_KEY_FILE` | (unset) | a Jellyfin API key, or a file holding it (an unreadable file = off, not a failed start) |
| `QC_JELLYFIN_PATH_MAP` | (unset) | Jellyfin's paths → the media roots: `<jellyfin>=<local>` pairs separated by `:` or `;` (`\` makes the next character literal), or JSON (`{"/movies": "/srv/movies"}`); longest prefix wins |
| `QC_HOOK_TOKEN` / `QC_HOOK_TOKEN_FILE` | (unset) | low-privilege token(s) for the re-index hooks (Bazarr, Sonarr, Radarr): accepted only on `/api/index/file`, 403 anywhere else. See [`../../docs/HOOKS.md`](../../docs/HOOKS.md) |
| `QC_UPDATE_CHECK` | `1` | the daily check for updates (GitHub's latest release; never updates); `0` = off until set under Settings ▸ Updates, which wins once set |
| `QC_INSTALL` / `QC_BUILD_COMMIT` | `pip` / *(none)* | this build: how it was installed (`docker`, `nixos`, `nix`, `pip`: the update steps) and a dev build's commit ("dev build <sha>, ahead of X.Y.Z"); the Docker image and the Nix packaging set them |
| `QC_INDEX_CHECK_INTERVAL` | `3600` | seconds between the timestamp-only checks for subtitles changed since indexing (idle I/O priority; never re-indexes); `0` = off |
| `QC_HLS_CACHE_MB` | `10240` | MiB the player's HLS segments may take under `<state>/hls/`; over it the least recently played go (never the last five minutes of what is playing); `0` = keep only those |
| `QC_PATH_MAP` | (unset) | the hooks' paths → the media roots: `<theirs>=<local>` pairs separated by `:` or `;` (`\` makes the next character literal), or JSON (`{"/tv": "/srv/shows"}`); longest prefix wins |
| `QC_PROXY_SECRET` | (unset) | defence-in-depth: when set on **both** services, nginx injects it and the backend rejects any request that reaches port 8000 without it (except `/api/health`), blocking direct hits that bypass nginx |
| `QC_FORWARDED_ALLOW_IPS` | `127.0.0.1,::1` | peers (addresses or CIDR networks) whose `X-Real-IP` and `Tailscale-User-Login`/`-Name` say who a pairing request came from: the bundled nginx. From anyone else they're ignored. The Docker app image sets the private ranges. See [`../../docs/API.md`](../../docs/API.md) (Pairing, Who is asking) |
| `QC_API_TOKEN` | (unset) | token(s) for programmatic clients (comma-separated for rotation); a client sends it as `X-API-Key`/`Bearer`/`-u api:<token>` and is then exempt from the CSRF header. Set on **both** services so `-u api:<token>` also passes the basic-auth gate. See [`../../docs/API.md`](../../docs/API.md) |

The backend has **no auth of its own** — the nginx front is the only gate. Two
built-in defences back that up: every state-changing request must carry an
`X-Quipclipper` header (a CSRF guard the frontend sends automatically), and
`QC_PROXY_SECRET` (above) lets the backend refuse traffic that didn't come
through nginx. Keep `QC_BIND` on loopback unless another proxy fronts it.

**Driving the API from agents/scripts:** set `QC_API_TOKEN` and use it as shown
in [`../../docs/API.md`](../../docs/API.md) — the full endpoint reference, auth
options, and worked examples. The live schema is at `/openapi.json` (`/docs` for
Swagger UI).

**Hardware video transcode:** the backend auto-detects an Intel iGPU at
`/dev/dri/renderD128` (probed once, reported as `hw_encode` in `/api/config`) and
uses `h264_vaapi` (Quick Sync via VAAPI) — for both the **browser-preview** video
re-encode and the **clip output** re-encode (Exact / `--no-lossless`) — falling
back to software `libx264` if the GPU encode fails. (Lossless cuts are stream
copies, so they never hit the encoder.) Pass the device into the container to
enable it (see [`docs/DEPLOY.md`](../../docs/DEPLOY.md), "hardware video transcode"). Override the node with
`QC_VAAPI_DEVICE` (e.g. a second GPU's `/dev/dri/renderD129`); set
`LIBVA_DRIVER_NAME` (`iHD` for Gen8+ Intel) if libva doesn't auto-select.

## Test

```bash
pytest
```
