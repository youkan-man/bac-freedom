"""BAC0 test devices sharing one physical BACnet/IP endpoint."""

from .device import VirtualDevice
from .discovery import discover_devices
from .factory import ObjectFactory
from .identity import DeviceIdentity
from .lab import Lab
from .patch import install_patch, is_patched, uninstall_patch
from .service import BacnetService, BacnetServiceProtocol, BacnetSettings

__version__ = "0.1.0"

__all__ = [
    "BacnetService",
    "BacnetServiceProtocol",
    "BacnetSettings",
    "DeviceIdentity",
    "Lab",
    "ObjectFactory",
    "VirtualDevice",
    "discover_devices",
    "install_patch",
    "is_patched",
    "uninstall_patch",
]
