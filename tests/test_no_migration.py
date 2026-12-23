"""0.0.7: everything that migrated from the old version is gone (code, option, translations, documentation), and an
installation that still has the removed option stored keeps starting."""
import hashlib
import importlib
import json
import re
from pathlib import Path

import pytest

from car_media_hub import browser_proc, cleaner, main, pipeline, sync
from car_media_hub import rss as rss_pkg
from car_media_hub.config import Config, load_config
from car_media_hub.db import Database
from car_media_hub.rss import item_key, url_key

ROOT = Path(__file__).resolve().parents[1]
OLD_WORDS = re.compile(r"rss_downloader|rss_import_state|import_state|media[_ -]?watcher|migrat", re.I)


def test_option_is_gone_from_config_schema_and_translations():
    config = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert "rss_import_state" not in config
    assert re.search(r'^version: "0\.0\.\d+"\s*$', config, re.M)
    for lang in ("en", "de"):
        assert "rss_import_state" not in (ROOT / "translations" / f"{lang}.yaml").read_text(encoding="utf-8"), lang
    assert not hasattr(Config(inbox_dir=Path("a"), staging_dir=Path("b"), library_dir=Path("c")), "rss_import_state")


def test_options_and_schema_still_match():
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert set(data["options"]) == set(data["schema"])
    for lang in ("en", "de"):
        translated = yaml.safe_load((ROOT / "translations" / f"{lang}.yaml").read_text(encoding="utf-8"))["configuration"]
        assert set(translated) == set(data["schema"]), lang  # no text left for an option that does not exist


def test_an_installation_that_still_stores_the_removed_option_starts(tmp_path):
    """Home Assistant keeps the options a person saved. The Supervisor drops a key that is not in the schema when it
    writes options.json; should one arrive anyway, the add-on ignores it (it reads only the keys it knows)."""
    options = tmp_path / "options.json"
    options.write_text(json.dumps({
        "inbox_dir": str(tmp_path / "inbox"), "staging_dir": str(tmp_path / "st"), "library_dir": str(tmp_path / "lib"),
        "rss_feed_url": "https://example.com/feed.xml", "rss_import_state": "/share/rss_downloader/downloaded.json",
    }))
    cfg = load_config(options)
    assert cfg.rss_feed_url == "https://example.com/feed.xml" and not hasattr(cfg, "rss_import_state")


def test_the_import_and_upgrade_code_is_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("car_media_hub.rss.state_import")
    assert not hasattr(rss_pkg, "import_rss_state") and "import_rss_state" not in rss_pkg.__all__
    for module, name in ((main, "import_legacy_state"), (main, "RSS_STATE_PREFIX"), (sync, "arm_empty_guard"),
                         (pipeline, "_repair_legacy"), (pipeline, "RSS_IMPORT_RELEASE_ID"),
                         (pipeline.Controller, "_upgrade_legacy_pending"), (cleaner, "repair_names"),
                         (cleaner, "map_renamed"), (browser_proc, "_fix_owner_tree")):
        assert not hasattr(module, name), name


def test_state_keys_of_handled_items_did_not_change():
    """The keys only moved to another module: what an installation has marked as handled stays handled."""
    digest = hashlib.sha256(b"https://example.com/a.zip").hexdigest()
    assert url_key("rss", "https://example.com/a.zip") == f"rss:url:{digest}"
    assert item_key("rss", "https://example.com/a.zip") == f"rss:item:{digest}"


@pytest.mark.parametrize("path", ["DOCS.md", "README.md", "config.yaml", "translations/en.yaml", "translations/de.yaml",
                                  "docs/HOWTO-UPDATE-HA.md", "run.sh", "Dockerfile"])
def test_no_word_about_the_old_version_in_docs_and_settings(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert not OLD_WORDS.search(text), OLD_WORDS.search(text).group(0)


def test_no_word_about_the_old_version_in_the_code():
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")) + sorted((ROOT / "tools").rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if OLD_WORDS.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:80]}")
    assert not hits, hits


def test_no_comment_names_what_an_old_version_stored():
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\b(stored|written|left|made) by 0\.\d\b|\bthe 0\.\d one\b|\bfrom 0\.1\b", line):
                hits.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:80]}")
    assert not hits, hits


def test_changelog_keeps_its_history_and_names_the_removal():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.index("## 0.0.7") < text.index("## 0.0.6")
    assert "rss_import_state" in text.split("## 0.0.6")[0]  # the new entry says what was removed
    assert "Migrating from rss_downloader" in text.split("## 0.0.6")[1]  # the old entries are history, left as they were


def test_deleting_from_the_library_forgets_every_track_without_a_release(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    try:
        db.create_release("rel1", "Album", "hash-of-archive", str(tmp_path / "st"))
        db.add_tracks("rel1", [("a" * 64, "Album/01.mp3")])  # relative to the release: not the library's business
        db.add_tracks("library", [("b" * 64, "Album/01.mp3"), ("c" * 64, "Album2/01.mp3"), ("d" * 64, "Album/sub/02.mp3")])
        db.add_tracks("stored-without-a-release", [("e" * 64, "Album/03.mp3")])
        assert db.delete_unowned_tracks_under("Album") == 3
        assert [db.has_track(x * 64) for x in "abcde"] == [True, False, True, False, False]
    finally:
        db.close()
