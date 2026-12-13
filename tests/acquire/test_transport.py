"""6A-03: HttpsTransport pins the checked address and bounds every read (socketpair, no network)."""

import os
import socket
import ssl
import threading
import time
import unittest
from unittest import mock

import helpers  # noqa: F401  (sets the import path)
from deepalpha.acquire import HttpsTransport, TransportError
from support.fake_web import forbid_network

PUBLIC = "93.184.216.34"
URL = "https://example.com/a/b?x=1"
SIX = {"host", "user-agent", "accept", "accept-language", "accept-encoding", "connection"}
HEADERS = {"User-Agent": "DeepAlpha/1"}


def rows(*addresses):
    return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443))
            for a in addresses]


class Rig:
    """Resolver, connector and tls fakes; the connector hands out one end of a socketpair."""

    def __init__(self, addresses=(PUBLIC,), serve=None):
        self.addresses, self.serve = addresses, serve or Rig.ok
        self.resolved, self.connected, self.tls_hosts, self.request = [], [], [], b""
        self.release = threading.Event()

    @staticmethod
    def ok(conn, body=b"hello"):
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nSet-Cookie: a=1\r\nSet-Cookie: b=2\r\n\r\n"
                     % len(body) + body)

    def resolver(self, host, port):
        self.resolved.append((host, port))
        return rows(*self.addresses)

    def connector(self, address, timeout):
        self.connected.append((address, timeout))
        client, server = socket.socketpair()
        threading.Thread(target=self.run, args=(server,), daemon=True).start()
        return client

    def tls(self, sock, server_hostname):
        self.tls_hosts.append(server_hostname)
        return sock

    def run(self, conn):
        try:
            while b"\r\n\r\n" not in self.request:
                data = conn.recv(4096)
                if not data:
                    return
                self.request += data
            self.serve(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def transport(self):
        return HttpsTransport(resolver=self.resolver, connector=self.connector, tls=self.tls)

    def get(self, url=URL, timeout=2, wait=5, max_bytes=1000):
        return self.transport().get(url, HEADERS, timeout=timeout, deadline=time.monotonic() + wait,
                                    max_bytes=max_bytes)


class TransportTests(unittest.TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def code(self, rig, **kw):
        with self.assertRaises(TransportError) as ctx:
            rig.get(**kw)
        return ctx.exception.code

    def test_connects_only_to_checked_address_with_six_headers(self):  # 6A-03 (a)
        rig = Rig(addresses=(PUBLIC, "93.184.216.35"))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://p:1", "http_proxy": "http://p:1"}):
            response = rig.get(timeout=3)
        self.assertEqual([a for a, _ in rig.connected], [PUBLIC])
        self.assertEqual(rig.resolved, [("example.com", 443)])
        self.assertEqual(rig.tls_hosts, ["example.com"])
        lines = rig.request.decode().split("\r\n")
        self.assertEqual(lines[0], "GET /a/b?x=1 HTTP/1.1")
        fields = [line.partition(":") for line in lines[1:] if line]
        self.assertEqual({k.lower() for k, _, _ in fields}, SIX)
        self.assertEqual(len(fields), 6)
        self.assertEqual(dict((k.lower(), v.strip()) for k, _, v in fields)["host"], "example.com")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"hello")
        self.assertEqual(response.headers["set-cookie"], "a=1, b=2")
        self.assertFalse(response.oversize)

    def test_mixed_public_and_private_is_refused(self):  # 6A-03 (b)
        for addresses in ((PUBLIC, "10.0.0.1"), ("10.0.0.1", PUBLIC)):
            rig = Rig(addresses)
            self.assertEqual(self.code(rig), "acquire_blocked_address")
            self.assertEqual(rig.connected, [])

    def test_non_public_addresses_are_refused(self):  # 6A-03 (c)
        for address in ("127.0.0.1", "::1", "169.254.169.254", "fd00::1", "0.0.0.0", "100.64.0.1",
                        "224.0.0.1", "ff02::1", "::ffff:10.0.0.1", "192.168.1.1",
                        "64:ff9b::a00:1", "2002:a00:1::", "2001:0:53aa:64c::1"):
            with self.subTest(address=address):
                rig = Rig((address,))
                self.assertEqual(self.code(rig), "acquire_blocked_address")
                self.assertEqual(rig.connected, [])

    def test_resolution_that_never_returns_hits_the_deadline(self):  # 6A-03 (d)
        rig = Rig()
        rig.resolver = lambda host, port: rig.release.wait(30)
        self.addCleanup(rig.release.set)
        started = time.monotonic()
        self.assertEqual(self.code(rig, timeout=0.3, wait=0.3), "acquire_timeout")
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertEqual(rig.connected, [])

    def test_byte_by_byte_body_hits_the_deadline(self):  # 6A-03 (e)
        def trickle(conn):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            for _ in range(1000):
                conn.sendall(b"x")
                time.sleep(0.1)
        rig = Rig(serve=trickle)
        started = time.monotonic()
        self.assertEqual(self.code(rig, timeout=0.5, wait=0.5), "acquire_timeout")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_byte_by_byte_headers_hit_the_deadline(self):  # 6A-03 (e)
        def trickle(conn):
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"y" * 500:
                conn.sendall(bytes([byte]))
                time.sleep(0.05)
        rig = Rig(serve=trickle)
        started = time.monotonic()
        self.assertEqual(self.code(rig, timeout=0.5, wait=0.5), "acquire_timeout")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_101_headers_are_a_protocol_error(self):  # 6A-03 (f)
        def many(conn):
            conn.sendall(b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-%d: 1\r\n" % i for i in range(101)) + b"\r\n")
        self.assertEqual(self.code(Rig(serve=many)), "acquire_protocol_error")

    def test_bad_status_line_is_a_protocol_error(self):  # 6A-03 (f)
        self.assertEqual(self.code(Rig(serve=lambda c: c.sendall(b"garbage\r\n\r\n"))), "acquire_protocol_error")

    def test_folded_header_becomes_one_line(self):
        rig = Rig(serve=lambda c: c.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html;\r\n - forged: line\r\nContent-Length: 0\r\n\r\n"))
        self.assertEqual(rig.get().headers["content-type"], "text/html; - forged: line")

    def test_body_over_limit_is_cut_and_flagged(self):  # 6A-03 (g)
        for size in (101, 100000):
            def big(conn, size=size):
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % size + b"x" * size)
            response = Rig(serve=big).get(max_bytes=100)
            self.assertTrue(response.oversize)
            self.assertEqual(len(response.body), 100)

    def test_body_at_limit_is_not_oversize(self):  # 6A-03 (g)
        def exact(conn):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 100)
        response = Rig(serve=exact).get(max_bytes=100)
        self.assertFalse(response.oversize)
        self.assertEqual(len(response.body), 100)

    def test_second_hop_rebinding_to_private_is_blocked(self):  # 6A-03 (h)
        rig = Rig()
        answers = [(PUBLIC,), ("10.0.0.1",)]
        rig.resolver = lambda host, port: rows(*answers.pop(0))
        transport = rig.transport()
        transport.get(URL, HEADERS, timeout=2, deadline=time.monotonic() + 5, max_bytes=100)
        with self.assertRaises(TransportError) as ctx:
            transport.get(URL, HEADERS, timeout=2, deadline=time.monotonic() + 5, max_bytes=100)
        self.assertEqual(ctx.exception.code, "acquire_blocked_address")
        self.assertEqual([a for a, _ in rig.connected], [PUBLIC])

    def test_connection_goes_to_ip_not_name(self):  # 6A-03 pinning
        rig = Rig()
        rig.get()
        self.assertEqual(len(rig.resolved), 1)
        self.assertNotIn("example.com", [a for a, _ in rig.connected])

    def test_unnormalized_url_is_invalid_before_resolution(self):
        rig = Rig()
        for url in ("https://EXAMPLE.com/a", "http://example.com/a", "https://example.com/a#frag",
                    "https://example.com:8443/a"):
            with self.subTest(url=url):
                self.assertEqual(self.code(rig, url=url), "acquire_request_invalid")
        self.assertEqual(rig.resolved, [])

    def test_resolution_failure_and_empty_answer(self):
        rig = Rig()
        rig.resolver = mock.Mock(side_effect=socket.gaierror)
        self.assertEqual(self.code(rig), "acquire_connection_error")
        rig.resolver = lambda host, port: []
        self.assertEqual(self.code(rig), "acquire_connection_error")

    def test_error_mapping(self):
        cases = [(ssl.SSLCertVerificationError(), "acquire_tls_error"),
                 (ssl.SSLError("handshake"), "acquire_connection_error"),
                 (socket.timeout(), "acquire_timeout"), (ConnectionRefusedError(), "acquire_connection_error")]
        for error, code in cases:
            with self.subTest(code=code, error=type(error).__name__):
                rig = Rig()
                rig.tls = mock.Mock(side_effect=error)
                self.assertEqual(self.code(rig), code)
        rig = Rig()
        rig.connector = mock.Mock(side_effect=ConnectionRefusedError)
        self.assertEqual(self.code(rig), "acquire_connection_error")

    def test_expired_deadline_never_resolves(self):
        rig = Rig()
        self.assertEqual(self.code(rig, wait=-1), "acquire_timeout")
        self.assertEqual(rig.connected, [])

    def test_server_closing_mid_body_is_an_error(self):
        def short(conn):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nabc")
        self.assertIn(self.code(Rig(serve=short)), {"acquire_protocol_error", "acquire_connection_error"})


if __name__ == "__main__":
    unittest.main()
