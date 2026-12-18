"""Use the same set of points on two independent devices. Run with python examples/object_factory.py."""

import asyncio
import json
from pathlib import Path

from bacfreedom import BacnetService, ObjectFactory


def add_diagnostics(objects: ObjectFactory, label: str) -> None:
    objects.character_string("Label", label)
    objects.binary_input("Alarm")


async def main() -> None:
    config = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
    points = config["devices"][0]["objects"]
    async with BacnetService() as service:
        a = service.create_device(name="AHU-A")
        b = service.create_device(name="AHU-B")
        for device in (a, b):
            device.objects.create_many(points)
            add_diagnostics(device.objects, device.localObjName)
        b.objects["Room"].presentValue = 28.0

        # Outdoor reserves analog-input 1, so Room is assigned 2 on both devices.
        client = service.create_device(name="Reader")
        for device in (a, b):
            room = device.objects["analog-input", 2]
            assert room is device.objects["Room"]
            value = await client.app.read_property(
                device.address, room.objectIdentifier, "present-value"
            )
            print(device.localObjName, device.address, room.objectIdentifier, float(value))
            assert value == (21.5 if device is a else 28.0)


if __name__ == "__main__":
    asyncio.run(main())
