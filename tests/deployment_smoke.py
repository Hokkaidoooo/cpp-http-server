#!/usr/bin/env python3
"""Exercise the Compose deployment through the configured Nginx reverse proxy."""

from __future__ import annotations

import http.client
import json
import random
import struct
import time
import uuid
import zlib
from urllib.parse import urlencode, urlsplit


PASSWORD = "Correct+horse-battery-2026"
DESCRIPTION = "Compose 与 Nginx 云端部署 smoke test"


def png_fixture(width: int = 64, height: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    source = random.Random(20261224)
    pixels = b"".join(
        b"\0" + bytes(source.randrange(256) for _ in range(width * 3))
        for _ in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )


class DeploymentSmoke:
    def __init__(self, base_url: str) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or not parsed.hostname or parsed.path or parsed.query:
            raise ValueError("base URL must be an HTTP origin without a path or query")
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.origin = f"http://{parsed.netloc}"

    def request(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=20)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            payload = response.read()
            return (
                response.status,
                {key.lower(): value for key, value in response.getheaders()},
                payload,
            )
        finally:
            connection.close()

    @staticmethod
    def expect(
        response: tuple[int, dict[str, str], bytes],
        expected_status: int,
        step: str,
    ) -> bytes:
        status, _, payload = response
        if status != expected_status:
            excerpt = payload[:1000].decode("utf-8", errors="replace")
            raise AssertionError(
                f"{step}: expected HTTP {expected_status}, got {status}; body={excerpt!r}"
            )
        return payload

    def wait_for_health(self) -> None:
        deadline = time.monotonic() + 120
        last_error = "no response"
        while time.monotonic() < deadline:
            try:
                response = self.request("GET", "/")
                if response[0] == 200 and response[2] == b"Hello, World!":
                    print("PASS Nginx -> Compose app health request")
                    return
                last_error = f"HTTP {response[0]}: {response[2][:300]!r}"
            except (OSError, http.client.HTTPException) as error:
                last_error = repr(error)
            time.sleep(1)
        raise TimeoutError(f"deployment did not become healthy within 120 seconds: {last_error}")

    def run(self) -> None:
        self.wait_for_health()
        self.expect(self.request("GET", "/images"), 401, "unauthenticated image listing")
        print("PASS unauthenticated access is rejected")

        username = "ci_" + uuid.uuid4().hex[:24]
        origin_header = {"Origin": self.origin}
        registration = urlencode({"username": username, "password": PASSWORD}).encode()
        self.expect(
            self.request(
                "POST",
                "/register",
                registration,
                {
                    **origin_header,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            ),
            201,
            "registration through Nginx",
        )
        print("PASS registration through Nginx")

        login = self.request(
            "POST",
            "/login",
            registration,
            {
                **origin_header,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        self.expect(login, 303, "login through Nginx")
        set_cookie = login[1].get("set-cookie")
        if not set_cookie:
            raise AssertionError("login returned no Set-Cookie header")
        cookie = set_cookie.split(";", 1)[0]
        print("PASS login and session cookie")

        png = png_fixture()
        boundary = "cpp-deployment-" + uuid.uuid4().hex
        multipart = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="deployment-smoke.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode() + png + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="description"\r\n\r\n'
            f"{DESCRIPTION}\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        upload = self.request(
            "POST",
            "/upload",
            multipart,
            {
                **origin_header,
                "Cookie": cookie,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        upload_body = self.expect(upload, 201, "PNG upload through Nginx")
        image = json.loads(upload_body)
        if image.get("name") != "deployment-smoke.png":
            raise AssertionError(f"unexpected uploaded image metadata: {image!r}")
        if image.get("description") != DESCRIPTION:
            raise AssertionError(f"uploaded description was not preserved: {image!r}")
        image_url = image.get("url")
        if not isinstance(image_url, str) or not image_url.startswith("/images/"):
            raise AssertionError(f"upload returned an invalid image URL: {image_url!r}")
        print("PASS authenticated PNG upload through Nginx")

        listing = self.expect(
            self.request("GET", "/images", headers={"Cookie": cookie}),
            200,
            "uploaded image listing",
        )
        if json.loads(listing) != [image]:
            raise AssertionError("uploaded image metadata did not round-trip through listing")

        downloaded = self.expect(
            self.request("GET", image_url, headers={"Cookie": cookie}),
            200,
            "uploaded PNG readback",
        )
        if downloaded != png:
            raise AssertionError("downloaded PNG bytes differ from the uploaded file")
        print("PASS metadata listing and byte-identical PNG readback through Nginx")

        self.expect(
            self.request("POST", "/logout", headers={**origin_header, "Cookie": cookie}),
            200,
            "logout through Nginx",
        )
        self.expect(
            self.request("GET", "/upload", headers={"Cookie": cookie}),
            401,
            "access after logout",
        )
        print("PASS logout invalidates the session")


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost")
    args = parser.parse_args()
    DeploymentSmoke(args.base_url).run()


if __name__ == "__main__":
    main()