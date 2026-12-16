import ipaddress
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import NamedTuple

ADB_HOST = os.environ.get("ADB_HOST", "adb-server")
ADB_PORT = os.environ.get("ADB_PORT", "5037")

PAIRING_CODE_RE = re.compile(r"^\d{6}$")


class AdbError(Exception):
    pass


def split_host_port(addr: str) -> tuple[str, str]:
    """Splits host:port, including the bracketed [v6::addr]:port form that a
    plain rpartition(':') would tear apart at the wrong colon."""
    if addr.startswith("["):
        host, sep, rest = addr[1:].partition("]")
        if not sep or not rest.startswith(":"):
            raise AdbError("IPv6 addresses must be written as [address]:port")
        return host, rest[1:]
    host, sep, port = addr.rpartition(":")
    if not sep:
        raise AdbError("Address must be in host:port form")
    if ":" in host:
        # fd00::5:5555 could be either host fd00::5 port 5555 or a bare address.
        raise AdbError("IPv6 addresses must be written as [address]:port")
    return host, port


def join_host_port(host: str, port: int | str) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _validate_addr(addr: str) -> str:
    """Only literal IP:port on a private/loopback range — never passed to a shell,
    but still validated so a malformed value can't be misread as an adb option
    (anything starting with '-') or reach an address outside the LAN."""
    if not addr or addr.startswith("-"):
        raise AdbError("Invalid address")
    host, port = split_host_port(addr)
    if not host or not port:
        raise AdbError("Address must be in host:port form")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise AdbError("Address host must be a literal IP address")
    if not (ip.is_private or ip.is_loopback):
        raise AdbError("Address must be on a private network")
    if not port.isdigit() or not (1 <= int(port) <= 65535):
        raise AdbError("Invalid port")
    return addr


def _validate_pairing_code(code: str) -> str:
    if not PAIRING_CODE_RE.match(code or ""):
        raise AdbError("Pairing code must be exactly 6 digits")
    return code


def _run(*args: str, timeout: int) -> subprocess.CompletedProcess:
    cmd = ["adb", "-H", ADB_HOST, "-P", ADB_PORT, *args]
    try:
        # errors="replace": adb relays device output, which isn't guaranteed
        # to be valid UTF-8, and a decode error must not escape as a crash.
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"adb command timed out after {timeout}s") from exc
    except OSError as exc:
        raise AdbError(f"could not run adb: {exc}") from exc


def pair(pairing_addr: str, code: str) -> str:
    """`code` is the 6-digit code the phone shows."""
    pairing_addr = _validate_addr(pairing_addr)
    code = _validate_pairing_code(code)
    result = _run("pair", pairing_addr, code, timeout=15)
    if result.returncode != 0 or "successfully paired" not in result.stdout.lower():
        raise AdbError(result.stderr.strip() or result.stdout.strip() or "Pairing failed")
    return result.stdout.strip()


READY_TIMEOUT_SECONDS = 10


def connect(connect_addr: str) -> str:
    """Connects and waits until the device is ready for commands. `adb
    connect` returns once the socket is up, but the TLS session can still be
    settling — or, just after pairing, be cut off while the phone replaces
    an older connection — and a command sent then fails."""
    connect_addr = _validate_addr(connect_addr)
    result = _run("connect", connect_addr, timeout=15)
    out = result.stdout.strip()
    if result.returncode != 0 or "unable to connect" in out.lower() or "failed" in out.lower():
        raise AdbError(out or result.stderr.strip() or "Connect failed")
    _wait_ready(connect_addr)
    return out


