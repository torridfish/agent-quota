"""Optional browser-cookie loaders kept for providers that still use them.

Claude and Codex no longer read browser cookies (they use per-account CLI
config directories).  This module is separated from ``common.py`` because it
is not part of the shared credential/config helpers used by the settings
server.
"""

from __future__ import annotations

import glob
import os
import sys
from collections.abc import Iterable, Mapping

try:
    import browser_cookie3
except ImportError:  # browser cookie support is optional
    browser_cookie3 = None


DEFAULT_BROWSERS = ("chrome", "chromium", "brave", "edge", "firefox", "helium")


# Linux cookie database globs for Chromium-family browsers, matching the
# paths browser_cookie3 searches.  browser_cookie3 queries the Linux keyring
# (Secret Service, then KWallet over D-Bus) in ChromiumBased.__init__ before
# checking whether a Cookies file exists on disk, so we verify that at least
# one Cookies file is present before invoking the loader.
_LINUX_CHROMIUM_COOKIE_GLOBS: Mapping[str, tuple[str, ...]] = {
    "chrome": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-beta", "-unstable")
        for pattern in (
            "~/.config/google-chrome{channel}/Default/Cookies",
            "~/.config/google-chrome{channel}/Profile */Cookies",
            "~/.var/app/com.google.Chrome/config/google-chrome{channel}/Default/Cookies",
            "~/.var/app/com.google.Chrome/config/google-chrome{channel}/Profile */Cookies",
        )
    ),
    "chromium": (
        "~/.config/chromium/Default/Cookies",
        "~/.config/chromium/Profile */Cookies",
        "~/.var/app/org.chromium.Chromium/config/chromium/Default/Cookies",
        "~/.var/app/org.chromium.Chromium/config/chromium/Profile */Cookies",
    ),
    "brave": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-Beta", "-Dev", "-Nightly")
        for pattern in (
            "~/.config/BraveSoftware/Brave-Browser{channel}/Default/Cookies",
            "~/.config/BraveSoftware/Brave-Browser{channel}/Profile */Cookies",
            "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser{channel}/Default/Cookies",
            "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser{channel}/Profile */Cookies",
        )
    ),
    "edge": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-beta", "-dev")
        for pattern in (
            "~/.config/microsoft-edge{channel}/Default/Cookies",
            "~/.config/microsoft-edge{channel}/Profile */Cookies",
            "~/.var/app/com.microsoft.Edge/config/microsoft-edge{channel}/Default/Cookies",
            "~/.var/app/com.microsoft.Edge/config/microsoft-edge{channel}/Profile */Cookies",
        )
    ),
    "helium": (
        "~/.config/net.imput.helium/Default/Cookies",
        "~/.config/net.imput.helium/Profile */Cookies",
    ),
    "vivaldi": (
        "~/.config/vivaldi/Default/Cookies",
        "~/.config/vivaldi/Profile */Cookies",
        "~/.config/vivaldi-snapshot/Default/Cookies",
        "~/.config/vivaldi-snapshot/Profile */Cookies",
        "~/.var/app/com.vivaldi.Vivaldi/config/vivaldi/Default/Cookies",
        "~/.var/app/com.vivaldi.Vivaldi/config/vivaldi/Profile */Cookies",
    ),
    "opera": (
        "~/.config/opera/Cookies",
        "~/.config/opera-beta/Cookies",
        "~/.config/opera-developer/Cookies",
        "~/.var/app/com.opera.Opera/config/opera/Cookies",
        "~/.var/app/com.opera.Opera/config/opera-beta/Cookies",
        "~/.var/app/com.opera.Opera/config/opera-developer/Cookies",
    ),
    # browser_cookie3.Arc inherits from ChromiumBased and queries the Linux
    # keyring in __init__ before failing on linux_cookies=None.
    "arc": (),
}


def _has_cookie_file(name: str) -> bool:
    """Return False when a Chromium-family browser has no Cookies file on disk."""
    if not (sys.platform.startswith("linux") or "bsd" in sys.platform.lower()):
        return True
    patterns = _LINUX_CHROMIUM_COOKIE_GLOBS.get(name)
    if patterns is None:
        return True
    for pattern in patterns:
        for match in glob.glob(os.path.expanduser(pattern)):
            if os.path.isfile(match):
                return True
    return False


