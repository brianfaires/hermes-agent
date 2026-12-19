"""The browser pm installs, and what draws with it. Versions and hashes live in pm/lock.json.

``chromium`` is the build Hermes's browser tools launch (``hermes_cli.browser_runtime``);
``diff2html`` is the page ``agent.diff_html`` loads into it to picture a diff.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from pm.filesystem import native
from pm.package import InstallError, Package, _missing_reason
from pm.registry import register
from pm.store import ALL_TARGETS, MUSL_TARGETS, Store, flatten_single_dir
from pm.update import npm_dist_tags


@register
class Chromium(Package):
    """Playwright resolves browsers by DIRECTORY NAME under one root:
    `<name with '-'→'_'>-<revision>`, no target suffix. The env points
    PLAYWRIGHT_BROWSERS_PATH at the store root itself. The entry carries
    the INSTALLATION_COMPLETE marker playwright checks.

    The version is `<playwright revision>+<chrome version>`. Every shipped
    target downloads that Chrome build from the Chrome-for-Testing CDN.
    The revision only names the store directory (`chromium-<revision>`),
    which is all Playwright's resolver reads. It has to be the revision
    of the Playwright release Hermes pins, even when the Chrome build is
    a later patch of that same milestone."""

    name = "chromium"
    optional = True
    # browser_exec's launcher drives this build, and its readiness check
    # installs it only once per process, so default-install it like the
    # other OS tools; `install.sh --skip-browser` declines it.
    default = True
    on_path = False
    # Neither Chrome-for-Testing nor Playwright's mirror builds for Android.
    gaps = {
        "linux-arm64-bionic": "no Chromium build for Android/Termux",
        **{target: "Playwright/Chrome-for-Testing publishes no musl build" for target in MUSL_TARGETS},
    }
    emulated_arch_targets = frozenset({"win32-arm64"})
    _CDN = "https://cdn.playwright.dev"

    # Chrome-for-Testing platform names.
    # win32-arm64 uses the win64 (x64) build: CfT publishes no native
    # win-arm64 chromium, and Windows ARM64 runs x64 binaries via built-in
    # emulation.
    _CFT = {
        "linux-x64": "linux64",
        "linux-arm64": "linux-arm64",
        "darwin-x64": "mac-x64",
        "darwin-arm64": "mac-arm64",
        "win32-x64": "win64",
        "win32-arm64": "win64",
    }

    def store_entry(self, version: str, target: str) -> str:
        revision = version.partition("+")[0]
        return f"{self.name.replace('-', '_')}-{revision}"

    def fetch_url(self, version: str, target: str) -> str:
        chrome = version.partition("+")[2]
        plat = self._CFT[target]
        return f"{self._CDN}/builds/cft/{chrome}/{plat}/chrome-{plat}.zip"

    def binary(self, entry: Path, target: str) -> Optional[Path]:
        # CfT nests the executable differently per platform. Resolve it
        # within the selected entry.
        names = {"chrome.exe"} if target.startswith("win32") else {"chrome", "chromium", "Google Chrome for Testing", "Chromium"}
        return next((p for p in sorted(entry.rglob("*")) if p.name in names and p.is_file()), None)

    def stage(self, store: Store, staged: Path, version: str, target: str) -> None:
        (staged / "INSTALLATION_COMPLETE").write_text("", encoding="utf-8")

    def verify(self, entry: Path, target: str) -> str:
        marker = entry / "INSTALLATION_COMPLETE"
        if not marker.is_file():
            return _missing_reason(marker, entry)
        binary = self.binary(entry, target)
        if binary is None:
            return f"Chromium executable missing under {native(entry)}"
        return self._binary_reason(binary, entry, target)

    def env(self, entry: Path, target: str) -> dict:
        binary = self.binary(entry, target)
        if binary is None:
            raise InstallError(self.name, f"Chromium executable missing under {native(entry)}")
        # Playwright launches without an executable_path (e.g. the
        # har-derived-api-client skill's `chromium.launch(channel="chromium")`)
        # find this build through the root; Hermes's own launcher asks
        # hermes_cli.browser_runtime.chromium_executable() instead.
        return {"PLAYWRIGHT_BROWSERS_PATH": str(entry.parent)}


@register
class Diff2html(Package):
    """diff2html's browser bundle (rtfpessoa/diff2html, MIT): ``agent.diff_html`` loads it into
    pm's Chromium to draw a diff as a GitHub pull request shows one (the locked-skill approval
    picture). Pure JavaScript, one npm tarball for every target, nothing executes it outside that
    page, so it rides with Chromium as a default."""

    name = "diff2html"
    optional = True
    default = True
    on_path = False
    # Only pm's Chromium draws with it, over a CDP pipe on inherited fds 3/4: nothing would where
    # pm builds no Chromium, nor on Windows.
    gaps = {**{target: f"no pm Chromium to draw with ({why})" for target, why in Chromium.gaps.items()},
            **{target: "agent.diff_html drives Chromium over fds 3/4, which Windows does not pass"
               for target in ALL_TARGETS if target.startswith("win32")}}
    url = "https://registry.npmjs.org/diff2html/-/diff2html-{version}.tgz"
    BUNDLE = "bundles/js/diff2html.min.js"
    STYLESHEET = "bundles/css/diff2html.min.css"

    def store_entry(self, version: str, target: str) -> str:
        return f"{self.name}-{version}"

    def stage(self, store: Store, staged: Path, version: str, target: str) -> None:
        flatten_single_dir(staged)  # the tarball's lone package/ dir

    def binary(self, entry: Path, target: str) -> Optional[Path]:
        return entry / self.BUNDLE

    def verify(self, entry: Path, target: str) -> str:
        for rel in (self.BUNDLE, self.STYLESHEET):
            if not (entry / rel).is_file():
                return _missing_reason(entry / rel, entry)
        return ""

    def latest_versions(self, target: str, locked=None) -> list[str]:
        latest = npm_dist_tags(self.name).get("latest")
        return [latest] if latest else []
