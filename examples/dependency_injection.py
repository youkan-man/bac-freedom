"""Share one BACnet service between consumers using constructor injection.

Run from the installed checkout: python examples/dependency_injection.py
Only the composition root creates, starts, and closes the concrete service.
"""

import asyncio

from bacfreedom import (
    BacnetService,
    BacnetServiceProtocol,
    BacnetSettings,
    VirtualDevice,
)


class EquipmentSetup:
    def __init__(self, bacnet: BacnetServiceProtocol) -> None:
        self._bacnet = bacnet

    def create_equipment(self) -> tuple[VirtualDevice, VirtualDevice]:
        # IDs and MACs are assigned within the shared service's Lab.
        a = self._bacnet.create_device(name="AHU-A", key="ahu/a")
        b = self._bacnet.create_device(name="AHU-B", key="ahu/b", network=2001)
        a.objects.analog_value("Temperature", 21.5, units="degreesCelsius")
        b.objects.analog_value("Temperature", 28.0, units="degreesCelsius")
        return a, b


class TemperatureReader:
    def __init__(self, bacnet: BacnetServiceProtocol) -> None:
        self._bacnet = bacnet
        self._client: VirtualDevice | None = None

    async def read(self, keys: tuple[str, ...]) -> dict[str, float]:
        if self._client is None:
            self._client = self._bacnet.create_device(name="TemperatureReader", key="reader")
        devices = [self._bacnet.get_device(key) for key in keys]
        values = await asyncio.gather(
            *(
                self._client.read(f"{device.address} analogValue 1 presentValue", timeout=2)
                for device in devices
            )
        )
        return {key: float(value) for key, value in zip(keys, values, strict=True)}


async def run_application(
    service: BacnetService,
    equipment: EquipmentSetup,
    reader: TemperatureReader,
) -> None:
    async with service:
        equipment.create_equipment()
        temperatures = await reader.read(("ahu/a", "ahu/b"))
        devices = service.devices
        print("Shared UDP endpoint:", service.endpoint)
        print(
            "Assigned IDs:", {device.localObjName: device.identity.device_id for device in devices}
        )
        print("BACnet addresses:", {device.localObjName: device.address for device in devices})
        print("Temperatures read over BACnet:", temperatures)
        assert temperatures == {"ahu/a": 21.5, "ahu/b": 28.0}
    # Both consumers borrowed the service. Its owner closed it once for all.
    assert all(device.closed for device in devices)
    print("All devices closed:", all(device.closed for device in devices))


def main() -> None:
    # Composition happens before an event loop exists; constructors do not bind.
    service = BacnetService(BacnetSettings(ip="127.0.0.1/32", port=47808))
    equipment = EquipmentSetup(service)
    reader = TemperatureReader(service)
    asyncio.run(run_application(service, equipment, reader))


if __name__ == "__main__":
    main()
