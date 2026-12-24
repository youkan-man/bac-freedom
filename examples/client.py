"""List devices and points with a separate BAC0 client.

First run: bac-freedom serve examples/lab.json
Then run:  python examples/client.py --endpoint 127.0.0.1:47808
"""

import argparse
import asyncio
import socket
from ipaddress import IPv4Interface

import BAC0
from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.pdu import LocalBroadcast
from bacpypes3.primitivedata import ObjectType

from bacfreedom import discover_devices, install_patch, uninstall_patch


async def main(endpoint: str, ip: str, port: int, broadcast_port: int | None) -> None:
    interface = IPv4Interface(ip)
    if broadcast_port is not None and interface.network.prefixlen >= 31:
        raise ValueError("use --ip with a subnet prefix for broadcast discovery")
    if port == 0:
        # BAC0 treats zero as 47808, which the local service normally owns.
        # Resolve an ephemeral source port before handing the address to BAC0.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((str(interface.ip), 0))
            port = probe.getsockname()[1]
    install_patch()
    BAC0.log_level("error", log_this=False)
    try:
        # The client only needs unicast replies on its own source port.
        async with BAC0.start(
            ip=f"{interface.ip}/32", port=port, deviceId=1099, ping=False
        ) as client:
            app = client.this_application.app
            if broadcast_port is None:
                replies = await discover_devices(client, endpoint)
            else:
                # Both processes can run on one host. BACpypes otherwise targets
                # the client's own UDP port when sending a local broadcast.
                link = next(iter(app.link_layers.values()))
                link.server.broadcast_address = (
                    str(interface.network.broadcast_address),
                    broadcast_port,
                )
                replies = await app.who_is(address=LocalBroadcast(), timeout=1.0)
            if not replies:
                print("No devices replied")
            for iam in replies:
                address, device = iam.pduSource, iam.iAmDeviceIdentifier
                name = await app.read_property(address, device, "object-name")
                print(device, name, "at", address)
                for oid in await app.read_object_list(address, device):
                    if oid[0] in (ObjectType.device, ObjectType.networkPort):
                        continue
                    label = await app.read_property(address, oid, "object-name")
                    try:
                        value = await app.read_property(address, oid, "present-value")
                    except ErrorRejectAbortNack as error:
                        # Custom objects may have no present-value.
                        value = str(error)
                    print("   ", oid, label, value)
    finally:
        uninstall_patch()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--endpoint", default="127.0.0.1:47808", help="BacFreedom IPv4:port")
    target.add_argument(
        "--broadcast",
        type=int,
        nargs="?",
        const=47808,
        metavar="PORT",
        help="send a local broadcast to this port (default 47808)",
    )
    parser.add_argument("--ip", default="127.0.0.1/8", help="local client IPv4/broadcast prefix")
    parser.add_argument(
        "--port", type=int, default=47809, help="local client UDP port (0 selects a free port)"
    )
    args = parser.parse_args()
    asyncio.run(main(args.endpoint, args.ip, args.port, args.broadcast))
