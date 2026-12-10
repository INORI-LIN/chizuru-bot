"""记忆抽取链的装配层（S3-07/S3-10）：准入 → 预留 → 调度 → 解析 → 单事务写回。

**为什么单独成模块**：`main.py` 是唯一框架入口与唯一出站路径，但抽取链不产生任何
出站、也不参与聊天装配，把它的编排顺序留在 `main.py` 只会让那个类继续膨胀。
本模块只搬运**装配顺序**，不新增任何判定。

**边界（与 `main.py` 的分工）**：

- 本模块**不做**触发分类、权限判定、出站发送、群开关读取、401/402 门禁的**判定**；
  这些全部由宿主通过 `ExtractionHost` 的窄接口提供——**宿主里只有一份实现**，
  本模块不复制、不改写。
- 本模块**不导入框架**（`astrbot.*`），因此可以在纯标准库环境下单测。
- 本模块**不产生任何出站**：不调用 `_deliver`，也没有任何面向群成员的文案。
  "抽取失败不发群通知"因此是结构事实，不是约定。

**与 `memory/` 的区别**：`memory/` 是纯逻辑（候选层、解析、准入谓词、写回计划），
本模块是**装配**：把存储、预算、调度、模型调用按固定顺序串起来，并在每个失败点
决定"记什么审计、是否回滚预留"。

**为什么不搬走 `_memory_authorized` / `_memory_store` / `_group_paused` 等小方法**：
它们被记忆注入、采集准入、命令面等多条路径共用（`_memory_store` 有 8 个调用点，
`_memory_authorized` 同时服务注入与抽取），搬走会造成双份定义或反向依赖。
它们留在 `main.py`，本模块经宿主接口调用。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

from . import memory, redact, storage
from .keys import GroupKey, MemberKey, RevisionSnapshot
from .policy import MessageFacts
from .scheduler import AdmissionRefused, DeadlineExceeded

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查期需要，避免循环导入
    from . import llm
    from .config import Settings


class ExtractionServices(Protocol):
    """抽取链需要的服务集合（`main._Services` 的结构化子集）。

    只声明真正用到的属性：结构化类型让本模块不必导入 `main._Services`，
    因而 `main` 可以放心导入本模块。
    """

    budget: object
    scheduler: object
    health: object


class ExtractionHost(Protocol):
    """宿主（`ChizuruPlugin`）向抽取链暴露的窄接口。

    每个方法都对应 `main.py` 里**已有**的实现（多数是私有方法的转发），
    本模块不重新实现其中的判定。
    """

    def payment_block(self, services: ExtractionServices) -> object | None:
        """401/402 粘滞降级是否已置位（置位则抽取不得发起付费调用）。"""

    def memory_store(self, services: ExtractionServices) -> storage.Storage | None:
        """取记忆存储；无存储或已降级返回 None。"""

    def group_key(self, facts: MessageFacts) -> GroupKey: ...

    def group_paused(self, stored: storage.Storage, group: GroupKey) -> bool: ...

    def memory_authorized(self, stored: storage.Storage, member: MemberKey) -> bool: ...

    def reserve_extraction(
        self, services: ExtractionServices, provider: object
    ) -> object | None:
        """抽取的预算预留；被拒绝返回 None（拒绝时宿主已记审计）。"""

    def mark_extraction_health(self, services: ExtractionServices, *, failed: bool) -> None: ...

    def write_memory(
        self,
        stored: storage.Storage,
        services: ExtractionServices,
        settings: Settings,
        member: MemberKey,
        result: memory.ExtractionResult,
        *,
        message_id: str,
        revision: RevisionSnapshot | None,
    ) -> None:
        """单事务写回候选（宿主实现内含修订号复核、来源去重与审计）。"""

    def audit(
        self,
        services: ExtractionServices,
        category: redact.EventCategory,
        **fields: object,
    ) -> None: ...

    def mark_payment_degraded(self, services: ExtractionServices, *reason: object) -> None: ...

    def payment_reason(self, code: object) -> tuple | None: ...

    async def ask_extraction(
        self,
        provider: object,
        plan: llm.LLMRequestPlan,
        settings: Settings,
        services: ExtractionServices,
        deadline: object,
    ) -> memory.ExtractionResult: ...


async def run_extraction(
    host: ExtractionHost,
    facts: MessageFacts,
    settings: Settings,
    services: ExtractionServices,
    *,
    provider: object,
    message_id: str,
    revision: RevisionSnapshot | None,
) -> None:
    """回复流程之后运行的后台抽取（S3-07/S3-10）。

    **这条路径没有任何出站**：不调用 `_deliver`，也没有任何文案——"不产生已记住通知"
    因此是结构事实。失败只记审计与计数，绝不抛出到处理器外：已送达的聊天不受影响。

    准入的四种拒绝都是**静默且常态**的（未授权、已暂停、总开关关闭、预算未配置），
    所以不逐条写审计——它们是默认状态而非异常，逐条记录只会把日志淹掉；维护者从
    `千鹤 状态` 的预算行与配置即可看到。
    """
    if not settings.memory.extraction_enabled or not services.budget.extraction_allowed:
        # 默认关闭（总开关关闭或预算未配置）：连存储都不读。判定仍由 `memory.admit`
        # 收口，这里只是避免在"从不会抽取"的部署里每轮多读两次库。
        return
    if host.payment_block(services) is not None:
        # 401/402 粘滞降级（S4-01）：付费调用已停用，抽取不得例外。静默——标志是在
        # 置位的那一刻记的 DEGRADATION 审计，这里逐条记录只会把日志淹掉。
        return
    stored = host.memory_store(services)
    if stored is None:
        return  # 无存储或已降级 = 记忆子系统不可用（R21、S3-11），不是错误
    group = host.group_key(facts)
    member = MemberKey(group, facts.sender_id)
    admission = memory.admit(
        source_text=facts.direct_text,
        authorized=host.memory_authorized(stored, member),
        paused=host.group_paused(stored, group),
        extraction_enabled=settings.memory.extraction_enabled,
        budget_allows=services.budget.extraction_allowed,
    )
    if not admission.allowed:
        return

    plan = memory.build_request(
        source_text=admission.source_text,
        max_retries=settings.limits.max_retries,
    )
    reservation = host.reserve_extraction(services, provider)
    if reservation is None:
        return

    try:
        result = await services.scheduler.submit_extraction(
            group,
            lambda deadline: host.ask_extraction(provider, plan, settings, services, deadline),
        )
    except AdmissionRefused:
        # 从未开始：额度可退，事件可重来（与聊天路径同一配对规则）。
        services.budget.cancel(reservation)
        host.audit(services, redact.EventCategory.MEMORY_OP, code=redact.ErrorCode.QUEUE_FULL)
        return
    except DeadlineExceeded:
        services.budget.settle(reservation, None)
        host.mark_extraction_health(services, failed=True)
        host.audit(
            services,
            redact.EventCategory.MEMORY_OP,
            code=redact.ErrorCode.PROVIDER_UNAVAILABLE,
        )
        return
    except asyncio.CancelledError:
        services.budget.settle(reservation, None)
        raise

    services.budget.settle(reservation, result.usage)
    if result.usage is not None:
        host.audit(services, redact.EventCategory.TOKEN_USAGE, tokens=result.usage)
    if memory.counts_as_failure(result):
        host.mark_extraction_health(services, failed=True)
        # 401/402 的粘滞降级在抽取侧同样置位（架构 §8.3：停用提供商调用 / 暂停付费
        # 请求**及抽取**）——聊天成功后仍有并发事件打付费调用，抽取不得绕过。
        hit = host.payment_reason(result.code)
        if hit is not None:
            host.mark_payment_degraded(services, *hit)
    else:
        host.mark_extraction_health(services, failed=False)
    host.write_memory(
        stored,
        services,
        settings,
        member,
        result,
        message_id=message_id,
        revision=revision,
    )
