"""What ``agent.diff_html`` draws a diff with, inside pm's Chromium. Version and hash live in pm/lock.json."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from pm.package import Package, _missing_reason
from pm.packages import Chromium
from pm.registry import register
from pm.store import ALL_TARGETS, Store, flatten_single_dir
from pm.update import npm_dist_tags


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