def helium(cookie_file=None, domain_name="", key_file=None):
    """Returns a cookiejar of the cookies used by Helium browser.

    Helium is a Chromium-based browser, so we use the chromium loader
    with Helium's cookie file path.
    """
    if cookie_file is None:
        for pattern in _LINUX_CHROMIUM_COOKIE_GLOBS["helium"]:
            for match in sorted(glob.glob(os.path.expanduser(pattern))):
                if os.path.isfile(match):
                    cookie_file = match
                    break
            if cookie_file is not None:
                break
    if not cookie_file or not os.path.isfile(cookie_file):
        if browser_cookie3 is None:
            raise RuntimeError("browser cookie support is not installed")
        raise browser_cookie3.BrowserCookieError("Failed to find cookies for Helium browser")
    return browser_cookie3.chromium(cookie_file=cookie_file, domain_name=domain_name, key_file=key_file)


def _firefox_xdg_fallback(domain: str):
    """Try ~/.config/mozilla/firefox when browser_cookie3 can't find the profile.

    Newer distros (Arch, Fedora, etc.) put Firefox data under XDG_CONFIG_HOME
    instead of ~/.mozilla. browser_cookie3 doesn't check this path, so we
    locate cookies.sqlite ourselves and pass it via cookie_file=.
    """
    xdg_dir = os.path.expanduser("~/.config/mozilla/firefox")
    if not os.path.isdir(xdg_dir) or browser_cookie3 is None:
        return None
    # Reuse browser_cookie3's profile.ini parsing to find the default profile
    try:
        profile_path = browser_cookie3.Firefox.get_default_profile(xdg_dir)
        cookie_files = glob.glob(os.path.join(profile_path, "cookies.sqlite"))
        if cookie_files:
            return browser_cookie3.firefox(cookie_file=cookie_files[0], domain_name=domain)
    except Exception:
        return None
    return None


def _load_cookie_candidates(
    domain: str,
    browsers: Iterable[str] | None = None,
    *,
    first_only: bool = False,
) -> list[tuple[dict, str]]:
    browsers = list(browsers or DEFAULT_BROWSERS)
    errors: list[str] = []
    candidates: list[tuple[dict, str]] = []

    for name in browsers:
        # First check if we have a local implementation (e.g., helium)
        loader = globals().get(name)
        if loader is None:
            if browser_cookie3 is None:
                errors.append(f"{name}: browser cookie support is not installed")
                continue
            # Fall back to browser_cookie3
            loader = getattr(browser_cookie3, name, None)
        if loader is None:
            errors.append(f"{name}: unsupported by browser_cookie3")
            continue

        if not _has_cookie_file(name):
            errors.append(f"{name}: no cookie file found")
            continue

        try:
            cj = loader(domain_name=domain)
            cookies = {c.name: c.value for c in cj}
        except Exception as exc:
            # Workaround: browser_cookie3 doesn't check ~/.config/mozilla/firefox
            # which is the default on newer distros following XDG Base Directory spec.
            # See https://github.com/NihilDigit/waybar-ai-usage/issues/9
            if name == "firefox":
                cj = _firefox_xdg_fallback(domain)
                if cj is not None:
                    cookies = {c.name: c.value for c in cj}
                    if cookies:
                        candidates.append((cookies, name))
                        if first_only:
                            return candidates
                        continue
            errors.append(f"{name}: {exc}")
            continue

        if cookies:
            candidates.append((cookies, name))
            if first_only:
                return candidates
            continue

        errors.append(f"{name}: no cookies found")

    if candidates:
        return candidates
    detail = "; ".join(errors) if errors else "no browsers provided"
    raise RuntimeError(f"Failed to read cookies for {domain}: {detail}")


def load_cookie_candidates(
    domain: str, browsers: Iterable[str] | None = None
) -> list[tuple[dict, str]]:
    """Load all non-empty cookie jars for a domain, in browser preference order."""
    return _load_cookie_candidates(domain, browsers, first_only=False)


def load_cookies(domain: str, browsers: Iterable[str] | None = None) -> tuple[dict, str]:
    """Load cookies for a domain from the first available browser in order."""
    return _load_cookie_candidates(domain, browsers, first_only=True)[0]


