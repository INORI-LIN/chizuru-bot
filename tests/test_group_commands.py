"""`group_commands.py` 的模块级契约测试（2026-12-10 补）。

**为什么需要**：`test_assembly.py` 的 `MaintainerCommandTests` 等已从端到端覆盖群命令
**行为**，但 `group_commands.py` 在测试里**被提及 0 次**——模块自身的契约（编排顺序、
失败配对、宿主接口的调用形态）没有独立验证。端到端测试一旦失败，无法区分是
「模块编排错了」还是「宿主实现错了」。

**本模块验证什么**（用轻量假宿主，不依赖 AstrBot 框架）：
1. 入口的**编排顺序**：去重 → 授权 → 观测 → 出站，每一步的前置条件
2. **失败配对**：`message_id` 缺失、重复事件、权限不足时**不出站**且审计正确
3. **宿主接口的调用形态**：`deliver` 的 `kind`/`llm_invoked` 参数、`dedup` 的
   begin/release/finish 配对
4. 纯函数的边界：`describe_group` 无存储/读失败一律按"未告知"，绝不建行

**不验证什么**：真实框架交互、真实存储、真实出站——那是 `test_assembly.py` 的职责。
"""

from __future__ import annotations

import unittest

from astrbot_plugin_chizuru import group_commands, help_notice, notice, redact, storage
from astrbot_plugin_chizuru.budget import BudgetLedger, PriceTable
from astrbot_plugin_chizuru.config import BudgetSettings
from astrbot_plugin_chizuru.health import HealthMonitor
from astrbot_plugin_chizuru.scheduler import SchedulerStats
from astrbot_plugin_chizuru.commands import CommandIntent, CommandKind, Permission
from astrbot_plugin_chizuru.config import MaintainerMap, Settings
from astrbot_plugin_chizuru.dedup import ActionKind, Claim, Outcome
from astrbot_plugin_chizuru.keys import BotInstanceKey, GroupKey
from astrbot_plugin_chizuru.policy import MessageFacts
from astrbot_plugin_chizuru.send_gate import SendKind

GROUP = GroupKey(BotInstanceKey(platform_id="aiocqhttp", self_id="10001"), "20002")


def facts(sender: str = "30003") -> MessageFacts:
    """`is_qq_id` 要求 sender_id 是 ASCII 十进制且不以 0 开头，所以用数字串。"""
    return MessageFacts(
        platform_id="aiocqhttp",
        self_id="10001",
        group_id="20002",
        sender_id=sender,
        is_group=True,
    )


class FakeDedup:
    """记录 begin/release/finish 的调用序列，验证配对。"""

    def __init__(self, claim: Claim = Claim.FIRST) -> None:
        self._claim = claim
        self.calls: list[tuple[str, object]] = []

    def begin(self, key: object) -> Claim:
        self.calls.append(("begin", key))
        return self._claim

    def release(self, key: object) -> None:
        self.calls.append(("release", key))

    def finish(self, key: object, outcome: object) -> None:
        self.calls.append(("finish", (key, outcome)))

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeHealth(HealthMonitor):
    """真实 `HealthMonitor`（它自带 `snapshot`）；只记录 `observe_platform` 的调用。"""

    def __init__(self) -> None:
        super().__init__()
        self.observed: list[dict[str, object]] = []

    def observe_platform(self, **kwargs: object) -> object:
        self.observed.append(kwargs)
        return super().observe_platform(**kwargs)


def _budget() -> BudgetLedger:
    """真实账本：空价目表（`千鹤 状态` 只读快照，不触发预留）。"""
    return BudgetLedger(BudgetSettings(), prices=PriceTable({}))


class FakeScheduler:
    """`stats()` 只需返回 `SchedulerStats`；命令面只读它拼状态行。"""

    def stats(self) -> SchedulerStats:
        return SchedulerStats(
            running_global=0,
            running_per_group={},
            waiting_chat={},
            waiting_extraction=0,
            closed=False,
        )


class FakeServices:
    def __init__(self, *, claim: Claim = Claim.FIRST) -> None:
        self.dedup = FakeDedup(claim)
        self.health = FakeHealth()
        self.budget = _budget()
        self.scheduler = FakeScheduler()
        self.storage = None


