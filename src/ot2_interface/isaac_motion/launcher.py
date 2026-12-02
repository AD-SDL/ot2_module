"""Run a protocol with opentrons.execute and send its motion to an Isaac Sim OT-2 server.

    OT2_SIMULATION_SERVER=tcp://127.0.0.1:5555 OT2_SIMULATION_IDENTITY=env_0.gamma \
        python -m ot2_interface.isaac_motion.launcher PROTOCOL.py

The installed opentrons is NOT patched. Two names are replaced in this process only:
  1. opentrons.hardware_control.api.Controller -> SimulationController. build_hardware_controller looks the name up
     when it is called, so the robot's hardware backend becomes the ZMQ motion backend.
  2. opentrons.execute._get_protocol_engine_config -> the same config with use_simulated_deck_config=True. Off the
     robot there is no deck configuration, which apiLevel 2.14+ protocols need. Older apiLevels never call it.

Refuses a server that is not loopback. Exits non-zero if the protocol fails, if the swapped backend was never
built, or if no move reached the server, so a silent fall-back cannot pass as a motion run. Prints one line
"ISAAC_MOTION_SUMMARY {json}"; OT2_ISAAC_REPORT=path also writes every motion command to a JSON file.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ot2_interface.isaac_motion import require_loopback

SUMMARY_PREFIX = "ISAAC_MOTION_SUMMARY "


def main(argv: list[str]) -> int:
    server = os.environ.get("OT2_SIMULATION_SERVER", "")
    identity = os.environ.get("OT2_SIMULATION_IDENTITY", "")
    if not server or not identity:
        print("isaac_motion launcher: set OT2_SIMULATION_SERVER and OT2_SIMULATION_IDENTITY", file=sys.stderr)
        return 2
    try:
        require_loopback(server)
    except ValueError as e:
        print(f"isaac_motion launcher: {e}", file=sys.stderr)
        return 2
    if not argv:
        print("usage: python -m ot2_interface.isaac_motion.launcher PROTOCOL.py", file=sys.stderr)
        return 2

    import opentrons
    import opentrons.hardware_control.api as ot2_api

    from ot2_interface.isaac_motion import zmq_client
    from ot2_interface.isaac_motion.simulation_controller import SimulationController

    state = {"controller_builds": 0, "deck_config_patched": False, "motion": []}

    orig_build = SimulationController.build.__func__

    async def _build(cls, *a, **k):
        inst = await orig_build(cls, *a, **k)
        state["controller_builds"] += 1
        return inst

    SimulationController.build = classmethod(_build)

    orig_move = zmq_client.ZMQSimulationClient.move_axes
    orig_home = zmq_client.ZMQSimulationClient.home_axes

    async def _move(self, target, speed=None, axis_max_speeds=None):
        state["motion"].append({"action": "move_axes", "target": dict(target), "speed": speed,
                                "axis_max_speeds": dict(axis_max_speeds or {})})
        return await orig_move(self, target, speed=speed, axis_max_speeds=axis_max_speeds)

    async def _home(self, axes=None):
        state["motion"].append({"action": "home", "axes": axes})
        return await orig_home(self, axes)

    zmq_client.ZMQSimulationClient.move_axes = _move
    zmq_client.ZMQSimulationClient.home_axes = _home

    ot2_api.Controller = SimulationController

    from opentrons import execute

    orig_cfg = execute._get_protocol_engine_config

    def _cfg():
        c = orig_cfg()
        state["deck_config_patched"] = True
        return c.model_copy(update={"use_simulated_deck_config": True})

    execute._get_protocol_engine_config = _cfg

    sys.argv = ["opentrons_execute", *argv]
    t0 = time.monotonic()
    rc, error = 1, None
    try:
        rc = execute.main()
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    except BaseException as e:  # noqa: BLE001  report it, then fail
        error = f"{type(e).__name__}: {e}"
        rc = 1
    moves = sum(1 for m in state["motion"] if m["action"] == "move_axes")
    homes = sum(1 for m in state["motion"] if m["action"] == "home")
    problems = []
    if state["controller_builds"] == 0:
        problems.append("the Isaac motion backend was never built (the Controller swap did not take effect)")
    if moves == 0:
        problems.append("no move reached the Isaac server")
    if rc == 0 and problems:
        rc = 3
    summary = {"returncode": rc, "error": error, "problems": problems, "server": server, "identity": identity,
               "opentrons": opentrons.__version__, "controller_builds": state["controller_builds"],
               "deck_config_patched": state["deck_config_patched"], "moves": moves, "homes": homes,
               "wall_s": round(time.monotonic() - t0, 2)}
    print(SUMMARY_PREFIX + json.dumps(summary), flush=True)
    report = os.environ.get("OT2_ISAAC_REPORT")
    if report:
        Path(report).write_text(json.dumps({**summary, "motion": state["motion"]}, indent=1))
    for p in problems:
        print(f"isaac_motion launcher: {p}", file=sys.stderr)
    if error:
        print(f"isaac_motion launcher: {error}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
