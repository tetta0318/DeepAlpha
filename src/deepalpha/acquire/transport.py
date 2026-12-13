"""Perform one pinned HTTPS GET with bounded resolution, reads and wire size."""
import http.client
import io
import ipaddress
import queue
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from deepalpha.research import SourceRequestError, normalize_url


class TransportError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass
class TransportResponse:
    status: int
    headers: dict
    body: bytes
    oversize: bool = False


class Transport(Protocol):
    def get(self, url, headers, *, timeout, deadline, max_bytes) -> TransportResponse: ...


def request_headers(user_agent):
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,text/csv,application/json,application/pdf",
        "Accept-Language": "ja,en;q=0.8",
        "Accept-Encoding": "gzip",
        "Connection": "close",
    }


def remaining(timeout, deadline):
    interval = min(timeout, deadline - time.monotonic())
    if interval <= 0:
        raise TimeoutError
    return interval


def resolve(host, port):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address):
    """Accept only global unicast addresses, including any IPv4 address embedded in IPv6."""
    if not address.is_global or address.is_multicast:
        mapped = getattr(address, "ipv4_mapped", None)
        return mapped is not None and is_public(mapped)
    if address.version == 6:
        embedded = address.sixtofour
        if address in _NAT64:
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if address.teredo is not None:
            return False
        return embedded is None or is_public(embedded)
    return True


def pinned_address(resolver, host, timeout, deadline):
    result = queue.Queue(1)

    def lookup():
        try:
            result.put((True, list(resolver(host, 443))))
        except Exception as exc:
            result.put((False, exc))

    threading.Thread(target=lookup, daemon=True).start()
    try:
        ok, rows = result.get(timeout=remaining(timeout, deadline))
    except queue.Empty:
        raise TimeoutError from None
    if not ok or not rows:
        raise TransportError("acquire_connection_error")
    first = None
    for row in rows:
        candidate = row if isinstance(row, str) else row[4][0]
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            raise TransportError("acquire_blocked_address") from None
        if "%" in candidate or not is_public(address):
            raise TransportError("acquire_blocked_address")
        if first is None:
            first = str(address)
    return first


def connect_ip(address, timeout):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((address, 443))
        return sock
    except BaseException:
        sock.close()
        raise


def wrap_tls(sock, *, server_hostname):
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context.wrap_socket(sock, server_hostname=server_hostname)


class DeadlineReader(io.RawIOBase):
    """Recalculate the deadline on every underlying read, including header lines."""

    def __init__(self, sock, timeout, deadline):
        self.sock = sock
        self.timeout = timeout
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(remaining(self.timeout, self.deadline))
        return self.sock.recv_into(buffer)


class ResponseSocket:
    def __init__(self, reader):
        self.reader = reader

    def makefile(self, mode):
        return io.BufferedReader(self.reader)


class PinnedConnection(http.client.HTTPConnection):
    default_port = 443  # keeps the Host header free of a port suffix
    def __init__(self, host, connected):
        super().__init__(host, 443)
        self.connected = connected

    def connect(self):
        self.sock = self.connected


class HttpsTransport:
    def __init__(self, *, resolver=None, connector=None, tls=None):
        self.resolver = resolver or resolve
        self.connector = connector or connect_ip
        self.tls = tls or wrap_tls

    def get(self, url, headers, *, timeout, deadline, max_bytes):
        try:
            if normalize_url(url) != url:
                raise TransportError("acquire_request_invalid")
            parts = urlsplit(url)
            host = parts.hostname
            address = pinned_address(self.resolver, host, timeout, deadline)
            with self.connector(address, remaining(timeout, deadline)) as raw:
                raw.settimeout(remaining(timeout, deadline))
                with self.tls(raw, server_hostname=host) as sock:
                    sock.settimeout(remaining(timeout, deadline))
                    conn = PinnedConnection(host, sock)
                    path = parts.path or "/"
                    if parts.query:
                        path += "?" + parts.query
                    conn.putrequest("GET", path, skip_accept_encoding=True)
                    for name, value in request_headers(headers["User-Agent"]).items():
                        conn.putheader(name, value)
                    conn.endheaders()
                    reader = DeadlineReader(sock, timeout, deadline)
                    with http.client.HTTPResponse(ResponseSocket(reader)) as response:
                        response.begin()
                        if response.headers.defects:
                            raise TransportError("acquire_protocol_error")
                        fields = {}
                        for key, value in response.getheaders():
                            key = key.lower()
                            value = " ".join(value.split())  # a folded header must stay one line
                            fields[key] = fields[key] + ", " + value if key in fields else value
                        body = bytearray()
                        while len(body) <= max_bytes:
                            remaining(timeout, deadline)
                            chunk = response.read(min(65536, max_bytes + 1 - len(body)))
                            if not chunk:
                                if response.length:
                                    raise TransportError("acquire_protocol_error")
                                break
                            body.extend(chunk)
                        remaining(timeout, deadline)
                        return TransportResponse(response.status, fields, bytes(body[:max_bytes]),
                                                 len(body) > max_bytes)
        except SourceRequestError as exc:
            raise TransportError("acquire_request_invalid") from exc
        except TimeoutError as exc:
            raise TransportError("acquire_timeout") from exc
        except ssl.SSLCertVerificationError as exc:
            raise TransportError("acquire_tls_error") from exc
        except http.client.RemoteDisconnected as exc:
            raise TransportError("acquire_connection_error") from exc
        except (http.client.HTTPException, ValueError) as exc:
            raise TransportError("acquire_protocol_error") from exc
        except OSError as exc:
            raise TransportError("acquire_connection_error") from exc
