#!/usr/bin/env python3
"""
Jellyfin Smart DLNA/UPnP Slicing & Caching Proxy

Runs on 127.0.0.1:8097 behind Nginx Endpoint 6 (/dlna/.+/contentdirectory/control).
Solves Jellyfin DLNA plugin timeouts on massive playlists (6,000+ tracks) and
incompatible UPnP SOAP dialects (e.g. Yamaha MusicCast vs WiiM vs Jellyfin):

1. Indexes audio playlists in memory directly from Nginx's cached REST API
   (/playlists/{id}/items?...) and serves arbitrary BrowseDirectChildren slices
   (RequestedCount=1, 8, 10, 100, 500, any StartingIndex, any SortCriteria, any
   XML namespace prefix) in < 5ms.
2. Serves BrowseMetadata in < 1ms for indexed tracks.
3. Normalizes SOAP cache keys for all other Browse requests and slices sub-pages
   from cached full-container responses (with stale-while-revalidate & singleflight).
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass
from urllib.parse import urlparse
from xml.sax.saxutils import escape, quoteattr
import xml.etree.ElementTree as ET
import urllib.request
import urllib.error
import threading
import uuid
import json
import time
import sys
import re
import os

# === CONFIGURATION ===
LISTEN_HOST = os.environ.get("DLNA_PROXY_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("DLNA_PROXY_PORT", "8097"))
CACHE_BASE = os.environ.get("JELLYFIN_CACHE_URL", "http://127.0.0.1:8096").rstrip("/")
ORIGIN_BASE = os.environ.get("JELLYFIN_ORIGIN_URL", "http://127.0.0.1:8095").rstrip("/")
PUBLIC_BASE = os.environ.get("JELLYFIN_PUBLIC_BASE", "http://127.0.0.1:8096").rstrip("/")
API_TOKEN = os.environ.get("JELLYFIN_API_TOKEN", "")
DLNA_CONFIG_PATH = os.environ.get(
    "JELLYFIN_DLNA_CONFIG",
    "/var/lib/jellyfin/plugins/configurations/Jellyfin.Plugin.Dlna.xml",
)
FALLBACK_USER_ID = os.environ.get("JELLYFIN_DLNA_USER_ID", "").strip()
DEVICE_PROFILE_ID = os.environ.get("JELLYFIN_DLNA_PROFILE_ID", "").strip()
DLNA_SERVER_ID = os.environ.get("JELLYFIN_DLNA_SERVER_ID", "").strip()
SSDP_FRIENDLY_NAME = os.environ.get("SSDP_FRIENDLY_NAME", "Jellyfin Cache Proxy")
DESCRIPTION_XML_PATH = os.environ.get("DESCRIPTION_XML_PATH", "/etc/jellyfin-proxy/description.xml")


def default_device_uuid(public_base=None):
    base = (public_base or PUBLIC_BASE).rstrip("/")
    location_url = f"{base}/jellyfin-proxy/description.xml"
    return f"uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'jellyfin-cache-proxy:{location_url}')}"


def _normalize_device_uuid(raw_uuid):
    cleaned = (raw_uuid or "").strip()
    if not cleaned:
        return default_device_uuid(PUBLIC_BASE)
    return cleaned if cleaned.startswith("uuid:") else f"uuid:{cleaned}"


SSDP_DEVICE_UUID = _normalize_device_uuid(os.environ.get("SSDP_DEVICE_UUID", ""))

FEISHIN_FIELDS = (
    "Fields=Genres&Fields=DateCreated&Fields=MediaSources&Fields=ChildCount"
    "&Fields=ParentId&Fields=SortName&Fields=PrimaryImageAspectRatio&Fields=MediaSourceCount"
)

PLAYLIST_LIST_TTL = 1800  # 30 minutes
PLAYLIST_TTL = 4 * 3600  # 4 hours fresh; stale served immediately while refreshing
SOAP_CACHE_FRESH_TTL = 6 * 3600  # 6 hours
SOAP_CACHE_STALE_TTL = 24 * 3600  # 24 hours
UPSTREAM_TIMEOUT = 180

DIDL_HEADER = (
    '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
    'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
)
DIDL_FOOTER = "</DIDL-Lite>"

PROTOCOL_INFO_MAP = {
    "flac": "http-get:*:audio/flac:DLNA.ORG_PN=FLAC;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "m4a": "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "mp4": "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "aac": "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "mp3": "http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "wav": "http-get:*:audio/wav:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "ogg": "http-get:*:audio/ogg:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "opus": "http-get:*:audio/opus:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "wma": "http-get:*:audio/x-ms-wma:DLNA.ORG_PN=WMABASE;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "aiff": "http-get:*:audio/aiff:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
    "aif": "http-get:*:audio/aiff:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000",
}


def detect_default_user_id():
    if FALLBACK_USER_ID:
        return FALLBACK_USER_ID.replace("-", "").lower()
    try:
        if os.path.exists(DLNA_CONFIG_PATH):
            tree = ET.parse(DLNA_CONFIG_PATH)
            root = tree.getroot()
            for el in root.iter():
                if local_name(el.tag) == "DefaultUserId" and el.text:
                    uid = el.text.strip().replace("-", "").lower()
                    if len(uid) == 32:
                        return uid
    except Exception as e:
        print(f"[WARN] Could not parse {DLNA_CONFIG_PATH}: {e}", file=sys.stderr)
    return ""


def local_name(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def format_uuid(id_str):
    clean = (id_str or "").replace("-", "").lower()
    if len(clean) == 32:
        return f"{clean[0:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:32]}"
    return id_str


def format_duration(ticks):
    if not ticks or ticks <= 0:
        return ""
    total_sec = ticks // 10_000_000
    rem_ticks = ticks % 10_000_000
    hh = total_sec // 3600
    mm = (total_sec % 3600) // 60
    ss = total_sec % 60
    if rem_ticks == 0:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    ms = rem_ticks // 10_000
    return f"{hh:02d}:{mm:02d}:{ss:02d}.{ms:03d}"


KNOWN_AUDIO_EXTS = ("flac", "m4a", "mp3", "wav", "ogg", "opus", "wma", "aiff", "aif", "aac", "mp4")


def normalize_container(raw_container, path=""):
    if path:
        _, ext = os.path.splitext(path)
        ext = ext.lstrip(".").lower()
        if ext in KNOWN_AUDIO_EXTS:
            return "m4a" if ext == "mp4" else ext

    raw = (raw_container or "").lower().strip().lstrip(".")
    if "," in raw:
        parts = [p.strip().lstrip(".") for p in raw.split(",") if p.strip()]
        for pref in ("m4a", "flac", "mp3", "opus", "ogg", "wav", "aac", "wma", "aiff", "aif"):
            if pref in parts:
                return pref
        if "mp4" in parts:
            return "m4a"
        if parts:
            return parts[0]
    if raw == "mp4":
        return "m4a"
    return raw or "flac"


def protocol_info_for(container):
    ext = (container or "").lower().lstrip(".")
    if ext in PROTOCOL_INFO_MAP:
        return PROTOCOL_INFO_MAP[ext]
    mime = ext or "mpeg"
    return f"http-get:*:audio/{mime}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01D00000000000000000000000000000"


def rewrite_public_urls(xml_bytes, public_base=None, origin_base=None):
    pub = (public_base or PUBLIC_BASE).rstrip("/")
    orig = (origin_base or ORIGIN_BASE).rstrip("/")
    text = xml_bytes.decode("utf-8", errors="replace")
    text = text.replace(f"{orig}/", f"{pub}/")
    text = text.replace("http://127.0.0.1:8095/", f"{pub}/")
    text = text.replace("http://127.0.0.1/", f"{pub}/")

    pub_parsed = urlparse(pub)
    if pub_parsed.hostname:
        text = re.sub(rf"http://{re.escape(pub_parsed.hostname)}/", f"{pub}/", text)

    orig_parsed = urlparse(orig)
    if orig_parsed.hostname:
        if orig_parsed.port:
            text = re.sub(
                rf"http://{re.escape(orig_parsed.hostname)}:{orig_parsed.port}/",
                f"{pub}/",
                text,
            )
        text = re.sub(rf"http://{re.escape(orig_parsed.hostname)}/", f"{pub}/", text)

    return text.encode("utf-8")


@dataclass
class PlaylistEntry:
    tracks: list
    is_audio: bool
    fetched_at: float
    update_id: str = "1"


@dataclass
class SoapCacheEntry:
    body: bytes
    fetched_at: float


@dataclass
class ContainerEntry:
    didl_open: str
    elements: list
    total: int
    update_id: str
    fetched_at: float


class DlnaProxyState:
    def __init__(self):
        self.user_id = detect_default_user_id()
        self.server_id = format_uuid(DLNA_SERVER_ID) if DLNA_SERVER_ID else ""
        self.lock = threading.RLock()

        self.playlist_ids = set()
        self.playlist_meta = {}
        self.playlist_ids_fetched_at = 0.0

        self.playlist_cache = {}  # pid -> PlaylistEntry
        self.playlist_locks = {}  # pid -> threading.Lock
        self.refreshing_playlists = set()

        self.tracks_by_id = {}  # track_id -> (compact_track_dict, pid)

        self.soap_cache = {}  # norm_key -> SoapCacheEntry
        self.soap_locks = {}  # norm_key -> threading.Lock
        self.refreshing_soap = set()

        self.container_cache = {}  # (uri, oid, sort_criteria) -> ContainerEntry
        self.refreshing_containers = set()

        self.counters = {
            "slice_hit": 0,
            "meta_hit": 0,
            "container_slice": 0,
            "soap_hit": 0,
            "soap_stale": 0,
            "miss": 0,
            "bypass": 0,
            "errors": 0,
        }

    def inc(self, name):
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + 1

    def get_playlist_lock(self, pid):
        with self.lock:
            if pid not in self.playlist_locks:
                self.playlist_locks[pid] = threading.Lock()
            return self.playlist_locks[pid]

    def get_soap_lock(self, key):
        with self.lock:
            if key not in self.soap_locks:
                self.soap_locks[key] = threading.Lock()
            return self.soap_locks[key]

    def ensure_user_id(self):
        with self.lock:
            if self.user_id:
                return self.user_id
        if not API_TOKEN:
            print("[WARN] JELLYFIN_API_TOKEN is not set; cannot auto-detect Jellyfin user_id.", file=sys.stderr)
            return ""
        url = f"{ORIGIN_BASE}/Users"
        req = urllib.request.Request(url, headers={"Authorization": f'MediaBrowser Token="{API_TOKEN}"'})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                users = json.loads(resp.read().decode("utf-8"))
            if isinstance(users, list) and users:
                selected = next(
                    (u for u in users if (u.get("Policy") or {}).get("IsAdministrator")),
                    users[0],
                )
                uid = (selected.get("Id") or "").replace("-", "").lower()
                if len(uid) == 32:
                    with self.lock:
                        self.user_id = uid
                    print(f"[INFO] Auto-detected Jellyfin user_id={uid} ({selected.get('Name', '')})")
                    return uid
        except Exception as e:
            print(f"[WARN] Failed to auto-detect Jellyfin user_id: {e}", file=sys.stderr)
        return ""

    def ensure_server_id(self):
        with self.lock:
            if self.server_id:
                return self.server_id
        url = f"{ORIGIN_BASE}/System/Info/Public"
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            raw_id = (info.get("Id") or "").strip()
            if raw_id:
                sid = format_uuid(raw_id)
                with self.lock:
                    self.server_id = sid
                print(f"[INFO] Auto-detected Jellyfin server_id={sid}")
                return sid
        except Exception as e:
            print(f"[WARN] Failed to auto-detect Jellyfin server_id: {e}", file=sys.stderr)
        return ""

    def refresh_playlist_ids(self, force=False):
        now = time.time()
        with self.lock:
            if not force and self.playlist_ids and (now - self.playlist_ids_fetched_at < PLAYLIST_LIST_TTL):
                return self.playlist_ids

        uid = self.ensure_user_id()
        if not uid:
            print("[WARN] Cannot refresh playlist IDs without user_id.", file=sys.stderr)
            with self.lock:
                return self.playlist_ids

        url = f"{ORIGIN_BASE}/Items?IncludeItemTypes=Playlist&Recursive=true&UserId={uid}&Fields=ChildCount"
        req = urllib.request.Request(url, headers={"Authorization": f'MediaBrowser Token="{API_TOKEN}"'})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = data.get("Items", [])
            new_ids = set()
            new_meta = {}
            for it in items:
                pid = (it.get("Id") or "").lower()
                if pid:
                    new_ids.add(pid)
                    new_meta[pid] = {
                        "name": it.get("Name", ""),
                        "child_count": it.get("ChildCount") or 0,
                    }
            with self.lock:
                self.playlist_ids = new_ids
                self.playlist_meta = new_meta
                self.playlist_ids_fetched_at = time.time()
            return new_ids
        except Exception as e:
            print(f"[WARN] Failed to refresh playlist IDs: {e}", file=sys.stderr)
            with self.lock:
                return self.playlist_ids

    def is_known_playlist(self, object_id):
        oid = (object_id or "").lower()
        if not oid:
            return False
        with self.lock:
            known = oid in self.playlist_ids
            age = time.time() - self.playlist_ids_fetched_at
        if known:
            if age > PLAYLIST_LIST_TTL:
                threading.Thread(target=self.refresh_playlist_ids, daemon=True).start()
            return True
        if age > 60:
            ids = self.refresh_playlist_ids()
            return oid in ids
        return False

    def _compact_track(self, item):
        tid = (item.get("Id") or "").lower()
        ms_list = item.get("MediaSources") or []
        ms = ms_list[0] if ms_list else {}
        container = normalize_container(ms.get("Container") or item.get("Container"), ms.get("Path") or "")
        size = ms.get("Size")
        etag = ms.get("ETag") or ""
        duration_ticks = ms.get("RunTimeTicks") or item.get("RunTimeTicks") or 0

        bitrate = None
        channels = None
        sample_rate = None
        for stream in ms.get("MediaStreams") or []:
            if stream.get("Type") == "Audio":
                bitrate = stream.get("BitRate")
                channels = stream.get("Channels")
                sample_rate = stream.get("SampleRate")
                break

        premiere = item.get("PremiereDate") or ""
        if len(premiere) >= 10:
            date_str = premiere[:10]
        elif item.get("ProductionYear"):
            date_str = str(item["ProductionYear"])
        else:
            date_str = ""

        img_tags = item.get("ImageTags") or {}
        if img_tags.get("Primary"):
            img_item_id = tid
            img_tag = img_tags["Primary"]
        elif item.get("AlbumId") and item.get("AlbumPrimaryImageTag"):
            img_item_id = item["AlbumId"].lower()
            img_tag = item["AlbumPrimaryImageTag"]
        else:
            img_item_id = ""
            img_tag = ""

        return {
            "id": tid,
            "uuid": format_uuid(tid),
            "title": item.get("Name") or "Unknown",
            "date": date_str,
            "genres": (item.get("Genres") or [])[:3],
            "artists": item.get("Artists") or [],
            "album_artist": item.get("AlbumArtist") or "",
            "album": item.get("Album") or "",
            "track_num": item.get("IndexNumber"),
            "duration_ticks": duration_ticks,
            "container": container,
            "size": size,
            "bitrate": bitrate,
            "channels": channels,
            "sample_rate": sample_rate,
            "etag": etag,
            "img_item_id": img_item_id,
            "img_tag": img_tag,
        }

    def _fetch_playlist_from_rest(self, pid, allow_schedule=True):
        # Match Endpoint 1 key used by jellyfin-cache-prewarm.py so Nginx REST cache is a HIT
        query_path = f"/playlists/{pid}/items?{FEISHIN_FIELDS}&IncludeItemTypes=Audio&UserId={self.user_id}"
        headers = {
            "Authorization": f'MediaBrowser Token="{API_TOKEN}"',
            "Accept-Encoding": "identity",
        }
        t0 = time.time()
        with urllib.request.urlopen(urllib.request.Request(f"{CACHE_BASE}{query_path}", headers=headers), timeout=UPSTREAM_TIMEOUT) as resp:
            cache_st = resp.headers.get("X-Cache-Status", "-")
            raw = resp.read()
        data = json.loads(raw.decode("utf-8"))
        raw_items = data.get("Items", [])

        # Jellyfin ignores IncludeItemTypes=Audio on playlists; skip video-only playlists so they fall back to :8095
        audio_items = [it for it in raw_items if it.get("Type") == "Audio" or it.get("MediaType") == "Audio"]
        if not audio_items:
            entry = PlaylistEntry(tracks=[], is_audio=False, fetched_at=time.time(), update_id="1")
        else:
            missing_ms = sum(1 for it in audio_items if not it.get("MediaSources"))
            if missing_ms > 0:
                if len(audio_items) <= 500:
                    try:
                        with urllib.request.urlopen(urllib.request.Request(f"{ORIGIN_BASE}{query_path}", headers=headers), timeout=UPSTREAM_TIMEOUT) as oresp:
                            orig_data = json.loads(oresp.read().decode("utf-8"))
                        orig_audio = [it for it in orig_data.get("Items", []) if it.get("Type") == "Audio" or it.get("MediaType") == "Audio"]
                        if orig_audio:
                            audio_items = orig_audio
                            cache_st = f"{cache_st}->ORIGIN"
                            missing_ms = sum(1 for it in audio_items if not it.get("MediaSources"))
                    except Exception as e:
                        print(f"[WARN] Origin MediaSources fallback failed for {pid}: {e}", file=sys.stderr)
                elif allow_schedule:
                    with self.lock:
                        if pid not in self.refreshing_playlists:
                            self.refreshing_playlists.add(pid)
                            timer = threading.Timer(30.0, self._bg_refresh_playlist, args=(pid,))
                            timer.daemon = True
                            timer.start()

            compact = [self._compact_track(it) for it in audio_items]
            entry = PlaylistEntry(
                tracks=compact,
                is_audio=True,
                fetched_at=time.time(),
                update_id=str(int(time.time()) % 100000),
            )
            with self.lock:
                for tr in compact:
                    existing = self.tracks_by_id.get(tr["id"])
                    if existing is not None and existing[0].get("size") is not None and tr.get("size") is None:
                        continue
                    self.tracks_by_id[tr["id"]] = (tr, pid)

        with self.lock:
            self.playlist_cache[pid] = entry
        elapsed = time.time() - t0
        meta_name = self.playlist_meta.get(pid, {}).get("name", pid)
        print(
            f"[INDEX] Playlist '{meta_name}' ({pid}): {len(entry.tracks)} tracks "
            f"(audio={entry.is_audio}, rest_cache={cache_st}) in {elapsed:.2f}s"
        )
        return entry

    def _bg_refresh_playlist(self, pid):
        try:
            pl_lock = self.get_playlist_lock(pid)
            with pl_lock:
                self._fetch_playlist_from_rest(pid, allow_schedule=False)
        except Exception as e:
            print(f"[WARN] Background playlist refresh failed for {pid}: {e}", file=sys.stderr)
        finally:
            with self.lock:
                self.refreshing_playlists.discard(pid)

    def get_playlist_tracks(self, pid):
        pid = pid.lower()
        now = time.time()
        with self.lock:
            entry = self.playlist_cache.get(pid)
        if entry is not None:
            if not entry.is_audio:
                if now - entry.fetched_at < PLAYLIST_TTL:
                    return entry, "NON-AUDIO"
            elif now - entry.fetched_at < PLAYLIST_TTL:
                return entry, "SLICE-HIT"
            else:
                with self.lock:
                    if pid not in self.refreshing_playlists:
                        self.refreshing_playlists.add(pid)
                        threading.Thread(target=self._bg_refresh_playlist, args=(pid,), daemon=True).start()
                return entry, "SLICE-STALE"

        pl_lock = self.get_playlist_lock(pid)
        with pl_lock:
            with self.lock:
                entry = self.playlist_cache.get(pid)
                if entry is not None and (time.time() - entry.fetched_at < PLAYLIST_TTL):
                    return entry, ("SLICE-HIT" if entry.is_audio else "NON-AUDIO")
            entry = self._fetch_playlist_from_rest(pid)
            return entry, ("SLICE-MISS" if entry.is_audio else "NON-AUDIO")

    def get_track_meta(self, item_id):
        with self.lock:
            return self.tracks_by_id.get((item_id or "").lower())

    def wait_for_cache_base(self, max_attempts=15, delay=2.0):
        probe_url = f"{CACHE_BASE}/healthz"
        for attempt in range(max_attempts):
            try:
                with urllib.request.urlopen(probe_url, timeout=5):
                    return True
            except urllib.error.HTTPError:
                # Any HTTP response means Nginx is accepting connections
                return True
            except Exception as e:
                if attempt == 0:
                    print(f"[INFO] Waiting for cache proxy at {CACHE_BASE} ({e})...")
                time.sleep(delay)
        print(f"[WARN] Cache proxy at {CACHE_BASE} did not respond after {max_attempts * delay:.0f}s.", file=sys.stderr)
        return False

    def preload_all_audio_playlists(self):
        # Retry briefly on boot until Jellyfin & Nginx are ready
        self.ensure_server_id()
        ids = set()
        for attempt in range(10):
            ids = self.refresh_playlist_ids(force=True)
            if ids:
                break
            time.sleep(3)
        if not ids:
            print("[WARN] Startup preload: no playlists discovered.", file=sys.stderr)
            return

        self.wait_for_cache_base()

        # Sort smaller playlists first or fetch sequentially to avoid overloading Origin
        for pid in sorted(ids):
            try:
                self.get_playlist_tracks(pid)
            except Exception as e:
                print(f"[WARN] Startup preload failed for {pid}: {e}", file=sys.stderr)

    def build_summary(self):
        with self.lock:
            loaded_audio = sum(1 for e in self.playlist_cache.values() if e.is_audio)
            total_tracks = sum(len(e.tracks) for e in self.playlist_cache.values() if e.is_audio)
            return {
                "status": "ok",
                "user_id": self.user_id,
                "server_id": self.server_id,
                "public_base": PUBLIC_BASE,
                "playlists_known": len(self.playlist_ids),
                "playlists_loaded": len(self.playlist_cache),
                "audio_playlists_loaded": loaded_audio,
                "total_tracks_indexed": total_tracks,
                "tracks_meta_indexed": len(self.tracks_by_id),
                "soap_cache_entries": len(self.soap_cache),
                "container_slices": len(self.container_cache),
                "counters": dict(self.counters),
            }


STATE = DlnaProxyState()


def build_item_xml(track, parent_id):
    tid = track["id"]
    parts = [
        f'<item restricted="1" id={quoteattr(tid)} parentID={quoteattr(parent_id)}>',
        f"<dc:title>{escape(track['title'])}</dc:title>",
        "<upnp:class>object.item.audioItem.musicTrack</upnp:class>",
    ]
    if track["date"]:
        parts.append(f"<dc:date>{escape(track['date'])}</dc:date>")
    for g in track["genres"]:
        parts.append(f"<upnp:genre>{escape(g)}</upnp:genre>")
    parts.append("<upnp:publisher />")
    for artist in track["artists"]:
        parts.append(f"<upnp:actor>{escape(artist)}</upnp:actor>")
    for artist in track["artists"]:
        parts.append(f"<upnp:artist>{escape(artist)}</upnp:artist>")
    if track["artists"]:
        parts.append(f"<dc:creator>{escape(track['artists'][0])}</dc:creator>")
    if track["album_artist"]:
        parts.append(f'<upnp:artist role="AlbumArtist">{escape(track["album_artist"])}</upnp:artist>')
    if track["album"]:
        parts.append(f"<upnp:album>{escape(track['album'])}</upnp:album>")
    if track["track_num"] is not None:
        parts.append(f"<upnp:originalTrackNumber>{track['track_num']}</upnp:originalTrackNumber>")

    ext = track["container"] or "flac"
    res_attrs = []
    dur_str = format_duration(track["duration_ticks"])
    if dur_str:
        res_attrs.append(f"duration={quoteattr(dur_str)}")
    if track["size"]:
        res_attrs.append(f'size="{track["size"]}"')
    if track["channels"]:
        res_attrs.append(f'nrAudioChannels="{track["channels"]}"')
    if track["sample_rate"]:
        res_attrs.append(f'sampleFrequency="{track["sample_rate"]}"')
    if track["bitrate"]:
        res_attrs.append(f'bitrate="{track["bitrate"]}"')
    res_attrs.append(f"protocolInfo={quoteattr(protocol_info_for(ext))}")

    query_params = []
    if DEVICE_PROFILE_ID:
        query_params.append(f"DeviceProfileId={DEVICE_PROFILE_ID}")
    query_params.extend([
        "DeviceId=test",
        f"MediaSourceId={tid}",
        "Static=true",
    ])
    if track["etag"]:
        query_params.append(f"Tag={track['etag']}")
    query_params.append("dlnaheaders=true")
    stream_url = f"{PUBLIC_BASE}/dlna/audio/{track['uuid']}/stream.{ext}?{'&'.join(query_params)}"
    parts.append(f"<res {' '.join(res_attrs)}>{escape(stream_url)}</res>")

    if track["img_item_id"] and track["img_tag"]:
        art_160 = f"{PUBLIC_BASE}/Items/{track['img_item_id']}/Images/Primary/0/{track['img_tag']}/jpg/160/160/0/0"
        art_48 = f"{PUBLIC_BASE}/Items/{track['img_item_id']}/Images/Primary/0/{track['img_tag']}/jpg/48/48/0/0"
        parts.append(f'<upnp:albumArtURI dlna:profileID="JPEG_TN">{escape(art_160)}</upnp:albumArtURI>')
        parts.append(f"<upnp:icon>{escape(art_48)}</upnp:icon>")
        parts.append(
            '<res protocolInfo="http-get:*:image/jpeg:DLNA.ORG_PN=JPEG_TN;DLNA.ORG_OP=00;DLNA.ORG_CI=0;'
            f'DLNA.ORG_FLAGS=00D00000000000000000000000000000" resolution="160x160">{escape(art_160)}</res>'
        )

    parts.append("</item>")
    return "".join(parts)


def wrap_browse_response(didl_xml, num_returned, total_matches, update_id="1"):
    body = (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>'
        '<SOAP-ENV:Envelope SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
        'xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/">'
        "<SOAP-ENV:Body>"
        '<u:BrowseResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
        f"<Result>{escape(didl_xml)}</Result>"
        f"<NumberReturned>{num_returned}</NumberReturned>"
        f"<TotalMatches>{total_matches}</TotalMatches>"
        f"<UpdateID>{escape(str(update_id))}</UpdateID>"
        "</u:BrowseResponse>"
        "</SOAP-ENV:Body>"
        "</SOAP-ENV:Envelope>"
    )
    return body.encode("utf-8")


def parse_soap_browse(body_bytes, soap_action):
    try:
        root = ET.fromstring(body_bytes)
    except ET.ParseError:
        return None

    body_el = None
    for el in root:
        if local_name(el.tag) == "Body":
            body_el = el
            break
    if body_el is None or len(body_el) == 0:
        return None

    action_el = body_el[0]
    action_name = local_name(action_el.tag)
    if action_name != "Browse" and "#browse" not in (soap_action or "").lower():
        return None

    fields = {}
    for child in action_el:
        fields[local_name(child.tag)] = (child.text or "").strip()

    try:
        start_idx = max(0, int(fields.get("StartingIndex", "0") or "0"))
    except ValueError:
        start_idx = 0
    try:
        req_count = max(0, int(fields.get("RequestedCount", "0") or "0"))
    except ValueError:
        req_count = 0

    return {
        "object_id": fields.get("ObjectID", "0"),
        "browse_flag": fields.get("BrowseFlag", "BrowseDirectChildren") or "BrowseDirectChildren",
        "filter": fields.get("Filter", "*"),
        "starting_index": start_idx,
        "requested_count": req_count,
        "sort_criteria": fields.get("SortCriteria", ""),
    }


def extract_container_entry(soap_xml_bytes):
    """
    If upstream returned a complete BrowseDirectChildren response (NumberReturned == TotalMatches > 0),
    split its DIDL-Lite child elements verbatim so sub-slices (e.g. 0..8, 8..8, 1..1) can be served
    instantly without querying Jellyfin again.
    """
    try:
        root = ET.fromstring(soap_xml_bytes)
    except ET.ParseError:
        return None

    result_text = None
    num_ret = 0
    tot_matches = 0
    update_id = "1"

    for el in root.iter():
        ln = local_name(el.tag)
        if ln == "Result" and el.text:
            result_text = el.text
        elif ln == "NumberReturned" and el.text:
            try:
                num_ret = int(el.text.strip())
            except ValueError:
                pass
        elif ln == "TotalMatches" and el.text:
            try:
                tot_matches = int(el.text.strip())
            except ValueError:
                pass
        elif ln == "UpdateID" and el.text:
            update_id = el.text.strip()

    if not result_text or tot_matches <= 0 or num_ret != tot_matches:
        return None

    # Validate XML structure via ElementTree
    try:
        didl_root = ET.fromstring(result_text)
    except ET.ParseError:
        return None

    expected_count = len(list(didl_root))
    if expected_count != tot_matches:
        return None

    m_open = re.search(r"<DIDL-Lite\b[^>]*>", result_text)
    m_close = result_text.rfind("</DIDL-Lite>")
    if not m_open or m_close == -1:
        return None

    didl_open = m_open.group(0)
    inner = result_text[m_open.end():m_close]
    elements = [m.group(0) for m in re.finditer(r"<(container|item)\b[^>]*>.*?</\1>", inner, re.S)]
    if len(elements) != expected_count:
        return None

    return ContainerEntry(
        didl_open=didl_open,
        elements=elements,
        total=tot_matches,
        update_id=update_id,
        fetched_at=time.time(),
    )


def slice_container_entry(entry, start_idx, req_count):
    if req_count == 0:
        sliced = entry.elements[start_idx:]
    else:
        sliced = entry.elements[start_idx : start_idx + req_count]
    didl = f"{entry.didl_open}{''.join(sliced)}{DIDL_FOOTER}"
    return wrap_browse_response(didl, len(sliced), entry.total, entry.update_id)


def build_description_xml(server_id, device_uuid=None, friendly_name=None, public_base=None):
    sid = format_uuid(server_id) if server_id else "00000000-0000-0000-0000-000000000000"
    udn = _normalize_device_uuid(device_uuid) if device_uuid is not None else SSDP_DEVICE_UUID
    name = friendly_name or SSDP_FRIENDLY_NAME
    pub = (public_base or PUBLIC_BASE).rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">'
        "<specVersion><major>1</major><minor>0</minor></specVersion>"
        "<device>"
        "<deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>"
        "<dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>"
        f"<friendlyName>{escape(name)}</friendlyName>"
        "<manufacturer>Jellyfin</manufacturer>"
        "<manufacturerURL>https://jellyfin.org</manufacturerURL>"
        "<modelDescription>Jellyfin Cache Proxy UPnP Media Server</modelDescription>"
        "<modelName>Jellyfin Cache Proxy</modelName>"
        "<modelNumber>1.0</modelNumber>"
        f"<UDN>{escape(udn)}</UDN>"
        f"<presentationURL>{escape(pub)}/</presentationURL>"
        "<serviceList>"
        "<service>"
        "<serviceType>urn:schemas-upnp-org:service:ContentDirectory:1</serviceType>"
        "<serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>"
        f"<SCPDURL>/dlna/{escape(sid)}/contentdirectory/contentdirectory.xml</SCPDURL>"
        f"<controlURL>/dlna/{escape(sid)}/contentdirectory/control</controlURL>"
        f"<eventSubURL>/dlna/{escape(sid)}/contentdirectory/events</eventSubURL>"
        "</service>"
        "<service>"
        "<serviceType>urn:schemas-upnp-org:service:ConnectionManager:1</serviceType>"
        "<serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>"
        f"<SCPDURL>/dlna/{escape(sid)}/connectionmanager/connectionmanager.xml</SCPDURL>"
        f"<controlURL>/dlna/{escape(sid)}/connectionmanager/control</controlURL>"
        f"<eventSubURL>/dlna/{escape(sid)}/connectionmanager/events</eventSubURL>"
        "</service>"
        "</serviceList>"
        "</device>"
        "</root>"
    )
    return xml.encode("utf-8")


def forward_to_origin(uri, headers_dict, body_bytes, method="POST"):
    target_url = f"{ORIGIN_BASE}{uri}"
    fwd_headers = {}
    for k, v in headers_dict.items():
        lk = k.lower()
        if lk in ("host", "accept-encoding", "connection", "content-length", "transfer-encoding"):
            continue
        fwd_headers[k] = v

    # Enforce reachable LAN IP:PORT Host header so Jellyfin embeds PUBLIC_BASE in URLs
    host_val = PUBLIC_BASE.replace("http://", "").replace("https://", "")
    fwd_headers["Host"] = host_val
    fwd_headers["Accept-Encoding"] = "identity"
    if body_bytes is not None:
        fwd_headers["Content-Length"] = str(len(body_bytes))

    req = urllib.request.Request(target_url, data=body_bytes, headers=fwd_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
            status = resp.status
            resp_headers = list(resp.headers.items())
            data = resp.read()
            return status, resp_headers, data
    except urllib.error.HTTPError as e:
        return e.code, list(e.headers.items()), e.read()


class DlnaProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Quiet default stderr request logging; critical events & Nginx cache.log cover traffic
        pass

    def _send_bytes(self, status, body_bytes, content_type='text/xml; charset="utf-8"', cache_status="-", extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("EXT", "")
        self.send_header("X-Cache-Status", cache_status)
        if extra_headers:
            for k, v in extra_headers:
                lk = k.lower()
                if lk in ("content-length", "transfer-encoding", "connection", "content-type", "x-cache-status", "ext", "server", "date"):
                    continue
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body_bytes)

    def do_GET(self):
        if self.path == "/health":
            payload = json.dumps(STATE.build_summary(), indent=2).encode("utf-8")
            self._send_bytes(200, payload, content_type="application/json", cache_status="BYPASS")
            return
        if self.path == "/jellyfin-proxy/description.xml":
            if DESCRIPTION_XML_PATH and os.path.isfile(DESCRIPTION_XML_PATH):
                with open(DESCRIPTION_XML_PATH, "rb") as f:
                    payload = f.read()
            else:
                sid = STATE.ensure_server_id()
                payload = build_description_xml(sid)
            self._send_bytes(
                200,
                payload,
                content_type='text/xml; charset="utf-8"',
                cache_status="BYPASS",
                extra_headers=[("Access-Control-Allow-Origin", "*")],
            )
            return
        self._send_bytes(404, b'{"error":"not found"}', content_type="application/json", cache_status="BYPASS")

    def do_POST(self):
        if self.path == "/admin/refresh":
            STATE.refresh_playlist_ids(force=True)
            threading.Thread(target=STATE.preload_all_audio_playlists, daemon=True).start()
            payload = json.dumps({"status": "refresh_started"}).encode("utf-8")
            self._send_bytes(202, payload, content_type="application/json", cache_status="BYPASS")
            return

        content_len = int(self.headers.get("Content-Length") or "0")
        body_bytes = self.rfile.read(content_len) if content_len > 0 else b""
        soap_action = self.headers.get("SOAPACTION", "")

        browse = parse_soap_browse(body_bytes, soap_action)
        if browse is None:
            # Non-Browse SOAP action (Search, GetSystemUpdateID, etc.) -> transparent passthrough
            STATE.inc("bypass")
            try:
                status, resp_headers, data = forward_to_origin(self.path, dict(self.headers.items()), body_bytes)
                if status == 200:
                    data = rewrite_public_urls(data)
                self._send_bytes(status, data, cache_status="BYPASS", extra_headers=resp_headers)
            except Exception as e:
                STATE.inc("errors")
                print(f"[ERR] Passthrough {self.path}: {e}", file=sys.stderr)
                self._send_bytes(502, f"Bad Gateway: {e}".encode("utf-8"), content_type="text/plain", cache_status="ERROR")
            return

        oid = browse["object_id"]
        flag = browse["browse_flag"]
        start_idx = browse["starting_index"]
        req_count = browse["requested_count"]
        sort_criteria = browse["sort_criteria"]

        # --- Fast Path 1: BrowseDirectChildren on known playlist ---
        if flag == "BrowseDirectChildren" and STATE.is_known_playlist(oid):
            try:
                entry, status_tag = STATE.get_playlist_tracks(oid)
                if entry.is_audio:
                    STATE.inc("slice_hit")
                    tracks = entry.tracks
                    sliced = tracks[start_idx:] if req_count == 0 else tracks[start_idx : start_idx + req_count]
                    didl = DIDL_HEADER + "".join(build_item_xml(t, oid) for t in sliced) + DIDL_FOOTER
                    resp_xml = wrap_browse_response(didl, len(sliced), len(tracks), entry.update_id)
                    self._send_bytes(200, resp_xml, cache_status=status_tag)
                    return
                # Video / non-audio playlist -> fall through to container/SOAP handler below
            except Exception as e:
                print(f"[WARN] Playlist slice failed for {oid}, falling back to origin: {e}", file=sys.stderr)

        # --- Fast Path 2: BrowseMetadata on indexed track ---
        if flag == "BrowseMetadata":
            meta_hit = STATE.get_track_meta(oid)
            if meta_hit is not None:
                STATE.inc("meta_hit")
                track, pid = meta_hit
                didl = DIDL_HEADER + build_item_xml(track, pid) + DIDL_FOOTER
                resp_xml = wrap_browse_response(didl, 1, 1, "1")
                self._send_bytes(200, resp_xml, cache_status="META-HIT")
                return

        # --- Fast Path 3: Container Slicer for non-playlist BrowseDirectChildren (e.g. playlists folder, root) ---
        cont_key = (self.path, oid.lower(), sort_criteria)
        norm_key = (self.path, oid.lower(), flag, start_idx, req_count, sort_criteria)

        if flag == "BrowseDirectChildren":
            with STATE.lock:
                c_entry = STATE.container_cache.get(cont_key)
                if c_entry is None and sort_criteria:
                    # Also reuse unsorted full container if exact sort wasn't warmed yet
                    c_entry = STATE.container_cache.get((self.path, oid.lower(), ""))
            if c_entry is not None:
                age = time.time() - c_entry.fetched_at
                if age < SOAP_CACHE_FRESH_TTL:
                    STATE.inc("container_slice")
                    resp_xml = slice_container_entry(c_entry, start_idx, req_count)
                    self._send_bytes(200, resp_xml, cache_status="CONTAINER-SLICE")
                    return
                elif age < SOAP_CACHE_STALE_TTL:
                    STATE.inc("container_slice")
                    resp_xml = slice_container_entry(c_entry, start_idx, req_count)
                    self._bg_refresh_soap(norm_key, cont_key, dict(self.headers.items()), body_bytes, flag, start_idx)
                    self._send_bytes(200, resp_xml, cache_status="CONTAINER-STALE")
                    return

        # --- Fast Path 4: Normalized SOAP Cache ---
        with STATE.lock:
            s_entry = STATE.soap_cache.get(norm_key)
        if s_entry is not None:
            age = time.time() - s_entry.fetched_at
            if age < SOAP_CACHE_FRESH_TTL:
                STATE.inc("soap_hit")
                self._send_bytes(200, s_entry.body, cache_status="HIT")
                return
            elif age < SOAP_CACHE_STALE_TTL:
                STATE.inc("soap_stale")
                self._bg_refresh_soap(norm_key, cont_key, dict(self.headers.items()), body_bytes, flag, start_idx)
                self._send_bytes(200, s_entry.body, cache_status="STALE")
                return

        # --- Upstream Origin Fetch with Singleflight Lock ---
        s_lock = STATE.get_soap_lock(norm_key)
        with s_lock:
            with STATE.lock:
                s_entry = STATE.soap_cache.get(norm_key)
                if s_entry is not None and (time.time() - s_entry.fetched_at < SOAP_CACHE_FRESH_TTL):
                    STATE.inc("soap_hit")
                    self._send_bytes(200, s_entry.body, cache_status="HIT")
                    return
            try:
                status, resp_headers, data = self._fetch_and_store_soap(
                    norm_key, cont_key, dict(self.headers.items()), body_bytes, flag, start_idx
                )
                STATE.inc("miss")
                self._send_bytes(
                    status,
                    data,
                    cache_status=("MISS" if status == 200 else "ERROR"),
                    extra_headers=resp_headers,
                )
            except Exception as e:
                STATE.inc("errors")
                print(f"[ERR] Upstream SOAP error for oid={oid}: {e}", file=sys.stderr)
                self._send_bytes(502, f"Bad Gateway: {e}".encode("utf-8"), content_type="text/plain", cache_status="ERROR")

    def _fetch_and_store_soap(self, norm_key, cont_key, headers_dict, body_bytes, flag, start_idx):
        status, resp_headers, data = forward_to_origin(self.path, headers_dict, body_bytes)
        if status == 200 and data:
            data = rewrite_public_urls(data)
            now = time.time()
            with STATE.lock:
                STATE.soap_cache[norm_key] = SoapCacheEntry(body=data, fetched_at=now)
            if flag == "BrowseDirectChildren" and start_idx == 0:
                c_entry = extract_container_entry(data)
                if c_entry is not None:
                    with STATE.lock:
                        STATE.container_cache[cont_key] = c_entry
        return status, resp_headers, data

    def _bg_refresh_soap(self, norm_key, cont_key, headers_dict, body_bytes, flag, start_idx):
        with STATE.lock:
            if norm_key in STATE.refreshing_soap:
                return
            STATE.refreshing_soap.add(norm_key)

        def runner():
            try:
                s_lock = STATE.get_soap_lock(norm_key)
                with s_lock:
                    self._fetch_and_store_soap(norm_key, cont_key, headers_dict, body_bytes, flag, start_idx)
            except Exception as e:
                print(f"[WARN] Background SOAP refresh failed for {norm_key[1]}: {e}", file=sys.stderr)
            finally:
                with STATE.lock:
                    STATE.refreshing_soap.discard(norm_key)

        threading.Thread(target=runner, daemon=True).start()


def main():
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), DlnaProxyHandler)
    print(
        f"jellyfin-dlna-proxy listening on http://{LISTEN_HOST}:{LISTEN_PORT} "
        f"(user={STATE.user_id}, cache={CACHE_BASE}, origin={ORIGIN_BASE}, public={PUBLIC_BASE})"
    )
    threading.Thread(target=STATE.preload_all_audio_playlists, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
