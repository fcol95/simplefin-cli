import base64
import io
import unittest
import urllib.request
import urllib.response
from email.message import Message
from unittest import mock

from simplefin_cli import client

ACCESS = "https://user:secret@beta-bridge.simplefin.org/simplefin"


def token_for(url: str) -> str:
    return base64.b64encode(url.encode()).decode()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeOpener:
    def __init__(self, body: bytes):
        self.body = body
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        return FakeResponse(self.body)


class RedirectTests(unittest.TestCase):
    def test_redirects_are_refused(self):
        handler = client._RefuseRedirects()
        req = urllib.request.Request("https://beta-bridge.simplefin.org/simplefin/accounts")
        with self.assertRaises(client.SimpleFINError) as ctx:
            handler.redirect_request(req, None, 302, "Found", Message(), "http://evil.example/x")
        self.assertIn("redirected", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))

    def test_real_opener_refuses_redirects_end_to_end(self):
        """Drive urllib's real opener chain with a fake HTTPS transport that answers 3xx."""
        real_build = urllib.request.build_opener

        def build_with_fake_transport(code, location):
            class FakeHTTPS(urllib.request.HTTPSHandler):
                def https_open(self, req):
                    headers = Message()
                    headers["Location"] = location
                    response = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, code)
                    response.msg = "Redirect"
                    return response

            def build(*handlers):
                handlers = [h for h in handlers if not isinstance(h, urllib.request.HTTPSHandler)]
                opener = real_build(*handlers, FakeHTTPS())
                # build_opener drops the default redirect handler when given a subclass of it.
                redirect = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
                self.assertEqual([type(h) for h in redirect], [client._RefuseRedirects])
                return opener

            return build

        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                build = build_with_fake_transport(code, "http://evil.example/steal")
                with mock.patch.object(urllib.request, "build_opener", side_effect=build):
                    with self.assertRaises(client.SimpleFINError) as ctx:
                        client.fetch_accounts(ACCESS)
                    self.assertIn("redirected", str(ctx.exception))
                    with self.assertRaises(client.SimpleFINError):
                        client.claim_access_url(token_for("https://beta-bridge.simplefin.org/simplefin/claim/abc"))


class ResponseSizeTests(unittest.TestCase):
    def test_oversized_response_is_rejected(self):
        opener = FakeOpener(b"x" * 11)
        with mock.patch.object(client, "MAX_RESPONSE_BYTES", 10), \
                mock.patch.object(urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(client.SimpleFINError) as ctx:
                client.fetch_accounts(ACCESS)
        self.assertIn("exceeded", str(ctx.exception))

    def test_normal_response_parses(self):
        opener = FakeOpener(b'{"accounts": []}')
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            self.assertEqual(client.fetch_accounts(ACCESS), {"accounts": []})
        sent = opener.requests[0]
        self.assertNotIn("secret", sent.full_url)
        self.assertIn("Authorization", sent.unredirected_hdrs)


class ClaimHostTests(unittest.TestCase):
    def test_known_bridge_hosts(self):
        self.assertTrue(client.is_known_bridge("https://beta-bridge.simplefin.org/simplefin/claim/x"))
        self.assertTrue(client.is_known_bridge("https://simplefin.org/x"))
        self.assertFalse(client.is_known_bridge("https://simplefin.org.evil.example/x"))
        self.assertFalse(client.is_known_bridge("https://evilsimplefin.org/x"))

    def test_unknown_claim_host_refused_before_any_request(self):
        with mock.patch.object(urllib.request, "build_opener") as build:
            with self.assertRaises(client.SimpleFINError) as ctx:
                client.claim_access_url(token_for("https://attacker.example/claim/abc"))
        build.assert_not_called()
        self.assertIn("--any-host", str(ctx.exception))

    def test_unknown_access_url_host_refused(self):
        opener = FakeOpener(b"https://u:p@attacker.example/simplefin")
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(client.SimpleFINError):
                client.claim_access_url(token_for("https://beta-bridge.simplefin.org/simplefin/claim/abc"))

    def test_any_host_allows_self_hosted_bridge(self):
        opener = FakeOpener(b"https://u:p@bridge.home.example/simplefin")
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            url = client.claim_access_url(token_for("https://bridge.home.example/claim/abc"), allow_any_host=True)
        self.assertEqual(url, "https://u:p@bridge.home.example/simplefin")

    def test_known_bridge_claim_succeeds(self):
        opener = FakeOpener(ACCESS.encode())
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            self.assertEqual(client.claim_access_url(token_for("https://beta-bridge.simplefin.org/simplefin/claim/abc")), ACCESS)
        self.assertEqual(opener.requests[0].get_method(), "POST")


if __name__ == "__main__":
    unittest.main()
