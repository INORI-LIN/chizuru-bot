"""记忆命令面的装配层（S3-03/S3-04）：授权两步、群内查看、纠正/删除/关闭/删除全部。

**为什么单独成模块**：`main.py` 是唯一框架入口与唯一出站路径，但记忆命令面不参与
聊天装配、也不调用模型，把它留在 `main.py` 只会让那个类继续膨胀。本模块只搬运
**装配顺序**，不新增任何判定——授权版本比对、存储可用性、群开关、修订号、出站门控
与审计全部由宿主通过 `MemoryCommandHost` 的窄接口提供（**宿主里只有一份实现**）。

**边界（与 `main.py` 的分工）**：

- 本模块**不做**触发分类、权限判定、预算预留、调度、模型调用；
  权限仍由 `control.authorize` 在宿主侧判定后传入已解析的 `intent`。
- 本模块**不导入框架**（`astrbot.*`）——因此可以在纯标准库环境下单测。
  唯一例外是类型标注（`TYPE_CHECKING` 下导入）。
- 本模块**只走固定提示出口**（`FIXED_NOTICE`）：命令永不调用模型、不写互动历史、
  不触发抽取；暂停群里仍可达（需求 §4.4"暂停时保留成员删除通道"）。
- `_deliver_fixed` / `_storage_failed` / `_clear_group_history` / `_record_cleanup_failure`
  被聊天路径与群命令面共用，**留在 `main.py`**，本模块经宿主接口调用。

**与 `memory/` 的区别**：`memory/` 是纯逻辑（候选层、解析、准入谓词、写回计划、
授权文案与两步窗口），本模块是**装配**：把存储、授权窗口、固定提示出口按固定顺序
串起来，并在每个失败点决定"记什么审计、是否如实回复未完成"。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from . import commands, memory, redact, storage
from .control import authorize
from .dedup import ActionKind, Claim, DedupKey, Outcome
from .keys import GroupKey, MemberKey
from .policy import MessageFacts
from .send_gate import SendKind

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查期需要，避免循环导入
    from astrbot.api.event import AstrMessageEvent

    from .config import Settings

    _Services = MemoryCommandServices  # 兼容搬移前的签名标注


class MemoryCommandServices(Protocol):
    """记忆命令面需要的服务集合（`main._Services` 的结构化子集）。"""

    dedup: object
    storage: object
    memory_consent: object
    memory_view: object


class MemoryCommandHost(Protocol):
    """宿主（`ChizuruPlugin`）向记忆命令面暴露的窄接口。

    每个方法都对应 `main.py` 里**已有**的实现，本模块不重新实现其中的判定。
    """

    def group_key(self, facts: MessageFacts) -> GroupKey: ...

    def message_id(self, event: object) -> str | None: ...

    def memory_store(self, services: MemoryCommandServices) -> storage.Storage | None: ...

    def storage_failed(
    self,
    services: MemoryCommandServices,
    facts: MessageFacts,
    message_id: str,
    *,
    category: redact.EventCategory,
) -> None: ...

    def audit(
    self,
    services: MemoryCommandServices,
    category: redact.EventCategory,
    **fields: object,
) -> None: ...

    async def deliver_memory(
    self,
    event: object,
    facts: MessageFacts,
    settings: Settings,
    services: MemoryCommandServices,
    group: GroupKey,
    text: str,
) -> tuple[Outcome, bool]: ...

    def memory_snapshot(
    self,
    services: MemoryCommandServices,
    member: MemberKey,
) -> tuple[bool, tuple[storage.MemoryFact, ...]] | None: ...

    def clear_group_history(
    self,
    services: MemoryCommandServices,
    facts: MessageFacts,
    settings: Settings,
    group: GroupKey,
    message_id: str,
) -> object: ...

    def record_cleanup_failure(
    self, services: MemoryCommandServices, group: GroupKey, *, count: int = 1
) -> None: ...

    def clear_cleanup_failure(self, services: MemoryCommandServices, group: GroupKey) -> None: ...


async def handle_memory_consent(
    host: MemoryCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """`记忆 开启` / `记忆 确认开启`：成员级两步授权（S3-03），文案逐字取自附录 C.2。

    第一步只回复说明全文并记录待确认窗口（写入面不发生，也不建库）；第二步在窗口内
    同群同人才写入授权行（带说明版本）。窗口不满足时**重发全文并重开窗口**——与
    `群上下文 确认开启` 的失败语义完全一致，因此不需要任何额外失败文案。
    """
    group = host.group_key(facts)
    member = MemberKey(group, facts.sender_id)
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

    if intent.kind is commands.CommandKind.MEMORY_ENABLE:
        services.dedup.finish(key, await show_consent(host, event, facts, settings, services, group, member))
        return

    confirmed = services.memory_consent.confirm(
        member,
        actor_id=facts.sender_id,
        version=memory.CONSENT_VERSION,
    )
    if confirmed is not memory.ConsentOutcome.CONFIRMED:
        services.dedup.finish(key, await show_consent(host, event, facts, settings, services, group, member))
        return

    stored = host.memory_store(services)
    if stored is None:
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    try:
        stored.memories.set_authorized(member, authorized=True, auth_version=memory.CONSENT_VERSION)
    except storage.StorageFailure:
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    services.dedup.finish(
        key, await host.reply_memory(event, facts, settings, services, group, memory.CONFIRM_SUCCESS_TEXT)
    )


async def handle_memory_view(
    host: MemoryCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """`记忆 查看` / `记忆 查看 确认`：两步查看（S3-04），先提示群内可见再列出。

    第一步**先确认授权再回提示**（未开启时不引导查看）；第二步**重新读一次**再列出——
    窗口与读取之间可能已经撤回或过期，列出陈旧内容等于绕过撤回。
    """
    group = host.group_key(facts)
    member = MemberKey(group, facts.sender_id)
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

    snapshot = host.memory_snapshot(services, member)
    if snapshot is None:
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    authorized, _records = snapshot
    if not authorized:
        services.dedup.finish(
            key, await host.reply_memory(event, facts, settings, services, group, memory.STATUS_CLOSED_TEXT)
        )
        return

    if intent.kind is commands.CommandKind.MEMORY_LIST:
        services.dedup.finish(key, await show_view_notice(host, event, facts, settings, services, group, member))
        return

    confirmed = services.memory_view.confirm(
        member,
        actor_id=facts.sender_id,
        version=memory.VIEW_NOTICE_VERSION,
    )
    if confirmed is not memory.ConsentOutcome.CONFIRMED:
        services.dedup.finish(key, await show_view_notice(host, event, facts, settings, services, group, member))
        return

    snapshot = host.memory_snapshot(services, member)
    if snapshot is None:
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    authorized, records = snapshot
    if not authorized:
        services.dedup.finish(
            key, await host.reply_memory(event, facts, settings, services, group, memory.STATUS_CLOSED_TEXT)
        )
        return
    services.dedup.finish(
        key,
        await host.reply_memory(
            event, facts, settings, services, group, memory.list_body(records), count=len(records)
        ),
    )


async def handle_memory_control(
    host: MemoryCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    intent: commands.CommandIntent,
) -> None:
    """`记忆 状态/纠正/删除/关闭/删除全部`：直接读写本人数据（S3-04）。

    `记忆 关闭` 与 `记忆 删除全部` 是**同一 kind**：需求 §4.4 与附录 C.2 都写作
    "均撤回授权并清除已有记忆"，因此等价实现，顺序固定为**先撤权、再清空**——反过来
    会留下"仍授权、无记录"的窗口，抽取可能立刻写回新记录。该分支**不要求当前已授权**：
    对"已撤回但事实残留"的成员，关闭与删除必须仍然可用。
    """
    group = host.group_key(facts)
    member = MemberKey(group, facts.sender_id)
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

    if intent.kind is commands.CommandKind.MEMORY_STATUS:
        snapshot = host.memory_snapshot(services, member)
        if snapshot is None:
            services.dedup.finish(
                key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
            )
            return
        authorized, records = snapshot
        text = memory.status_line(
            authorized=authorized,
            count=len(records),
            limit=settings.memory.max_records_per_member,
            days=settings.memory.ttl_days,
        )
        services.dedup.finish(
            key,
            await host.reply_memory(
                event, facts, settings, services, group, text, count=len(records) if authorized else None
            ),
        )
        return

    if intent.kind is commands.CommandKind.MEMORY_CORRECT:
        stored = host.memory_store(services)
        if stored is None:
            services.dedup.finish(
                key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
            )
            return
        record_id = int(intent.record_id)
        content = memory.prepare_source(intent.argument)
        if content is None:
            services.dedup.finish(
                key, await host.reply_memory(event, facts, settings, services, group, memory.CORRECT_REFUSED_TEXT)
            )
            return
        try:
            updated = stored.memories.correct(member, record_id, content=content)
        except ValueError:
            # 编号超出存储层上界：与"没有找到"同一回执（不区分原因）。
            updated = None
        except storage.StorageFailure:
            services.dedup.finish(
                key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
            )
            return
        text = memory.record_updated(record_id) if updated is not None else memory.record_missing(record_id)
        services.dedup.finish(key, await host.reply_memory(event, facts, settings, services, group, text))
        return

    if intent.kind is commands.CommandKind.MEMORY_DELETE:
        stored = host.memory_store(services)
        if stored is None:
            services.dedup.finish(
                key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
            )
            return
        record_id = int(intent.record_id)
        try:
            deleted = stored.memories.delete(member, record_id)
        except ValueError:
            deleted = False
        except storage.StorageFailure:
            services.dedup.finish(
                key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
            )
            return
        text = memory.record_deleted(record_id) if deleted else memory.record_missing(record_id)
        services.dedup.finish(key, await host.reply_memory(event, facts, settings, services, group, text))
        return

    # 记忆 关闭 / 记忆 删除全部（等价）。
    stored = host.memory_store(services)
    if stored is None:
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    try:
        stored.memories.set_authorized(member, authorized=False, auth_version=memory.CONSENT_VERSION)
        stored.memories.clear(member)
    except storage.StorageFailure:
        # 撤权已生效但清空未完成时也如实回这一句：**不虚报已清除**（架构 §8.3）。
        services.dedup.finish(
            key, await host.reply_memory_unavailable(event, facts, settings, services, group, message_id)
        )
        return
    services.dedup.finish(
        key, await host.reply_memory(event, facts, settings, services, group, memory.DISABLE_SUCCESS_TEXT)
    )


async def show_consent(
    host: MemoryCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    group: GroupKey,
    member: MemberKey,
) -> Outcome:
    """回复授权说明全文；**送达成功才记录待确认窗口**（S3-03 步骤 1）。"""
    outcome, sent = await host.deliver_memory(event, facts, settings, services, group, memory.CONSENT_TEXT)
    if sent:
        services.memory_consent.begin(
            member,
            actor_id=facts.sender_id,
            version=memory.CONSENT_VERSION,
        )
    host.audit(services, redact.EventCategory.MEMORY_OP)
    return outcome


async def show_view_notice(
    host: MemoryCommandHost,
    event: AstrMessageEvent,
    facts: MessageFacts,
    settings: Settings,
    services: _Services,
    group: GroupKey,
    member: MemberKey,
) -> Outcome:
    """回复查看提示；**送达成功才记录待确认窗口**（S3-04 步骤 1）。"""
    outcome, sent = await host.deliver_memory(event, facts, settings, services, group, memory.VIEW_NOTICE_TEXT)
    if sent:
        services.memory_view.begin(
            member,
            actor_id=facts.sender_id,
            version=memory.VIEW_NOTICE_VERSION,
        )
    host.audit(services, redact.EventCategory.MEMORY_OP)
    return outcome

