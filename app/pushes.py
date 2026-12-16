"""Installing staged APKs on devices. Every push — clicked in the UI or
queued by auto-update — goes through create_install(), so the trust and
compatibility checks can't be skipped by any caller."""
import logging

import adb_client
import db
import discovery
import notify
import selection
import staging

logger = logging.getLogger("pushes")


class PushRefused(Exception):
    pass


# adb's reasons for refusing an APK because of the copy already on the phone.
DOWNGRADE = "INSTALL_FAILED_VERSION_DOWNGRADE"
KEY_MISMATCH = "INSTALL_FAILED_UPDATE_INCOMPATIBLE"


def blocked_by_existing(log: str | None) -> bool:
    return bool(log) and (DOWNGRADE in log or KEY_MISMATCH in log)


def explain_blocked(addr: str, package: str, log: str) -> str:
    """Why the phone refused, in words, naming every profile that still has
    the app: a copy in Private space or a work profile blocks an older or
    differently signed build even after it's uninstalled from the main one."""
    if not blocked_by_existing(log):
        return ""
    try:
        profiles = adb_client.profiles_holding(addr, package)
    except adb_client.AdbError:
        profiles = []
    what = "a newer version" if DOWNGRADE in log else "a copy signed with a different key"
    text = f"Why: the phone already has {what} of {package}"
    if profiles:
        text += " in " + ", ".join(name for _, name in profiles) + "."
        if any(user != 0 for user, _ in profiles):
            text += (" Uninstalling it from one profile leaves it in the others, and Android refuses the install "
                     "(from here or from the APK by hand) until it's gone from all of them.")
    else:
        text += "."
    return text + " Remove it from every profile, then push again. That deletes the app's data in each profile."


def refresh_abis(serial: str, addr: str) -> str:
    """Best effort: a device that can't be queried keeps its last known ABIs.
    Its model name is read at the same time, for display."""
    try:
        abis = adb_client.device_abis(addr)
    except adb_client.AdbError:
        device = db.get_device(serial)
        return device["abis"] if device else ""
    db.set_device_abis(serial, abis)
    try:
        if model := adb_client.device_model(addr):
            db.set_device_model(serial, model)
    except adb_client.AdbError:
        pass
    return " ".join(abis)


def refresh_installed(serial: str, addr: str, package: str) -> adb_client.PackageInfo | None:
    """Records what the device reports for `package` and returns it: None if
    it isn't installed or the device couldn't be asked."""
    try:
        info = adb_client.package_info(addr, package)
    except adb_client.AdbError:
        return None
    if info is None:
        db.upsert_device_package(serial, package, installed=False)
    else:
        db.upsert_device_package(
            serial, package, installed=True, version_code=info.version_code,
            version_name=info.version_name, update_time=info.update_time,
        )
    return info


def debug_over_installed(device, apk, installed: dict | None = None) -> str | None:
    """Why a debug build can't go to this device, or None if it can. A phone
    that has the app signed with any other key refuses a debug build as an
    update, and the only way past that is uninstalling the app, which deletes
    its data. So it's blocked here, before the phone refuses it: unless the
    copy on the phone is a debug build this server pushed with the same key.
    `installed` is db.device_packages_map(), for a caller checking many builds."""
    if not apk["is_debug"]:
        return None
    if installed is None:
        installed = db.device_packages_map()
    row = installed.get((device["serial"], apk["package_name"]))
    if row is None or not row["installed"]:
        return None
    came_from = selection.origin(row)
    if came_from and came_from["state"] in ("ours", "likely") and came_from.get("debug"):
        pushed = db.get_staged_apk(came_from["apk_id"]) if came_from.get("apk_id") else None
        if pushed is not None and pushed["signer_sha256"] == apk["signer_sha256"]:
            return None
    name = device["nickname"] or device["serial"]
    return (f"{name} already has {apk['package_name']} {row['version_name'] or ''} installed, signed with a "
            f"different key. {apk['filename']} is a debug build, so the phone would refuse it, and getting past "
            f"that means uninstalling the app and losing its data. Push the signed build instead, or uninstall "
            f"the app on the phone first.").replace("  ", " ")


