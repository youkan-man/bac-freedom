"""Explicit, reversible extension of BAC0.start/connect/lite.

Importing bacfreedom never changes BAC0. Call install_patch() to enable
``BAC0.start(shared=lab, ...)``; calls without shared still invoke BAC0's
original constructor.
"""

from __future__ import annotations

import inspect
from functools import wraps
from importlib.metadata import version

import BAC0
from BAC0.core.io.Write import WriteProperty
from BAC0.scripts.Lite import Lite
from bacpypes3.pdu import IPv4Address

from .device import build_write_request
from .lab import Lab

_originals: dict = {}
_wrappers: dict = {}


async def _compatible_i_am(self):
    # BAC0 2026.7.25 waits forever for i_am to be an async function, whereas
    # BACpypes3 0.1.1 deliberately makes it synchronous. Invoke exactly once,
    # then await only when a result is awaitable.
    # /32 and ephemeral UDP clients have no broadcast transport. They still
    # answer directed Who-Is, but cannot send an unsolicited broadcast I-Am.
    address = self.localIPAddr
    if address.addrPort == 0 or address.addrBroadcastTuple == address.addrTuple:
        self._initialized = True
        return
    result = self.this_application.app.i_am()
    if inspect.isawaitable(result):
        await result
    self._initialized = True


def _compatible_write_request(self, args, vendor_id=0):
    # The upstream regex only accepts decimal routed MACs. External BAC0
    # clients need the same multioctet address support as virtual clients.
    return build_write_request(args)


def _dispatch(original, args, shared, kwargs):
    if shared is None:
        return original(*args, **kwargs)
    if not isinstance(shared, Lab):
        raise TypeError("shared must be a running bacfreedom.Lab")
    if len(args) > 1:
        raise TypeError("shared mode accepts at most one positional argument (ip)")
    if args:
        if "ip" in kwargs:
            raise TypeError("ip was specified both positionally and by keyword")
        kwargs["ip"] = args[0]

    # Accept an explicit repeated endpoint, but never silently redirect it.
    endpoint = IPv4Address(shared.endpoint)
    if "ip" in kwargs:
        ip = kwargs.pop("ip")
        if not isinstance(ip, str):
            raise ValueError("ip must name the shared Lab IPv4 address")
        requested = IPv4Address(ip)
        if requested.addrTuple[0] != endpoint.addrTuple[0]:
            raise ValueError("ip differs from the shared Lab endpoint")
        if ":" in ip and requested.addrPort != endpoint.addrPort:
            raise ValueError("port in ip differs from the shared Lab endpoint")
    if "port" in kwargs:
        port = kwargs.pop("port")
        if isinstance(port, bool) or not isinstance(port, int) or port != endpoint.addrPort:
            raise ValueError("port differs from the shared Lab endpoint")
    if "mask" in kwargs:
        raise TypeError("configure the subnet on Lab(ip='address/prefix'), not on a virtual device")

    aliases = {
        "deviceId": "device_id",
        "localObjName": "name",
        "networkNumber": "network",
        "vendorId": "vendor_id",
    }
    for old, new in aliases.items():
        if old in kwargs:
            if new in kwargs:
                raise TypeError(f"specify only one of {old} and {new}")
            kwargs[new] = kwargs.pop(old)
    if "device_id" not in kwargs:
        raise TypeError("shared mode requires deviceId (or device_id)")
    return shared.device(**kwargs)


def install_patch() -> None:
    """Enable shared mode. Safe to call repeatedly; does not edit installed files.

    The supported BAC0/BACpypes versions are fixed because this adapter also
    corrects their synchronous I-Am compatibility mismatch.
    """
    if _originals:
        return
    expected = {"BAC0": "2026.7.25", "BACpypes3": "0.1.1"}
    for package, pinned in expected.items():
        installed = version(package)
        if installed != pinned:
            raise RuntimeError(f"bac-freedom requires {package}=={pinned}; found {installed}")
    for name in ("start", "lite", "connect"):
        original = getattr(BAC0, name)

        def make_wrapper(constructor):
            @wraps(constructor)
            def start(*args, shared=None, **kwargs):
                return _dispatch(constructor, args, shared, kwargs)

            return start

        wrapper = make_wrapper(original)
        _originals[name] = original
        _wrappers[name] = wrapper
        setattr(BAC0, name, wrapper)
    _originals["_i_am"] = Lite._i_am
    Lite._i_am = _compatible_i_am
    _originals["build_wp_request"] = WriteProperty.build_wp_request
    WriteProperty.build_wp_request = _compatible_write_request


def uninstall_patch() -> None:
    """Restore the attributes installed by this module, leaving other patches intact."""
    if not _originals:
        return
    for name in ("start", "lite", "connect"):
        if getattr(BAC0, name) is _wrappers[name]:
            setattr(BAC0, name, _originals[name])
    if Lite._i_am is _compatible_i_am:
        Lite._i_am = _originals["_i_am"]
    if WriteProperty.build_wp_request is _compatible_write_request:
        WriteProperty.build_wp_request = _originals["build_wp_request"]
    _originals.clear()
    _wrappers.clear()


def is_patched() -> bool:
    return bool(_originals)
