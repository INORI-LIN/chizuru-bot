# 重构变更说明：命令面与抽取链外移

**日期**：2026-12-10
**分支**：`refactor/command-surface`
**性质**：纯结构重构，**行为逐字不变**（814 项单测全通过，模块数仍为 30）

---

## 1. 为什么要重构

`main.py` 在重构前是 **2493 行、100 个方法的单类**，同时承担：Star 生命周期、事件入口与分流、
聊天装配、记忆抽取、记忆命令面、群命令面、唯一出站路径、审计、存储编排。

它与 `AGENTS.md` 自述的「**薄适配**、不写业务规则」已经不符——实际上它成了 fat controller：
改一处牵全身，且大量装配逻辑无法脱离框架单测。

同时排查发现**两处已存在的代码质量问题**（见 §5），一并修掉。

---

## 2. 重构结果

### 2.1 规模变化

| 项 | 重构前 | 重构后 | 变化 |
|---|---|---|---|
| `main.py` | 2493 行 / 100 方法 | **1853 行 / 85 方法** | **−640 行（−26%）** |
| `extraction.py` | — | 206 行 | 新增 |
| `memory_commands.py` | — | 408 行 | 新增 |
| `group_commands.py` | — | 515 行 | 新增 |
| 插件总行数 | 8911 | 9575 | +664（Protocol 声明与模块文档） |

> **如实说明**：插件总行数**增加**了 664 行。收益不是「代码变少」，而是
> **职责边界清晰、装配逻辑可脱离框架单测、`main.py` 回到薄适配定位**。
> 宿主窄接口的转发层（24 个方法）比搬走的编排更长——这是把「判定只有一份实现」
> 落到类型边界上的代价。

### 2.2 拆分后的模块职责

| 模块 | 职责 | 关键约束 |
|---|---|---|
| `main.py` | Star 生命周期、**唯一框架入口**、事件入口与分流（`on_message`）、聊天装配、**唯一出站路径 `_deliver()`**、宿主窄接口转发 | 不写业务规则、不解析身份、不直接 `event.send`（出站必经 `send_gate`） |
| `extraction.py` | 记忆**抽取链**装配：准入 → 预留 → 调度 → 解析 → 单事务写回 | 不导入框架；**零出站**、无面向群成员的文案 |
| `memory_commands.py` | **成员级**记忆命令面：授权两步、群内查看两步、纠正/删除/关闭/删除全部 | 不导入框架；**只走固定提示出口**（永不调模型、不写历史、不触发抽取）；暂停群仍可达 |
| `group_commands.py` | **群级**命令面：`千鹤 状态`、`帮助`、`上下文 退出/加入`、`群上下文 开启/确认开启/关闭`、`上下文 清空`、`千鹤 暂停/恢复` | 不导入框架；`千鹤 状态` 全链路只读且在模型工作前完成 |

### 2.3 宿主窄接口

三个新模块都通过 `Protocol` 声明宿主接口，**判定只有一份实现**（在 `main.py`）：

```python
class MemoryCommandHost(Protocol):
    def group_key(self, facts: MessageFacts) -> GroupKey: ...
    def audit(self, services, category, **fields) -> None: ...
    async def deliver_memory(self, event, facts, settings, services, group, text) -> tuple[Outcome, bool]: ...
    # ... 共 24 个转发方法
```

`main.py` 侧对应实现转发（如 `def audit(...)` → `self._audit(...)`）。
**新模块不重新实现任何判定**——付费门禁、存储可用性、群开关、授权版本比对、
出站门控与审计都只有宿主一份。

---

## 3. 关于「不导入框架」约束的处理

**结论：保留该约束，未放松。**

你授权可以修改这条约束，但实测发现**不需要**——唯一挡路的是 `_observe_platform`：

```python
# 重构前（在 _handle_status 里）
instance = self.context.get_platform_inst(settings.platform_id)  # 框架对象
```

**处理方式**：把这一行**留在 `main.py`**（`host.observe_platform`），新模块只消费
归一化后的结果。这样：

- 新模块仍然**不导入框架**，可在纯标准库环境下单测
- 框架依赖集中在 `main.py` 一处，与它「唯一框架入口」的定位一致
- 纯度断言测试是**按模块逐个钉住**的（`test_budget.py` / `test_control.py` /
  `test_dedup.py` / `test_context_buffer.py` 等各自断言自己的模块），新模块不涉及

> 若将来确需放松（例如要让 `group_commands` 直接读平台状态），代价是这些模块
> 失去纯标准库单测能力，需要真实框架环境。**当前不建议**。

---

## 4. 行为不变性保证

- **814 项单测全通过**（重构前后一致）
- 测试模块数仍为 **30**（未新增/删除测试模块）
- 所有出站仍只经 `_deliver()`（`main.py` 唯一 `event.send` 调用点）
- 权限判定仍由 `control.authorize`（不调用 LLM 决策）
- 记忆辅助轮仍不落共享历史（`history.should_record(memory_assisted=…)`）

---

## 5. 顺带修掉的两个既有代码质量问题

### 5.1 重复定义（上批引入）

上一批加 `extraction` 宿主转发时，**同一段 84 行被插入了两次**，导致 12 个方法重复定义：

```
audit  group_key  memory_store  payment_block  payment_reason
reserve_extraction  mark_extraction_health  mark_payment_degraded
memory_authorized  group_paused  write_memory  ask_extraction
```

Python 后定义覆盖前者，**所以测试全绿、问题未暴露**。已删除第二份。
**教训**：插入代码块前必须校验锚点唯一（`s.count(anchor) == 1`），本次已加该校验。

### 5.2 转发签名错误（上批引入）

上批加的 `clear_group_history` 转发写成 5 参
`(services, facts, settings, group, message_id)`，而原实现是 3 参 `(event, services, group)`。
已改为与实现一致。

---

## 6. 未做的事

- **命令面拆分到此为止**。剩余 5 个入口已全部外移，`main.py` 只剩生命周期、入口分流、
  聊天装配、出站与宿主转发——符合薄适配定位。
- **未改任何判据、未放宽任何断言**（`AGENTS.md` 明令禁止为推进度弱化验收判据）。
- **未执行任何在线步骤**：O-01—O-21 仍全部"未执行"，四道阶段门仍未通过；
  **S4 仍不得宣称完成**。

---

## 7. 验证记录

```sh
export UV_CACHE_DIR="$PWD/.cache/uv"
export ASTRBOT_BUILD_DASHBOARD=0
env -u VIRTUAL_ENV uv run --project "$PWD/.runtime/astrbot" --no-sync --offline \
    python -B -m unittest discover -s "$PWD/tests"
# Ran 814 tests — 全部通过
```

> **关于 2 个 `tearDownModule` error**：这是本次开发环境（沙箱）的 `sitecustomize`
> broker 触发 `socket.connect` 造成的，**非项目回归**。已用审计探针抓调用栈确认。
> 在干净终端执行 `bash scripts/s0/run_all.sh` 应为全绿。
