"""Listing the apps on a phone, pulling one off it, and what happens to a
pulled app afterwards: staging (one APK or a split set), pushing it whole,
downloading it, and deleting every file of it."""
import io
import json
import os
import subprocess
import time
import zipfile

import pytest

import adb_client
import apk_verify
import db
import device_pull
import discovery
import pushes
import staging
from conftest import CSRF

SERIAL = "PHONE1"
ADDR = "192.168.1.50:37000"
SIGNER = "a" * 64
PKG = "io.example.app"
REMOTE = [f"/data/app/~~abc==/{PKG}-xyz==/base.apk", f"/data/app/~~abc==/{PKG}-xyz==/split_config.arm64_v8a.apk"]


def _done(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.fixture
def phone(monkeypatch):
    """A trusted, reachable phone with PKG installed as a base APK plus one
    split. `files` maps each remote path to what a pull writes; `infos` to
    what aapt2 would say about it."""
    db.upsert_paired_device(SERIAL, ADDR)
    db.set_device_trusted(SERIAL, True)
    state = {
        "paths": list(REMOTE),
        "files": {REMOTE[0]: b"base", REMOTE[1]: b"split"},
        "infos": {b"base": apk_verify.PackageInfo(PKG, 42, "4.2", ()),
                  b"split": apk_verify.PackageInfo(PKG, 42, "", ("arm64-v8a",), split="config.arm64_v8a")},
        "signers": {},
        "pulled": [],
    }
    monkeypatch.setattr(discovery, "ensure_connected", lambda device, allow_scan=True: (device["serial"], ADDR))
    monkeypatch.setattr(adb_client, "package_paths", lambda addr, package, user: list(state["paths"]))
    monkeypatch.setattr(adb_client, "remote_size", lambda addr, path: len(state["files"][path]))

    def pull(addr, path, local, max_bytes):
        state["pulled"].append(path)
        data = state["files"].get(path + ":actual", state["files"][path])
        if len(data) > max_bytes:
            raise adb_client.AdbError("over the cap")
        with open(local, "wb") as f:
            f.write(data)
        return len(data)
    monkeypatch.setattr(adb_client, "pull", pull)

    def content(path):
        with open(path, "rb") as f:
            return f.read()
    monkeypatch.setattr(apk_verify, "assert_apk_container", lambda path: None)
    monkeypatch.setattr(apk_verify, "is_unsigned", lambda path: False)
    monkeypatch.setattr(apk_verify, "verify_signature",
                        lambda path: apk_verify.SignerInfo(state["signers"].get(content(path), SIGNER), False))
    monkeypatch.setattr(apk_verify, "get_package_info", lambda path: state["infos"][content(path)])
    return state


def _pull(authed, package=PKG, user=0, **kw):
    data = {"csrf_token": CSRF, "package": package, "user": str(user), **kw}
    return authed.post(f"/devices/{SERIAL}/pull", data=data, follow_redirects=False)


# ---- adb output parsing: the phone's output is not trusted ----

def test_list_packages_keeps_only_valid_names(monkeypatch):
    out = ("package:io.island.Island versionCode:15810526\n"
           "package:com.example.ok versionCode:3\n"
           "package:../../etc versionCode:1\n"
           "package:bad name versionCode:1\n"
           "garbage\n")
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: _done(out))
    apps = adb_client.list_packages(ADDR, 0)
    assert apps == [adb_client.InstalledApp("com.example.ok", 3), adb_client.InstalledApp("io.island.Island", 15810526)]


def test_list_packages_passes_the_profile(monkeypatch):
    seen = []
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: seen.append(a) or _done(""))
    adb_client.list_packages(ADDR, 10)
    assert seen[0][-2:] == ("--user", "10")
    with pytest.raises(adb_client.AdbError):
        adb_client.list_packages(ADDR, -1)


def test_package_paths_accepts_installed_app_paths(monkeypatch):
    out = "".join(f"package:{p}\n" for p in REMOTE)
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: _done(out))
    assert adb_client.package_paths(ADDR, PKG, 0) == REMOTE


