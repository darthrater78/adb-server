"""The README banner's version ordering, for date versions and the 3.x
releases before them."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "dev_banner", Path(__file__).resolve().parent.parent / "scripts" / "dev_banner.py")
dev_banner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dev_banner)
key = dev_banner.version_key


def test_date_versions_order():
    tags = ["v3.11.0", "v2026.12.16-dev.1", "v2026.12.16-rc.1", "v2026.12.16",
            "v2026.12.16-2-dev.1", "v2026.12.16-2", "v2026.12.16-3", "v2027.01.05"]
    assert sorted(tags, key=key) == tags


def test_unrecognised_tags():
    assert key("v2026.12.16-foo") is None and key("latest") is None


def test_a_same_day_release_is_not_a_dev_build():
    releases = [{"tag_name": "v2026.12.16", "prerelease": False},
                {"tag_name": "v2026.12.16-dev.1", "prerelease": True},
                {"tag_name": "v2026.12.16-2", "prerelease": False}]
    assert dev_banner.pick_dev(releases) is None
    releases.append({"tag_name": "v2026.12.16-3-dev.1", "prerelease": True})
    assert dev_banner.pick_dev(releases)["tag_name"] == "v2026.12.16-3-dev.1"
