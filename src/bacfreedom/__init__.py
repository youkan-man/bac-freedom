"""BAC0 test devices sharing one physical BACnet/IP endpoint."""

from .device import PointSelection, VirtualDevice
from .discovery import discover_devices
from .factory import ObjectFactory
from .identity import DeviceIdentity
from .lab import Lab
from .objects import PointDefinitions, PointKind
from .patch import install_patch, is_patched, uninstall_patch
from .service import BacnetService, BacnetServiceProtocol, BacnetSettings

__version__ = "0.2.0"

__all__ = [
    "BacnetService",
    "BacnetServiceProtocol",
    "BacnetSettings",
    "DeviceIdentity",
    "Lab",
    "ObjectFactory",
    "PointDefinitions",
    "PointKind",
    "PointSelection",
    "VirtualDevice",
    "discover_devices",
    "install_patch",
    "is_patched",
    "uninstall_patch",
]
