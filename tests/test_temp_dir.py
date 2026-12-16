"""The node's scratch folder defaults to ~/.madsci/.ot2_temp and can be configured.

The default is unchanged from before. What changed: startup used to fail on a
home with no ~/.madsci (the folder was created without its parents), and the
folder can now be moved with temp_dir (NODE_TEMP_DIR), for example on a shared
account. These tests run the real startup_handler of both
node classes in simulation, with a mock resource client, a home folder that has
no .madsci in it, and the working directory moved to a scratch folder.

Nothing here opens a network connection: a fixture fails any test that tries.

Run with:  pytest tests/test_temp_dir.py
"""

import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import ot2_rest_node
import otflex_rest_node

NODE_MODULES = [ot2_rest_node, otflex_rest_node]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Fail the test if anything tries to open a TCP connection."""
    real_connect = socket.socket.connect

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError(f"test tried to connect to {address}")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """An empty home, a private system temp folder, and a scratch working dir."""
    home = tmp_path / "home"
    home.mkdir()
    system_tmp = tmp_path / "system_tmp"
    system_tmp.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    # The node config reads settings files from the working directory.
    monkeypatch.chdir(work)
    monkeypatch.delenv("NODE_TEMP_DIR", raising=False)
    return SimpleNamespace(home=home, system_tmp=system_tmp, tmp_path=tmp_path)


def started_node(module, **config):
    """Run the real startup_handler on a node object that was never started."""
    node = object.__new__(module.OT2Node)
    node.config = module.OT2NodeConfig(simulation=True, **config)
    node.resource_client = MagicMock()
    node.logger = MagicMock()
    node.node_info = SimpleNamespace(node_name="test_ot2", node_id="test")
    node.startup_handler()
    return node


@pytest.mark.parametrize("module", NODE_MODULES)
def test_default_temp_dir_is_madsci_ot2_temp_as_before(module, sandbox):
    node = started_node(module)
    assert node.temp_dir == sandbox.home / ".madsci" / ".ot2_temp"
    assert node.temp_dir.is_dir()
    assert Path(node.protocols_folder_path).is_relative_to(node.temp_dir)
    assert list(sandbox.system_tmp.iterdir()) == []


@pytest.mark.parametrize("module", NODE_MODULES)
def test_default_works_on_a_home_with_no_madsci_folder(module, sandbox):
    # The sandbox home starts empty; before this fix startup raised FileNotFoundError.
    assert not (sandbox.home / ".madsci").exists()
    node = started_node(module)
    assert node.temp_dir.is_dir()


@pytest.mark.parametrize("module", NODE_MODULES)
def test_configured_temp_dir_is_created_and_used(module, sandbox):
    wanted = sandbox.tmp_path / "configured" / "nested" / "scratch"
    node = started_node(module, temp_dir=wanted)
    assert node.temp_dir == wanted
    assert wanted.is_dir()
    assert Path(node.protocols_folder_path).is_relative_to(wanted)
    assert list(sandbox.system_tmp.iterdir()) == []


@pytest.mark.parametrize("module", NODE_MODULES)
def test_temp_dir_can_be_set_from_the_environment(module, sandbox, monkeypatch):
    wanted = sandbox.tmp_path / "from_env"
    monkeypatch.setenv("NODE_TEMP_DIR", str(wanted))
    node = started_node(module)
    assert node.temp_dir == wanted
    assert wanted.is_dir()


@pytest.mark.parametrize("module", NODE_MODULES)
def test_reset_reuses_the_default_temp_dir(module, sandbox):
    node = started_node(module)
    first = node.temp_dir
    node.startup_handler()
    assert node.temp_dir == first == sandbox.home / ".madsci" / ".ot2_temp"
