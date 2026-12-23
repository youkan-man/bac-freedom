"""Receive IPv4 broadcasts and unicast on one Linux UDP socket."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import struct

from bacpypes3.pdu import IPv4Address

# Linux in_pktinfo has an interface index, a local address and the IP header
# destination. Some supported Python versions don't export the option number.
_IP_PKTINFO = getattr(socket, "IP_PKTINFO", 8)
_PKTINFO = struct.Struct("=I4s4s")
_LIMITED_BROADCAST = b"\xff" * 4


class BroadcastTransport:
    """Retain the configured BACnet/IP identity despite the wildcard bind."""

    def __init__(
        self, sock: socket.socket, address: IPv4Address, protocol: asyncio.DatagramProtocol
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._socket = sock
        self._protocol = protocol
        self._ip = address.ip.packed
        self._destinations = {self._ip}
        self._host_prefix = address.network.prefixlen == 32
        if address.network.prefixlen < 31:
            self._destinations.add(address.network.broadcast_address.packed)
        self._source = [(socket.IPPROTO_IP, _IP_PKTINFO, _PKTINFO.pack(0, self._ip, b""))]
        sock.setsockopt(socket.IPPROTO_IP, _IP_PKTINFO, 1)
        sock.bind(("0.0.0.0", address.addrPort))
        self._loop.add_reader(sock, self._receive)

    def _receive(self) -> None:
        try:
            data, controls, flags, peer = self._socket.recvmsg(
                65535, socket.CMSG_SPACE(_PKTINFO.size)
            )
        except (BlockingIOError, InterruptedError):
            return
        if flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
            return
        for level, option, info in controls:
            if level != socket.IPPROTO_IP or option != _IP_PKTINFO:
                continue
            _, local, destination = _PKTINFO.unpack(info)
            # For a host-only address Linux still reports the interface's
            # local address for an incoming subnet broadcast. Other unicast
            # packets have their own destination in both fields.
            if destination == _LIMITED_BROADCAST:
                if local != self._ip:
                    return
            elif destination not in self._destinations and not (
                self._host_prefix
                and local == self._ip
                and not ipaddress.IPv4Address(destination).is_multicast
            ):
                return
            self._protocol.datagram_received(data, peer)
            return

    def sendto(self, data: bytes, endpoint: tuple[str, int]) -> None:
        self._socket.sendmsg([data], self._source, 0, endpoint)

    def close(self) -> None:
        if self._socket.fileno() != -1:
            self._loop.remove_reader(self._socket)
            self._socket.close()