class FakeHost:
    """记录宿主窄接口的调用；`message_id=None` 模拟上游不给 message_id。"""

    def __init__(self, *, message_id: str | None = "m-1") -> None:
        self._message_id = message_id
        self.audits: list[tuple[object, dict[str, object]]] = []
        self.delivered: list[dict[str, object]] = []
        self.delivered_fixed: list[str] = []
        self.observed = 0

    def group_key(self, facts: MessageFacts) -> GroupKey:
        return GROUP

    def message_id(self, event: object) -> str | None:
        return self._message_id

    def audit(self, services: object, category: object, **fields: object) -> None:
        self.audits.append((category, fields))

    def observe_platform(self, services: object, settings: object) -> None:
        self.observed += 1

    def storage_failed(self, services: object, facts: object, message_id: str, *, category: object) -> None:
        self.audits.append((category, {"storage_failed": True}))

    async def deliver(
        self,
        event: object,
        facts: object,
        settings: object,
        services: object,
        group: object,
        text: str,
        *,
        kind: object,
        llm_invoked: bool,
    ) -> tuple[Outcome, bool]:
        self.delivered.append({"text": text, "kind": kind, "llm_invoked": llm_invoked})
        return Outcome.COMPLETED, True

    async def deliver_fixed(
        self, event: object, facts: object, settings: object, services: object, group: object, text: str
    ) -> Outcome:
        self.delivered_fixed.append(text)
        return Outcome.COMPLETED

    def clear_group_history(self, *args: object, **kwargs: object) -> object:
        return None

    def record_cleanup_failure(self, *args: object, **kwargs: object) -> None:
        return None

    def clear_cleanup_failure(self, *args: object, **kwargs: object) -> None:
        return None


def settings(*, maintainer: bool = True) -> Settings:
    """真实 `Settings`：身份已配置、群在允许范围内；`maintainer` 决定维护者档是否放行。"""
    maintainers = MaintainerMap(
        mapping={"20002": frozenset({"30003"})} if maintainer else {}
    )
    return Settings(
        platform_id="aiocqhttp",
        self_id="10001",
        allowed_group_ids=frozenset({"20002"}),
        maintainers=maintainers,
        notice_version=notice.NOTICE_VERSION,
    )


def intent(kind: CommandKind, permission: Permission) -> CommandIntent:
    return CommandIntent(kind=kind, permission=permission)


STATUS_INTENT = intent(CommandKind.STATUS, Permission.MAINTAINER)
HELP_INTENT = intent(CommandKind.HELP, Permission.MEMBER)


class StatusCommandTests(unittest.IsolatedAsyncioTestCase):
    """`千鹤 状态`：全链路只读、模型工作前完成、权限不足静默。"""

    async def test_order_is_dedup_then_authorize_then_observe_then_deliver(self):
        host = FakeHost()
        services = FakeServices()
        await group_commands.handle_status(
            host, object(), facts(), settings(), services, STATUS_INTENT
        )
        # 去重 begin → 出站 → finish
        self.assertEqual(services.dedup.names(), ["begin", "finish"])
        # 平台观测发生在出站之前
        self.assertEqual(host.observed, 1)
        # 只出站一次，且是 FIXED_NOTICE + 不调模型
        self.assertEqual(len(host.delivered), 1)
        self.assertIs(host.delivered[0]["kind"], SendKind.FIXED_NOTICE)
        self.assertFalse(host.delivered[0]["llm_invoked"])

    async def test_missing_message_id_never_delivers(self):
        host = FakeHost(message_id=None)
        services = FakeServices()
        await group_commands.handle_status(
            host, object(), facts(), settings(), services, STATUS_INTENT
        )
        self.assertEqual(host.delivered, [])
        self.assertEqual(services.dedup.names(), [])  # 连去重都没开始
        self.assertEqual(host.audits[0][0], redact.EventCategory.IGNORED)

    async def test_duplicate_event_never_delivers(self):
        host = FakeHost()
        services = FakeServices(claim=Claim.IN_FLIGHT)
        await group_commands.handle_status(
            host, object(), facts(), settings(), services, STATUS_INTENT
        )
        self.assertEqual(host.delivered, [])
        self.assertEqual(host.observed, 0)
        self.assertEqual(services.dedup.names(), ["begin"])  # 不 release、不 finish

    async def test_denied_permission_releases_dedup_and_stays_silent(self):
        """权限不足必须 `release`（事件可重来），且不发任何提示。"""
        host = FakeHost()
        services = FakeServices()
        await group_commands.handle_status(
            host, object(), facts(), settings(maintainer=False), services, STATUS_INTENT
        )
        self.assertEqual(host.delivered, [])
        self.assertEqual(services.dedup.names(), ["begin", "release"])
        self.assertEqual(host.audits[0][0], redact.EventCategory.IGNORED)


