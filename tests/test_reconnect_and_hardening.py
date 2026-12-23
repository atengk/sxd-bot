"""断线重连死锁修复、多号 EOF 闪断分流与巡检加固回归测试套件

覆盖 ADR-0037 确立的核心契约：
1. 全局静默探测恢复跨重启持久化生效（即使内存字典清空且全员处于避让态）；
2. 多账号 15 秒滑动窗口内同时纯 EOF 自动回滚首个误避让账号并切入退避重连；
3. 单账号纯 EOF 维持零容忍避让，并持久化 evade_reason 与 evade_probe_at；
4. ConfigDatabase 重启不覆写避让中账号的 hosting_enabled；
5. FarmGetFarmlandinfoListResp 二进制编解码回归；
6. farm.py 不再重复发 Mod 13 Act 12/13 且收获超时即熔断；practice.py 现代协议成功后跳过旧版 Act 37；
7. 日志脱敏过滤器与 SSE 日志桥接脱敏；
8. SXDClient 最近出站轨迹写入元宝减少审计详情。

@author Ateng
@since 2026-12-23
"""

import asyncio
import logging
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from core.context import GameContext
from core.events import EventBus
from network.client import SXDClient
from protocol.builder import PacketBuilder
from protocol.contracts.mod_13_farm import FarmGetFarmlandinfoListResp
from protocol.messages.player import PlayerInfoResp, PlayerUpdatePlayerDataResp
from storage.config_db import AccountRecord, ConfigDatabase
from storage.player_db import PlayerDatabase, PlayerProfileRecord
from storage.subscriber import SqliteStorageSubscriber
from storage.worker import StorageWorker
from tasks.routine.farm import FarmTask
from tasks.routine.practice import PracticeTask
from web.logging_bridge import EventBusLogHandler, UvicornTokenRedactFilter, redact_sensitive_text
from web.session_manager import AccountSessionManager


