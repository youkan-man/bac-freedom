"""Real loopback peers; virtual devices never get their own UDP sockets."""

import asyncio
import socket
from contextlib import asynccontextmanager
from functools import wraps

import pytest
from bacpypes3.app import Application
from bacpypes3.local.device import DeviceObject
from bacpypes3.local.networkport import NetworkPortObject


def deadline(seconds):
    """Bound a test coroutine using APIs also available on Python 3.10."""

    def decorate(function):
        @wraps(function)
        async def run(*args, **kwargs):
            return await asyncio.wait_for(function(*args, **kwargs), timeout=seconds)

        return run

    return decorate


@pytest.fixture
def udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@asynccontextmanager
async def independent_client():
    """An unpatched BACpypes client on an OS-assigned loopback port."""
    app = Application.from_object_list(
        [
            DeviceObject(
                objectIdentifier=("device", 4194300),
                objectName="Independent test client",
                apduTimeout=300,
                numberOfApduRetries=0,
            ),
            NetworkPortObject(
                "127.0.0.1/32:0",
                objectIdentifier=("network-port", 1),
                objectName="Client UDP",
                networkNumber=1,
                networkNumberQuality="configured",
            ),
        ]
    )
    try:
        for link in app.link_layers.values():
            await asyncio.gather(*link.server._transport_tasks)
            await link.server._local_transport_ready.wait()
        yield app
    finally:
        app.close()
        await asyncio.sleep(0)


def decode_i_am(packet):
    """Read only the BVLC/NPDU/I-Am fields under test, without the server code."""
    if len(packet) < 8 or packet[0] != 0x81 or packet[1] != 0x0A:
        return None
    if int.from_bytes(packet[2:4], "big") != len(packet) or packet[4] != 1:
        return None
    control = packet[5]
    offset = 6
    if control & 0x20:
        destination_length = packet[offset + 2]
        offset += 3 + destination_length
    source = None
    if control & 0x08:
        network = int.from_bytes(packet[offset : offset + 2], "big")
        length = packet[offset + 2]
        source = (network, bytes(packet[offset + 3 : offset + 3 + length]))
        offset += 3 + length
    if control & 0x20:
        offset += 1  # hop count follows all NPDU addresses
    if control & 0x80 or packet[offset : offset + 3] != b"\x10\x00\xc4":
        return None
    identifier = int.from_bytes(packet[offset + 3 : offset + 7], "big")
    if identifier >> 22 != 8:
        return None
    return identifier & 0x3FFFFF, source


async def wire_discover(endpoint, network=None, *, limits=None, timeout=0.18):
    """Send Who-Is, optionally with a DNET, and record the actual UDP and BACnet sources."""
    header = (
        b"\x01\x00" if network is None else b"\x01\x20" + network.to_bytes(2, "big") + b"\x00\xff"
    )
    npdu = header + b"\x10\x08"
    if limits is not None:
        for tag, value in enumerate(limits):
            length = max(1, (value.bit_length() + 7) // 8)
            npdu += bytes([(tag << 4) | 8 | length]) + value.to_bytes(length, "big")
    packet = b"\x81\x0a" + (4 + len(npdu)).to_bytes(2, "big") + npdu
    host, port = endpoint.rsplit(":", 1)
    loop = asyncio.get_running_loop()
    replies = {}
    incoming = asyncio.Queue()

    class Capture(asyncio.DatagramProtocol):
        def datagram_received(self, data, address):
            incoming.put_nowait((data, address))

    transport, _ = await loop.create_datagram_endpoint(
        Capture, local_addr=("127.0.0.1", 0), family=socket.AF_INET
    )
    try:
        transport.sendto(packet, (host, int(port)))
        end = loop.time() + timeout
        while (remaining := end - loop.time()) > 0:
            try:
                response, udp_source = await asyncio.wait_for(incoming.get(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            decoded = decode_i_am(response)
            if decoded is not None:
                device_id, routed_source = decoded
                assert device_id not in replies, f"duplicate I-Am for device {device_id}"
                replies[device_id] = (udp_source, routed_source)
        return replies
    finally:
        transport.close()
        await asyncio.sleep(0)
