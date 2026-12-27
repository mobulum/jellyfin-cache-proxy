#!/usr/bin/env python3
"""
Lightweight SSDP Responder and Periodic Announcer for 'jellyfin-proxy'.
Listens on UDP 1900 for M-SEARCH requests and replies with jellyfin-proxy.
Also broadcasts periodic NOTIFY (ssdp:alive) packets every SSDP_NOTIFY_INTERVAL seconds.
"""

import os
import signal
import socket
import struct
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

MULTICAST_GROUP = "239.255.255.250"
SSDP_PORT = 1900
SERVER_NAME = os.environ.get("SSDP_SERVER_NAME", "Linux/6.8 UPnP/1.0 JellyfinCacheProxy/1.0")
STOP_EVENT = threading.Event()


def resolve_server_endpoint(public_base=None, server_ip=None, server_port=None):
    base = (public_base or os.environ.get("JELLYFIN_PUBLIC_BASE") or "http://127.0.0.1:8096").strip().rstrip("/")
    parsed = urlparse(base if "://" in base else f"http://{base}")
    ip = (server_ip or "").strip() or parsed.hostname or "127.0.0.1"
    raw_port = (str(server_port).strip() if server_port is not None else "")
    if raw_port:
        port = int(raw_port)
    elif parsed.port:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    elif parsed.scheme == "http":
        port = 80
    else:
        port = 8096
    return ip, port


def resolve_device_uuid(location_url, explicit_uuid=None):
    cleaned = (explicit_uuid or "").strip()
    if cleaned:
        return cleaned if cleaned.startswith("uuid:") else f"uuid:{cleaned}"
    return f"uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'jellyfin-cache-proxy:{location_url}')}"


def parse_unicast_targets(raw):
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


PUBLIC_BASE = os.environ.get("JELLYFIN_PUBLIC_BASE", "http://127.0.0.1:8096").rstrip("/")
SERVER_IP, SERVER_PORT = resolve_server_endpoint(
    PUBLIC_BASE,
    os.environ.get("SSDP_SERVER_IP"),
    os.environ.get("SSDP_SERVER_PORT"),
)
LOCATION_URL = f"http://{SERVER_IP}:{SERVER_PORT}/jellyfin-proxy/description.xml"
DEVICE_UUID = resolve_device_uuid(LOCATION_URL, os.environ.get("SSDP_DEVICE_UUID"))
UNICAST_TARGETS = parse_unicast_targets(os.environ.get("SSDP_UNICAST_TARGETS", ""))
NOTIFY_INTERVAL = int(os.environ.get("SSDP_NOTIFY_INTERVAL", "60"))

TARGETS = [
    ("upnp:rootdevice", f"{DEVICE_UUID}::upnp:rootdevice"),
    (DEVICE_UUID, DEVICE_UUID),
    ("urn:schemas-upnp-org:device:MediaServer:1", f"{DEVICE_UUID}::urn:schemas-upnp-org:device:MediaServer:1"),
    ("urn:schemas-upnp-org:service:ContentDirectory:1", f"{DEVICE_UUID}::urn:schemas-upnp-org:service:ContentDirectory:1"),
    ("urn:schemas-upnp-org:service:ConnectionManager:1", f"{DEVICE_UUID}::urn:schemas-upnp-org:service:ConnectionManager:1"),
]


def make_alive_notify(st, usn):
    return (
        f"NOTIFY * HTTP/1.1\r\n"
        f"HOST: {MULTICAST_GROUP}:{SSDP_PORT}\r\n"
        f"CACHE-CONTROL: max-age=1800\r\n"
        f"LOCATION: {LOCATION_URL}\r\n"
        f"NT: {st}\r\n"
        f"NTS: ssdp:alive\r\n"
        f"SERVER: {SERVER_NAME}\r\n"
        f"USN: {usn}\r\n"
        f"\r\n"
    ).encode("utf-8")


def make_byebye_notify(st, usn):
    return (
        f"NOTIFY * HTTP/1.1\r\n"
        f"HOST: {MULTICAST_GROUP}:{SSDP_PORT}\r\n"
        f"NT: {st}\r\n"
        f"NTS: ssdp:byebye\r\n"
        f"USN: {usn}\r\n"
        f"\r\n"
    ).encode("utf-8")


def make_msearch_response(st, usn):
    return (
        f"HTTP/1.1 200 OK\r\n"
        f"CACHE-CONTROL: max-age=1800\r\n"
        f"DATE: {time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime())}\r\n"
        f"EXT:\r\n"
        f"LOCATION: {LOCATION_URL}\r\n"
        f"SERVER: {SERVER_NAME}\r\n"
        f"ST: {st}\r\n"
        f"USN: {usn}\r\n"
        f"\r\n"
    ).encode("utf-8")


def _send_notify_packets(packet_builder):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        for st, usn in TARGETS:
            packet = packet_builder(st, usn)
            sock.sendto(packet, (MULTICAST_GROUP, SSDP_PORT))
            for target_ip in UNICAST_TARGETS:
                try:
                    sock.sendto(packet, (target_ip, SSDP_PORT))
                except Exception:
                    pass
    finally:
        sock.close()


def announcer_loop():
    while not STOP_EVENT.is_set():
        try:
            _send_notify_packets(make_alive_notify)
        except Exception as e:
            print(f"[Announcer] Error: {e}", file=sys.stderr)
            if STOP_EVENT.wait(10):
                break
            continue
        STOP_EVENT.wait(NOTIFY_INTERVAL)


def listener_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except Exception:
            pass

    sock.bind(("", SSDP_PORT))
    sock.settimeout(1.0)

    mreq = struct.pack("4sl", socket.inet_aton(MULTICAST_GROUP), socket.INADDR_ANY)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)

    print(
        f"Jellyfin-proxy SSDP responder running on UDP {SSDP_PORT} "
        f"for {LOCATION_URL} (uuid={DEVICE_UUID}, unicast={UNICAST_TARGETS})"
    )

    try:
        while not STOP_EVENT.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except Exception as e:
                if STOP_EVENT.is_set():
                    break
                print(f"[Listener] Error: {e}", file=sys.stderr)
                continue

            try:
                text = data.decode("utf-8", errors="ignore")
                lines = text.splitlines()
                if not lines:
                    continue

                first_line = lines[0].strip().upper()
                if "M-SEARCH" not in first_line:
                    continue

                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().upper()] = v.strip()

                man = headers.get("MAN", "").strip('"')
                if man.lower() != "ssdp:discover":
                    continue

                st_req = headers.get("ST", "")
                for st, usn in TARGETS:
                    if st_req in ("ssdp:all", st, "upnp:rootdevice"):
                        resp = make_msearch_response(st, usn)
                        sock.sendto(resp, addr)
            except Exception as e:
                print(f"[Listener] Error: {e}", file=sys.stderr)
    finally:
        sock.close()


def _handle_shutdown(signum, _frame):
    print(f"Received signal {signum}, sending ssdp:byebye and shutting down...")
    STOP_EVENT.set()


def main():
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    t_announcer = threading.Thread(target=announcer_loop, daemon=True)
    t_announcer.start()
    try:
        listener_loop()
    finally:
        try:
            _send_notify_packets(make_byebye_notify)
        except Exception as e:
            print(f"[Shutdown] Error sending ssdp:byebye: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
