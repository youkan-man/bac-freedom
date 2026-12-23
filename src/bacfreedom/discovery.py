"""Discover routed devices through a single BACnet/IP endpoint."""

from __future__ import annotations

import asyncio
from math import isfinite

from BAC0.scripts.Lite import Lite
from bacpypes3.apdu import IAmRequest
from bacpypes3.app import Application
from bacpypes3.pdu import IPv4Address, RemoteBroadcast, RemoteStation

from .identity import validate_network


async def _discover_networks(
    app: Application, networks: tuple[int, ...], timeout: float
) -> list[IAmRequest]:
    groups = await asyncio.gather(
        *(app.who_is(address=RemoteBroadcast(net), timeout=timeout) for net in networks)
    )
    # BACpypes matches a broadcast Who-Is against all concurrent I-Ams.
    # Only accept each reply in the group for its actual source network.
    return [
        iam
        for net, group in zip(networks, groups, strict=True)
        for iam in group
        if isinstance(iam.pduSource, RemoteStation) and iam.pduSource.addrNet == net
    ]


async def discover_devices(
    client: Lite | Application, endpoint: str, *, timeout: float = 1.0
) -> list[IAmRequest]:
    """Learn routes from a shared IPv4 endpoint and return its devices' native I-Ams.

    Run on the external client's loop. The router query and the subsequent
    parallel Who-Is requests each have a timeout in seconds. An unresponsive
    router raises TimeoutError. A live router with no devices returns [].
    """
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    app = client if isinstance(client, Application) else client.this_application.app
    # BACpypes installs the routes from I-Am-Router-To-Network before it
    # resolves the future. A plain who_is(address=ip) only matches that station.
    try:
        replies = await asyncio.wait_for(
            app.nse.who_is_router_to_network(destination=IPv4Address(endpoint)), timeout
        )
    except asyncio.TimeoutError:
        replies = []
    if not replies:
        raise TimeoutError(f"no BACnet router response from {endpoint}")
    networks = {validate_network(net) for _, reply in replies for net in reply.iartnNetworkList}
    if networks.intersection(app.nsap.adapters):
        raise ValueError("client local network conflicts with a virtual network number")
    return await _discover_networks(app, tuple(sorted(networks)), timeout)