@pytest.mark.parametrize("path", [
    "/system/app/Foo/Foo.apk",                 # a system app
    "/data/app/../../data/system/x.apk",        # traversal
    "/data/app/x/base.apk; rm -rf /",           # shell metacharacters
    "/data/app/x/base.so",                      # not an APK
])
def test_package_paths_refuses_anything_else(monkeypatch, path):
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: _done(f"package:{path}\n"))
    with pytest.raises(adb_client.AdbError):
        adb_client.package_paths(ADDR, PKG, 0)


def test_package_paths_not_installed(monkeypatch):
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: _done("", returncode=1))
    with pytest.raises(adb_client.AdbError, match="isn't installed"):
        adb_client.package_paths(ADDR, PKG, 0)


def test_pull_and_size_refuse_unvalidated_paths():
    with pytest.raises(adb_client.AdbError):
        adb_client.pull(ADDR, "/sdcard/secret.apk", "/tmp/x", max_bytes=10)
    with pytest.raises(adb_client.AdbError):
        adb_client.remote_size(ADDR, "/data/app/../x.apk")


def test_badging_reports_a_split():
    out = "package: name='com.x' versionCode='7' versionName='' split='config.fr'\n"
    assert apk_verify.parse_badging(out).split == "config.fr"
    assert apk_verify.parse_badging("package: name='com.x' versionCode='7' versionName='1'\n").split is None


# ---- pulling and staging ----

def test_pull_stages_a_split_set_as_one_app(authed, phone):
    r = _pull(authed)
    assert r.status_code == 303 and "upload-" in r.headers["location"]
    [apk] = db.list_staged_apks()
    assert apk["package_name"] == PKG and apk["version_code"] == 42 and apk["source"] == "upload"
    assert apk["abis"] == "arm64-v8a"  # the native code came in the split
    files = staging.apk_files(apk)
    assert len(files) == 2 and all(os.path.isfile(f) for f in files)
    assert open(files[0], "rb").read() == b"base"
    assert phone["pulled"] == REMOTE
    assert "Pulled from" in apk["release_notes"]
    # The working directory is gone.
    assert not [n for n in os.listdir(os.path.join(staging.STAGING_ROOT, "uploads")) if n.startswith("_pull_")]
    assert any(e["action"] == "apk_pulled" for e in db.list_audit())


def test_pull_of_a_single_apk_has_no_splits(authed, phone):
    phone["paths"] = REMOTE[:1]
    _pull(authed)
    [apk] = db.list_staged_apks()
    assert apk["splits"] == "" and staging.apk_files(apk) == [apk["path"]]


def test_pull_refuses_mixed_signers(authed, phone):
    phone["signers"][b"split"] = "b" * 64
    r = _pull(authed)
    assert "certificates" in r.headers["location"]
    assert db.list_staged_apks() == []


def test_pull_refuses_a_split_from_another_version(authed, phone):
    phone["infos"][b"split"] = apk_verify.PackageInfo(PKG, 41, "", (), split="config.en")
    _pull(authed)
    assert db.list_staged_apks() == []


def test_pull_refuses_two_base_apks(authed, phone):
    phone["infos"][b"split"] = apk_verify.PackageInfo(PKG, 42, "4.2", ())
    _pull(authed)
    assert db.list_staged_apks() == []


def test_pull_refuses_unsigned(authed, phone, monkeypatch):
    monkeypatch.setattr(apk_verify, "is_unsigned", lambda path: True)
    _pull(authed)
    assert db.list_staged_apks() == []


def test_pull_refuses_over_the_cap(authed, phone, monkeypatch):
    monkeypatch.setattr(device_pull, "MAX_PULL_BYTES", 5)
    r = _pull(authed)
    assert "cap" in r.headers["location"]
    assert phone["pulled"] == []  # refused before anything was copied
    assert db.list_staged_apks() == []


def test_pull_refuses_a_different_package(authed, phone):
    phone["infos"][b"base"] = apk_verify.PackageInfo("com.other", 42, "4.2", ())
    phone["infos"][b"split"] = apk_verify.PackageInfo("com.other", 42, "", (), split="config.en")
    _pull(authed)
    assert db.list_staged_apks() == []


def test_pulling_the_same_build_twice_is_refused(authed, phone):
    _pull(authed)
    r = _pull(authed)
    assert "already" in r.headers["location"]
    assert len(db.list_staged_apks()) == 1


