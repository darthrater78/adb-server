"""Devices: pairing, reconnecting, finding a moved port, trust and nicknames,
and the apps on a device: listing them and pulling one."""
import ipaddress
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import adb_client
import auth
import db
import device_pull
import discovery
import pushes
from web import check_csrf, client_ip, context, dom_id, record_audit, redirect, templates

router = APIRouter()
logger = logging.getLogger("adb_server")

ADD_CARD = "add-device"  # the Add a device panel, as a card a redirect can open


# ---- devices ----

@router.get("/devices", response_class=HTMLResponse)
def devices_page(request: Request, session: dict = Depends(auth.require_auth), error: str | None = None,
                 ok: str | None = None, trust: str | None = None):
    """`trust` names a just-paired device to offer trusting right away; it
    only shows for a device that exists and isn't trusted yet."""
    devices = db.list_devices()
    offer = next((d for d in devices if d["serial"] == trust and not d["trusted"]), None) if trust else None
    return templates.TemplateResponse(
        request, "devices.html",
        context(request, session, card_ids=[ADD_CARD, *(dom_id(d["serial"]) for d in devices)], devices=devices,
                offer=offer, own_ip=_own_address(request), state=_device_states(devices), error=error, ok=ok),
    )


def _device_states(devices) -> dict[str, dict]:
    """How each device stands right now, by serial: its connection as the
    adb server reports it, how many apps it has from here, and its last push."""
    try:
        transports = adb_client.transport_states()
    except adb_client.AdbError:
        transports = None
    installed = db.device_packages_map()
    last_push = {}
    for i in db.list_installs():  # newest first
        last_push.setdefault(i["device_serial"], i)
    states = {}
    for d in devices:
        addr = d["last_connect_addr"]
        if transports is None:
            link = "unknown"
        else:
            link = {"device": "connected", "unauthorized": "unauthorized"}.get(transports.get(addr or ""),
                                                                               "offline" if addr in transports else "disconnected")
        states[d["serial"]] = {
            "link": link,
            "ip": _host(addr),
            "apps": sum(1 for (serial, _), row in installed.items() if serial == d["serial"] and row["installed"]),
            "last_push": last_push.get(d["serial"]),
        }
    return states


def _host(addr: str | None) -> str:
    """The IP of a stored ip:port, to start the Pair again form with."""
    try:
        return adb_client.split_host_port(addr or "")[0]
    except adb_client.AdbError:
        return ""


def _back(back: str, serial: str, **flash):
    """After an action on a device: its card on Status when that's where the
    action was, else its card here."""
    return redirect("/status" if back == "/status" else "/devices", card=dom_id(serial), **flash)


def _own_address(request: Request) -> str:
    """The address an Android browser is coming from: the phone itself, when
    it's pairing itself. Only offered as the form's starting value (a proxy
    or a VPN makes it something else), and only a private address ever is."""
    if "android" not in request.headers.get("user-agent", "").lower():
        return ""
    try:
        ip = ipaddress.ip_address(client_ip(request) or "")
    except ValueError:
        return ""
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if ip.is_private and not ip.is_loopback else ""


def _port(value: str) -> str:
    """A port as typed. Someone copying the whole "192.168.1.50:41235" off
    the phone still means its port."""
    return value.strip().rpartition(":")[2]


@router.post("/devices/pair")
def pair_device(
    request: Request,
    session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...),
    ip: str = Form(...),
    pairing_port: str = Form(...),
    pairing_code: str = Form(...),
    connect_port: str = Form(""),
):
    """Sync route, so Starlette runs it in a threadpool: without a connect
    port, the phone's is found by a port scan that can take several seconds."""
    check_csrf(request, session, csrf_token)
    try:
        serial, addr = _pair_and_connect(ip, pairing_port, pairing_code, connect_port)
    except adb_client.AdbError as exc:
        return redirect("/devices", card=ADD_CARD, error=str(exc))
    return _register_paired(request, serial, addr)


@router.post("/devices/{serial}/pair")
def pair_device_again(
    serial: str,
    request: Request,
    session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...),
    ip: str = Form(...),
    pairing_port: str = Form(...),
    pairing_code: str = Form(...),
    connect_port: str = Form(""),
):
    """Pairs a device that is already here again, from its own card: Android
    forgets a paired computer after a week by default. The record stays as it
    is (name, trust, history) only when the phone that answers reports this
    device's serial. Any other phone is filed as itself, as Add a device
    would, and never inherits this one's trust. Sync route, for the port scan."""
    check_csrf(request, session, csrf_token)
    if db.get_device(serial) is None:
        raise HTTPException(status_code=404)
    try:
        confirmed, addr = _pair_and_connect(ip, pairing_port, pairing_code, connect_port)
    except adb_client.AdbError as exc:
        return _back("/devices", serial, error=str(exc))
    if not discovery.is_same_device(serial, addr, confirmed):
        _register_paired(request, confirmed, addr)
        return _back("/devices", serial, error=f"A different phone answered ({confirmed}), so this device was left as "
                                               "it is. That one is listed under its own serial")
    serial = discovery.record(serial, confirmed, addr)
    pushes.refresh_abis(serial, addr)
    record_audit(request, "device_pair", f"{serial} at {addr}, paired again")
    return _back("/devices", serial, ok="Paired again. Its name, trust and history are as they were")


