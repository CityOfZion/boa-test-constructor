import asyncio
import itertools
import json
import pathlib
import threading
import subprocess
import shlex
import logging
import sys
import time
import yaml
import platform
import re
from neo3.core import types
from neo3.wallet import wallet, account
from neo3.api import noderpc
from neo3.api.wrappers import ChainFacade
from neo3.api.helpers.txbuilder import START_IGNORE_RUNTIMELOG, STOP_IGNORE_RUNTIMELOG
from neo3.vm import ScriptBuilder, Syscalls
from typing import Optional
from dataclasses import dataclass


log = logging.getLogger("neogo")
log.addHandler(logging.StreamHandler(sys.stdout))

RE_RUNTIME_LOG = re.compile(r"INFO\truntime log\t(\{.*})")

RE_CAPTURE_START_IGNORE_MARKER = re.compile(
    r"INFO\truntime log\t{\"tx\": \"(.*?)\", \"script\": \".*?\", \"msg\": \""
    + START_IGNORE_RUNTIMELOG
    + '"'
)

RE_CAPTURE_STOP_IGNORE_MARKER = re.compile(
    r"INFO\truntime log\t{\"tx\": \"(.*?)\", \"script\": \".*?\", \"msg\": \""
    + STOP_IGNORE_RUNTIMELOG
    + '"'
)

SYNC_RUNTIMELOG = "SYNC_RUNTIMELOG_"

RE_CAPTURE_SYNC_MARKER = re.compile(
    r"INFO\truntime log\t{\"tx\": \".*?\", \"script\": \".*?\", \"msg\": \"("
    + SYNC_RUNTIMELOG
    + r"\d+)\""
)


@dataclass
class RuntimeLog:
    txid: types.UInt256
    contract: types.UInt160
    msg: str


class NeoGoNode:
    wallet: wallet.Wallet
    account_committee: account.Account
    facade: ChainFacade
    runtime_logs: list[RuntimeLog]

    def __init__(self, config_path: Optional[str] = None):
        self.data_dir = pathlib.Path(__file__).parent.joinpath("data")
        if config_path is None:
            self.config_path = str(self.data_dir.joinpath("protocol.unittest.yml"))
            self.consensus_wallet_path = self.data_dir.joinpath("wallet1_solo.json")
        else:
            self.config_path = config_path
            self.consensus_wallet_path = pathlib.Path(config_path).parent.joinpath(
                "wallet1_solo.json"
            )
        self.system = platform.system().lower()
        self._thread: Optional[threading.Thread] = None
        self._process: Optional[subprocess.Popen[str]] = None
        self._ready = False
        self._terminate = False
        self._parse_config()
        self.runtime_logs = []
        self._sync_ids = itertools.count()
        self._sync_events: dict[str, threading.Event] = {}

    def start(self):
        log.debug("starting")

        prog = "neogo"
        posix = True
        if self.system == "windows":
            prog += ".exe"
            posix = False

        cmd = f"{self.data_dir}/{prog} node --config-file {self.config_path} --relative-path {self.data_dir}"

        self._process = subprocess.Popen(
            shlex.split(cmd, posix=posix),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            shell=False,
        )

        def process_stdout(process):
            capture = True
            for output in iter(process.stdout.readline, b""):
                if "RPC server already started" in output:
                    self._ready = True
                    # WARNING: do not terminate this loop. stdout must be read as long as the process lives otherwise
                    # we'll eventually hit the PIPE buffer limit and hang the child process.
                if (match := RE_CAPTURE_SYNC_MARKER.match(output)) is not None:
                    if (event := self._sync_events.get(match.group(1))) is not None:
                        event.set()
                elif RE_CAPTURE_START_IGNORE_MARKER.match(output) is not None:
                    capture = False
                elif RE_CAPTURE_STOP_IGNORE_MARKER.match(output) is not None:
                    capture = True
                elif (match := RE_RUNTIME_LOG.match(output)) is not None and capture:
                    logline = json.loads(match.group(1))
                    txid = types.UInt256.from_string(logline["tx"])
                    contract = types.UInt160.from_string(logline["script"])
                    msg = logline["msg"]
                    self.runtime_logs.append(RuntimeLog(txid, contract, msg))
                if self._terminate:
                    break

        self._thread = threading.Thread(target=process_stdout, args=(self._process,))
        self._thread.start()

        while not self._ready:
            time.sleep(0.0001)
        log.debug("running")

    def stop(self):
        log.debug("stopping")
        if self._process is not None:
            self._process.kill()
            self._process.wait()

        if self._thread is not None and self._thread.is_alive():
            self._terminate = True
        log.debug("stopped")

    async def sync_runtime_logs(self, timeout: float = 10.0) -> None:
        """
        Wait until all output the node wrote so far has been processed, so that `runtime_logs` includes the logs of
        every invocation that completed before this call.

        The logs are read from the node's stdout by a separate thread, which can lag behind the RPC responses.
        This logs a unique marker and waits until that thread has seen it.
        """
        marker = f"{SYNC_RUNTIMELOG}{next(self._sync_ids)}"
        event = threading.Event()
        self._sync_events[marker] = event
        try:
            sb = ScriptBuilder()
            sb.emit_push(marker)
            sb.emit_syscall(Syscalls.SYSTEM_RUNTIME_LOG)
            async with noderpc.NeoRpcClient(self.facade.rpc_host) as client:
                await client.invoke_script(sb.to_array())
            if not await asyncio.to_thread(event.wait, timeout):
                raise TimeoutError("timed out waiting for the node's runtime logs")
        finally:
            del self._sync_events[marker]

    def reset(self):
        # neo-go uses an in memory database so there's no need to reset anything
        pass

    def _parse_config(self):
        with open(self.config_path) as f:
            config: dict = list(yaml.load_all(f, yaml.FullLoader))[0]
            data = config["ApplicationConfiguration"]

            consensus_wallet_password = data["Consensus"]["UnlockWallet"]["Password"]
            self.wallet = wallet.Wallet.from_file(
                str(self.consensus_wallet_path.absolute()),
                passwords=[
                    consensus_wallet_password,
                    consensus_wallet_password,
                ],
            )
            self.wallet.accounts[0].label = "committee-signature"
            self.wallet.accounts[1].label = "committee"
            self.account_committee = self.wallet.accounts[1]
            self.account_committee = self.wallet.import_multisig_address(
                1, [self.wallet.account_default.public_key]  # type: ignore
            )

            # TODO: warn if port is :0 because then we can't tell where the RPC server is running on
            address = data["RPC"]["Addresses"][0]
            host = f"http://{address}"
            self.facade = ChainFacade(rpc_host=host)
            self.facade._emit_log_marker = True