def test_pull_requires_a_trusted_device(authed, phone):
    db.set_device_trusted(SERIAL, False)
    r = _pull(authed)
    assert "Trust" in r.headers["location"]
    assert phone["pulled"] == [] and db.list_staged_apks() == []


def test_pull_rechecks_trust_after_reconnecting(authed, phone, monkeypatch):
    def revoke(device, allow_scan=True):
        db.set_device_trusted(SERIAL, False)
        return SERIAL, ADDR
    monkeypatch.setattr(discovery, "ensure_connected", revoke)
    _pull(authed)
    assert phone["pulled"] == []


def test_pull_requires_csrf(authed, phone):
    r = authed.post(f"/devices/{SERIAL}/pull", data={"csrf_token": "wrong", "package": PKG, "user": "0"},
                    follow_redirects=False)
    assert r.status_code in (400, 403)
    assert phone["pulled"] == []


def test_pull_rejects_a_bad_package_name(authed, phone):
    r = _pull(authed, package="../../x")
    assert r.status_code == 303 and phone["pulled"] == []


def test_pull_unknown_device_is_404(authed, phone):
    r = authed.post("/devices/NOPE/pull", data={"csrf_token": CSRF, "package": PKG, "user": "0"}, follow_redirects=False)
    assert r.status_code == 404


def test_pull_needs_sign_in(client, phone):
    r = client.post(f"/devices/{SERIAL}/pull", data={"csrf_token": CSRF, "package": PKG, "user": "0"},
                    follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    assert phone["pulled"] == []


# ---- the apps page ----

def test_apps_page_lists_each_profile_and_filters(authed, phone, monkeypatch):
    monkeypatch.setattr(adb_client, "list_users", lambda addr: [(0, "Owner"), (10, "Work profile")])
    monkeypatch.setattr(adb_client, "list_packages", lambda addr, user: [
        adb_client.InstalledApp("io.island.Island", 1), adb_client.InstalledApp("com.example.notes", 2)]
        if user == 10 else [adb_client.InstalledApp("com.example.notes", 3)])
    page = authed.get(f"/devices/{SERIAL}/apps").text
    assert "Work profile" in page and "io.island.Island" in page and 'name="user" value="10"' in page
    filtered = authed.get(f"/devices/{SERIAL}/apps?q=island").text
    assert "io.island.Island" in filtered and "com.example.notes" not in filtered


def test_apps_page_for_an_untrusted_device_lists_nothing(authed, phone, monkeypatch):
    db.set_device_trusted(SERIAL, False)
    called = []
    monkeypatch.setattr(adb_client, "list_users", lambda addr: called.append(1) or [(0, "Owner")])
    page = authed.get(f"/devices/{SERIAL}/apps").text
    assert "Trust this device" in page and not called


def test_devices_page_links_to_apps_for_trusted_devices_only(authed, phone, monkeypatch):
    monkeypatch.setattr(adb_client, "transport_states", lambda: {})
    assert f"/devices/{SERIAL}/apps" in authed.get("/devices").text
    db.set_device_trusted(SERIAL, False)
    assert f"/devices/{SERIAL}/apps" not in authed.get("/devices").text


# ---- after the pull: push, download, delete ----

def test_a_split_set_is_pushed_whole(authed, phone, monkeypatch):
    _pull(authed)
    [apk] = db.list_staged_apks()
    calls = []
    monkeypatch.setattr(adb_client, "install_multiple", lambda addr, files: calls.append(files) or _done("Success"))
    monkeypatch.setattr(adb_client, "install", lambda *a, **k: pytest.fail("single install for a split set"))
    monkeypatch.setattr(pushes, "refresh_abis", lambda serial, addr: "x86_64 arm64-v8a")
    monkeypatch.setattr(pushes, "refresh_installed", lambda *a: None)
    install_id = db.insert_install(SERIAL, apk["id"], status="pending")
    pushes.run_push(install_id, dict(db.get_device(SERIAL)), dict(db.get_staged_apk(apk["id"])))
    assert calls == [staging.apk_files(apk)]
    assert db.get_install(install_id)["status"] == "success"


def test_install_multiple_keeps_the_install_rules(monkeypatch):
    seen = []
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: seen.append(a) or _done("Success"))
    adb_client.install_multiple(ADDR, ["/data/staging/uploads/a.apk", "/data/staging/uploads/a.split0.apk"])
    args = seen[0]
    assert args[:6] == ("-s", ADDR, "install-multiple", "-r", "--user", "current")
    assert not {"-g", "-d", "-t"} & set(args)


