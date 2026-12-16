"""Pulling an installed app off a trusted phone and staging it, so it can be
pushed to another device or downloaded.

What comes off the phone is held to the same rules as an upload: every file
must be a real APK with a verifying signature, and a base APK with split APKs
must all be one app (same package, version and signer). An unsigned file is
refused outright: an app a phone has installed is always signed, so one that
isn't was not what the phone was running."""
import hashlib
import json
import logging
import os
import tempfile
import zipfile
from typing import NamedTuple

import adb_client
import apk_verify
import db
import discovery
import staging
import uploads

logger = logging.getLogger("adb_server")

MAX_PULL_BYTES = apk_verify.MAX_APK_BYTES  # for the whole app: base and splits together


class PullRefused(Exception):
    """Something to show the operator, as a flash message."""


class PulledApp(NamedTuple):
    apk_id: int
    package: str
    version: str
    files: int
    warnings: list[str]


def connect_trusted(serial: str) -> tuple[dict, str]:
    """The trusted device `serial` and a working address for it. Trust is
    checked here, server-side, after reconnecting, as a push does."""
    device = db.get_device(serial)
    if device is None:
        raise PullRefused("No such device")
    if not device["trusted"]:
        raise PullRefused("Trust this device before reading apps from it")
    try:
        confirmed, addr = discovery.ensure_connected(dict(device))
    except adb_client.AdbError as exc:
        raise PullRefused(f"Couldn't reach the phone: {exc}") from exc
    current = db.get_device(confirmed)
    if current is None or not current["trusted"]:
        raise PullRefused("That device is no longer trusted")
    return dict(current), addr


def _pull_dir() -> str:
    directory = uploads.upload_dir()
    os.makedirs(directory, exist_ok=True)
    return tempfile.mkdtemp(dir=directory, prefix="_pull_")


def _verify_set(paths: list[str]) -> tuple[str, list[str], apk_verify.SignerInfo, apk_verify.PackageInfo, tuple[str, ...]]:
    """Checks the pulled files as one app. Returns the base APK's path, the
    split paths, the signer, the base's package info, and every ABI the set
    carries native code for (a phone often gets its native code as a split)."""
    base, splits, signer, abis = None, [], None, []
    for path in paths:
        apk_verify.assert_apk_container(path)
        if apk_verify.is_unsigned(path):
            raise apk_verify.ApkVerifyError("one of its files is unsigned, which an installed app never is")
        this_signer = apk_verify.verify_signature(path)
        info = apk_verify.get_package_info(path)
        if signer is None:
            signer = this_signer
        elif this_signer.fingerprint != signer.fingerprint:
            raise apk_verify.ApkVerifyError("its files are signed by different certificates")
        abis.extend(a for a in info.abis if a not in abis)
        if info.split is None:
            if base is not None:
                raise apk_verify.ApkVerifyError("it has more than one base APK")
            base = (path, info)
        else:
            splits.append((path, info))
    if base is None:
        raise apk_verify.ApkVerifyError("none of its files is a base APK")
    base_path, base_info = base
    for _, info in splits:
        if info.name != base_info.name or info.version_code != base_info.version_code:
            raise apk_verify.ApkVerifyError("its split APKs belong to a different package or version")
    return base_path, [p for p, _ in splits], signer, base_info, tuple(abis)


def _set_digest(paths: list[str]) -> str:
    """One APK: its own sha256, so it dedupes against the same file uploaded
    by hand. Several: a sha256 over their sorted sha256s."""
    digests = sorted(apk_verify.sha256_file(p) for p in paths)
    if len(digests) == 1:
        return digests[0]
    return hashlib.sha256("\n".join(digests).encode()).hexdigest()


def _copy_files(addr: str, package: str, user: int, work: str) -> list[str]:
    """Copies every APK file of `package` into `work`, under the cap for the
    whole app: checked on the sizes the phone reports before anything is
    copied, then enforced on the bytes as they arrive."""
    try:
        remote = adb_client.package_paths(addr, package, user)
        reported = sum(adb_client.remote_size(addr, p) for p in remote)
        if reported > MAX_PULL_BYTES:
            raise PullRefused(f"{package} is {reported // (1024 * 1024)} MB, over the "
                              f"{MAX_PULL_BYTES // (1024 * 1024)} MB cap")
        local, total = [], 0
        for i, path in enumerate(remote):
            dest = os.path.join(work, f"{i}.apk")
            total += adb_client.pull(addr, path, dest, max_bytes=MAX_PULL_BYTES - total)
            local.append(dest)
        return local
    except adb_client.AdbError as exc:
        raise PullRefused(f"Couldn't pull {package}: {exc}") from exc


