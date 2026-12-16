"""run_protocol must fail the action whenever the run did not succeed.

MADSci records an action that returns None as SUCCEEDED, so every path through
run_protocol that is not a successful run has to fail it. A run that never
started (rejected protocol, unreachable robot) returns ActionFailed so the node
stays ready; runs the robot reports as failed or stopped still raise, as before. These tests call the
real run_protocol and execute of both node classes on a node object that was
never started, so no MADSci manager is needed.

Nothing here opens a network connection. The simulation cases run the protocol
through opentrons.simulate in process, the hardware cases use a mock driver, and
a fixture fails any test that tries to connect anywhere.

Run with:  pytest tests/test_run_protocol.py
"""
import re

import os
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from madsci.common.types.action_types import ActionFailed

import ot2_rest_node
import otflex_rest_node
from ot2_interface.ot2_driver_http import OT2_Config, OT2_Driver

NODE_MODULES = [ot2_rest_node, otflex_rest_node]

# A small OT-2 protocol. run_protocol replaces $volume before the run, and the
# p1000 rejects anything above 1000 uL, which gives a protocol that
# opentrons.simulate refuses without any other change.
PROTOCOL = """
from opentrons import protocol_api

metadata = {"protocolName": "run_protocol test", "apiLevel": "2.12"}


def run(protocol: protocol_api.ProtocolContext):
    plate = protocol.load_labware("corning_96_wellplate_360ul_flat", "2")
    tips = protocol.load_labware("opentrons_96_tiprack_1000ul", "11")
    pipette = protocol.load_instrument("p1000_single_gen2", "left", tip_racks=[tips])
    pipette.pick_up_tip()
    pipette.aspirate($volume, plate["A1"])
    pipette.dispense($volume, plate["A2"])
    pipette.return_tip()
"""

SIMULATOR_REJECTION = "Cannot aspirate more than pipette max volume"


@pytest.fixture(scope="module", autouse=True)
def _opentrons_config_dir(tmp_path_factory):
    """Keep opentrons out of ~/.opentrons unless the caller chose a folder."""
    if "OT_API_CONFIG_DIR" in os.environ:
        yield
        return
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OT_API_CONFIG_DIR", str(tmp_path_factory.mktemp("otcfg")))
        yield


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Fail the test if anything tries to open a TCP connection."""
    real_connect = socket.socket.connect

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError(f"test tried to connect to {address}")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def make_node(module, driver, simulation):
    """Build a node object without starting it, with only what run_protocol uses."""
    node = object.__new__(module.OT2Node)
    node.config = SimpleNamespace(simulation=simulation)
    node.ot2_interface = driver
    # A MADSci 0.8 node always has a resource client.
    node.resource_client = MagicMock()
    node.logger = MagicMock()
    node.node_info = SimpleNamespace(node_name="test_ot2", node_id="test")
    return node


def write_protocol(tmp_path):
    """Write the test protocol and return its path."""
    path = tmp_path / "protocol.py"
    path.write_text(PROTOCOL)
    return path


def simulated_node(module):
    """A node in simulation mode with a real simulation driver."""
    driver = OT2_Driver(OT2_Config(ip="192.0.2.1"), simulation=True)
    return make_node(module, driver, simulation=True)


def hardware_node(module, run_status=None, transfer_error=None):
    """A node in hardware mode whose driver is a mock that never touches a robot."""
    driver = MagicMock(spec=OT2_Driver)
    driver.simulation = False
    if transfer_error is not None:
        driver.transfer.side_effect = transfer_error
    else:
        driver.transfer.return_value = ("protocol-1", "run-1")
        driver.execute.return_value = {"data": {"id": "run-1", "status": run_status}}
    driver.get_run_log.return_value = {"data": {}, "commands": {"data": []}}
    return make_node(module, driver, simulation=False)


@pytest.mark.parametrize("module", NODE_MODULES)
def test_simulated_valid_protocol_succeeds(module, tmp_path):
    node = simulated_node(module)
    result = node.run_protocol(
        protocol=write_protocol(tmp_path), parameters={"volume": 50}
    )
    assert result["data"]["status"] == "succeeded"
    assert result["data"]["simulated"] is True


@pytest.mark.parametrize("module", NODE_MODULES)
def test_simulated_rejected_protocol_fails(module, tmp_path):
    node = simulated_node(module)
    result = node.run_protocol(
        protocol=write_protocol(tmp_path), parameters={"volume": 1500}
    )
    # The step fails without raising, so the node is not put in an error state.
    assert isinstance(result, ActionFailed)
    assert re.search(SIMULATOR_REJECTION, result.errors[0].message)


@pytest.mark.parametrize("module", NODE_MODULES)
def test_rejected_protocol_error_is_the_exception_text(module, tmp_path):
    node = simulated_node(module)
    result = node.run_protocol(
        protocol=write_protocol(tmp_path), parameters={"volume": 1500}
    )
    message = result.errors[0].message
    assert message.startswith("Run did not complete: ExceptionInProtocolError")
    assert "Traceback" not in message


@pytest.mark.parametrize("module", NODE_MODULES)
def test_simulated_run_skips_resource_tracking(module, tmp_path):
    node = simulated_node(module)
    node.parse_logs = MagicMock()
    node.run_protocol(protocol=write_protocol(tmp_path), parameters={"volume": 50})
    node.parse_logs.assert_not_called()


@pytest.mark.parametrize("module", NODE_MODULES)
def test_hardware_transfer_error_fails(module, tmp_path):
    node = hardware_node(module, transfer_error=ConnectionError("robot unreachable"))
    result = node.run_protocol(protocol=write_protocol(tmp_path), parameters={"volume": 50})
    assert isinstance(result, ActionFailed)
    assert "robot unreachable" in result.errors[0].message
    # No run was created, so there is no run log to ask the robot for.
    node.ot2_interface.get_run_log.assert_not_called()


@pytest.mark.parametrize("module", NODE_MODULES)
def test_hardware_failed_run_fails(module, tmp_path):
    node = hardware_node(module, run_status="failed")
    with pytest.raises(Exception, match="Run failed"):
        node.run_protocol(protocol=write_protocol(tmp_path), parameters={"volume": 50})
    # The run exists, so resource tracking still reads its log on hardware.
    node.ot2_interface.get_run_log.assert_called_once_with("run-1")


@pytest.mark.parametrize("module", NODE_MODULES)
def test_hardware_stopped_run_fails(module, tmp_path):
    node = hardware_node(module, run_status="stopped")
    with pytest.raises(Exception, match="Run was stopped"):
        node.run_protocol(protocol=write_protocol(tmp_path), parameters={"volume": 50})


@pytest.mark.parametrize("module", NODE_MODULES)
def test_hardware_succeeded_run_returns_run_log(module, tmp_path):
    node = hardware_node(module, run_status="succeeded")
    result = node.run_protocol(
        protocol=write_protocol(tmp_path), parameters={"volume": 50}
    )
    assert result == {"data": {}, "commands": {"data": []}}
    node.ot2_interface.get_run_log.assert_called_with("run-1")


def test_protocol_file_parameters_are_substituted(tmp_path):
    node = simulated_node(ot2_rest_node)
    protocol = write_protocol(tmp_path)
    node.run_protocol(protocol=protocol, parameters={"volume": 25})
    assert "$volume" not in Path(protocol).read_text()
