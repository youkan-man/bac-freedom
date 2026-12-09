"""Run a complete shared-endpoint BAC0 example: python examples/shared_devices.py."""

import asyncio

import BAC0

from bacfreedom import Lab, install_patch, uninstall_patch


async def main() -> None:
    install_patch()
    try:
        async with Lab(ip="127.0.0.1/32", port=47808, network=2000) as lab:
            async with BAC0.start(shared=lab, deviceId=1001, mac=1, localObjName="AHU-A") as a:
                async with BAC0.start(shared=lab, deviceId=1002, mac=2, localObjName="AHU-B") as b:
                    a.add_analog_value("Temperature", 1, 21.5, units="degreesCelsius")
                    b.add_analog_value("Temperature", 1, 28.0, units="degreesCelsius")

                    # The test client is another virtual node, so no additional
                    # UDP socket is needed for this in-process example.
                    client = lab.device(device_id=1099, mac=99, name="TestClient")
                    print("Shared UDP endpoint:", a.identity.endpoint, b.identity.endpoint)
                    print("Distinct BACnet addresses:", a.address, b.address)
                    before = await asyncio.gather(
                        client.read(f"{a.address} analogValue 1 presentValue"),
                        client.read(f"{b.address} analogValue 1 presentValue"),
                    )
                    print("Before write:", before)
                    await client._write(f"{a.address} analogValue 1 presentValue 23.0 - 8")
                    after = await asyncio.gather(
                        client.read(f"{a.address} analogValue 1 presentValue"),
                        client.read(f"{b.address} analogValue 1 presentValue"),
                    )
                    print("After write:", after)
    finally:
        uninstall_patch()


if __name__ == "__main__":
    asyncio.run(main())
