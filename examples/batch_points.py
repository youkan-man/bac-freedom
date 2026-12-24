"""Use one definition for two devices and exercise local and BACnet writes."""

import asyncio

from bacfreedom import BacnetService, PointDefinitions

POINTS: PointDefinitions = {
    "Room": {"type": "analog-input", "units": "degreesCelsius"},
    "Run": "binary-value",
    "Setpoint": {"type": "analog-value", "value": 23.0},
    "Pulses": "accumulator",
}


async def main():
    async with BacnetService() as service:
        a = await service.create_device_async(name="AHU-A", objects=POINTS)
        b = await service.create_device_async(name="AHU-B", objects=POINTS)
        before = a.get_values()
        target = a.objects["Setpoint"]
        changes = asyncio.Queue()

        def changed(point, old, new):
            changes.put_nowait((str(point.objectName), old, new))

        with a.watch(changed):
            a.set_values(Room=21.5, Run=True)
            a.add_pulses("Pulses", 3)

            # Priority 8 keeps the effective value at 24 until the command is released.
            await b.write_value(target, 24.0, priority=8)
            effective = a.set_values(Setpoint=22.0)
            assert effective["Setpoint"] == 24.0
            value, _ = await asyncio.gather(
                a.wait_for_value(target, 22.0, timeout=2),
                b.release_value(target, priority=8),
            )
            assert value == 22.0

            # Wait for the five effective changes before shutting down the event loop.
            for _ in range(5):
                name, old, new = await asyncio.wait_for(changes.get(), timeout=2)
                print(name, old, "→", new)

        print("AHU-A", a.get_values())
        print("AHU-B", b.get_values())
        assert b.get_values() == before
        a.set_values(before)
        assert a.get_values() == before


if __name__ == "__main__":
    asyncio.run(main())
