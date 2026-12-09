#!/usr/bin/env python3
"""arr-watcher: auto-add ARM/Tdarr rips to Radarr/Sonarr.

Watches <WATCH_DIR>/{movies,tv} for stable .mkv/.mp4 files (Tdarr output),
then:
  movies -> Radarr lookup, auto-add if missing, trigger DownloadedMoviesScan
  tv     -> Sonarr lookup, auto-add series if missing, leave for Manual Import

Runs on TrueNAS as uid 568. Mount host /mnt/Storage/Media to /media so the
paths the watcher sees are identical to the paths Radarr/Sonarr see
(no path translation needed). If WATCH_DIR starts with /mnt/Storage/Media
(e.g. running on the rip box over NFS), paths are rewritten to /media for
API calls.

Stdlib only. State in /data/processed.json so restarts don't reprocess.
"""

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("arr-watcher")

# Config file (volume-mounted, e.g. TrueNAS host path -> /config) provides
# defaults; real environment variables override the file.
CONFIG_FILE = os.environ.get("CONFIG_FILE", "/config/api-keys.conf")


def load_file_config(path):
    cfg = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    cfg[k] = v
    except FileNotFoundError:
        return {}
    if cfg:
        log.info("Loaded %d keys from %s", len(cfg), path)
    return cfg


_file_cfg = load_file_config(CONFIG_FILE)


def cfg(name, default=""):
    return os.environ.get(name) or _file_cfg.get(name) or default


RADARR_URL = cfg("RADARR_URL", "http://192.168.1.38:30025").rstrip("/")
RADARR_KEY = cfg("RADARR_API_KEY")
SONARR_URL = cfg("SONARR_URL", "http://192.168.1.38:30113").rstrip("/")
SONARR_KEY = cfg("SONARR_API_KEY")
WATCH_DIR = cfg("WATCH_DIR", "/media/Disc_rips/encoded")
STATE_FILE = cfg("STATE_FILE", "/data/processed.json")
POLL = int(cfg("POLL_INTERVAL", "60"))
RADARR_ROOT = cfg("RADARR_ROOT", "/media")
SONARR_ROOT = cfg("SONARR_ROOT", "/media/shows")
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v"}

TITLE_YEAR_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<year>\d{4})\)")
JOBID_SUFFIX_RE = re.compile(r"_\d+$")


def api(base, key, method, path, body=None):
    url = base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Api-Key", key)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        log.error("%s %s -> HTTP %s: %s", method, path, e.code, detail)
        return None
    except Exception as e:  # noqa: BLE001 - network flakiness, keep polling
        log.error("%s %s failed: %s", method, path, e)
        return None


def to_arr_path(local_path):
    """Rewrite a local watch path to the path Radarr/Sonarr see."""
    if local_path.startswith("/mnt/Storage/Media"):
        return "/media" + local_path[len("/mnt/Storage/Media"):]
    return local_path


def strip_jobid(name):
    return JOBID_SUFFIX_RE.sub("", name).strip()


def parse_title_year(name):
    name = strip_jobid(os.path.splitext(name)[0])
    m = TITLE_YEAR_RE.match(name)
    if m:
        return m.group("title").strip(), int(m.group("year"))
    return name, None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def stable_files(root):
    """Yield video files whose size is unchanged since the last poll."""
    found = []
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in VIDEO_EXTS:
                found.append(os.path.join(dirpath, fn))
    return found


