"""Optional Isaac Sim motion backend for simulation mode (off by default).

In simulation mode the driver validates a protocol with opentrons.simulate, which moves nothing. When the node is
configured with ``isaac_motion_url``, the driver then runs the same protocol a second time under opentrons.execute
in a subprocess (``python -m ot2_interface.isaac_motion.launcher``). The launcher swaps PRISM's ZMQ motion backend
(``simulation_controller.SimulationController``) into the unmodified opentrons package at runtime, so every gantry
and plunger move goes to the OT-2 of an Isaac Sim scene, timed like the real robot. Only motion is sent; the Isaac
side infers tips and liquids from that motion.

``simulation_controller.py``, ``zmq_client.py`` and ``axis_mapper.py`` are adapted from the OT-2 simulation
backend in simlab (RoryMB/simlab), as carried in PRISM (ramanathanlab/PRISM, ProtocolGenerator/Code/forks/
opentrons.patch). The changes time each move and wait for it to finish, like the real robot. Both projects are
MIT licensed; the license texts are in THIRD_PARTY_LICENSES.md in this folder.

This module imports nothing heavy, so the node can validate its settings without pyzmq installed.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


def require_loopback(url: str) -> str:
    """Return ``url`` if it is ``tcp://<loopback address>:<port>``, else raise ValueError.

    Accepts 127.0.0.0/8 and ::1 literals, and ``localhost`` only when every address it resolves to is loopback.
    """
    u = urlparse(str(url))
    if u.scheme != "tcp" or not u.hostname or not u.port:
        raise ValueError(f"Isaac motion URL {url!r} refused: expected tcp://127.0.0.1:<port>")
    host = u.hostname
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        if host != "localhost":
            raise ValueError(f"Isaac motion URL {url!r} refused: the host must be a loopback address") from None
        addrs = {ipaddress.ip_address(ai[4][0].split("%")[0]) for ai in socket.getaddrinfo(host, u.port)}
    if not addrs or not all(a.is_loopback for a in addrs):
        raise ValueError(f"Isaac motion URL {url!r} refused: not loopback ({sorted(map(str, addrs))})")
    return url