def _pair_and_connect(ip: str, pairing_port: str, pairing_code: str, connect_port: str) -> tuple[str, str]:
    """Pairs with the phone at `ip`, then connects to it: (its serial, its
    ip:port). An AdbError's text says which half failed and what to do."""
    ip, pairing_port, connect_port = ip.strip().strip("[]"), _port(pairing_port), _port(connect_port)
    try:
        adb_client.pair(adb_client.join_host_port(ip, pairing_port), pairing_code.strip())
    except adb_client.AdbError as exc:
        raise adb_client.AdbError(f"{exc}. The port and code only work while the pairing dialog "
                                  "is open on the phone: open it again for new ones") from exc
    try:
        if connect_port:
            addr = adb_client.join_host_port(ip, connect_port)
            adb_client.connect(addr)
            return adb_client.get_serialno(addr), addr
        found = discovery.find_paired_port(ip, int(pairing_port))
        if found is None:
            raise adb_client.AdbError(f"nothing on {ip} answered")
        return found
    except adb_client.AdbError as exc:
        raise adb_client.AdbError(f"The phone accepted the code, but connecting to it failed ({exc}). "
                                  "Pair again with a new code, and fill in Connect port: the port "
                                  "beside IP address & Port on the Wireless debugging screen") from exc


def _register_paired(request: Request, serial: str, addr: str) -> RedirectResponse:
    """Records a just-paired, connected device."""
    adopted = None
    if db.get_device(serial) is None:
        # Re-pairing a phone recorded before 1.0 under its old ip:port: carry
        # its nickname and history over rather than adding a twin. Not its
        # trust: sharing an IP doesn't prove it's the same phone (DHCP may
        # have handed the address on), and new devices start untrusted.
        ip = adb_client.split_host_port(addr)[0]
        for old in db.list_devices():
            if discovery.is_legacy_serial(old["serial"]) and adb_client.split_host_port(old["serial"])[0] == ip:
                if db.rename_device(old["serial"], serial):
                    adopted = old["serial"]
                    db.set_device_trusted(serial, False)
                break
    db.upsert_paired_device(serial, addr)
    pushes.refresh_abis(serial, addr)
    record_audit(request, "device_pair", f"{serial} at {addr}"
           + (f", took over the record of {adopted}; trust cleared" if adopted else ""))
    if db.get_device(serial)["trusted"]:
        return _back("/devices", serial, ok="Paired")
    if adopted:
        return redirect("/devices", trust=serial, ok="Paired. It took over the older record for that IP (nickname "
                                                      "and history kept) — trust it again if it's the same phone")
    return redirect("/devices", trust=serial, ok="Paired")


@router.post("/devices/{serial}/connect")
def reconnect_device(
    serial: str, request: Request, session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...), connect_addr: str = Form(...),
):
    check_csrf(request, session, csrf_token)
    device = db.get_device(serial)
    if device is None:
        raise HTTPException(status_code=404)
    addr = connect_addr.strip()
    try:
        adb_client.connect(addr)
        confirmed = adb_client.get_serialno(addr)
    except adb_client.AdbError as exc:
        return _back("/devices", serial, error=str(exc))
    if not discovery.is_same_device(serial, addr, confirmed):
        return _back("/devices", serial, error="That address now answers as a different device - not updated")
    serial = discovery.record(serial, confirmed, addr)
    pushes.refresh_abis(serial, addr)
    return _back("/devices", serial, ok="Reconnected")


@router.post("/devices/{serial}/find")
def find_device(serial: str, request: Request, session: dict = Depends(auth.require_auth), csrf_token: str = Form(...),
                back: str = Form("/devices")):
    """Sync route, so Starlette runs it in a threadpool: the port scan can
    take several seconds and must not block the event loop. Offered on each
    device's card on Status as well as here."""
    check_csrf(request, session, csrf_token)
    device = db.get_device(serial)
    if device is None:
        raise HTTPException(status_code=404)
    try:
        serial, addr = discovery.ensure_connected(device)
    except adb_client.AdbError as exc:
        return _back(back, serial, error=str(exc))
    pushes.refresh_abis(serial, addr)
    return _back(back, serial, ok=f"Found at {addr}")


@router.post("/devices/{serial}/trust")
def trust_device(
    serial: str, request: Request, session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...), trusted: str = Form(...), nickname: str | None = Form(None),
    back: str = Form("/devices"),
):
    """The trust prompt after pairing can name the device in the same step,
    and it (like Trust on Status) goes on to the device's card on Status."""
    check_csrf(request, session, csrf_token)
    if db.get_device(serial) is None:
        raise HTTPException(status_code=404)
    if nickname is not None and nickname.strip():
        db.set_device_nickname(serial, nickname.strip()[:100])
    db.set_device_trusted(serial, trusted == "1")
    record_audit(request, "device_trust" if trusted == "1" else "device_untrust", serial)
    if trusted == "1":
        return _back(back, serial, ok="Trusted. It can receive pushes now")
    return _back(back, serial, ok="Trust revoked")