def test_download_a_split_set_as_a_zip(authed, phone):
    _pull(authed)
    [apk] = db.list_staged_apks()
    r = authed.get(f"/staged/{apk['id']}/download")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'{PKG}-4.2.zip' in r.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert names[:2] == ["base.apk", "split0.apk"]
    # The temporary zip is removed once sent.
    assert not [n for n in os.listdir(os.path.join(staging.STAGING_ROOT, "uploads")) if n.startswith("_zip_")]


def test_download_a_single_apk(authed, phone):
    phone["paths"] = REMOTE[:1]
    _pull(authed)
    [apk] = db.list_staged_apks()
    r = authed.get(f"/staged/{apk['id']}/download")
    assert r.status_code == 200 and r.content == b"base"
    assert f'{PKG}-4.2.apk' in r.headers["content-disposition"]


def test_download_needs_sign_in_and_a_live_file(client, authed, phone):
    _pull(authed)
    [apk] = db.list_staged_apks()
    assert authed.get("/staged/99999/download").status_code == 404
    client.cookies.clear()
    assert client.get(f"/staged/{apk['id']}/download", follow_redirects=False).status_code in (303, 401, 403)


def test_download_refuses_a_path_outside_staging(authed, phone, tmp_path):
    outside = tmp_path / "outside.apk"
    outside.write_bytes(b"secret")
    apk_id = db.insert_staged_apk(None, "1", "x.apk", "f" * 64, PKG, SIGNER, str(outside), source="upload")
    assert authed.get(f"/staged/{apk_id}/download").status_code == 404


def test_deleting_a_pulled_app_removes_every_file(authed, phone):
    _pull(authed)
    [apk] = db.list_staged_apks()
    files = staging.apk_files(apk)
    r = authed.post(f"/staged/{apk['id']}/delete-version", data={"csrf_token": CSRF}, follow_redirects=False)
    assert r.status_code == 303
    assert not any(os.path.exists(f) for f in files)


def test_upload_card_offers_download(authed, phone):
    _pull(authed)
    [apk] = db.list_staged_apks()
    page = authed.get("/apps").text
    assert f"/staged/{apk['id']}/download" in page and "Download zip" in page and "split APKs" in page


