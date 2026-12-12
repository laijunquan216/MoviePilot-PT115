"""管理员触发的有界 STRM 字节探测。禁止代理、隐式跳转和跨源凭据。"""

from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from ipaddress import ip_address, ip_network
import re
import socket
from urllib.parse import urljoin, urlsplit

from .cloud_verify import parse_origin, verify_range


RFC1918 = tuple(ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
LABEL_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
REDIRECTS = {301, 302, 303, 307, 308}
MAX_HOPS = 2
TIMEOUT = 4


class ProbeError(ValueError):
    """错误文本仅使用固定原因码。"""


def addresses(host: str, port: int, local_origin: bool) -> tuple[str, ...]:
    try:
        ip_address(host)
    except ValueError:
        if not LABEL_HOST.fullmatch(host) or "." not in host:
            raise ProbeError("unsafe_probe_host") from None
    values = tuple(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    if not values:
        raise ProbeError("probe_dns_empty")
    for value in values:
        ip = ip_address(value)
        permitted = ip.is_global and not ip.is_multicast and not ip.is_reserved
        if local_origin and ip.version == 4:
            permitted |= any(ip in network for network in RFC1918)
        if not permitted or ip.is_loopback or ip.is_link_local:
            raise ProbeError("unsafe_probe_address")
    return values


def _target(url: str) -> tuple[object, str]:
    if len(url) > 4096 or not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
        raise ProbeError("unsafe_probe_url")
    try:
        parsed = urlsplit(url)
        origin = parse_origin(f"{parsed.scheme}://{parsed.netloc}")
    except ValueError:
        raise ProbeError("unsafe_probe_url") from None
    if parsed.fragment or not origin:
        raise ProbeError("unsafe_probe_url")
    return parsed, origin


def _request(parsed, local_origin: bool):
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ips = addresses(parsed.hostname, port, local_origin)
    cls = HTTPSConnection if parsed.scheme == "https" else HTTPConnection
    conn = cls(parsed.hostname, port, timeout=TIMEOUT)
    # TLS still validates the original hostname; the transport only dials the inspected address.
    conn._create_connection = lambda _address, timeout, source_address=None: socket.create_connection(
        (ips[0], port), timeout, source_address,
    )
    target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    try:
        conn.request("GET", target, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"})
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def inspect_range(url: str, origin: str, allowed: tuple[str, ...], size: int | None) -> dict:
    checks = {"redirect": ("unknown", "redirect_unobserved"), "range": ("unknown", "range_unavailable")}
    try:
        for hop in range(MAX_HOPS + 1):
            parsed, target_origin = _target(url)
            if hop == 0:
                if target_origin != origin:
                    raise ProbeError("unapproved_initial_origin")
            elif parsed.scheme != "https" or target_origin not in allowed:
                if parsed.scheme == "https" and LABEL_HOST.fullmatch(parsed.hostname) and "." in parsed.hostname:
                    checks["pending_origin"] = ("unknown", target_origin)
                raise ProbeError("unapproved_redirect_origin")
            connection, response = _request(parsed, hop == 0)
            with closing(connection), closing(response):
                if response.status in REDIRECTS:
                    location = response.getheader("Location")
                    if not location or hop == MAX_HOPS:
                        raise ProbeError("invalid_redirect_chain")
                    # Reject raw whitespace before urljoin can normalize it.
                    if any(ord(char) <= 32 or ord(char) == 127 for char in location):
                        raise ProbeError("unsafe_probe_url")
                    url = urljoin(url, location)
                    continue
                checks["redirect"] = (("pass", f"http_{response.status}_after_redirect") if hop
                                      else ("fail", f"http_{response.status}_without_redirect"))
                media_type = (response.getheader("Content-Type") or "").split(";", 1)[0].lower()
                encoding = response.getheader("Content-Encoding") or "identity"
                length = response.getheader("Content-Length")
                if (not hop or response.status != 206 or length not in (None, "1")
                        or encoding.lower() != "identity" or not (
                            media_type == "application/octet-stream" or media_type.startswith(("video/", "audio/")))):
                    checks["range"] = ("fail", "invalid_media_range_headers")
                else:
                    checks["range"] = verify_range(206, response.getheader("Content-Range") or "", response.read(1), size)
                return checks
    except ProbeError as error:
        checks["redirect"] = ("fail", str(error))
    except (OSError, HTTPException, ValueError):
        checks["range"] = ("unknown", "probe_transport_error")
    return checks
