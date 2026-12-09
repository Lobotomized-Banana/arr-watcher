# arr-watcher (TrueNAS)

Watches Tdarr-encoded rips and files them into Radarr/Sonarr automatically.

- `encoded/movies/*.mkv` → Radarr lookup → auto-add (Any profile, root `/media`) → `DownloadedMoviesScan` → lands in `/media/<Movie (Year)>/`
- `encoded/tv/*.mkv` → Sonarr lookup → auto-add series (Any profile, root `/media/shows`) → **stays queued for one Manual Import per disc** (disc rips carry no SxxExx info, so episodes need one confirmation in Sonarr → Activity → Manual Import)

## 1. Tdarr libraries (on TrueNAS)

Make sure the Tdarr container mounts the host path **/mnt/Storage/Media → /media**
(same mapping your Radarr/Sonarr use). Then create two libraries:

| Library | Source | Output | Flow |
|---|---|---|---|
| Disc Rips – Movies | `/media/Disc_rips/completed/movies` | `/media/Disc_rips/encoded/movies` | HEVC MKV transcode, **preserve folder structure + filenames** |
| Disc Rips – TV | `/media/Disc_rips/completed/tv` | `/media/Disc_rips/encoded/tv` | HEVC MKV transcode, **preserve folder structure + filenames** |

Rules:
- Output **MKV**, keep the `Title (Year)` folder names ARM creates (the watcher parses them).
- Do NOT point Tdarr output at the final library. `encoded/` is staging.
- Do NOT delete the `completed/` original until the arr import is confirmed.

## 2. Deploy on TrueNAS (via GHCR)

Once pushed to GitHub, Actions builds and publishes the image to
`ghcr.io/<your-user>/arr-watcher:latest` automatically. On TrueNAS:

```bash
# make the package visible: GitHub → profile → Packages → arr-watcher
# → Package settings → Change visibility (public), or grant the TrueNAS
# user access for a private package
docker pull ghcr.io/<your-user>/arr-watcher:latest
```

then point the compose file at it instead of building:

```yaml
services:
  arr-watcher:
    image: ghcr.io/<your-user>/arr-watcher:latest
    # build: .   # no longer needed
```

Manual alternative (no Actions): from any logged-in machine,

```bash
echo "$CR_PAT" | docker login ghcr.io -u <your-user> --password-stdin
docker tag arr-watcher:1.0 ghcr.io/<your-user>/arr-watcher:1.0
docker push ghcr.io/<your-user>/arr-watcher:1.0
```

(`CR_PAT` = a classic PAT with `write:packages`, or a fine-grained token
with Packages read/write on this repo.)

## 3. First live test

```bash
# copy this folder to TrueNAS, e.g. /mnt/Storage/Media/Disc_rips/arr-watcher
# or /root/arr-watcher. Then pick ONE config style:
#
# A) volume-mounted config file (recommended on TrueNAS):
cp config/api-keys.conf.template config/api-keys.conf
nano config/api-keys.conf   # paste your Radarr + Sonarr API keys
mkdir -p data
docker compose up -d --build
#
# B) .env file instead of the mounted config:
# cp .env.template .env && nano .env   (env vars override the config file)
docker logs -f arr-watcher
```

The container runs as `568:568`, mounts `/mnt/Storage/Media:/media`
(identical to the arrs' view, so no path translation), and keeps state in
`./data/processed.json`.

## 3. First live test

1. Run one movie through Tdarr so an `.mkv` lands in
   `/media/Disc_rips/encoded/movies/<Title (Year)>/`.
2. Watch `docker logs -f arr-watcher`: you should see lookup → added (or
   already in library) → scan triggered.
3. Check Radarr → Activity → Queue, then the movie folder under `/media/`.

TV discs: after the watcher adds the series, go to
Sonarr → Series → Import (Manual Import), point at
`/media/Disc_rips/encoded/tv/<Series>/`, assign episodes once.

## Notes

- `.env` holds API keys: `chmod 600 .env`.
- Files already processed are recorded in `data/processed.json`; delete an
  entry to reprocess that file.
- Movies already in Radarr are skipped to a scan (no duplicate add).
