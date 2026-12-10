"""群命令面的装配层：`千鹤 状态`、`帮助`、`上下文 退出/加入`、`群上下文 开启/确认开启/关闭`、
`上下文 清空`、`千鹤 暂停/恢复`。

**为什么单独成模块**：`main.py` 是唯一框架入口与唯一出站路径，但群命令面不参与聊天装配、
也不调用模型，把它留在 `main.py` 只会让那个类继续膨胀。本模块只搬运**装配顺序**，
不新增任何判定——权限判定、存储可用性、群开关、修订号、出站门控与审计全部由宿主通过
`GroupCommandHost` 的窄接口提供（**宿主里只有一份实现**）。

**边界（与 `main.py` 的分工）**：

- 本模块**不做**触发分类、权限判定、预算预留、调度、模型调用；权限仍由 `control.authorize`
  判定（`千鹤 状态` 在任何模型工作之前完成，全链路只读）。
- 本模块**不导入框架**（`astrbot.*`）——唯一例外是类型标注（`TYPE_CHECKING` 下导入）。
  因此可以在纯标准库环境下单测。**平台实例的读取留在宿主**（`host.observe_platform`），
  本模块只消费归一化后的结果，不碰 `context.get_platform_inst()`。
- 本模块**只走固定提示出口**（`FIXED_NOTICE`）：命令永不调用模型、不写互动历史、
  不触发抽取；`千鹤 暂停` 期间 `FIXED_NOTICE` 仍可达（`_group_state` 豁免暂停）。
- `_deliver_fixed` / `_storage_failed` / `_clear_group_history` / `_record_cleanup_failure`
  被聊天路径与记忆命令面共用，**留在 `main.py`**，本模块经宿主接口调用。

**与 `memory_commands.py` 的区别**：后者是成员级的记忆授权与查看/纠正/删除（成员本人操作、
成员修订号），本模块是**群级**的告知、上下文开关与暂停（维护者操作、群修订号）。
两者的两步确认窗口是**独立实例**，互不作废。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from . import commands, health, help_notice, notice, redact, storage
from .control import authorize
from .dedup import ActionKind, Claim, DedupKey, Outcome
from .keys import GroupKey, MemberKey
from .policy import MessageFacts
from .send_gate import SendKind

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查期需要，避免循环导入
    from astrbot.api.event import AstrMessageEvent

    from .config import Settings

    _Services = GroupCommandServices


class GroupCommandServices(Protocol):
    """群命令面需要的服务集合（`main._Services` 的结构化子集）。"""

    dedup: object
    storage: object
    health: object
    notice: object


class GroupCommandHost(Protocol):
    """宿主（`ChizuruPlugin`）向群命令面暴露的窄接口。

    每个方法都对应 `main.py` 里**已有**的实现，本模块不重新实现其中的判定。
    """

    def group_key(self, facts: MessageFacts) -> GroupKey: ...

    def message_id(self, event: AstrMessageEvent) -> str | None: ...

    def audit(
        self,
        services: GroupCommandServices,
        category: redact.EventCategory,
        **fields: object,
    ) -> None: ...

    def observe_platform(self, services: GroupCommandServices, settings: Settings) -> None:
        """读平台实例并喂给 `health`（宿主侧唯一碰 `context` 的地方）。"""

    def storage_failed(
        self,
        services: GroupCommandServices,
        facts: MessageFacts,
        message_id: str,
        *,
        category: redact.EventCategory,
    ) -> None: ...

    async def deliver(
        self,
        event: AstrMessageEvent,
        facts: MessageFacts,
        settings: Settings,
        services: GroupCommandServices,
        group: GroupKey,
        text: str,
        *,
        kind: SendKind,
        llm_invoked: bool,
    ) -> tuple[Outcome, bool]:
        """唯一出站路径（宿主的 `_deliver`，含发送前修订重读）。"""

    async def deliver_fixed(
        self,
        event: AstrMessageEvent,
        facts: MessageFacts,
        settings: Settings,
        services: GroupCommandServices,
        group: GroupKey,
        text: str,
    ) -> Outcome:
        """固定提示出口（不受暂停约束）。"""

    async def clear_group_history(
        self,
        event: AstrMessageEvent,
        services: GroupCommandServices,
        group: GroupKey,
    ) -> None: ...

    def record_cleanup_failure(
        self, services: GroupCommandServices, group: GroupKey, *, count: int = 1
    ) -> None: ...

    def clear_cleanup_failure(self, services: GroupCommandServices, group: GroupKey) -> None: ...


async def handle_status(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """维护者状态查询：全链路只读，且在任何模型工作之前完成。"""
    group = host.group_key(facts)
    message_id = host.message_id(event)
    if message_id is None:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    key = DedupKey(group=group, message_id=message_id, action=ActionKind.CHAT_REPLY)
    if services.dedup.begin(key) is not Claim.FIRST:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    if not authorize(intent, facts, settings).allowed:
        # 权限不足不发提示（附录 D.2 no_permission_reply=false 的插件侧对应）。
        services.dedup.release(key)
        host.audit(services, redact.EventCategory.IGNORED)
        return

    host.observe_platform(services, settings)
    snapshot = services.health.snapshot(
        budget=services.budget.snapshot(),
        scheduler=services.scheduler.stats(),
    )
    lines = list(health.format_report(snapshot, configured=settings.identity_configured))
    lines.append(describe_group(host, services, facts))
    report = "\n".join(lines)
    outcome, _ = await host.deliver(
        event,
        facts,
        settings,
        services,
        group,
        report,
        kind=SendKind.FIXED_NOTICE,
        llm_invoked=False,
    )
    services.dedup.finish(key, outcome)


def describe_group(host: GroupCommandHost, services: _Services, facts: MessageFacts) -> str:
    """群上下文状态行（**维护者可见新文案，待评审**）：只读，绝不建行。

    无存储或读失败时按"未告知"显示——降级原因由 `health` 的既有行解释。
    """
    stored = services.storage
    if stored is None or stored.database.failed:
        return notice.describe_policy(notice_version="", context_enabled=False, paused=False)
    try:
        policy = stored.groups.policy(host.group_key(facts))
    except storage.StorageFailure:
        return notice.describe_policy(notice_version="", context_enabled=False, paused=False)
    return notice.describe_policy(
        notice_version=policy.notice_version,
        context_enabled=policy.context_enabled,
        paused=policy.paused,
    )


async def handle_help(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """成员命令：逐字回复附录 C.6 的使用说明（S1-17）。

    零模型调用、不写互动历史、不触发抽取；经 `FIXED_NOTICE` 出站，因此暂停群里
    仍然可达（与 `千鹤 状态`、记忆类回执同例）。文案不含任何用户数据，不需要
    发送前重读修订号。
    """
    group = host.group_key(facts)
    message_id = host.message_id(event)
    if message_id is None:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    key = DedupKey(group=group, message_id=message_id, action=ActionKind.CHAT_REPLY)
    if services.dedup.begin(key) is not Claim.FIRST:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    if not authorize(intent, facts, settings).allowed:
        # 可信范围内的成员即可（MEMBER 档）；拒绝不发提示，与既有命令同口径。
        services.dedup.release(key)
        host.audit(services, redact.EventCategory.IGNORED)
        return
    outcome = await host.deliver_fixed(
        event, facts, settings, services, group, help_notice.HELP_NOTICE_TEXT
    )
    services.dedup.finish(key, outcome)

    # ---- 控制：上下文 退出 / 加入（S2-04） ----


async def handle_context_switch(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """成员本人的上下文退出/加入：确定性状态变更，**本批静默**（回执文案待审）。

    顺序：先持久化 → 再清本人缓冲 → 最后清受影响群历史。即使历史清理失败，
    采集也已经停止（fail-closed），且不虚报已删除（架构 §8.3）。
    """
    group = host.group_key(facts)
    message_id = host.message_id(event)
    if message_id is None:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    key = DedupKey(group=group, message_id=message_id, action=ActionKind.CHAT_REPLY)
    if services.dedup.begin(key) is not Claim.FIRST:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    if not authorize(intent, facts, settings).allowed:
        services.dedup.release(key)
        host.audit(services, redact.EventCategory.IGNORED)
        return

    stored = services.storage
    if stored is None or stored.database.failed:
        # 无法持久化就什么都不做：不虚报成功，相关能力保持关闭。
        services.health.set_degraded(health.Degradation.MEMORY_STORE_FAILED)
        host.audit(
            services,
            redact.EventCategory.CONTEXT_OP,
            parts=(facts.group_id, message_id),
            code=redact.ErrorCode.MEMORY_STORE_FAILED,
        )
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    member = MemberKey(group, facts.sender_id)
    try:
        if intent.kind is commands.CommandKind.CONTEXT_LEAVE:
            stored.members.opt_out(member)
            services.context_buffer.clear_member(member)
            await host.clear_group_history(event, services, group)
        else:
            stored.members.opt_in(
                member,
                required_notice_version=settings.notice_version,
            )
    except storage.PolicyRefused:
        # 本群未告知/未开启/已暂停：加入不生效，按忽略记录（不发提示）。
        services.dedup.finish(key, Outcome.COMPLETED)
        host.audit(services, redact.EventCategory.IGNORED)
        return
    except storage.StorageFailure:
        services.health.set_degraded(health.Degradation.MEMORY_STORE_FAILED)
        host.audit(
            services,
            redact.EventCategory.CONTEXT_OP,
            parts=(facts.group_id, message_id),
            code=redact.ErrorCode.MEMORY_STORE_FAILED,
        )
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    host.audit(services, redact.EventCategory.CONTEXT_OP)
    services.dedup.finish(key, Outcome.COMPLETED)

    # ---- 控制：群告知两步开启（S2-02） ----


async def handle_group_notice(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """`群上下文 开启` / `群上下文 确认开启`：两步告知（B1a），文案逐字取自附录 C.1。

    第一步只回复全文并记录待确认窗口（写入面不发生）；第二步在窗口内同群同人才写入
    告知版本并开启采集。窗口不满足时**重发全文并重开窗口**——B1a 的"要求重新发起"
    因此不需要任何新文案。
    """
    group = host.group_key(facts)
    message_id = host.message_id(event)
    if message_id is None:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    key = DedupKey(group=group, message_id=message_id, action=ActionKind.CHAT_REPLY)
    if services.dedup.begin(key) is not Claim.FIRST:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    if not authorize(intent, facts, settings).allowed:
        services.dedup.release(key)
        host.audit(services, redact.EventCategory.IGNORED)
        return

    if not notice_version_ready(host, settings, services):
        # 部署声明的文案版本与插件内文本不一致：不展示、不写入、不回（回执文案待审），
        # 只留审计——否则会出现"写了版本 A 却按版本 B 判定"的永不开启。
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    if intent.kind is commands.CommandKind.GROUP_NOTICE_OPEN:
        outcome = await deliver_notice(host, 
            event, facts, settings, services, group, actor_id=facts.sender_id
        )
        services.dedup.finish(key, outcome)
        return

    confirmed = services.notice.confirm(
        group,
        actor_id=facts.sender_id,
        version=settings.notice_version,
    )
    if confirmed is notice.ConfirmOutcome.CONFIRMED:
        outcome = record_notice(host, group, facts, settings, services, message_id)
        services.dedup.finish(key, outcome)
        return

    # 过期 / 换人 / 无待确认 / 版本不符：一律重发全文并重开窗口（语义完全相同）。
    outcome = await deliver_notice(host, 
        event, facts, settings, services, group, actor_id=facts.sender_id
    )
    services.dedup.finish(key, outcome)


def notice_version_ready(host: GroupCommandHost, settings: Settings, services: _Services) -> bool:
    """部署配置的告知版本必须与插件内文案版本一致，否则拒绝（fail-closed）。

    不一致时宁可什么都不做：写入 A 却按 B 判定会让采集永远打不开，而群内文案
    （告知全文）此时与实际采集行为不符，不能靠猜。
    """
    if settings.notice_version == notice.NOTICE_VERSION:
        return True
    host.audit(
        services,
        redact.EventCategory.CONTEXT_OP,
        code=redact.ErrorCode.REQUEST_INVALID,
    )
    return False


def record_notice(
    host: GroupCommandHost,
    group: GroupKey,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    message_id: str,
) -> Outcome:
    """写入告知版本、时间与告知人（幂等）；无存储或写失败都按"未发生"处理。"""
    stored = services.storage
    if stored is None or stored.database.failed:
        host.storage_failed(services, facts, message_id, category=redact.EventCategory.CONTEXT_OP)
        return Outcome.COMPLETED
    try:
        stored.groups.record_notice_confirmed(
            group,
            version=settings.notice_version,
            actor_id=facts.sender_id,
        )
    except storage.StorageFailure:
        host.storage_failed(services, facts, message_id, category=redact.EventCategory.CONTEXT_OP)
        return Outcome.COMPLETED
    host.audit(services, redact.EventCategory.CONTEXT_OP)
    return Outcome.COMPLETED


async def deliver_notice(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    group: GroupKey,
    *,
    actor_id: str,
) -> Outcome:
    """回复告知全文；**只有送达成功才记录待确认窗口**（B1a 步骤 1）。"""
    outcome, sent = await host.deliver(
        event,
        facts,
        settings,
        services,
        group,
        notice.NOTICE_TEXT,
        kind=SendKind.FIXED_NOTICE,
        llm_invoked=False,
    )
    if sent:
        services.notice.begin(group, actor_id=actor_id, version=settings.notice_version)
    host.audit(services, redact.EventCategory.CONTEXT_OP)
    return outcome

    # ---- 控制：关闭 / 清空 / 暂停 / 恢复（S2-05） ----


async def handle_group_control(
    host: GroupCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """`群上下文 关闭`、`上下文 清空`、`千鹤 暂停/恢复`：状态变更，**静默无回执**。

    顺序：先写状态（失败即停采）→ 再清缓冲 → 最后清受影响群历史。"暂停时保留成员
    删除通道"由结构保证：`上下文 退出` 只读成员状态，不看 `paused`。
    """
    group = host.group_key(facts)
    message_id = host.message_id(event)
    if message_id is None:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    key = DedupKey(group=group, message_id=message_id, action=ActionKind.CHAT_REPLY)
    if services.dedup.begin(key) is not Claim.FIRST:
        host.audit(services, redact.EventCategory.IGNORED)
        return
    if not authorize(intent, facts, settings).allowed:
        services.dedup.release(key)
        host.audit(services, redact.EventCategory.IGNORED)
        return

    stored = services.storage
    available = stored is not None and not stored.database.failed

    if intent.kind is commands.CommandKind.CONTEXT_CLEAR:
        # 清空是隐私动作：存储不可用时仍清内存与会话历史，只跳过修订号（在途失效收窄）。
        if available:
            try:
                stored.groups.bump_revision(group)
            except storage.StorageFailure:
                host.storage_failed(services, facts, message_id, category=redact.EventCategory.CONTEXT_OP)
        else:
            host.audit(
                services,
                redact.EventCategory.CONTEXT_OP,
                parts=(facts.group_id, message_id),
                code=redact.ErrorCode.MEMORY_STORE_FAILED,
            )
        services.context_buffer.clear_group(group)
        await host.clear_group_history(event, services, group)
        host.audit(services, redact.EventCategory.CONTEXT_OP)
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    if not available:
        host.storage_failed(services, facts, message_id, category=redact.EventCategory.CONTEXT_OP)
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    try:
        if intent.kind is commands.CommandKind.GROUP_CONTEXT_CLOSE:
            stored.groups.set_context_enabled(
                group,
                enabled=False,
                required_notice_version=settings.notice_version,
            )
            services.context_buffer.clear_group(group)
            await host.clear_group_history(event, services, group)
        elif intent.kind is commands.CommandKind.PAUSE:
            set_paused(stored, group, paused=True)
            services.context_buffer.clear_group(group)
        else:  # RESUME
            set_paused(stored, group, paused=False)
    except storage.PolicyRefused:
        # 本群没有策略行（从未告知）或版本不匹配：不生效，按忽略记录（不发提示）。
        services.dedup.finish(key, Outcome.COMPLETED)
        host.audit(services, redact.EventCategory.IGNORED)
        return
    except storage.StorageFailure:
        host.storage_failed(services, facts, message_id, category=redact.EventCategory.CONTEXT_OP)
        services.dedup.finish(key, Outcome.COMPLETED)
        return

    host.audit(services, redact.EventCategory.CONTEXT_OP)
    services.dedup.finish(key, Outcome.COMPLETED)

def set_paused(stored: storage.Storage, group: GroupKey, *, paused: bool) -> None:
    """暂停 / 恢复；**没有策略行时先建行**——从未开启采集的群也必须能静音。

    `bump_revision` 建出的行是"未告知 + 未开启"，因此不会让采集意外打开。
    """
    try:
        stored.groups.set_paused(group, paused=paused)
    except storage.PolicyRefused:
        stored.groups.bump_revision(group)
        stored.groups.set_paused(group, paused=paused)