def _stage(device: dict, user: int, local: list[str], base_path: str, split_paths: list[str],
           signer: apk_verify.SignerInfo, info: apk_verify.PackageInfo, abis: tuple[str, ...]) -> PulledApp:
    """Moves verified files into staging, named by content, and records them
    as one staged upload."""
    digest = _set_digest(local)
    if (existing := db.get_uploaded_apk_by_sha256(digest)) is not None:
        raise PullRefused(f"That exact build is already staged as \"{existing['filename']}\"")
    final_base = os.path.join(uploads.upload_dir(), f"{digest}.apk")
    final_splits = [os.path.join(uploads.upload_dir(), f"{digest}.split{i}.apk") for i in range(len(split_paths))]
    os.replace(base_path, final_base)
    for src, dest in zip(split_paths, final_splits):
        os.replace(src, dest)

    version = info.version_name or str(info.version_code or "")
    name = device["nickname"] or device["model"] or device["serial"]
    profile = "" if user == 0 else f", profile {user}"
    apk_id = db.insert_staged_apk(
        repo_id=None, tag=(version or info.name)[:120],
        filename=uploads.display_filename(f"{info.name}-{version}.apk"), sha256=digest,
        package_name=info.name, signer_sha256=signer.fingerprint, path=final_base,
        version_code=info.version_code, version_name=info.version_name, abis=" ".join(abis),
        source="upload", is_debug=signer.debug,
        release_notes=f"Pulled from {name}{profile} ({len(local)} APK file{'' if len(local) == 1 else 's'}).",
        splits=final_splits,
    )
    if apk_id is None:
        for path in [final_base, *final_splits]:
            staging.remove_file(path)
        raise PullRefused("That exact build is already staged")
    return PulledApp(apk_id, info.name, version, len(local), uploads.upload_warnings(info, signer))


def pull_app(serial: str, package: str, user: int) -> PulledApp:
    """Pulls `package` from profile `user` of the trusted device `serial`,
    verifies it and stages it as an upload. Blocking: runs in a worker thread.
    Raises PullRefused with the reason."""
    package = adb_client.validate_package(package)
    device, addr = connect_trusted(serial)
    work = _pull_dir()
    try:
        local = _copy_files(addr, package, user, work)
        try:
            base_path, split_paths, signer, info, abis = _verify_set(local)
        except apk_verify.ApkVerifyError as exc:
            raise PullRefused(f"{package} from the phone was refused: {exc}") from exc
        if info.name != package:
            raise PullRefused(f"The phone's files for {package} are for a different package ({info.name})")
        return _stage(device, user, local, base_path, split_paths, signer, info, abis)
    finally:
        staging.remove_tree(work)


def download_name(apk) -> str:
    """The file name a download is offered under: package and version, in a
    conservative character set (the version name came from the APK)."""
    files = staging.apk_files(apk)
    version = apk["version_name"] or apk["tag"]
    stem = uploads.display_filename(f"{apk['package_name']}-{version}").removesuffix(".apk")
    return f"{stem}.zip" if len(files) > 1 else f"{stem}.apk"


def build_zip(apk) -> str:
    """Writes a staged multi-file app as a zip of its APKs (stored, since
    APKs are already compressed) to a temporary file in staging, and returns
    its path. The caller removes it once sent."""
    fd, path = tempfile.mkstemp(dir=uploads.upload_dir(), prefix="_zip_", suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
            files = staging.apk_files(apk)
            zf.write(files[0], "base.apk")
            for i, split in enumerate(files[1:]):
                zf.write(split, f"split{i}.apk")
            zf.writestr("README.txt", f"{apk['package_name']} {apk['version_name'] or apk['tag']}\n"
                        "Install all of these together, for example:\n"
                        "  adb install-multiple base.apk split*.apk\n")
    except BaseException:
        staging.remove_file(path)
        raise
    return path


def splits_of(apk) -> int:
    return len(json.loads(apk["splits"])) if apk["splits"] else 0
