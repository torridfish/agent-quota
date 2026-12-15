"""Browser-preference cache scoping for the remaining cookie-auth providers.

Claude and Codex no longer use browser cookies; their cache keys are per CLI
config directory (covered by their own test modules).
"""

import unittest
from unittest import mock

import providers.zen as zen
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def warm_cache(store: dict):
    def fake(name, fetch, ttl=60):
        if ttl and name in store:
            return store[name]
        store[name] = fetch()
        return store[name]

    return fake


class BrowserCacheScopeTests(unittest.TestCase):
    def test_zen_cache_key_keeps_workspace_and_adds_browser(self) -> None:
        store: dict = {}

        with mock.patch.object(zen, "get_cached_or_fetch", warm_cache(store)), \
                mock.patch.object(
                    zen, "_fetch_zen_balance_uncached",
                    lambda browsers=None: {"source": browsers[0] if browsers else "auto"},
                ), \
                mock.patch.object(zen, "load_zen_config", lambda: {"WORKSPACE_ID": "wrk_1"}):
            zen.get_zen_balance(["chrome"])
            data = zen.get_zen_balance(["firefox"])
            zen.get_zen_balance()

        self.assertEqual(data["source"], "firefox")
        self.assertEqual(
            set(store),
            {"zen-balance-wrk_1:chrome", "zen-balance-wrk_1:firefox", "zen-balance-wrk_1"},
        )


if __name__ == "__main__":
    unittest.main()
