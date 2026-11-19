"""Bounded public documentation reads for environment compatibility decisions."""

import ipaddress
import socket
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

import httpx

from platform.errors import RunnerError

DEFAULT_DOCUMENTATION_HOSTS = (
    "learn.microsoft.com", "github.com", "raw.githubusercontent.com", "docs.docker.com", "hub.docker.com",
    "docs.localstack.cloud", "docs.aws.amazon.com", "cloud.google.com", "firebase.google.com",
    "www.postgresql.org", "redis.io", "www.mongodb.com", "docs.confluent.io", "kafka.apache.org",
    "docs.python.org", "nodejs.org", "www.rabbitmq.com",
)
MAX_DOCUMENT_BYTES = 256 * 1024


class _DocumentationText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "nav", "footer"}:
            self.hidden += 1
        if tag in {"p", "div", "section", "li", "pre", "br", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "nav", "footer"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div", "section", "li", "pre", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def documentation_host(url: str, allowed_hosts: tuple[str, ...]) -> str:
    try:
        parsed = urlsplit(url)
        if (not isinstance(url, str) or not 1 <= len(url) <= 2000 or parsed.scheme != "https"
                or parsed.hostname not in allowed_hosts or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                or "\\" in url or any(character.isspace() or ord(character) < 32 for character in url)):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise RunnerError("Use a public HTTPS documentation URL on an operator-approved host, without credentials, query or fragment.") from None
    return parsed.hostname


def fetch_documentation(url: str, allowed_hosts: tuple[str, ...], cancelled: threading.Event,
                        deadline: float) -> dict:
    hostname = documentation_host(url, allowed_hosts)
    deadline = min(deadline, time.monotonic() + 15.0)
    if cancelled.is_set() or time.monotonic() >= deadline:
        raise RunnerError("Documentation lookup was cancelled or exceeded the operation deadline.")
    try:
        addresses = {ipaddress.ip_address(entry[4][0]) for entry in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)}
    except (OSError, ValueError):
        raise RunnerError("The documentation hostname could not be resolved.") from None
    if not addresses or any(not address.is_global or address.is_multicast or str(address) == "168.63.129.16" for address in addresses):
        raise RunnerError("Documentation lookups cannot connect to private, local, reserved or metadata addresses.")
    address = min(addresses, key=lambda item: (item.version, str(item)))
    authority = f"[{address}]" if address.version == 6 else str(address)
    parsed = urlsplit(url)
    target = urlunsplit(("https", authority, parsed.path or "/", "", ""))
    remaining = min(15.0, deadline - time.monotonic())
    if cancelled.is_set() or remaining <= 0:
        raise RunnerError("Documentation lookup was cancelled or exceeded the operation deadline.")
    try:
        with httpx.Client(timeout=remaining, trust_env=False, follow_redirects=False) as client:
            with client.stream("GET", target, headers={"Host": hostname, "Accept": "text/html,text/plain,text/markdown",
                    "Accept-Encoding": "identity", "User-Agent": "ProjectSandbox-Documentation/1.0"},
                    extensions={"sni_hostname": hostname}) as response:
                if 300 <= response.status_code < 400:
                    raise RunnerError("Documentation redirects are not followed. Use the document's direct URL on an approved host.")
                if response.status_code != 200:
                    raise RunnerError(f"Documentation request returned HTTP {response.status_code}; no compatibility claim was verified.")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if not content_type.startswith("text/"):
                    raise RunnerError("Compatibility evidence must be a readable text or HTML document.")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise RunnerError("Use an uncompressed documentation endpoint for bounded retrieval.")
                content = bytearray()
                truncated = False
                for chunk in response.iter_bytes(chunk_size=8192):
                    if cancelled.is_set() or time.monotonic() >= deadline:
                        raise RunnerError("Documentation lookup was cancelled or exceeded the operation deadline.")
                    available = MAX_DOCUMENT_BYTES - len(content)
                    content.extend(chunk[:available])
                    if len(chunk) > available:
                        truncated = True
                        break
    except httpx.HTTPError:
        raise RunnerError("Public documentation could not be retrieved securely; compatibility remains unverified.") from None
    text = content.decode("utf-8-sig", errors="replace")
    if content_type == "text/html":
        parser = _DocumentationText()
        parser.feed(text)
        text = "".join(parser.parts)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise RunnerError("The documentation page contained no readable compatibility evidence.")
    return {"url": url, "lines": lines, "truncated": truncated}