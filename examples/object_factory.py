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
        rooms = {}
        for device in (a, b):
            device.objects.create_many(points)
            rooms[device] = device.objects["Room"]
            add_diagnostics(device.objects, device.localObjName)
        b.set_value(rooms[b], 28.0)
        meter = b.objects["Energy"]
        b.add_pulses(meter, 7)
        b.add_pulses(meter, 18)
        assert b.get_value(meter) == 1202

        # Outdoor reserves analog-input 1, so Room is assigned 2 on both devices.
        client = service.create_device(name="Reader")
        for device, room in rooms.items():
            assert room is device.objects["analog-input", 2]
            value = await client.read_value(room)
            print(device.localObjName, device.address, room.objectIdentifier, float(value))
            assert value == device.get_value(room) == (21.5 if device is a else 28.0)
            energy = device.objects["Energy"]
            count = await client.read_value(energy)
            assert count == (1200 if device is a else 1202)
            print(
                device.localObjName, energy.objectIdentifier, count * energy.scale.floatScale, "kWh"
            )


if __name__ == "__main__":
    asyncio.run(main())
