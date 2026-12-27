#!/usr/bin/env python3
"""
Jellyfin Cache Pre-warm Script
Iterates through DLNA root, playlist folders, and REST API playlists to warm up
the Nginx proxy cache. Ensures snappy response times (<10ms instead of 30-180s)
for massive music libraries across UPnP players (WiiM), Feishin, Finamp, and Jellyfin Web.
"""

import urllib.request
import urllib.parse
import json
import re
import html
import time
import sys
import os
import fcntl

# === CONFIGURATION ===
# Nginx caching proxy URL (default: http://127.0.0.1:8096 or your server LAN IP)
CACHE_BASE = os.environ.get("JELLYFIN_CACHE_URL", "http://127.0.0.1:8096").rstrip("/")

# Jellyfin backend origin URL (direct port, default: http://127.0.0.1:8095)
ORIGIN_BASE = os.environ.get("JELLYFIN_ORIGIN_URL", "http://127.0.0.1:8095").rstrip("/")

# Jellyfin API Token (Generate in Dashboard -> Administration -> API Keys)
API_TOKEN = os.environ.get("JELLYFIN_API_TOKEN", "")
AUTH_HEADER = f'MediaBrowser Token="{API_TOKEN}"'

# Lock file to avoid overlapping runs
LOCK_FILE_PATH = os.environ.get("PREWARM_LOCK_FILE", "/tmp/jellyfin-cache-prewarm.lock")

# Minimum track count in a playlist to qualify for REST pre-warming
PREWARM_MIN_TRACKS = int(os.environ.get("PREWARM_MIN_TRACKS", "50"))

# Enable/disable UPnP/DLNA pre-warming (can be disabled for REST-only setups)
ENABLE_DLNA_PREWARM = os.environ.get("ENABLE_DLNA_PREWARM", "true").lower() in ("1", "true", "yes", "on")

# Optional explicit Jellyfin server ID for DLNA endpoints (auto-detected from /System/Info/Public if unset)
DLNA_SERVER_ID = os.environ.get("JELLYFIN_DLNA_SERVER_ID", "").strip()

# UPnP ContentDirectory Control Endpoint helper & DLNA Proxy admin URL
DLNA_PROXY_ADMIN_URL = os.environ.get("JELLYFIN_DLNA_PROXY_URL", "http://127.0.0.1:8097").rstrip("/")
DLNA_SOAP_ACTION = '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'


def format_uuid(id_str):
    clean = (id_str or "").replace("-", "").lower()
    if len(clean) == 32:
        return f"{clean[0:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:32]}"
    return id_str


def resolve_dlna_server_id():
    if DLNA_SERVER_ID:
        return format_uuid(DLNA_SERVER_ID)
    url = f"{ORIGIN_BASE}/System/Info/Public"
    code, _, _, data = http_get(url, timeout=15)
    if code == 200 and data:
        try:
            raw_id = (json.loads(data.decode("utf-8")).get("Id") or "").strip()
            if raw_id:
                return format_uuid(raw_id)
        except Exception as e:
            print(f"  [WARN] Failed to parse /System/Info/Public: {e}", file=sys.stderr)
    return ""

FEISHIN_FIELDS = "Fields=Genres&Fields=DateCreated&Fields=MediaSources&Fields=ChildCount&Fields=ParentId&Fields=SortName&Fields=PrimaryImageAspectRatio&Fields=MediaSourceCount"

SYMFONIUM_PLAYLIST_FIELDS = (
    "Genres,SortName,Path,Overview,RunTimeTicks,ParentId,People,ProviderIds,"
    "OriginalTitle,Studios,ProductionLocations,MediaSources,DateCreated,"
    "VoteCount,RemoteTrailers,ProductionYear,CommunityRating,OfficialRating,"
    "UserDataPlayCount,UserDataLastPlayedDate"
)


def http_get(url, headers=None, timeout=420):
    req_headers = headers or {}
    req = urllib.request.Request(url, headers=req_headers)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            cache_status = resp.headers.get("X-Cache-Status", "-")
            elapsed = time.time() - t0
            return resp.status, cache_status, elapsed, data
    except urllib.error.HTTPError as e:
        elapsed = time.time() - t0
        return e.code, "ERROR", elapsed, b""
    except Exception as e:
        elapsed = time.time() - t0
        return 0, str(e), elapsed, b""


