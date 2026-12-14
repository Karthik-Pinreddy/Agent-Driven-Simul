import unittest

from platform.egress import PACKAGE_DOWNLOAD_HOSTS, proxy_configuration
from platform.profile import RuntimeNetwork


class EgressProxyConfigurationTests(unittest.TestCase):
    def test_internet_mode_allows_package_hosts_before_non_public_deny(self) -> None:
        configuration, hosts = proxy_configuration(RuntimeNetwork("internet"), {})
        self.assertIn("acl runtime_package_hosts dstdomain -n " + " ".join(PACKAGE_DOWNLOAD_HOSTS), configuration)
        self.assertIn("http_access allow runtime_package_hosts", configuration)
        self.assertLess(configuration.index("http_access allow runtime_package_hosts"),
                        configuration.index("http_access deny runtime_non_public"))
        self.assertEqual(hosts, "")

    def test_allowlist_mode_keeps_resolved_hosts_and_package_host_acl(self) -> None:
        policy = RuntimeNetwork("allowlist", ("example.com",))
        configuration, hosts = proxy_configuration(policy, {"example.com": "93.184.216.34 example.com\n"})
        self.assertIn("acl runtime_hosts dstdomain -n example.com", configuration)
        self.assertIn("acl runtime_addresses dst 93.184.216.34", configuration)
        self.assertIn("acl runtime_package_hosts dstdomain -n " + " ".join(PACKAGE_DOWNLOAD_HOSTS), configuration)
        self.assertIn("93.184.216.34 example.com\n", hosts)


if __name__ == "__main__":
    unittest.main()