def test_splits_column_is_added_to_an_old_database(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    db.init_db()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE staged_apks DROP COLUMN splits")
    db.init_db()
    with sqlite3.connect(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(staged_apks)")}
    assert "splits" in cols


def test_apk_files_reads_the_split_list():
    row = {"path": "/s/a.apk", "splits": json.dumps(["/s/a.split0.apk"])}
    assert staging.apk_files(row) == ["/s/a.apk", "/s/a.split0.apk"]
    assert staging.apk_files({"path": "/s/b.apk", "splits": ""}) == ["/s/b.apk"]


# ---- the pull itself: capped and time-limited, whatever the phone says ----

@pytest.fixture
def fake_adb(tmp_path, monkeypatch):
    """An `adb` on PATH whose `exec-out cat` behaviour the test picks."""
    def make(script: str):
        exe = tmp_path / "bin" / "adb"
        exe.parent.mkdir(exist_ok=True)
        exe.write_text("#!/bin/sh\n" + script + "\n")
        exe.chmod(0o755)
        monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    return make


def test_pull_streams_the_file(fake_adb, tmp_path):
    fake_adb("head -c 3000 /dev/zero")
    out = tmp_path / "x.apk"
    assert adb_client.pull(ADDR, REMOTE[0], str(out), max_bytes=10_000) == 3000
    assert out.stat().st_size == 3000


def test_pull_stops_at_the_cap_even_if_the_phone_lied(fake_adb, tmp_path):
    fake_adb("head -c 5000000 /dev/zero")
    out = tmp_path / "x.apk"
    with pytest.raises(adb_client.AdbError, match="cap"):
        adb_client.pull(ADDR, REMOTE[0], str(out), max_bytes=1_500_000)
    assert out.stat().st_size <= 1_500_000


def test_pull_gives_up_on_a_stalled_phone(fake_adb, tmp_path):
    fake_adb("exec sleep 30")
    started = time.monotonic()
    with pytest.raises(adb_client.AdbError, match="timed out"):
        adb_client.pull(ADDR, REMOTE[0], str(tmp_path / "x.apk"), max_bytes=1000, timeout=1)
    assert time.monotonic() - started < 10


def test_pull_reports_adb_errors(fake_adb, tmp_path):
    fake_adb("echo 'error: device offline' >&2; exit 1")
    with pytest.raises(adb_client.AdbError, match="device offline"):
        adb_client.pull(ADDR, REMOTE[0], str(tmp_path / "x.apk"), max_bytes=1000)


def test_a_phone_that_underreports_sizes_is_still_capped(authed, phone, monkeypatch):
    monkeypatch.setattr(device_pull, "MAX_PULL_BYTES", 6)
    phone["files"][REMOTE[1] + ":actual"] = b"much-bigger-than-reported"
    r = _pull(authed)
    assert "cap" in r.headers["location"]
    assert db.list_staged_apks() == []
    assert not [n for n in os.listdir(os.path.join(staging.STAGING_ROOT, "uploads")) if n.startswith("_pull_")]


# ---- uninstalling an app from one profile ----

@pytest.fixture
def listed(monkeypatch):
    apps = {0: [adb_client.InstalledApp(PKG, 42)], 10: []}
    monkeypatch.setattr(adb_client, "list_packages", lambda addr, user: apps[user])
    removed = []
    monkeypatch.setattr(adb_client, "uninstall_from_profile", lambda addr, package, user: removed.append((package, user)))
    monkeypatch.setattr(pushes, "refresh_installed", lambda *a: None)
    return removed


def _uninstall(authed, package=PKG, user=0, csrf=CSRF):
    return authed.post(f"/devices/{SERIAL}/uninstall", data={"csrf_token": csrf, "package": package, "user": str(user)},
                       follow_redirects=False)


def test_uninstall_removes_from_that_profile_only(authed, phone, listed):
    r = _uninstall(authed)
    assert r.status_code == 303 and "Uninstalled" in r.headers["location"] and "#profile-0" in r.headers["location"]
    assert listed == [(PKG, 0)]
    assert any(e["action"] == "app_uninstalled" for e in db.list_audit())


def test_uninstall_refuses_an_app_not_in_the_profiles_list(authed, phone, listed):
    r = _uninstall(authed, package="com.android.systemui")
    assert "Not+uninstalled" in r.headers["location"] or "Not%20uninstalled" in r.headers["location"]
    r = _uninstall(authed, user=10)  # installed in profile 0, not 10
    assert listed == []


def test_uninstall_requires_trust_csrf_and_a_valid_package(authed, phone, listed):
    assert _uninstall(authed, csrf="wrong").status_code in (400, 403)
    _uninstall(authed, package="x; reboot")
    db.set_device_trusted(SERIAL, False)
    _uninstall(authed)
    assert listed == []
    assert authed.post("/devices/NOPE/uninstall", data={"csrf_token": CSRF, "package": PKG, "user": "0"},
                       follow_redirects=False).status_code == 404


def test_uninstall_from_profile_command(monkeypatch):
    seen = []
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: seen.append(a) or _done("Success"))
    adb_client.uninstall_from_profile(ADDR, PKG, 10)
    assert seen[0] == ("-s", ADDR, "shell", "pm", "uninstall", "--user", "10", PKG)
    monkeypatch.setattr(adb_client, "_run", lambda *a, **k: _done("Failure [DELETE_FAILED_INTERNAL_ERROR]"))
    with pytest.raises(adb_client.AdbError, match="DELETE_FAILED"):
        adb_client.uninstall_from_profile(ADDR, PKG, 0)


def test_apps_page_offers_uninstall_behind_a_confirm(authed, phone, monkeypatch):
    monkeypatch.setattr(adb_client, "list_users", lambda addr: [(0, "Owner")])
    monkeypatch.setattr(adb_client, "list_packages", lambda addr, user: [adb_client.InstalledApp(PKG, 1)])
    page = authed.get(f"/devices/{SERIAL}/apps").text
    assert 'href="#uninstall-0-1"' in page and f'action="/devices/{SERIAL}/uninstall"' in page