def dlna_browse(control_url, object_id, starting_index=0, requested_count=500, sort_criteria="", user_agent="okhttp/4.9.1"):
    soap_body = (
        f'<?xml version="1.0" encoding="utf-8" standalone="yes"?>'
        f'<s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
        f'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<s:Body>'
        f'<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
        f'<ObjectID>{object_id}</ObjectID>'
        f'<BrowseFlag>BrowseDirectChildren</BrowseFlag>'
        f'<Filter>*</Filter>'
        f'<StartingIndex>{starting_index}</StartingIndex>'
        f'<RequestedCount>{requested_count}</RequestedCount>'
        f'<SortCriteria>{sort_criteria}</SortCriteria>'
        f'</u:Browse>'
        f'</s:Body>'
        f'</s:Envelope>'
    )
    req = urllib.request.Request(
        control_url,
        data=soap_body.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": DLNA_SOAP_ACTION,
            "User-Agent": user_agent,
        },
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = resp.read().decode("utf-8", errors="ignore")
            cache_status = resp.headers.get("X-Cache-Status", "NONE")
            elapsed = time.time() - t0
            return cache_status, elapsed, data
    except Exception as e:
        elapsed = time.time() - t0
        print(f"  [DLNA ERROR] ObjectID={object_id} count={requested_count}: {e}", file=sys.stderr)
        return "ERROR", elapsed, None


def refresh_dlna_proxy_index():
    try:
        req = urllib.request.Request(f"{DLNA_PROXY_ADMIN_URL}/admin/refresh", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"  Triggered jellyfin-dlna-proxy index refresh (HTTP {resp.status}).")
    except Exception as e:
        print(f"  [INFO] Could not trigger jellyfin-dlna-proxy refresh: {e}")


def prewarm_dlna():
    print("=== [2/2] Starting DLNA Pre-warming (WiiM / MusicCast / UPnP Players) ===")

    # 0. Ask jellyfin-dlna-proxy to refresh its playlist index from the already-warm REST cache
    refresh_dlna_proxy_index()

    if not ENABLE_DLNA_PREWARM:
        print("  [INFO] DLNA pre-warming disabled (ENABLE_DLNA_PREWARM=false). Skipping.")
        return

    server_id = resolve_dlna_server_id()
    if not server_id:
        print("  [WARN] Could not resolve Jellyfin server ID for DLNA pre-warming. Skipping.", file=sys.stderr)
        return

    control_url = f"{CACHE_BASE}/dlna/{server_id}/contentdirectory/control"
    print(f"  Using DLNA endpoint: {control_url}")

    # 1. Root container (dynamically discover Music and Playlists IDs)
    st, el, root_xml = dlna_browse(control_url, "0", 0, 500)
    print(f"  [{st}] DLNA Root (0..500) in {el:.2f}s")

    music_root_id = None
    root_playlists_id = None
    if root_xml:
        root_containers = re.findall(
            r'&lt;container.*?id="([a-f0-9_]+)".*?&lt;dc:title&gt;(.*?)&lt;/dc:title&gt;',
            root_xml,
        )
        for cid, cname in root_containers:
            cname_dec = html.unescape(cname).strip()
            if cname_dec == "Music":
                music_root_id = cid
            elif cname_dec == "Playlists":
                root_playlists_id = cid

    # 2. Warm top-level Music & Playlists containers (both unsorted for WiiM and sorted for MusicCast)
    sort_variants = ("", "+upnp:originalTrackNumber,+dc:title")
    containers_to_warm = []
    if music_root_id:
        containers_to_warm.append(("DLNA Music Root", music_root_id))
        containers_to_warm.append(("DLNA Music->Playlists", f"playlists_{music_root_id}"))
        containers_to_warm.append(("DLNA Music->Latest", f"latest_{music_root_id}"))
    if root_playlists_id:
        containers_to_warm.append(("DLNA Root Playlists Folder", root_playlists_id))

    playlist_xml = None
    for label, cid in containers_to_warm:
        for sort_crit in sort_variants:
            st_c, el_c, xml_c = dlna_browse(control_url, cid, 0, 500, sort_criteria=sort_crit)
            tag = "sorted" if sort_crit else "unsorted"
            print(f"  [{st_c}] {label} ({tag}) in {el_c:.2f}s")
            if "Playlists" in label and not sort_crit and xml_c:
                playlist_xml = xml_c

    # 3. Warm individual playlists (handled in <5ms by jellyfin-dlna-proxy for audio playlists)
    if playlist_xml:
        playlist_matches = re.findall(
            r'&lt;container.*?id="([a-f0-9]{32})".*?&lt;dc:title&gt;(.*?)&lt;/dc:title&gt;',
            playlist_xml,
        )
        print(f"  Found {len(playlist_matches)} DLNA playlists.")
        for pid, title in playlist_matches:
            title = html.unescape(title)
            st_pl, el_pl, _ = dlna_browse(control_url, pid, 0, 8, sort_criteria="+upnp:originalTrackNumber,+dc:title")
            print(f"  [{st_pl}] DLNA Playlist: '{title}' (0..8) in {el_pl:.2f}s")