def create_install(device, apk) -> int:
    """Validates a push and records it as pending. Raises PushRefused."""
    if apk["pruned_at"]:
        raise PushRefused("That release's file was pruned — it can no longer be pushed")
    # The actual security boundary: enforced here, server-side, not just by
    # hiding the button in the UI.
    if not device["trusted"]:
        raise PushRefused("Device is not trusted")
    if not selection.compatible(apk["abis"], device["abis"]):
        raise PushRefused(f"{apk['filename']} doesn't support this device's CPU ({device['abis']})")
    if reason := debug_over_installed(device, apk):
        raise PushRefused(reason)
    return db.insert_install(device["serial"], apk["id"], status="pending")


def _device_label(device) -> str:
    return device["nickname"] or device["serial"]


def run_push(install_id: int, device: dict, apk: dict) -> None:
    """Blocking. Runs in a worker thread (Starlette's threadpool for a
    BackgroundTasks sync callable, or asyncio.to_thread for auto-update) so a
    slow adb install doesn't block the single-worker event loop."""
    db.set_install_status(install_id, "installing")
    status, log = "failed", ""
    try:
        # Wireless ADB ports drift. Re-resolve and re-confirm identity
        # immediately before installing (scanning the device's IP if its
        # stored port went stale) rather than trusting the last pairing.
        serial, addr = discovery.ensure_connected(device)
        # Trust again, as it stands now, for whichever record answered: it
        # may have been revoked since the push was queued.
        current = db.get_device(serial)
        if current is None or not current["trusted"]:
            raise adb_client.AdbError("Device is no longer trusted — not installed")
        device_abis = refresh_abis(serial, addr)
        if not selection.compatible(apk["abis"], device_abis):
            raise adb_client.AdbError(
                f"{apk['filename']} is built for {apk['abis']}, but this device supports {device_abis}"
            )
        files = staging.apk_files(apk)
        # An app pulled from a phone may be a base APK plus splits: they go in together.
        result = (adb_client.install_multiple(addr, files) if len(files) > 1
                  else adb_client.install(addr, apk["path"]))
        log = ((result.stdout or "") + (result.stderr or "")).strip()[:8000]
        status = "success" if result.returncode == 0 and "Success" in result.stdout else "failed"
        info = refresh_installed(serial, addr, apk["package_name"])
        if status == "failed" and (why := explain_blocked(addr, apk["package_name"], log)):
            log = f"{log}\n\n{why}"
        if status == "success":
            # lastUpdateTime pins this exact install: a later reinstall of the
            # same version from elsewhere changes it.
            db.set_package_origin(serial, apk, update_time=info.update_time if info else None)
    except adb_client.AdbError as exc:
        log = str(exc)
    except Exception:
        # Anything unexpected here (DB hiccup, etc.) must still resolve the
        # install row — otherwise it's stuck "installing" forever and the
        # status page polls indefinitely with nothing to show for it.
        logger.exception("push job %s crashed", install_id)
        log = "Internal error during push — check server logs"
    db.finish_install(install_id, status, log)
    what = f"{apk['source_label']} {apk.get('version_name') or apk['tag']}"
    if status == "success":
        notify.send("install_success", f"Installed {what}", f"on {_device_label(device)}")
    else:
        notify.send("install_failed", f"Install failed: {what}", f"on {_device_label(device)}: {log[:500]}")


def auto_push_targets(repo_id: int) -> list[tuple[int, dict, dict]]:
    """Installs to queue for the repo's newest release on every trusted
    device following it that doesn't already have it. Returns
    (install_id, device, apk) triples, already recorded as pending."""
    variants = [v for v in db.list_latest_variants() if v["repo_id"] == repo_id]
    if not variants:
        return []
    installed = db.device_packages_map()
    queued = []
    for device in db.list_followers(repo_id):
        apk = selection.pick_variant(variants, device["abis"])
        if apk is None:
            continue
        state = selection.update_state(installed.get((device["serial"], apk["package_name"])), apk)
        if state in ("current", "newer"):
            continue
        try:
            install_id = create_install(device, apk)
        except PushRefused as exc:
            logger.info("auto-update skipped for %s: %s", device["serial"], exc)
            continue
        queued.append((install_id, dict(device), dict(apk)))
    return queued