class TestReconnectAndHardening(unittest.IsolatedAsyncioTestCase):
    """断线自愈、多号闪断分流与安全加固回归测试

    @author Ateng
    @since 2026-12-23
    """

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "config.sqlite")
        self.db = ConfigDatabase(db_path=self.db_path, auto_bootstrap=False)
        self.db.add_account(
            AccountRecord(alias="大号", username="u1", password="p1", server="s813", server_id=25268, player_id=4)
        )
        self.db.add_account(
            AccountRecord(alias="小号", username="u2", password="p2", server="s813", server_id=25268, player_id=5)
        )
        self.sm = AccountSessionManager(db=self.db, event_bus=EventBus())

    def tearDown(self) -> None:
        self.sm.stop_all_hosting()
        self._tmpdir.cleanup()

    async def test_silent_probe_persists_across_restart(self) -> None:
        """全员避让后重建管理器（模拟进程重启），持久化探测到期后依然自动恢复"""
        self.sm.trigger_evade("大号", reason="微端/网页端自登让位 (EOF断开)", probe_delay_sec=0.05)
        self.sm.trigger_evade("小号", reason="微端/网页端自登让位 (EOF断开)", probe_delay_sec=0.05)
        self.sm.stop_all_hosting()

        # 模拟进程重启：重新打开 ConfigDatabase，验证不会把避让账号强改回 hosting_enabled=1
        restarted_db = ConfigDatabase(db_path=self.db_path, auto_bootstrap=False)
        self.assertFalse(restarted_db.get_account("大号").hosting_enabled)
        self.assertEqual(restarted_db.get_account("大号").evade_state, "evading")
        self.assertGreater(restarted_db.get_account("大号").evade_probe_at, 0.0)

        restarted_sm = AccountSessionManager(db=restarted_db, event_bus=EventBus())
        try:
            # 模拟不走任何 worker 的场景，直接由全局探测恢复
            await asyncio.sleep(0.08)
            resumed = restarted_sm.check_silent_probes()
            self.assertEqual(set(resumed), {"大号", "小号"})
            self.assertEqual(restarted_db.get_account("大号").evade_state, "none")
            self.assertEqual(restarted_db.get_account("小号").evade_state, "none")
            self.assertTrue(restarted_db.get_account("大号").hosting_enabled)
            self.assertTrue(restarted_db.get_account("小号").hosting_enabled)
        finally:
            restarted_sm.stop_all_hosting()

    async def test_cluster_eof_rolls_back_first_account(self) -> None:
        """15 秒窗口内双号先后 EOF 时，自动回滚首个账号避让并让次号进入退避重连"""
        should_evade_first = self.sm._handle_active_eof("大号")
        self.assertTrue(should_evade_first)
        self.assertEqual(self.db.get_account("大号").evade_state, "evading")

        should_evade_second = self.sm._handle_active_eof("小号")
        self.assertFalse(should_evade_second)
        # 首个账号应已被自动回滚恢复托管
        main_acc = self.db.get_account("大号")
        self.assertEqual(main_acc.evade_state, "none")
        self.assertTrue(main_acc.hosting_enabled)
        # 第二个账号未进入避让
        alt_acc = self.db.get_account("小号")
        self.assertEqual(alt_acc.evade_state, "none")

    def test_farm_farmland_binary_roundtrip(self) -> None:
        """FarmGetFarmlandinfoListResp 必须支持真实二进制列表编解码且不触发 read_json 异常"""
        sample = FarmGetFarmlandinfoListResp(
            field_0=[(9, 4, "梦一场", "发财树", 3, 0, 100000, 3600, 1700000000, 1, 1, 3, 0)],
            field_1=8,
            field_2=0,
        )
        encoded = sample.encode_payload()
        decoded = FarmGetFarmlandinfoListResp.decode(encoded)
        self.assertEqual(len(decoded.field_0), 1)
        self.assertEqual(decoded.field_0[0][0], 9)
        self.assertEqual(decoded.field_0[0][2], "梦一场")
        self.assertEqual(decoded.field_1, 8)

    async def test_farm_skips_coin_tree_and_breaks_on_harvest_timeout(self) -> None:
        """FarmTask 不再重复发 Mod 13 Act 12/13，且经典收获首次超时即熔断"""
        ctx = GameContext()
        ctx.set_connected(True)
        client = MagicMock(spec=SXDClient)
        sent = []

        lands = FarmGetFarmlandinfoListResp(
            field_0=[
                (9, 4, "梦一场", "草", 3, 0, 0, 0, 0, 1, 1, 1, 0),
                (10, 4, "梦一场", "草", 3, 0, 0, 0, 0, 1, 1, 1, 0),
            ],
            field_1=0,
            field_2=0,
        ).encode_payload()

        async def mock_request(pkt, timeout_sec=2.0):
            sent.append((pkt.mod, pkt.act))
            if pkt.mod == 13 and pkt.act == 0:
                return lands
            if pkt.mod == 13 and pkt.act == 6:
                raise TimeoutError("timeout")
            return b""

        client.request = AsyncMock(side_effect=mock_request)
        await FarmTask().execute(client, ctx)

        self.assertEqual(sent.count((13, 6)), 1)
        self.assertNotIn((13, 12), sent)
        self.assertNotIn((13, 13), sent)

    async def test_practice_skips_legacy_act37_when_modern_ok(self) -> None:
        """PracticeTask 在现代练功 Mod 584 正常响应时不再盲探旧版 Mod 0 Act 37"""
        ctx = GameContext()
        ctx.set_connected(True)
        client = MagicMock(spec=SXDClient)
        sent = []

        async def mock_request(pkt, timeout_sec=2.0):
            sent.append((pkt.mod, pkt.act))
            if pkt.mod == 584 and pkt.act == 1:
                return bytes(24)
            return b""

        client.request = AsyncMock(side_effect=mock_request)
        client.send_packet = AsyncMock()
        await PracticeTask().execute(client, ctx)

        self.assertIn((584, 1), sent)
        self.assertNotIn((0, 37), sent)

    async def test_recent_egress_trace_recorded_on_ingot_delta(self) -> None:
        """SXDClient 出站环形缓冲应在 Mod 0 Act 3 元宝减少时写入 tb_audit_log"""
        ctx = GameContext()
        ctx.set_connected(True)
        bus = EventBus()
        client = SXDClient(context=ctx, event_bus=bus)
        client._running = True
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        client._writer = writer

        await client.send_packet(PacketBuilder(mod=0, act=22).build())
        self.assertEqual(len(client.get_recent_egress()), 1)

        pdb = PlayerDatabase(server_id=25268, player_id=99, base_dir=self._tmpdir.name)
        worker = StorageWorker(pdb)
        worker.start()
        try:
            sub = SqliteStorageSubscriber(
                worker=worker,
                player_db=pdb,
                player_id=99,
                context=ctx,
                egress_trace_provider=client.get_recent_egress,
            )
            sub.attach_to_event_bus(bus)

            # 预先持久化初始角色画像基线并同步上下文
            ctx.update_player_info(nickname="测试", player_id=99, level=100, coins=1000, ingots=500, power=50)
            pdb.upsert_player_profile(
                PlayerProfileRecord(player_id=99, nickname="测试", level=100, coins=1000, ingots=500, power=50)
            )

            # 模拟服务端扣减 2 元宝
            ctx.set_active_task("peach_pet")
            upd = PlayerUpdatePlayerDataResp(updates={19: 498}).encode_payload()
            await bus.emit(0, 3, upd)
            await asyncio.sleep(0.05)
            worker.flush()

            audits = pdb.get_recent_audit_logs(limit=5)
            self.assertGreaterEqual(len(audits), 1)
            trace = audits[0].details.get("recent_egress", [])
            self.assertEqual(len(trace), 1)
            self.assertEqual(trace[0]["mod"], 0)
            self.assertEqual(trace[0]["act"], 22)
        finally:
            worker.stop()

    def test_log_redaction_and_uvicorn_filter(self) -> None:
        """日志脱敏应掩码 URL token、password 与 Bearer 令牌"""
        raw = 'GET /api/events?token=SecretPass%40123 Authorization: Bearer abc.def.ghi password=my_pwd'
        masked = redact_sensitive_text(raw)
        self.assertNotIn("SecretPass", masked)
        self.assertNotIn("abc.def.ghi", masked)
        self.assertNotIn("my_pwd", masked)
        self.assertIn("token=<REDACTED>", masked)

        filt = UvicornTokenRedactFilter()
        rec = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:1234", "GET", "/api/events?token=Admin%40123", "1.1", 200),
            exc_info=None,
        )
        self.assertTrue(filt.filter(rec))
        self.assertNotIn("Admin", rec.getMessage())

        bus = EventBus()
        captured = []
        bus.subscribe_event("log", lambda d: captured.append(d))
        handler = EventBusLogHandler(bus)
        log_rec = logging.LogRecord(
            name="tasks.routine.farm",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="[大号] token=LeakValue",
            args=(),
            exc_info=None,
        )
        handler.emit(log_rec)
        self.assertEqual(len(captured), 1)
        self.assertNotIn("LeakValue", captured[0]["message"])


if __name__ == "__main__":
    unittest.main()
