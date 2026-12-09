"""Read the default examples/lab.json devices from a separate BAC0 process.

First run: bac-freedom serve examples/lab.json
Then run:  python examples/client.py
"""

import asyncio

import BAC0
from bacpypes3.pdu import IPv4Address, RemoteBroadcast

from bacfreedom import install_patch, uninstall_patch


async def main() -> None:
    install_patch()
    BAC0.log_level("error", log_this=False)
    try:
        # This is a separate external BACnet/IP client, not one of the virtual
        # devices. It needs its own source endpoint, as any UDP client does.
        async with BAC0.start(ip="127.0.0.1/32", port=47809, deviceId=1099, ping=False) as client:
            app = client.this_application.app
            await app.nsap.update_router_references(
                app.nsap.local_adapter.adapterNet,
                IPv4Address("127.0.0.1:47808"),
                [2000, 2001],
            )
            for network in (2000, 2001):
                found = await app.who_is(address=RemoteBroadcast(network), timeout=1.0)
                for iam in found:
                    print("Discovered:", iam.iAmDeviceIdentifier, "at", iam.pduSource)
            values = await asyncio.gather(
                client.read("2000:1 analogValue 1 presentValue"),
                client.read("2000:2 analogValue 1 presentValue"),
                client.read("2001:1 analogValue 1 presentValue"),
            )
            print("Temperatures:", values)
    finally:
        uninstall_patch()


if __name__ == "__main__":
    asyncio.run(main())