def prewarm_rest():
    print("=== [1/2] Starting REST API Pre-warming (Feishin / Finamp / Web) ===")

    if not API_TOKEN:
        print("  [ERROR] JELLYFIN_API_TOKEN is not set. Skipping REST pre-warming.", file=sys.stderr)
        return

    users_url = f"{ORIGIN_BASE}/Users"
    code, _, el, data = http_get(users_url, headers={"Authorization": AUTH_HEADER}, timeout=30)
    if code != 200:
        print(f"  [ERROR] Failed to fetch users list (HTTP {code})", file=sys.stderr)
        return

    try:
        users = json.loads(data.decode("utf-8"))
    except Exception as e:
        print(f"  [ERROR] Failed to parse users JSON: {e}", file=sys.stderr)
        return

    for u in users:
        uid = u.get("Id")
        uname = u.get("Name")
        print(f"  Checking playlists for user: {uname} ({uid})...")

        pl_url = (
            f"{ORIGIN_BASE}/Items?IncludeItemTypes=Playlist&Recursive=true&UserId={uid}&Fields=ChildCount"
        )
        p_code, _, _, p_data = http_get(pl_url, headers={"Authorization": AUTH_HEADER}, timeout=30)
        if p_code != 200:
            continue

        try:
            pl_items = json.loads(p_data.decode("utf-8")).get("Items", [])
        except Exception:
            continue

        # Pre-warm user's Playlists folder view (used by Smart TVs, Web, and mobile apps when clicking 'Playlists')
        views_url = f"{ORIGIN_BASE}/Users/{uid}/Views"
        v_code, _, _, v_data = http_get(views_url, headers={"Authorization": AUTH_HEADER}, timeout=30)
        if v_code == 200:
            try:
                user_views = json.loads(v_data.decode("utf-8")).get("Items", [])
                for v in user_views:
                    if v.get("CollectionType") == "playlists":
                        view_id = v.get("Id")
                        # 1. Folder metadata
                        http_get(f"{CACHE_BASE}/Users/{uid}/Items/{view_id}", headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
                        # 2. Folder listing contents (standard Jellyfin Web/TV query)
                        folder_list_url = (
                            f"{CACHE_BASE}/Users/{uid}/Items?StartIndex=0&Limit=100"
                            f"&Fields=PrimaryImageAspectRatio%2CSortName%2CPath%2CChildCount%2CMediaSourceCount%2CPrimaryImageAspectRatio"
                            f"&ImageTypeLimit=1&ParentId={view_id}&SortBy=IsFolder%2CSortName&SortOrder=Ascending"
                        )
                        c_fl, st_fl, t_fl, _ = http_get(folder_list_url, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
                        print(f"    [Playlists folder list: {st_fl}] HTTP {c_fl} in {t_fl:.2f}s")
                        # 3. Jellyfin Web 12.3 /Items playlists listing
                        web_playlists_url = (
                            f"{CACHE_BASE}/Items?userId={uid}&startIndex=0&limit=100&recursive=true"
                            f"&sortOrder=Ascending&parentId={view_id}"
                            f"&fields=MediaSourceCount&fields=PrimaryImageAspectRatio"
                            f"&sortBy=SortName&imageTypeLimit=1&enableImageTypes=Primary&enableImageTypes=Backdrop"
                        )
                        c_wp, st_wp, t_wp, _ = http_get(web_playlists_url, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
                        print(f"    [Web /Items playlists list: {st_wp}] HTTP {c_wp} in {t_wp:.2f}s")
                    elif v.get("CollectionType") == "music":
                        music_view_id = v.get("Id")
                        sym_music_pl_url = (
                            f"{CACHE_BASE}/Users/{uid}/Items?Recursive=true&ParentId={music_view_id}"
                            f"&Fields=Tags&UserId={uid}&IncludeItemTypes=Playlist"
                        )
                        c_sm, st_sm, t_sm, _ = http_get(sym_music_pl_url, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
                        print(f"    [Symfonium music playlists list: {st_sm}] HTTP {c_sm} in {t_sm:.2f}s")
            except Exception as e:
                print(f"    [WARN] Failed to prewarm playlists folder view: {e}", file=sys.stderr)

        sym_root_url = f"{CACHE_BASE}/Users/{uid}/Items?UserId={uid}"
        c_sr, st_sr, t_sr, _ = http_get(sym_root_url, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
        print(f"    [Symfonium root items: {st_sr}] HTTP {c_sr} in {t_sr:.2f}s")

        sym_all_pl_url = f"{CACHE_BASE}/Users/{uid}/Items?Fields=Tags&UserId={uid}&IncludeItemTypes=Playlist"
        c_sa, st_sa, t_sa, _ = http_get(sym_all_pl_url, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
        print(f"    [Symfonium all playlists list: {st_sa}] HTTP {c_sa} in {t_sa:.2f}s")

        for item in pl_items:
            pid = item.get("Id")
            pname = item.get("Name")
            child_count = item.get("ChildCount") or 0

            # Only prewarm playlists that contain enough tracks to warrant caching
            if child_count < PREWARM_MIN_TRACKS:
                continue

            print(f"    Warming REST playlist: '{pname}' ({child_count} tracks)...")

            # 1a) Feishin items endpoint (full playlist)
            url_1 = f"{CACHE_BASE}/playlists/{pid}/items?{FEISHIN_FIELDS}&IncludeItemTypes=Audio&UserId={uid}"
            c1, st1, t1, _ = http_get(url_1, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Feishin items: {st1}] HTTP {c1} in {t1:.2f}s")

            # 1b) Feishin paginated items (first screen: 0..200)
            url_1b = f"{CACHE_BASE}/playlists/{pid}/items?{FEISHIN_FIELDS}&IncludeItemTypes=Audio&UserId={uid}&Limit=200&StartIndex=0"
            c1b, st1b, t1b, _ = http_get(url_1b, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Feishin items (0..200): {st1b}] HTTP {c1b} in {t1b:.2f}s")

            # 1c) If playlist > 200 items, pre-warm second chunk (200..400) for fast scrolling
            if child_count > 200:
                url_1c = f"{CACHE_BASE}/playlists/{pid}/items?{FEISHIN_FIELDS}&IncludeItemTypes=Audio&UserId={uid}&Limit=200&StartIndex=200"
                c1c, st1c, t1c, _ = http_get(url_1c, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
                print(f"      [Feishin items (200..400): {st1c}] HTTP {c1c} in {t1c:.2f}s")

            # 2) Feishin metadata endpoint
            url_2 = f"{CACHE_BASE}/users/{uid}/items/{pid}?{FEISHIN_FIELDS}&Ids={pid}"
            c2, st2, t2, _ = http_get(url_2, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Feishin meta: {st2}] HTTP {c2} in {t2:.2f}s")

            # 3) Finamp items endpoint
            url_3 = f"{CACHE_BASE}/Items?UserId={uid}&IncludeItemTypes=Audio&ParentId={pid}"
            c3, st3, t3, _ = http_get(url_3, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Finamp items: {st3}] HTTP {c3} in {t3:.2f}s")

            # 4) Jellyfin Web client items endpoint (top 300 tracks)
            url_4 = (
                f"{CACHE_BASE}/Users/{uid}/Items?ParentId={pid}&Limit=300"
                f"&Fields=Chapters%2CMediaSources%2CTrickplay&ExcludeLocationTypes=Virtual"
                f"&EnableTotalRecordCount=false&CollapseBoxSetItems=false"
            )
            c4, st4, t4, _ = http_get(url_4, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Web items (300): {st4}] HTTP {c4} in {t4:.2f}s")

            # 5) Symfonium full playlist items endpoint (no Limit, rich Fields)
            url_5 = (
                f"{CACHE_BASE}/Users/{uid}/Items?ParentId={pid}&ExcludeLocationTypes=Virtual"
                f"&Fields={SYMFONIUM_PLAYLIST_FIELDS}&UserId={uid}"
            )
            c5, st5, t5, _ = http_get(url_5, headers={"Authorization": AUTH_HEADER, "X-Warmup": "1"})
            print(f"      [Symfonium items: {st5}] HTTP {c5} in {t5:.2f}s")


def main():
    try:
        lock_file = open(LOCK_FILE_PATH, "w")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        print("Pre-warm is already running in the background. Skipping.")
        sys.exit(0)

    t_start = time.time()
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting integrated Jellyfin Cache Pre-warming...")
    prewarm_rest()
    prewarm_dlna()
    total_time = time.time() - t_start
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Finished cache pre-warming in {total_time:.2f}s.")


if __name__ == "__main__":
    main()