def handle_movie(fpath):
    parent = os.path.basename(os.path.dirname(fpath))
    title, year = parse_title_year(parent)
    if not year:
        title, year = parse_title_year(os.path.basename(fpath))
    log.info("Movie candidate: %s (%s) <- %s", title, year, fpath)

    term = urllib.parse.quote(f"{title} {year}" if year else title)
    results = api(RADARR_URL, RADARR_KEY, "GET", f"/api/v3/movie/lookup?term={term}") or []
    cand = None
    for r in results:
        if year and r.get("year") != year:
            continue
        cand = r
        break
    if cand is None and results:
        cand = results[0]
    if cand is None:
        log.warning("Radarr lookup found nothing for %s (%s), skipping", title, year)
        return "lookup_failed"

    if cand.get("id"):
        log.info("Already in Radarr (id=%s): %s", cand["id"], cand.get("title"))
    else:
        payload = dict(cand)
        payload["qualityProfileId"] = 1  # Any
        payload["rootFolderPath"] = RADARR_ROOT
        payload["monitored"] = True
        payload["addOptions"] = {"searchForMovie": False, "addMethod": "manual"}
        added = api(RADARR_URL, RADARR_KEY, "POST", "/api/v3/movie", payload)
        if not added or not added.get("id"):
            log.error("Radarr add failed for %s", title)
            return "add_failed"
        log.info("Added to Radarr (id=%s): %s", added.get("id"), added.get("title"))

    scan_path = to_arr_path(os.path.dirname(fpath))
    cmd = api(RADARR_URL, RADARR_KEY, "POST", "/api/v3/command",
              {"name": "DownloadedMoviesScan", "path": scan_path})
    log.info("Radarr scan triggered for %s (command id=%s)", scan_path,
             (cmd or {}).get("id"))
    return "import_queued"


def handle_tv(fpath):
    parent = os.path.basename(os.path.dirname(fpath))
    title, year = parse_title_year(parent)
    if title == os.path.basename(WATCH_DIR.rstrip("/")) or title in ("tv", "movies"):
        title, year = parse_title_year(os.path.basename(fpath))
    log.info("Series candidate: %s (%s) <- %s", title, year, fpath)

    term = urllib.parse.quote(f"{title} {year}" if year else title)
    results = api(SONARR_URL, SONARR_KEY, "GET", f"/api/v3/series/lookup?term={term}") or []
    cand = None
    for r in results:
        if year and r.get("year") != year:
            continue
        cand = r
        break
    if cand is None and results:
        cand = results[0]
    if cand is None:
        log.warning("Sonarr lookup found nothing for %s (%s), skipping", title, year)
        return "lookup_failed"

    if cand.get("id"):
        log.info("Already in Sonarr (id=%s): %s", cand["id"], cand.get("title"))
    else:
        payload = dict(cand)
        payload["qualityProfileId"] = 1  # Any
        payload["languageProfileId"] = 1
        payload["rootFolderPath"] = SONARR_ROOT
        payload["monitored"] = True
        payload["seasonFolder"] = True
        payload["addOptions"] = {"searchForMissingEpisodes": False,
                                 "searchForCutoffUnmetEpisodes": False}
        added = api(SONARR_URL, SONARR_KEY, "POST", "/api/v3/series", payload)
        if not added or not added.get("id"):
            log.error("Sonarr add failed for %s", title)
            return "add_failed"
        log.info("Added to Sonarr (id=%s): %s", added.get("id"), added.get("title"))

    # Deliberately no auto-scan: disc rips carry no SxxExx info, so the
    # episodes must be assigned once in Sonarr -> Series -> Import (Manual
    # Import) pointed at the staged folder below.
    log.info("QUEUED FOR MANUAL IMPORT in Sonarr: %s", to_arr_path(fpath))
    return "manual_import_needed"


def main():
    if not RADARR_KEY or not SONARR_KEY:
        log.error("RADARR_API_KEY and SONARR_API_KEY must be set. Exiting.")
        raise SystemExit(1)
    movies_dir = os.path.join(WATCH_DIR, "movies")
    tv_dir = os.path.join(WATCH_DIR, "tv")
    log.info("Watching %s (movies) and %s (tv)", movies_dir, tv_dir)
    state = load_state()
    sizes = {}
    while True:
        try:
            for kind, root in (("movie", movies_dir), ("tv", tv_dir)):
                if not os.path.isdir(root):
                    continue
                for fpath in stable_files(root):
                    if fpath in state:
                        continue
                    size = os.path.getsize(fpath)
                    if sizes.get(fpath) != size:
                        sizes[fpath] = size  # changed or first sighting; wait a poll
                        continue
                    sizes.pop(fpath, None)
                    try:
                        status = handle_movie(fpath) if kind == "movie" else handle_tv(fpath)
                    except Exception:  # noqa: BLE001 - never kill the loop on one file
                        log.exception("Failed processing %s", fpath)
                        status = "error"
                    state[fpath] = {"status": status, "time": time.time()}
                    save_state(state)
        except Exception:  # noqa: BLE001 - keep the watcher alive
            log.exception("Poll loop error")
        time.sleep(POLL)


if __name__ == "__main__":
    main()