def _wait_ready(addr: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    state = ""
    while True:
        result = _run("-s", addr, "get-state", timeout=5)
        state = result.stdout.strip() or result.stderr.strip()
        if result.returncode == 0 and state == "device":
            return
        if "unauthorized" in state:
            raise AdbError(f"{addr} refused this server's key — pair it again")
        if time.monotonic() >= deadline:
            raise AdbError(f"{addr} connected but never became ready ({state or 'no state'})")
        time.sleep(0.5)


def disconnect(addr: str) -> None:
    """Drops adb's connection to `addr`, if it has one. Best effort."""
    addr = _validate_addr(addr)
    try:
        _run("disconnect", addr, timeout=10)
    except AdbError:
        pass


# What a real hardware serial looks like. Checked because it becomes the
# device's identity (and a URL path segment), and because an ip:port-shaped
# value here would mean we read adb's transport name, not the device's.
_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def get_serialno(target: str) -> str:
    """The device's own hardware serial. Not `adb get-serialno`: for a
    wireless device that returns adb's transport name — the ip:port — which
    changes every time wireless debugging restarts, so it can't be used to
    recognise the device on its next port. `target` is an ip:port."""
    target = _validate_addr(target)
    for prop in ("ro.serialno", "ro.boot.serialno"):
        result = _run("-s", target, "shell", "getprop", prop, timeout=10)
        if result.returncode != 0:
            raise AdbError(result.stderr.strip() or "Device did not report a serial")
        serial = result.stdout.strip()
        if _SERIAL_RE.match(serial) and serial.lower() != "unknown":
            return serial
    raise AdbError("Device did not report a serial")


def install(addr: str, apk_path: str, timeout: int = 180) -> subprocess.CompletedProcess:
    addr = _validate_addr(addr)
    # apk_path is always a server-generated /data/staging/<repo_id>/<sha256>.apk
    # path, never user input, so no separate validation needed here. -r only —
    # never -g (auto-grant permissions), -d (allow downgrade) or -t (test APKs).
    # --user current: without it adb installs into every profile on the phone,
    # Private space and work profiles included, and a copy left in one of those
    # keeps blocking an older version after the app is uninstalled from the main one.
    return _run("-s", addr, "install", "-r", "--user", "current", apk_path, timeout=timeout)


# What adb reports for each connection: device (ready), offline, unauthorized, ...
_TRANSPORT_STATE_RE = re.compile(r"^[a-z-]+$")


def transport_states() -> dict[str, str]:
    """Every connection the adb server has, by address, and its state.
    Raises AdbError if the adb server can't be reached."""
    result = _run("devices", timeout=10)
    if result.returncode != 0:
        raise AdbError(result.stderr.strip() or "adb server did not answer")
    states = {}
    for line in result.stdout.strip().splitlines()[1:]:
        addr, _, state = line.partition("\t")
        state = state.strip()
        if addr and _TRANSPORT_STATE_RE.match(state):
            states[addr.strip()] = state
    return states


def list_devices() -> list[str]:
    result = _run("devices", timeout=10)
    lines = result.stdout.strip().splitlines()[1:]
    return [line.split("\t")[0] for line in lines if "\t" in line and line.split("\t")[1].strip() == "device"]


# Java package names: dot-separated identifiers. Checked before a package name
# is ever placed on an `adb shell` command line, where the device's shell
# would otherwise interpret it.
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_VERSION_CODE_RE = re.compile(r"\bversionCode=(\d+)")
_VERSION_NAME_RE = re.compile(r"\bversionName=(\S+)")
# "lastUpdateTime=2026-09-24 21:10:45": digits and separators only, so it is safe to store and show.
_UPDATE_TIME_RE = re.compile(r"\blastUpdateTime=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_ABI_RE = re.compile(r"^[a-z0-9_-]+$")
# "User 10: ceDataInode=0 ... installed=true ...": which profiles have the package.
_USER_INSTALLED_RE = re.compile(r"^\s*User (\d+):[^\n]*?\binstalled=(true|false)", re.M)
# "UserInfo{10:Private space:1090}"
_USER_INFO_RE = re.compile(r"UserInfo\{(\d+):([^:}]*):")
_USER_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 ._()'-]")


def validate_package(package: str) -> str:
    if not PACKAGE_RE.match(package or ""):
        raise AdbError("Invalid package name")
    return package


class PackageInfo(NamedTuple):
    version_code: int | None
    version_name: str | None
    update_time: str | None  # lastUpdateTime, in the device's own clock and format


def _dumpsys_package(addr: str, package: str) -> str | None:
    """`dumpsys package` for `package`, or None if the device doesn't know it."""
    addr = _validate_addr(addr)
    package = validate_package(package)
    result = _run("-s", addr, "shell", "dumpsys", "package", package, timeout=20)
    if result.returncode != 0:
        raise AdbError(result.stderr.strip() or "Could not query installed packages")
    return result.stdout if f"Package [{package}]" in result.stdout else None


def _installed_users(dumpsys: str) -> dict[int, bool]:
    return {int(u): flag == "true" for u, flag in _USER_INSTALLED_RE.findall(dumpsys)}


def current_user(addr: str) -> int:
    """The profile the phone is showing, 0 unless it says otherwise."""
    addr = _validate_addr(addr)
    result = _run("-s", addr, "shell", "am", "get-current-user", timeout=10)
    out = result.stdout.strip()
    return int(out) if result.returncode == 0 and out.isdigit() else 0


def package_info(addr: str, package: str) -> PackageInfo | None:
    """What the device at `addr` reports for `package`, or None if it isn't
    installed in the profile in use. A copy only in another profile (Private
    space, a work profile) counts as not installed here. Raises AdbError if it
    can't be queried."""
    out = _dumpsys_package(addr, package)
    if out is None:
        return None
    users = _installed_users(out)
    if users and not all(users.values()):
        if not any(users.values()) or not users.get(current_user(addr), False):
            return None
    code = _VERSION_CODE_RE.search(out)
    name = _VERSION_NAME_RE.search(out)
    updated = _UPDATE_TIME_RE.search(out)
    return PackageInfo(
        int(code.group(1)) if code else None,
        name.group(1) if name else None,
        updated.group(1) if updated else None,
    )


def profiles_holding(addr: str, package: str) -> list[tuple[int, str]]:
    """Every profile that has `package` installed, as (user id, name): the
    main profile, Private space, a work profile. Empty if none has it."""
    out = _dumpsys_package(addr, package)
    if out is None:
        return []
    users = [u for u, installed in _installed_users(out).items() if installed]
    if not users:
        return []
    result = _run("-s", addr, "shell", "pm", "list", "users", timeout=10)
    names = {int(u): _USER_NAME_UNSAFE.sub("", n)[:40] for u, n in _USER_INFO_RE.findall(result.stdout or "")}
    return [(u, names.get(u) or f"profile {u}") for u in sorted(users)]


def uninstall_everywhere(addr: str, package: str) -> None:
    """Removes `package` from every profile on the phone, with its data."""
    addr = _validate_addr(addr)
    package = validate_package(package)
    result = _run("-s", addr, "shell", "pm", "uninstall", package, timeout=60)
    if result.returncode != 0 or "Success" not in result.stdout:
        raise AdbError(result.stdout.strip() or result.stderr.strip() or "Uninstall failed")


_MODEL_UNSAFE = re.compile(r"[^A-Za-z0-9 ._()+/-]")


def device_model(addr: str) -> str:
    """Make and model, e.g. "Google Pixel 8", for display. Device-reported,
    so reduced to a plain character set and length."""
    addr = _validate_addr(addr)
    parts = []
    for prop in ("ro.product.manufacturer", "ro.product.model"):
        result = _run("-s", addr, "shell", "getprop", prop, timeout=10)
        if result.returncode != 0:
            raise AdbError(result.stderr.strip() or "Could not read the device model")
        parts.append(_MODEL_UNSAFE.sub("", result.stdout.strip())[:40])
    maker, model = parts
    # Many models already start with the maker ("SM-S918B" doesn't; "Pixel 8" doesn't; "OnePlus 12" does).
    name = model if not maker or model.lower().startswith(maker.lower()) else f"{maker.title()} {model}"
    return name.strip()[:60]


def device_abis(addr: str) -> list[str]:
    """The supported ABIs of the device at `addr`, most preferred first."""
    addr = _validate_addr(addr)
    result = _run("-s", addr, "shell", "getprop", "ro.product.cpu.abilist", timeout=10)
    if result.returncode != 0:
        raise AdbError(result.stderr.strip() or "Could not read device ABIs")
    return [a for a in result.stdout.strip().split(",") if _ABI_RE.match(a)]


# ---- reading apps off a device ----

# `pm list packages --show-versioncode` prints "package:<name> versionCode:<n>".
_LIST_PACKAGE_RE = re.compile(r"^package:(\S+) versionCode:(\d+)\s*$", re.M)
# Where Android keeps an installed app's APKs. Anything else in `pm path`'s
# output (a system app's /system path, or something unexpected) is refused:
# the phone's output is not trusted, and these paths go back into adb commands.
_REMOTE_APK_RE = re.compile(r"^/data/app/[A-Za-z0-9._~=+-]+(/[A-Za-z0-9._~=+-]+)*\.apk$")
_SIZE_RE = re.compile(r"^\d{1,12}$")


class InstalledApp(NamedTuple):
    package: str
    version_code: int


def _validate_user(user: int) -> str:
    if not isinstance(user, int) or not 0 <= user <= 100_000:
        raise AdbError("Invalid profile")
    return str(user)


def list_users(addr: str) -> list[tuple[int, str]]:
    """Every profile on the phone, as (user id, name): the main one (0), a work
    profile, Private space. Names are device-reported, so reduced to a plain
    character set and length."""
    addr = _validate_addr(addr)
    result = _run("-s", addr, "shell", "pm", "list", "users", timeout=10)
    if result.returncode != 0:
        raise AdbError(result.stderr.strip() or "Could not list the phone's profiles")
    users = [(int(u), _USER_NAME_UNSAFE.sub("", n)[:40] or f"profile {u}")
             for u, n in _USER_INFO_RE.findall(result.stdout or "")]
    return sorted(users) or [(0, "Owner")]


def list_packages(addr: str, user: int) -> list[InstalledApp]:
    """The apps installed in one profile, leaving out the ones the system came
    with (-3), sorted by package name. A line that isn't a valid package name
    is dropped, since the list is read from the phone."""
    addr = _validate_addr(addr)
    result = _run("-s", addr, "shell", "pm", "list", "packages", "-3", "--show-versioncode",
                  "--user", _validate_user(user), timeout=30)
    if result.returncode != 0:
        raise AdbError(result.stderr.strip() or result.stdout.strip() or "Could not list the phone's apps")
    apps = {name: int(code) for name, code in _LIST_PACKAGE_RE.findall(result.stdout or "") if PACKAGE_RE.match(name)}
    return [InstalledApp(name, apps[name]) for name in sorted(apps)]


def package_paths(addr: str, package: str, user: int) -> list[str]:
    """The APK files of `package` in profile `user`: its base APK and any split
    APKs. Raises if it isn't installed there, or if any path isn't one of an
    installed app's."""
    addr = _validate_addr(addr)
    package = validate_package(package)
    result = _run("-s", addr, "shell", "pm", "path", "--user", _validate_user(user), package, timeout=20)
    lines = [l.strip() for l in (result.stdout or "").splitlines() if l.strip()]
    paths = [l.removeprefix("package:") for l in lines if l.startswith("package:")]
    if result.returncode != 0 or not paths:
        raise AdbError(f"{package} isn't installed in that profile")
    if len(paths) > 64:
        raise AdbError(f"{package} has more APK files than expected ({len(paths)})")
    for path in paths:
        if not _REMOTE_APK_RE.match(path) or ".." in path:
            raise AdbError(f"{package} isn't an app you installed (its files aren't under /data/app), so it can't be pulled")
    return paths


def remote_size(addr: str, path: str) -> int:
    """Size in bytes of a file `package_paths` returned."""
    addr = _validate_addr(addr)
    if not _REMOTE_APK_RE.match(path) or ".." in path:
        raise AdbError("Invalid path on the device")
    result = _run("-s", addr, "shell", "stat", "-c", "%s", path, timeout=15)
    out = (result.stdout or "").strip()
    if result.returncode != 0 or not _SIZE_RE.match(out):
        raise AdbError("Could not read the size of the app's files")
    return int(out)


def pull(addr: str, path: str, local_path: str, max_bytes: int, timeout: int = 900) -> int:
    """Copies a file `package_paths` returned to `local_path` (always a
    server-generated path in staging, never user input) and returns its size.
    Streamed through `exec-out cat` and stopped at `max_bytes`, so a phone
    that misreports a size can't write more than the cap to this server."""
    addr = _validate_addr(addr)
    if not _REMOTE_APK_RE.match(path) or ".." in path:
        raise AdbError("Invalid path on the device")
    cmd = ["adb", "-H", ADB_HOST, "-P", ADB_PORT, "-s", addr, "exec-out", "cat", path]
    written = 0
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors)
        except OSError as exc:
            raise AdbError(f"could not run adb: {exc}") from exc
        # A phone that stops sending would block read() for good: the timer
        # kills adb at the deadline, which ends the read.
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            with open(local_path, "wb") as out:
                while chunk := proc.stdout.read(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise AdbError(f"the app is over the {max_bytes // (1024 * 1024)} MB cap")
                    out.write(chunk)
            returncode = proc.wait()
        finally:
            timed_out = not timer.is_alive()
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if timed_out:
            raise AdbError(f"adb command timed out after {timeout}s")
        if returncode != 0 or written == 0:
            errors.seek(0)
            err = errors.read(2000).decode(errors="replace").strip()[:300]
            raise AdbError(err or "adb couldn't read the file from the phone")
    return written


def uninstall_from_profile(addr: str, package: str, user: int) -> None:
    """Removes `package` from profile `user` only, with its data in that
    profile. Copies in other profiles stay."""
    addr = _validate_addr(addr)
    package = validate_package(package)
    result = _run("-s", addr, "shell", "pm", "uninstall", "--user", _validate_user(user), package, timeout=60)
    if result.returncode != 0 or "Success" not in (result.stdout or ""):
        raise AdbError((result.stdout or "").strip()[:300] or (result.stderr or "").strip()[:300] or "Uninstall failed")


def install_multiple(addr: str, apk_paths: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    """install(), for an app delivered as a base APK plus split APKs: they are
    installed together, as one app. Same flags and the same rules as install()."""
    addr = _validate_addr(addr)
    return _run("-s", addr, "install-multiple", "-r", "--user", "current", *apk_paths, timeout=timeout)
