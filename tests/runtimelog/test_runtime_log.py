import asyncio
import json
import time
from unittest import mock
from boaconstructor import SmartContractTestCase
from boaconstructor.node import RE_RUNTIME_LOG
from neo3.wallet import account
from neo3.network.payloads.verification import Signer


class RuntimeLogTest(SmartContractTestCase):
    genesis: account.Account

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        asyncio.run(cls.asyncSetupClass())

    @classmethod
    async def asyncSetupClass(cls) -> None:
        cls.genesis = cls.node.wallet.account_get_by_label("committee")
        cls.contract_hash = await cls.deploy("resources/runtimelog_contract.nef", cls.genesis)

    async def test_print_str1(self):
        msg = "msg1"
        await self.call("print_str", [msg], return_type=None)
        self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(msg, self.runtime_logs[0].msg)

    async def test_print_str2(self):
        """validate that notifications are reset between test cases"""
        msg = "msg2"
        await self.call("print_str", [msg], return_type=None)
        self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(msg, self.runtime_logs[0].msg)

    async def test_with_peristed_tx(self):
        msg = "msg3"
        await self.call("print_str", [msg], return_type=None, signing_accounts=[self.genesis], signers=[Signer(self.genesis.script_hash)])
        self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(msg, self.runtime_logs[0].msg)

    async def test_bytes(self):
        msg = b"msg1"
        await self.call("print_bytes", [msg], return_type=None)
        self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(msg.decode('utf-8'), self.runtime_logs[0].msg)

    async def test_list(self):
        msg = [1,2,3,4,5]
        await self.call("print_list", [msg], return_type=None)
        self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(json.dumps(msg, separators=(',', ':')), self.runtime_logs[0].msg)

    async def test_slow_log_reader(self):
        """validate that logs are captured before `call` returns, even if the stdout reader thread lags behind"""

        class SlowPattern:
            def match(self, line):
                match = RE_RUNTIME_LOG.match(line)
                if match is not None:
                    time.sleep(0.2)
                return match

        msg = "slow reader"
        with mock.patch("boaconstructor.node.RE_RUNTIME_LOG", SlowPattern()):
            await self.call("print_str", [msg], return_type=None)
            self.assertEqual(1, len(self.runtime_logs))
        self.assertEqual(self.contract_hash, self.runtime_logs[0].contract)
        self.assertEqual(msg, self.runtime_logs[0].msg)