class HelpCommandTests(unittest.IsolatedAsyncioTestCase):
    """`帮助`：逐字回复附录 C.6，零模型调用，走固定提示出口。"""

    async def test_replies_verbatim_and_uses_the_fixed_notice_path(self):
        host = FakeHost()
        services = FakeServices()
        await group_commands.handle_help(
            host, object(), facts(), settings(), services, HELP_INTENT
        )
        self.assertEqual(host.delivered_fixed, [help_notice.HELP_NOTICE_TEXT])
        # 不走 `deliver`（那条会做发送前修订重读；帮助文案不含用户数据）
        self.assertEqual(host.delivered, [])
        self.assertEqual(services.dedup.names(), ["begin", "finish"])

    async def test_missing_message_id_stays_silent(self):
        host = FakeHost(message_id=None)
        services = FakeServices()
        await group_commands.handle_help(
            host, object(), facts(), settings(), services, HELP_INTENT
        )
        self.assertEqual(host.delivered_fixed, [])
        self.assertEqual(host.delivered, [])

    async def test_untrusted_scope_releases_and_stays_silent(self):
        """`帮助` 是 MEMBER 档——可信范围内的成员即放行；不在可信范围则静默且可重来。

        换群号即脱离可信范围（`is_trusted_scope` 是权限与触发共用的唯一谓词）。
        """
        host = FakeHost()
        services = FakeServices()
        outside = MessageFacts(
            platform_id="aiocqhttp",
            self_id="10001",
            group_id="99999",  # 不在 allowed_group_ids
            sender_id="30003",
            is_group=True,
        )
        await group_commands.handle_help(
            host, object(), outside, settings(), services, HELP_INTENT
        )
        self.assertEqual(host.delivered_fixed, [])
        self.assertEqual(services.dedup.names(), ["begin", "release"])


class DescribeGroupTests(unittest.TestCase):
    """`describe_group`：只读，**绝不建行**；无存储或读失败一律按"未告知"。"""

    def test_no_storage_reports_unnoticed_without_touching_storage(self):
        host = FakeHost()
        services = FakeServices()  # storage is None
        line = group_commands.describe_group(host, services, facts())
        self.assertEqual(
            line,
            notice.describe_policy(notice_version="", context_enabled=False, paused=False),
        )

    def test_failed_database_reports_unnoticed(self):
        class _Failed:
            failed = True

        class _Stored:
            database = _Failed()

        host = FakeHost()
        services = FakeServices()
        services.storage = _Stored()
        line = group_commands.describe_group(host, services, facts())
        self.assertEqual(
            line,
            notice.describe_policy(notice_version="", context_enabled=False, paused=False),
        )

    def test_read_failure_reports_unnoticed(self):
        """读失败按"未告知"——不用"未知"换放行（架构 §8.3）。"""

        class _Groups:
            def policy(self, group: object) -> object:
                raise storage.StorageFailure("boom")

        class _Db:
            failed = False

        class _Stored:
            database = _Db()
            groups = _Groups()

        host = FakeHost()
        services = FakeServices()
        services.storage = _Stored()
        line = group_commands.describe_group(host, services, facts())
        self.assertEqual(
            line,
            notice.describe_policy(notice_version="", context_enabled=False, paused=False),
        )


class NoticeVersionGuardTests(unittest.TestCase):
    """`notice_version_ready`：版本不一致一律拒绝（fail-closed）。"""

    def test_matching_version_passes_without_audit(self):
        host = FakeHost()
        self.assertTrue(group_commands.notice_version_ready(host, settings(), object()))
        self.assertEqual(host.audits, [])

    def test_mismatched_version_refuses_and_audits(self):
        host = FakeHost()
        mismatched = Settings(
            platform_id="aiocqhttp",
            self_id="10001",
            allowed_group_ids=frozenset({"20002"}),
            notice_version="notice-999",
        )
        self.assertFalse(group_commands.notice_version_ready(host, mismatched, object()))
        self.assertEqual(len(host.audits), 1)
        category, fields = host.audits[0]
        self.assertIs(category, redact.EventCategory.CONTEXT_OP)
        self.assertIs(fields["code"], redact.ErrorCode.REQUEST_INVALID)


class SetPausedTests(unittest.TestCase):
    """`set_paused`：无策略行时先建行——从未开启采集的群也必须能静音。"""

    def test_creates_the_row_when_policy_is_missing(self):
        calls: list[tuple[str, object]] = []

        class _Groups:
            def set_paused(self, group: object, *, paused: bool) -> None:
                calls.append(("set_paused", paused))
                if not any(name == "bump" for name, _ in calls):
                    raise storage.PolicyRefused("no row")

            def bump_revision(self, group: object) -> None:
                calls.append(("bump", group))

        class _Stored:
            groups = _Groups()

        group_commands.set_paused(_Stored(), GROUP, paused=True)
        self.assertEqual([name for name, _ in calls], ["set_paused", "bump", "set_paused"])
        self.assertTrue(calls[-1][1])

    def test_existing_row_does_not_bump(self):
        calls: list[str] = []

        class _Groups:
            def set_paused(self, group: object, *, paused: bool) -> None:
                calls.append("set_paused")

            def bump_revision(self, group: object) -> None:
                calls.append("bump")

        class _Stored:
            groups = _Groups()

        group_commands.set_paused(_Stored(), GROUP, paused=False)
        self.assertEqual(calls, ["set_paused"])


if __name__ == "__main__":
    unittest.main()