@router.post("/devices/{serial}/nickname")
def nickname_device(
    serial: str, request: Request, session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...), nickname: str = Form(""),
):
    check_csrf(request, session, csrf_token)
    if db.get_device(serial) is None:
        raise HTTPException(status_code=404)
    db.set_device_nickname(serial, nickname.strip()[:100] or None)
    return _back("/devices", serial, ok="Name saved")


@router.post("/devices/{serial}/delete")
def delete_device(serial: str, request: Request, session: dict = Depends(auth.require_auth), csrf_token: str = Form(...)):
    check_csrf(request, session, csrf_token)
    db.delete_device(serial)
    record_audit(request, "device_forget", serial)
    return redirect("/devices", ok="Device forgotten")


# ---- apps on a device: list them, pull one ----

@router.get("/devices/{serial}/apps", response_class=HTMLResponse)
def device_apps_page(serial: str, request: Request, session: dict = Depends(auth.require_auth),
                     q: str = "", error: str | None = None, ok: str | None = None):
    """The apps installed on a trusted phone, one list per profile, read live
    over adb. `q` filters by package name, server-side (no client JS)."""
    device = db.get_device(serial)
    if device is None:
        raise HTTPException(status_code=404)
    query = q.strip()[:100].lower()
    profiles, problem = [], None
    try:
        device, addr = device_pull.connect_trusted(serial)
        for user, name in adb_client.list_users(addr):
            try:
                apps = adb_client.list_packages(addr, user)
                profiles.append({"user": user, "name": name, "total": len(apps), "error": None,
                                 "apps": [a for a in apps if query in a.package.lower()]})
            except adb_client.AdbError as exc:
                profiles.append({"user": user, "name": name, "total": 0, "apps": [], "error": str(exc)[:200]})
    except (device_pull.PullRefused, adb_client.AdbError) as exc:
        problem = str(exc)[:300]
    return templates.TemplateResponse(
        request, "device_apps.html",
        context(request, session, device=device, profiles=profiles, problem=problem, q=q.strip()[:100],
                max_mb=device_pull.MAX_PULL_BYTES // (1024 * 1024), error=error, ok=ok),
    )


@router.post("/devices/{serial}/pull")
def pull_device_app(
    serial: str, request: Request, session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...), package: str = Form(...), user: int = Form(0),
):
    """Pulls one app off the phone and stages it as an upload. Sync on
    purpose: Starlette runs it in a threadpool, keeping adb, apksigner and
    aapt2 off the event loop. A large app takes a while; the browser waits."""
    check_csrf(request, session, csrf_token)
    if db.get_device(serial) is None:
        raise HTTPException(status_code=404)
    back = f"/devices/{quote(serial, safe='')}/apps"
    try:
        pulled = device_pull.pull_app(serial, package, user)
    except (device_pull.PullRefused, adb_client.AdbError) as exc:
        logger.warning("pull refused (%r %r): %s", serial[:80], package[:200], exc)
        return redirect(back, error=str(exc)[:400])
    record_audit(request, "apk_pulled", f"{pulled.package} {pulled.version} from {serial} user={user} "
                                        f"files={pulled.files} staged_id={pulled.apk_id}")
    staged = (f"Pulled {pulled.package} {pulled.version} ({pulled.files} APK file{'' if pulled.files == 1 else 's'}) "
              "and staged it. Push it to a device or download it from its card.")
    flash = {"warn": " ".join([staged, *pulled.warnings])} if pulled.warnings else {"ok": staged}
    return redirect(f"/apps#upload-{pulled.apk_id}", card="kind-upload", **flash)


@router.post("/devices/{serial}/uninstall")
def uninstall_device_app(
    serial: str, request: Request, session: dict = Depends(auth.require_auth),
    csrf_token: str = Form(...), package: str = Form(...), user: int = Form(0),
):
    """Uninstalls one app from one profile of a trusted phone, after the
    confirm dialog. Only an app the profile lists as one you installed: never
    a system app, whatever the form says."""
    check_csrf(request, session, csrf_token)
    if db.get_device(serial) is None:
        raise HTTPException(status_code=404)
    back = f"/devices/{quote(serial, safe='')}/apps#profile-{user if 0 <= user <= 100_000 else 0}"
    try:
        package = adb_client.validate_package(package)
        device, addr = device_pull.connect_trusted(serial)
        if package not in {a.package for a in adb_client.list_packages(addr, user)}:
            raise device_pull.PullRefused(f"{package} isn't an app you installed in that profile")
        adb_client.uninstall_from_profile(addr, package, user)
    except (device_pull.PullRefused, adb_client.AdbError) as exc:
        logger.warning("uninstall refused (%r %r): %s", serial[:80], package[:200], exc)
        return redirect(back, error=f"Not uninstalled: {str(exc)[:300]}")
    pushes.refresh_installed(device["serial"], addr, package)
    record_audit(request, "app_uninstalled", f"{package} from {serial} user={user}")
    return redirect(back, ok=f"Uninstalled {package} from that profile")
