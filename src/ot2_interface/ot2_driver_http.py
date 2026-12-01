"""Driver implemented using HTTP protocol supported by Opentrons"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

import requests
import yaml
from urllib3 import Retry

from ot2_interface.config import OT2_Config, PathLike, parse_ot2_args
from ot2_interface.protopiler.protopiler import ProtoPiler

SIMULATION_IMPORT_ERROR = (
    "Simulation mode needs the opentrons package, which is a required dependency "
    "of ot2_module and should always be present. Its absence means a broken "
    "install rather than a missing extra: reinstall with 'pip install ot2_module', "
    "or rebuild the container image."
)


class RobotStatus(Enum):
    """status of ot2"""

    IDLE = "idle"
    RUNNING = "running"
    FINISHING = "finishing"
    FAILED = "failed"
    PAUSED = "paused"
    OFFLINE = "offline"
    STOPPED = "stopped"


class RunStatus(Enum):
    """status of run on ot2"""

    IDLE = "idle"
    RUNNING = "running"
    FINISHING = "finishing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PAUSED = "paused"
    STOPPING = "stop-requested"
    STOPPED = "stopped"


class OT2_Driver:
    """Driver code for the OT2 utilizing the built in HTTP server."""

    def __init__(
        self,
        config: OT2_Config,
        retries: int = 5,
        retry_backoff: float = 1.0,
        retry_status_codes: Optional[List[int]] = None,
        simulation: bool = False,
        isaac_motion: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Initialize OT2 driver.

        Parameters
        ----------
        config : OT2_Config
            Dataclass of the ot2_config
        isaac_motion : dict, optional
            Simulation only, off by default. {"url": "tcp://127.0.0.1:<port>", "identity": "env_0.<name>",
            "timeout_s": 1800}. After opentrons.simulate accepts a protocol, run it again under
            opentrons.execute with the Isaac motion backend, so the OT-2 in an Isaac Sim scene moves.
            The URL must be loopback.
        """
        self.config: OT2_Config = config
        self.simulation = simulation
        self.isaac_motion: Optional[Dict[str, Any]] = None
        if isaac_motion:
            if not simulation:
                raise ValueError("isaac_motion is only allowed in simulation mode")
            from ot2_interface.isaac_motion import require_loopback

            self.isaac_motion = {
                "url": require_loopback(isaac_motion["url"]),
                "identity": isaac_motion["identity"],
                "timeout_s": float(isaac_motion.get("timeout_s") or 1800.0),
            }
        self._simulated_runs: Dict[str, Dict] = {}
        template_dir = Path(__file__).parent.resolve() / "protopiler/protocol_templates"
        assert template_dir.exists(), f"Template dir: {template_dir} does not exist"
        self.protopiler: ProtoPiler = ProtoPiler(template_dir=template_dir)

        self.retry_strategy = Retry(
            total=retries,
            backoff_factor=retry_backoff,
            status_forcelist=retry_status_codes,
        )

        self.base_url = f"http://{self.config.ip}:{self.config.port}"
        self.headers = {"Opentrons-Version": "2"}

        # __init__ performs no I/O. Call connect() when you intend to drive a real
        # robot. A simulation node builds the same object and never connects, so it
        # cannot reach the instrument whatever else it does.

    def connect(self) -> None:
        """Check the robot answers and put its lights in a known state.

        Not called from __init__, so that a node running in simulation can construct
        the driver without touching the network.
        """
        if self.simulation:
            raise RuntimeError(
                "connect() called on an OT2_Driver built in simulation mode."
            )
        test_conn_url = f"{self.base_url}/robot/lights"

        resp = requests.get(test_conn_url, headers=self.headers, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(
                f"Could not connect to opentrons with config {self.config}"
            )

        if "on" in resp.json() and not resp.json()["on"]:
            self.change_lights_status(status=True)
        else:
            self.change_lights_status(status=False)
            time.sleep(1)  # Can mix later
            self.change_lights_status(status=True)

    def compile_protocol(
        self,
        config_path,
        resource_file=None,
        resource_path=None,
        payload: Optional[Dict[str, Any]] = None,
        protocol_out_path=None,
    ) -> Tuple[str, str]:
        """Compile the protocols via protopiler

        This step will be skipped if a full protocol file is detected

        Parameters
        ----------
        config_path : PathLike
            path to the configuration file (the one with the ot2 commands )
        resource_file : PathLike, optional
            path to an existing resource file, by default None, will be created if None

        Returns
        -------
        Tuple: [str, str]
            path to the protocol file and resource file
        """
        if ".py" not in str(config_path):
            self.protopiler.load_config(
                config_path=config_path,
                resource_file=resource_file,
                resource_path=resource_path,
                protocol_out_path=protocol_out_path,
            )
            print(f"resource_file = {resource_file!s}")
            (
                protocol_out_path,
                protocol_resource_file,
            ) = self.protopiler.yaml_to_protocol(
                config_path,
                resource_file=resource_file,
                resource_file_out=resource_path,
                payload=payload,
            )

            return protocol_out_path, protocol_resource_file
        return config_path, None

    def _simulate_protocol(self, protocol_path: Path) -> Tuple[str, str]:
        """Run the compiled protocol through Opentrons' own simulator.

        This is not a stand-in for the robot's replies. opentrons.simulate executes
        the protocol against the same analysis engine the instrument uses, so it
        catches real defects: an unknown labware name, a volume beyond a pipette's
        capacity, aspirating from a slot nothing was loaded into, a Flex protocol
        with no trash defined. Faking the HTTP responses reports success for every
        one of those.

        What it does not do is move anything or know the physical state of a deck.
        """
        try:
            from opentrons.simulate import simulate
        except ImportError as e:
            raise RuntimeError(SIMULATION_IMPORT_ERROR) from e

        with protocol_path.open() as protocol_file:
            runlog, _bundle = simulate(protocol_file, str(protocol_path))
            print(runlog)  # Print the simulated protocol steps in the logs.

        run_id = f"simulated-{uuid4()}"
        self._simulated_runs[run_id] = {
            "data": {
                "id": run_id,
                "status": RunStatus.SUCCEEDED.value,
                "simulated": True,
                "commandCount": len(runlog),
                "protocol": str(protocol_path),
            }
        }
        if self.isaac_motion:
            try:
                motion = self._run_isaac_motion(protocol_path)
            except Exception as e:  # noqa: BLE001  never let a setup error read as success
                motion = {"returncode": 1, "error": f"{type(e).__name__}: {e}"}
            self._simulated_runs[run_id]["data"]["isaac_motion"] = motion
            if motion["returncode"] != 0:
                self._simulated_runs[run_id]["data"]["status"] = RunStatus.FAILED.value
        return f"simulated-protocol-{uuid4()}", run_id

    def _run_isaac_motion(self, protocol_path: Path) -> Dict[str, Any]:
        """Run the protocol under opentrons.execute with the Isaac motion backend, in a subprocess.

        Blocks until the Isaac OT-2 has made every move (about two minutes for the colour picker protocol at the
        real robot's speed). Returns the launcher's summary (moves, homes, wall time, return code, report path).
        """
        cfg = self.isaac_motion
        work = Path(tempfile.mkdtemp(prefix="ot2_isaac_motion_"))
        protocol_py = work / (protocol_path.stem + ".py")  # opentrons.execute needs a .py name
        shutil.copyfile(protocol_path, protocol_py)
        report = work / "isaac_motion_report.json"
        env = dict(
            os.environ,
            OT2_SIMULATION_SERVER=cfg["url"],
            OT2_SIMULATION_IDENTITY=cfg["identity"],
            OT2_ISAAC_REPORT=str(report),
        )
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "ot2_interface.isaac_motion.launcher", str(protocol_py)],
                env=env,
                capture_output=True,
                text=True,
                timeout=cfg["timeout_s"],
            )
            stdout, stderr, returncode = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as e:
            stdout, stderr, returncode = e.stdout or "", f"timed out after {cfg['timeout_s']:g} s", 124
            stdout = stdout.decode() if isinstance(stdout, bytes) else stdout
        summary: Dict[str, Any] = {}
        for line in stdout.splitlines():
            if line.startswith("ISAAC_MOTION_SUMMARY "):
                summary = json.loads(line.split(" ", 1)[1])
        summary.update(
            {
                "returncode": returncode,
                "wall_s": round(time.monotonic() - t0, 2),
                "report_path": str(report) if report.exists() else None,
                "stderr_tail": stderr[-2000:] if returncode else "",
            }
        )
        print(
            f"Isaac motion: returncode {returncode}, {summary.get('moves')} moves, "
            f"{summary.get('homes')} homes, {summary['wall_s']} s"
        )
        return summary

    def transfer(self, protocol_path: PathLike) -> Tuple[str, str]:
        """Transfer the protocol file to the OT2 via http

        Parameters
        ----------
        protocol_path : Union[Path, str]
            path to the protocol file, locally

        Returns
        -------
        Tuple[str, str]
            returns `protocol_id`, and `run_id` in that order
        """
        # Make sure its a path object
        protocol_path = Path(protocol_path)

        if self.simulation:
            return self._simulate_protocol(protocol_path)

        transfer_url = f"{self.base_url}/protocols"
        files = {"files": protocol_path.open("rb")}

        # Transfer the protocol
        transfer_resp = requests.post(
            url=transfer_url, files=files, headers=self.headers, timeout=600
        )
        print(transfer_resp.status_code)
        print(transfer_resp.text)
        print(transfer_resp.reason)
        protocol_id = transfer_resp.json()["data"]["id"]

        # Create the run
        run_url = f"{self.base_url}/runs"
        run_json = {"data": {"protocolId": protocol_id}}
        run_resp = requests.post(
            url=run_url, headers=self.headers, json=run_json, timeout=60
        )

        run_id = run_resp.json()["data"]["id"]

        return protocol_id, run_id

    def execute(self, run_id: str) -> Dict[str, Dict[str, str]]:
        """Execute a `play` command for a given protocol-id

        Parameters
        ----------
        run_id : str
            the run ID coming from `transfer()`

        Returns
        -------
        Dict[str, Dict[str, str]]
            the json response from the OT2 execute command
        """
        if self.simulation:
            return self._simulated_runs[run_id]

        execute_url = f"{self.base_url}/runs/{run_id}/actions"
        execute_json = {"data": {"actionType": "play"}}

        # TODO: do some error checking/handling on execute
        execute_run_resp = requests.post(
            url=execute_url, headers=self.headers, json=execute_json
        )
        if (
            execute_run_resp.status_code != 201
        ):  # this is the good response code for this endpoint
            print(f"Could not run play action on {run_id}")
            print(execute_run_resp.json())

        while True:
            try:
                if self.check_run_status(run_id) in {
                    RunStatus.FAILED,
                    RunStatus.SUCCEEDED,
                    RunStatus.STOPPED,
                }:
                    break
                time.sleep(1)

            except Exception as e:
                print(e)

        return self.get_run(run_id)

    def pause(self, run_id):
        """Execute a `pause` command for a given protocol-id

        Parameters
        ----------
        run_id : str
            the run ID coming from `transfer()`

        Returns
        -------
        Dict[str, Dict[str, str]]
            the json response from the OT2 pause command
        """
        execute_url = f"{self.base_url}/runs/{run_id}/actions"
        execute_json = {"data": {"actionType": "pause"}}

        # TODO: do some error checking/handling on execute
        execute_run_resp = requests.post(
            url=execute_url, headers=self.headers, json=execute_json
        )
        return execute_run_resp

    def resume(self, run_id):
        """Execute a `play` command for a given protocol-id

        Parameters
        ----------
        run_id : str
            the run ID coming from `transfer()`

        Returns
        -------
        Dict[str, Dict[str, str]]
            the json response from the OT2 play command
        """
        execute_url = f"{self.base_url}/runs/{run_id}/actions"
        execute_json = {"data": {"actionType": "play"}}

        # TODO: do some error checking/handling on execute
        execute_run_resp = requests.post(
            url=execute_url, headers=self.headers, json=execute_json
        )
        return execute_run_resp

    def cancel(self, run_id):
        """Execute a `stop` command for a given protocol-id

        Parameters
        ----------
        run_id : str
            the run ID coming from `transfer()`

        Returns
        -------
        Dict[str, Dict[str, str]]
            the json response from the OT2 execute command
        """
        execute_url = f"{self.base_url}/runs/{run_id}/actions"
        execute_json = {"data": {"actionType": "stop"}}

        # TODO: do some error checking/handling on execute
        execute_run_resp = requests.post(
            url=execute_url, headers=self.headers, json=execute_json
        )
        return execute_run_resp

    def check_run_status(self, run_id) -> RunStatus:
        """Checks the status of a run

        Parameters
        ----------
        run_id : str
            The run id, given by the opentrons API

        Returns
        -------
        RunStatus
            A enum of the current run status as reported by the ot2 (IDLE, RUNNING, FINISHING, FAILED, SUCCEEDED)
        """
        # check run
        check_run_url = f"{self.base_url}/runs/{run_id}"
        check_run_resp = requests.get(url=check_run_url, headers=self.headers)

        if check_run_resp.status_code != 200:
            print(f"Cannot check run {run_id}")

        status = RunStatus(check_run_resp.json()["data"]["status"])

        return status

    def get_run(self, run_id) -> Dict:
        """Get the OT2 summary of a specific run

        Parameters
        ----------
        run_id : str
            The run id given by the OT2 api

        Returns
        -------
        Dict
            The response json dictionary
        """
        run_url = f"{self.base_url}/runs/{run_id}"
        run_resp = requests.get(url=run_url, headers=self.headers)

        if run_resp.status_code != 200:
            print(f"Could not get run {run_id}")

        return run_resp.json()

    def get_run_log(self, run_id) -> Dict:
        """Get the OT2 summary of a specific run, with commands

        Parameters
        ----------
        run_id : str
            The run id given by the OT2 api

        Returns
        -------
        Dict
            The response json dictionary
        """
        if self.simulation:
            # No instrument to ask, and the configured address is unroutable, so
            # falling through would block on the TCP connect forever and leave the
            # node wedged as busy after an otherwise successful simulated run.
            # An empty command list is the honest answer: simulation moves nothing,
            # so there is no physical state for the caller to reconcile.
            result = dict(self._simulated_runs[run_id])
            result["commands"] = {"data": []}
            return result

        run_url = f"{self.base_url}/runs/{run_id}"
        run_resp = requests.get(
            url=run_url,
            headers=self.headers,
            params={"cursor": 0, "pageLength": 1000},
            timeout=60,
        )

        if run_resp.status_code != 200:
            print(f"Could not get run {run_id}")

        commands_url = f"{self.base_url}/runs/{run_id}/commands"
        commands_resp = requests.get(
            url=commands_url,
            headers=self.headers,
            params={"cursor": 0, "pageLength": 1000},
            timeout=60,
        )

        if commands_resp.status_code != 200:
            print(f"Could not get run {run_id} commands")

        result = run_resp.json()
        result["commands"] = commands_resp.json()

        return result

    def get_runs(self) -> Optional[List[Dict[str, str]]]:
        """Get all the runs currently stored on the ot2

        Returns
        -------
        Optional[List[Dict[str, str]]]
            Returns a list of dictionaries that contain simplified information about the runs
        """
        runs_url = f"{self.base_url}/runs"
        runs_resp = requests.get(url=runs_url, headers=self.headers)

        if runs_resp.status_code == 200:
            runs_simplified = []
            for run in runs_resp.json()["data"]:
                runs_simplified.append(
                    {
                        "runID": run["id"],
                        "protocolID": run["protocolId"],
                        "status": run["status"],
                        "current": run["current"],
                    }
                )

            return runs_simplified

        return None

    def get_robot_status(self) -> RobotStatus:
        """Return the status of the robot currently.

        Returns
        -------
        Status
            Either IDLE or RUNNING
        """
        runs = self.get_runs()
        if runs is None:
            return RobotStatus.OFFLINE.value

        for run in runs:
            run_status = run["status"]
            if (
                run_status == "succeeded" or run_status == "stop-requested"
            ):  # Can't handle succeeded in client
                continue
            if run_status in [elem.value for elem in RunStatus]:
                return RobotStatus(run_status).value

        return RobotStatus.IDLE.value

    def reset_robot_data(self):
        """Reset the robot data remove failed runs and protocols"""
        delete_url = f"{self.base_url}/runs/"

        for run in self.get_runs():
            if run["status"] == "failed":
                requests.delete(url=delete_url + run["runID"], headers=self.headers)

    def change_lights_status(self, status: bool = False):
        """switch the lights"""
        change_lights_url = f"{self.base_url}/robot/lights"
        payload = {"on": status}

        requests.post(change_lights_url, headers=self.headers, json=payload)

    def send_request(self, request_extension: str, **kwargs) -> requests.Response:
        """Allows us to send arbitrary requests to the ot2 http server.

        Parameters
        ----------
        request_extension : str
            The extension (following the ip:port/) of the url we are requesting

        Returns
        -------
        requests.Request
            The request object returned from the OT2

        Raises
        ------
        Exception
            If there is no `method` keyword argument, This method does not specify the http request method, user must provide as keyword argument
        """
        # sanitize preceding '/'
        request_extension = (
            request_extension if request_extension[0] != "/" else request_extension[1:]
        )
        url = f"{self.base_url}/{request_extension}"

        # check for headers
        if "headers" not in kwargs:
            kwargs["headers"] = {"Opentrons-Version": "2"}

        if "method" not in kwargs:
            raise Exception(
                "No request method specified, please provide GET, POST, UPDATE, DELETE as keyword argument"
            )
        kwargs["method"] = kwargs["method"].upper()

        return requests.request(url=url, **kwargs)

    def stream(
        self,
        command: str,
        params: dict,
        run_id: str = None,
        execute: bool = True,
        intent: str = "setup",
    ) -> str:
        """Wrapper for streaming individual commands to the OT2

        Parameters
        ----------
        command : str
            command type, to be executed on the OT2
        params : dict
            The arguments of the command, must follow api rules
        run_id : str, optional
            The run id to add this command to, by default will create a new run on the OT2, by default None
        execute : bool, optional
            Whether to execute the command now, or postpone execution of the run to later, by default True
        intent : str, optional
            either `protocol` or `setup`, whether the command should be executed immediately, or one a play action, by default "setup"

        Returns
        -------
        str
            The run id that was either given or created
        """

        return self._stream(command, params, run_id, execute=execute, intent=intent)

    def _stream(self, command, params, run_id=None, execute=True, intent="setup"):
        """Helper method that runs the streaming

                Parameters
        ----------
        command : str
            command type, to be executed on the OT2
        params : dict
            The arguments of the command, must follow api rules
        run_id : str, optional
            The run id to add this command to, by default will create a new run on the OT2, by default None
        execute : bool, optional
            Whether to execute the command now, or postpone execution of the run to later, by default True
        intent : str, optional
            either `protocol` or `setup`, whether the command should be executed immediately, or one a play action, by default "setup"

        Returns
        -------
        str
            The run id that was either given or created
        """

        if not run_id:
            # create a run
            run_resp = requests.post(
                url=f"{self.base_url}/runs",
                headers=self.headers,
                json={"data": {}},
                max_retries=self.retry_strategy,
            )
            run_id = run_resp.json()["data"]["id"]

        # queue the command
        enqueue_payload = {
            "data": {"commandType": command, "params": params, "intent": intent}
        }
        enqueue_resp = requests.post(
            url=f"{self.base_url}/runs/{run_id}/commands",
            headers=self.headers,
            json=enqueue_payload,
            max_retries=self.retry_strategy,
        )
        print(f"Enqueue return: {enqueue_resp.json()}")

        # run the command
        if execute:
            execute_command_resp = requests.post(
                url=f"{self.base_url}/runs/{run_id}/actions",
                headers=self.headers,
                json={"data": {"actionType": "play"}},
                max_retries=self.retry_strategy,
            )
            print(f"Execute return: {execute_command_resp.json()}")

        return run_id


def main(args):  # noqa: D103
    ot2s = []
    for ot2_raw_cfg in yaml.safe_load(open(args.robot_config)):
        driver = OT2_Driver(OT2_Config(**ot2_raw_cfg))
        driver.connect()
        ot2s.append(driver)

    ot2: OT2_Driver = ot2s[0]

    # Can pass in a full python file here, no resource files will be created, but it won't break the system
    protocol_file, resource_file = ot2.compile_protocol(
        config_path=args.protocol_config, resource_file=args.resource_file
    )
    if args.simulate:
        print("Beginning simulation")
        cmd = ["opentrons_simulate", protocol_file]
        subprocess.run(cmd)
        if args.delete:
            protocol_file.unlink()
            if not args.resource_file:
                resource_file.unlink()
    else:
        print("Beginning protocol")
        protocol_id, run_id = ot2.transfer(protocol_file)

        resp_data = ot2.execute(run_id)
        print(f"Protocol execution response data: {resp_data}")

        if args.delete:
            # TODO: add way to delete things from ot2
            pass


if __name__ == "__main__":
    args = parse_ot2_args()
    main(args)
