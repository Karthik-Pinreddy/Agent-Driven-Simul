"""Platform-owned public HTTP/HTTPS proxy, independent of application recipes."""

import hashlib
import ipaddress
import os
import subprocess

from platform import ROOT
from platform.errors import RunnerError
from platform.profile import RuntimeNetwork

PROXY_PORT = 3128
NON_PUBLIC_NETWORKS = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "168.63.129.16/32",
    "::/96", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23",
    "2001:db8::/32", "2002::/16", "3fff::/20", "5f00::/16", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
)
PACKAGE_DOWNLOAD_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "pypi.org",
    "files.pythonhosted.org",
)


def proxy_image() -> str:
    digest = hashlib.sha256((ROOT / "containers" / "egress.Dockerfile").read_bytes()).hexdigest()[:16]
    return "manual-sandbox-egress:" + digest


def build_proxy_image() -> dict:
    image = proxy_image()
    try:
        subprocess.run(["podman", "build", "--tag", image, "--file", str(ROOT / "containers" / "egress.Dockerfile"),
                        str(ROOT / "containers")], check=True, timeout=900,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        raise RunnerError("Could not build the platform egress image. Inspect the Podman build output.") from None
    return {"status": "built", "image": image}


def proxy_configuration(policy: RuntimeNetwork, lookups: dict[str, str]) -> tuple[str, str]:
    if not policy.enabled or set(lookups) != set(policy.allowed_hosts):
        raise RunnerError("Runtime proxy configuration requires all approved hostnames to be resolved.")
    hosts, destinations = [], set()
    for hostname in policy.allowed_hosts:
        addresses = set()
        for line in lookups[hostname].splitlines():
            if not line.strip():
                continue
            try:
                address = ipaddress.IPv4Address(line.split()[0])
            except ValueError:
                raise RunnerError(f"Could not resolve a public IPv4 destination for {hostname}.") from None
            if not address.is_global or address.is_multicast:
                raise RunnerError(f"Runtime hostname {hostname} resolves to a non-public address; access is denied.")
            addresses.add(str(address))
        if not addresses:
            raise RunnerError(f"Runtime hostname {hostname} has no public IPv4 addresses.")
        for address in sorted(addresses)[:8]:
            hosts.append(f"{address} {hostname}")
            destinations.add(address)
    configuration = [
        f"http_port {PROXY_PORT}", "visible_hostname sandbox-egress", "pid_filename /tmp/runtime-egress.pid",
        "cache_log /dev/stderr", "cache_store_log none", "logformat sandbox_egress %ts.%03tu %rm %>Hs %Ss %<st",
        "access_log stdio:/dev/stdout sandbox_egress", "cache deny all", "cache_mem 16 MB", "maximum_object_size 0 KB",
        "coredump_dir /tmp", "dns_timeout 5 seconds", "connect_timeout 10 seconds", "request_timeout 60 seconds",
        "read_timeout 300 seconds", "client_lifetime 1 hour", "request_body_max_size 16 MB", "max_filedescriptors 1024",
        "forwarded_for delete", "http_access deny manager", "acl runtime_methods method GET HEAD POST PUT PATCH DELETE OPTIONS CONNECT",
        "acl runtime_connect method CONNECT", "acl runtime_http port 80", "acl runtime_https port 443",
        "http_access deny !runtime_methods", "http_access deny runtime_connect !runtime_https",
        "http_access deny !runtime_connect !runtime_http",
        "acl runtime_local_names dstdomain -n .localhost .local .internal .lan .home .arpa .invalid .test",
        "acl runtime_package_hosts dstdomain -n " + " ".join(PACKAGE_DOWNLOAD_HOSTS),
        "acl runtime_non_public dst " + " ".join(NON_PUBLIC_NETWORKS),
        "http_access deny runtime_local_names", "http_access allow runtime_package_hosts", "http_access deny runtime_non_public",
    ]
    if policy.mode == "allowlist":
        configuration += ["hosts_file /tmp/runtime-egress.hosts", "dns_nameservers 127.0.0.1",
                          "acl runtime_hosts dstdomain -n " + " ".join(policy.allowed_hosts),
                          "acl runtime_addresses dst " + " ".join(sorted(destinations)),
                          "http_access allow runtime_hosts runtime_addresses"]
    else:
        configuration += ["acl runtime_public dst 0.0.0.0/0 2000::/3", "http_access allow runtime_public"]
    configuration.append("http_access deny all")
    return "\n".join(configuration) + "\n", "".join(host + "\n" for host in hosts)


def proxy_environment(component_names: list[str]) -> dict[str, str]:
    proxy = f"http://egress-proxy:{PROXY_PORT}"
    bypass = ",".join(["localhost", "127.0.0.1", "::1", *component_names])
    return {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "NO_PROXY": bypass, "no_proxy": bypass, "ALL_PROXY": "", "all_proxy": ""}