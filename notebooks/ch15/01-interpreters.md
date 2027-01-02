> 本次执行模式：**offline**。源码指纹：`a3439194efff`。

# 第 15 章实验：把循环交给代码——QuickJS 解释器与 PTC 批量调用

对应正文：[Interpreters](../../content/ch15-interpreters.md) 第 2～7 节。

订单审核 Agent 收到一批订单号。普通 Tool Calling 下，模型每查一单就要等一次结果，所有中间记录还会回到上下文。本实验让模型写一段 JavaScript，由 QuickJS 在 Agent 循环内批量查询、筛选和汇总，只把整理后的结果交回模型：

```text
普通 Tool Calling：模型 → 查询 A-100 → 结果进上下文 → 模型 → 查询 A-101 → ……
本实验：模型提出 eval(JavaScript) → QuickJS 等待 Promise.all 查询 → 只把风险摘要交回模型
```

**学习目标**：

- 用 `CodeInterpreterMiddleware` 提供的 `eval` 工具，在 QuickJS 中完成确定性过滤与聚合。
- 用 PTC（Programmatic Tool Calling，程序化工具调用）白名单把 `lookup_order` 暴露为 `tools.lookupOrder`，观察批量查询与缺失项处理。
- 比较 `call` / `turn` / `thread` 三种状态保留范围，用 `MemorySaver` + 相同 `thread_id` 观察跨轮变量恢复。
- 观察 `max_ptc_calls` 预算超限与 QuickJS 默认封闭边界（没有 `fetch`、`require`、`process`）。

默认预期：纯内存实验返回 `{ids: ["A-101", "A-102"], totalAmount: 2560}`；PTC 订单实验真实查询 7 次，返回风险订单 `A-104、A-101、A-102、A-105`，总金额 `5320`，缺失 `A-999`。断言失败说明某项实验承诺没满足，不能只凭最终回复“完成”判断。

## 1. 环境与运行模式

需要基础 Python。每份 Notebook 都建立自己的变量；**内核**是执行代码、保存变量的 Python 进程。请从第一格顺序运行，安装与内核选择见 [README](../README.md)。

- Python 3.12；锁定 deepagents 0.7.22、langchain 1.4.3、langchain-core 1.6.6、langgraph 1.2.13、langchain-openai 1.6.7。本章需要共享的 `quickjs` 可选依赖组（`langchain-quickjs==0.3.8`，依赖 `quickjs-rs` 与 `wasmtime`），不会装进其他 Notebook 的基础环境；版本以 [uv.lock](../uv.lock) 为准。先在仓库根目录执行 `uv sync --project notebooks --locked --extra quickjs`。
- 默认 `offline` 使用公共 `ScriptedChatModel` 按预先写好的响应“提出” `eval` 调用，不请求任何模型 API；QuickJS 执行、PTC 桥、工具函数和 `MemorySaver` 都真实运行。它验证机制，不证明真实模型会写出同样的 JavaScript。
- **live 模式当前显式拒绝**：本章五个实验的模型回复仍由脚本模型给出，尚未接入公共 `create_model()` 的真实模型调用。为避免 `--mode live` 被误标为通过，下面第一个代码格检测到 `live` 会直接抛出 `NotImplementedError`，不生成任何通过记录。
- Interpreters 仍是 Beta API，导入和创建中间件时会出现 `LangChainBetaWarning`；下面只隐藏这条已知提示，其他错误照常报告。
- 不需要搜索 Key、Agent Server、数据库或 Docker。订单是内存里的固定教学数据，不代表真实业务库。
- 从仓库根目录的终端执行：`uv run --project notebooks --locked --extra quickjs python -m course_notebooks.run ch15-interpreters`。交互式内核保持 `COURSE_MODE=offline`（默认即 offline）；不要把密钥写入代码格。

### 硅流真实模型（live）

状态：暂不支持（显式拒绝）。当前版本只验证 offline；`--mode live` 会在首个代码格明确失败，不会生成 provider/model 通过记录，待后续补齐真实模型调用后再更新本说明与验证表。


```python
import warnings
from importlib.metadata import version

from deepagents import create_deep_agent
from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain.tools import tool
from langchain_quickjs import CodeInterpreterMiddleware
from langgraph.checkpoint.memory import MemorySaver

from course_notebooks.model_config import selected_mode
from course_notebooks.nbtools import show_runtime, show_text
from course_notebooks.testing import ScriptedChatModel

if selected_mode() == "live":
    raise NotImplementedError(
        "第 15 章当前版本只验证了 offline 模式：尚未接入真实模型调用，已显式拒绝 live 以避免生成误导性的通过记录。"
    )

show_runtime()
print("langchain-quickjs", version("langchain-quickjs"))
warnings.filterwarnings("ignore", message=".*CodeInterpreterMiddleware.*is in beta.*")


def eval_call(code: str, call_id: str) -> AIMessage:
    """让脚本模型提出一次 eval 调用；真正执行 JavaScript 的是 QuickJS。"""
    return AIMessage(
        content="",
        tool_calls=[{"name": "eval", "args": {"code": code}, "id": call_id, "type": "tool_call"}],
    )


def tool_result(result, call_id: str) -> ToolMessage:
    matches = [
        message
        for message in result["messages"]
        if isinstance(message, ToolMessage) and message.tool_call_id == call_id
    ]
    assert len(matches) == 1, f"预期恰好一条 {call_id} 的工具结果，实际 {len(matches)} 条"
    return matches[0]
```

    运行模式： offline （脚本模型）
    Python： 3.12.7 平台： Windows AMD64
    deepagents==0.7.22
    langchain==1.4.3
    langchain-core==1.6.6
    langgraph==1.2.13
    langchain-openai==1.6.7
    langchain-quickjs 0.3.8


## 2. 纯内存解释器：让 eval 做确定性筛选

`create_deep_agent` 会组装 Agent 循环；`CodeInterpreterMiddleware` 向 Agent 增加一个名为 `eval` 的工具。模型不是直接操作 QuickJS，而是像调用其他工具那样，把一段 JavaScript 作为 `eval` 的参数。这里 `mode="call"` 表示每次 `eval` 结束后重置解释器，下一次调用从空环境开始。

本实验里有三个容易混淆的角色：

| 名称 | 在本实验中做什么 | 谁负责 |
|---|---|---|
| 脚本模型 `ScriptedChatModel` | 按预设响应提出 `eval` 工具调用，再给出最终回复 | 我们传入的固定 `AIMessage` 列表 |
| `eval` 工具 | 接收 `code` 参数，把 JavaScript 交给 QuickJS 执行 | `CodeInterpreterMiddleware` |
| QuickJS 解释器 | 真正运行 JavaScript，筛选并计算；最后一条表达式作为结果返回 | `quickjs-rs` / `wasmtime` |

`AIMessage` 表示模型回复，其中 `tool_calls` 列表里的一项就是“工具调用请求”；`ToolMessage` 是工具执行后返回给模型的结果。JavaScript 的最后一条表达式（这里是对象字面量，外面加了括号）就是返回给模型的内容，`console.log` 输出也会被捕获，但更适合调试。

下面把三个实验合在一起：`memory_model` 先提出一次 `eval`，等真实结果回来后再说出最终回复。


```python
MEMORY_JS = """
const orders = [
  { id: "A-100", amount: 320, refunds: 0 },
  { id: "A-101", amount: 1800, refunds: 0 },
  { id: "A-102", amount: 760, refunds: 3 },
];

const risky = orders
  .filter((order) => order.amount >= 1000 || order.refunds >= 2)
  .sort((left, right) => right.amount - left.amount);

({
  ids: risky.map((order) => order.id),
  totalAmount: risky.reduce((sum, order) => sum + order.amount, 0),
});
"""

memory_model = ScriptedChatModel(responses=[
    eval_call(MEMORY_JS, "memory-1"),
    AIMessage(content="高金额或多个退款的订单为 A-101、A-102，总额 2560。"),
])
memory_agent = create_deep_agent(
    model=memory_model,
    system_prompt="Use eval for deterministic filtering and aggregation.",
    middleware=[CodeInterpreterMiddleware(mode="call")],
)
memory_result = memory_agent.invoke({"messages": [HumanMessage(content="筛选高金额或多次退款的订单")]})

for index, message in enumerate(memory_result["messages"], start=1):
    if isinstance(message, AIMessage) and message.tool_calls:
        show_text(f"{index}. 模型提出工具请求：", ", ".join(call["name"] for call in message.tool_calls))
    elif isinstance(message, ToolMessage):
        show_text(f"{index}. eval 返回给模型：", message.content)
    elif isinstance(message, AIMessage):
        show_text(f"{index}. 模型最终回复：", message.content)
    else:
        show_text(f"{index}. {type(message).__name__}：", str(message.content))
```

    
    1. HumanMessage：
    筛选高金额或多次退款的订单
    
    2. 模型提出工具请求：
    eval
    
    3. eval 返回给模型：
    <result>{ids: ["A-101", "A-102"], totalAmount: 2560}</result>
    
    4. 模型最终回复：
    高金额或多个退款的订单为 A-101、A-102，总额 2560。



```python
memory_calls = [call for message in memory_result["messages"] if isinstance(message, AIMessage) for call in message.tool_calls]
memory_returns = [message for message in memory_result["messages"] if isinstance(message, ToolMessage)]

assert [call["name"] for call in memory_calls] == ["eval"]
assert len(memory_returns) == 1
assert memory_returns[0].name == "eval"
assert memory_returns[0].status == "success"
assert memory_returns[0].tool_call_id == memory_calls[0]["id"]
assert memory_returns[0].content == '<result>{ids: ["A-101", "A-102"], totalAmount: 2560}</result>'
assert "refunds" not in memory_returns[0].content
assert memory_result["messages"][-1].content.startswith("高金额或")

show_text("校验通过：", "模型请求 eval，QuickJS 真实执行筛选，模型只收到汇总对象。")
```

    
    校验通过：
    模型请求 eval，QuickJS 真实执行筛选，模型只收到汇总对象。


输出里应该看到三条消息：模型的 `eval` 请求 → `ToolMessage` 返回 `<result>{ids: ["A-101", "A-102"], totalAmount: 2560}</result>` → 模型最终回复。`ToolMessage.status == "success"` 只说明这次 `eval` 调用正常返回，不说明 JavaScript 写得对；模型最终回复是脚本模型预设的文本，也不证明它理解了数据。后面预算实验会看到：即使脚本出错，`eval` 的工具状态仍可能是 `success`，错误写在内容里的 `<error>` 标签中。

## 3. 用 PTC 批量查订单：只把汇总交回模型

真实业务里只有订单号，数据要从工具读取。启用 PTC 后，白名单里的 Agent 工具会以异步函数形式出现在 JavaScript 的 `tools` 命名空间里。函数名从 Python 的 `snake_case` 转成 `camelCase`：`lookup_order` → `tools.lookupOrder`；**参数仍沿用原工具 Schema**，所以还是 `{ order_id: ... }`，不要写成 `orderId`。

`ptc=[lookup_order]` 直接传 `BaseTool` 对象，只把这个工具暴露给 PTC，不注册成普通工具；另一种写法是 `tools=[lookup_order]` 配 `ptc=["lookup_order"]`（按名称从 Agent 工具集中匹配）。两种写法不要混用。PTC 调用不逐次走普通工具调用路径，也不会逐次触发 `interrupt_on` 审批，所以高副作用工具（转账、删除、发信）应保留普通 Tool Calling 加审批。

下面用本地 `ORDERS` 固定数据定义 `lookup_order`，并用 `executions` 记录每次真实调用，方便核对“7 个订单号都查了，但模型只看到一个小对象”。`mode="turn"` 允许同一轮内多次 `eval` 共享变量；`max_ptc_calls=16` 是主动收紧的预算（默认 256），本实验只有 7 次合法查询。


```python
ORDERS = {
    "A-100": {"amount": 320, "refunds": 0},
    "A-101": {"amount": 1800, "refunds": 0},
    "A-102": {"amount": 760, "refunds": 3},
    "A-103": {"amount": 400, "refunds": 0},
    "A-104": {"amount": 2200, "refunds": 1},
    "A-105": {"amount": 560, "refunds": 2},
}


def make_lookup_tool(executions):
    @tool
    def lookup_order(order_id: str) -> dict:
        """Return one order by ID."""
        executions.append(order_id)
        order = ORDERS.get(order_id)
        return {"order_id": order_id, **order} if order else {"order_id": order_id, "error": "not_found"}
    return lookup_order
```


```python
ORDER_JS = """
const ids = ["A-100", "A-101", "A-102", "A-103", "A-104", "A-105", "A-999"];

const rows = await Promise.all(
  ids.map((orderId) => tools.lookupOrder({ order_id: orderId })),
);

const missing = rows
  .filter((row) => row.error === "not_found")
  .map((row) => row.order_id);

const risky = rows
  .filter((row) => !row.error)
  .filter((row) => row.amount >= 1000 || row.refunds >= 2)
  .sort((left, right) => right.amount - left.amount);

({
  riskyIds: risky.map((row) => row.order_id),
  totalAmount: risky.reduce((sum, row) => sum + row.amount, 0),
  missing,
});
"""

order_executions = []
order_lookup = make_lookup_tool(order_executions)
order_model = ScriptedChatModel(responses=[
    eval_call(ORDER_JS, "order-1"),
    AIMessage(content="风险订单：A-104、A-101、A-102、A-105；总额 5320；未找到 A-999。"),
])
order_agent = create_deep_agent(
    model=order_model,
    middleware=[CodeInterpreterMiddleware(ptc=[order_lookup], mode="turn", max_ptc_calls=16)],
)
order_result = order_agent.invoke({"messages": [HumanMessage(content="批量审核 A-100 到 A-105，并加入不存在的 A-999")]})

for index, message in enumerate(order_result["messages"], start=1):
    if isinstance(message, AIMessage) and message.tool_calls:
        show_text(f"{index}. 模型提出工具请求：", ", ".join(call["name"] for call in message.tool_calls))
    elif isinstance(message, ToolMessage):
        show_text(f"{index}. eval 返回给模型：", message.content)
    elif isinstance(message, AIMessage):
        show_text(f"{index}. 模型最终回复：", message.content)
    else:
        show_text(f"{index}. {type(message).__name__}：", str(message.content))

show_text("实际调用了 lookup_order 的次数：", str(len(order_executions)))
```

    
    1. HumanMessage：

    
    批量审核 A-100 到 A-105，并加入不存在的 A-999
    
    2. 模型提出工具请求：
    eval
    
    3. eval 返回给模型：
    <result>{riskyIds: ["A-104", "A-101", "A-102", "A-105"], totalAmount: 5320,
      missing: ["A-999"]}</result>
    
    4. 模型最终回复：
    风险订单：A-104、A-101、A-102、A-105；总额 5320；未找到 A-999。
    
    实际调用了 lookup_order 的次数：
    7



```python
order_calls = [call for message in order_result["messages"] if isinstance(message, AIMessage) for call in message.tool_calls]
order_returns = [message for message in order_result["messages"] if isinstance(message, ToolMessage)]
order_return = tool_result(order_result, "order-1")

assert [call["name"] for call in order_calls] == ["eval"]
assert len(order_returns) == 1 and order_return.name == "eval"
assert len(order_executions) == 7
assert sorted(order_executions) == ["A-100", "A-101", "A-102", "A-103", "A-104", "A-105", "A-999"]
assert order_return.content == (
    '<result>{riskyIds: ["A-104", "A-101", "A-102", "A-105"], totalAmount: 5320, missing: ["A-999"]}</result>'
)
assert "refunds" not in order_return.content
assert order_result["messages"][-1].content.startswith("风险订单：")

show_text("校验通过：", "7 次查询真实发生；模型只收到风险订单、总额和缺失项。")
```

    
    校验通过：
    7 次查询真实发生；模型只收到风险订单、总额和缺失项。


观察输出：真实的 `lookup_order` 被调用了 7 次（`A-999` 返回 `error: "not_found"`，不会让整批失败），但对话里只有一条 `eval` 的 `ToolMessage`，内容就是 `{riskyIds, totalAmount, missing}`。这说明**循环与聚合在 JavaScript 中完成**，中间 7 份完整订单没有回到模型上下文。`executions` 是 Python 工具内部记录，证明工具真的执行了，不是模型说“我查过了”。

## 4. 状态保留范围：call / turn / thread

`CodeInterpreterMiddleware` 的 `mode` 决定 JavaScript 变量能活多久：

| `mode` | 状态范围 | 适合场景 | 风险 |
|---|---|---|---|
| `"call"` | 每次 `eval` 后重置，隔离最强 | 单次无状态计算 | 多次 `eval` 需要重新准备数据 |
| `"turn"` | 当前 Agent turn 内的多次 `eval` 共享 | 一次请求里分步计算 | 下一轮不能复用 |
| `"thread"` | 同一线程跨 Agent turn 保留，靠 Snapshot 恢复 | 分段分析、跨轮累积 | 旧变量可能影响后续请求 |

`"thread"` 模式不需要自己写存储：在 Agent turn 开始时，中间件从 Graph State 恢复最近的解释器 Snapshot，在 turn 结束时保存新 Snapshot。`MemorySaver` 是 LangGraph 的内存 Checkpointer，负责把线程的 Graph State 留在进程内；它只适合本实验，服务重启后要换持久化 Checkpointer。注意 Snapshot 保存的是 QuickJS 虚拟机内存，不是业务数据事务：恢复 JavaScript 变量不会回滚已经发生的数据库写入或外部调用。

下面同一个 `thread_agent` 用相同 `thread_id` 跑两轮：第一轮设置 `counter = 10`，第二轮读取 `counter + 5`。随后换一个新的 `thread_id` 做对照，预期看不到旧变量。


```python
thread_model = ScriptedChatModel(responses=[
    eval_call("var counter = 10; counter;", "thread-1"),
    AIMessage(content="counter 已设为 10。"),
    eval_call("counter + 5;", "thread-2"),
    AIMessage(content="counter + 5 的结果是 15。"),
    eval_call("counter + 5;", "thread-new"),
    AIMessage(content="新线程里没有 counter，读取失败。"),
])
thread_agent = create_deep_agent(
    model=thread_model,
    middleware=[CodeInterpreterMiddleware(mode="thread")],
    checkpointer=MemorySaver(),
)
thread_config = {"configurable": {"thread_id": "order-review-001"}}
isolated_config = {"configurable": {"thread_id": "order-review-002"}}

first_turn = thread_agent.invoke({"messages": [HumanMessage(content="把 counter 设为 10")]}, config=thread_config)
second_turn = thread_agent.invoke({"messages": [HumanMessage(content="读取 counter 并加 5")]}, config=thread_config)
isolated_turn = thread_agent.invoke({"messages": [HumanMessage(content="换一个新线程读取 counter")]}, config=isolated_config)

show_text("第一轮 eval 返回：", tool_result(first_turn, "thread-1").content)
show_text("第二轮 eval 返回（相同 thread_id）：", tool_result(second_turn, "thread-2").content)
show_text("新 thread_id 的 eval 返回：", tool_result(isolated_turn, "thread-new").content)
```

    
    第一轮 eval 返回：
    <result>10</result>
    
    第二轮 eval 返回（相同 thread_id）：
    <result>15</result>
    
    新 thread_id 的 eval 返回：
    <error type="ReferenceError">counter is not defined
        at &lt;eval&gt; (eval_script:1:1)
    </error>



```python
assert tool_result(first_turn, "thread-1").content == "<result>10</result>"
assert tool_result(second_turn, "thread-2").content == "<result>15</result>"
assert tool_result(second_turn, "thread-2").status == "success"
isolated_return = tool_result(isolated_turn, "thread-new")
assert isolated_return.status == "success"
assert '<error type="ReferenceError">' in isolated_return.content
assert "counter is not defined" in isolated_return.content

show_text("校验通过：", "相同 thread_id 跨轮保留 counter；新 thread_id 读不到旧变量。")
```

    
    校验通过：
    相同 thread_id 跨轮保留 counter；新 thread_id 读不到旧变量。


## 5. 预算与默认封闭边界

能循环调用工具，也意味着错误代码会快速放大调用量。`CodeInterpreterMiddleware` 的主要配置：

| 参数 | 默认值 | 作用 |
|---|---:|---|
| `memory_limit` | 64 MB | 每个线程的 QuickJS 堆内存上限 |
| `timeout` | 5 秒 | 每次 `eval` 的 JavaScript 执行预算（不含等待异步宿主工具的时间） |
| `max_result_chars` | 4000 | 截断结果、错误和控制台输出 |
| `max_ptc_calls` | 256 | 每次 `eval` 最多允许的 PTC 调用数 |
| `ptc` | `None` | PTC 工具白名单；省略即关闭 |
| `mode` | `"thread"` | 状态保留范围 |

先检查默认环境：QuickJS 默认只有内存计算能力，没有文件、网络、进程和 Shell。下面让 JavaScript 报告这些全局名字的类型。

再检查预算：设 `max_ptc_calls=2`，但代码循环 3 次调用 `tools.lookupOrder`。预期第三次被预算拦截，返回 `<error type="PTCCallBudgetExceeded">`，并且真实 Python 工具只执行了前两次。


```python
SANDBOX_JS = "({ fetchType: typeof fetch, requireType: typeof require, processType: typeof process, evalType: typeof eval })"
sandbox_model = ScriptedChatModel(responses=[
    eval_call(SANDBOX_JS, "sandbox-1"),
    AIMessage(content="默认环境没有 fetch、require、process。"),
])
sandbox_agent = create_deep_agent(model=sandbox_model, middleware=[CodeInterpreterMiddleware(mode="call")])
sandbox_result = sandbox_agent.invoke({"messages": [HumanMessage(content="检查 JavaScript 全局环境")]})

show_text("QuickJS 返回：", tool_result(sandbox_result, "sandbox-1").content)
```

    
    QuickJS 返回：

    
    <result>{fetchType: "undefined", requireType: "undefined", processType:
      "undefined", evalType: "function"}</result>



```python
sandbox_return = tool_result(sandbox_result, "sandbox-1")
assert sandbox_return.status == "success"
assert sandbox_return.content == (
    '<result>{fetchType: "undefined", requireType: "undefined", processType: "undefined", evalType: "function"}</result>'
)
show_text("校验通过：", "默认 QuickJS 看不到 fetch、require、process；eval 只是普通函数。")
```

    
    校验通过：
    默认 QuickJS 看不到 fetch、require、process；eval 只是普通函数。



```python
BUDGET_JS = """
const rows = [];
for (let i = 0; i < 3; i++) rows.push(await tools.lookupOrder({ order_id: "A-100" }));
rows.length;
"""

budget_executions = []
budget_lookup = make_lookup_tool(budget_executions)
budget_model = ScriptedChatModel(responses=[
    eval_call(BUDGET_JS, "budget-1"),
    AIMessage(content="预算已触发，批次被拦截。"),
])
budget_agent = create_deep_agent(
    model=budget_model,
    middleware=[CodeInterpreterMiddleware(ptc=[budget_lookup], mode="call", max_ptc_calls=2)],
)
budget_result = budget_agent.invoke({"messages": [HumanMessage(content="连续查询三次 A-100")]})

show_text("预算超限时 eval 返回：", tool_result(budget_result, "budget-1").content)
show_text("真实 lookup_order 执行记录：", str(budget_executions))
```

    
    预算超限时 eval 返回：
    <error type="PTCCallBudgetExceeded">PTC call budget exceeded (limit=2,
      attempted=3, function=tools.lookupOrder)</error>
    
    真实 lookup_order 执行记录：
    ['A-100', 'A-100']



```python
budget_return = tool_result(budget_result, "budget-1")
assert budget_return.status == "success"
assert budget_return.content.startswith('<error type="PTCCallBudgetExceeded">')
assert "limit=2" in budget_return.content and "attempted=3" in budget_return.content
assert budget_executions == ["A-100", "A-100"]

show_text("校验通过：", "预算拦下第三次 PTC 调用；真实工具只执行前两次。")
```

    
    校验通过：
    预算拦下第三次 PTC 调用；真实工具只执行前两次。


### PTC 未暴露工具不会产生宿主调用

PTC 白名单只决定 JavaScript 能看到什么：如果 `lookup_order` 只是普通工具或完全没加入 `ptc`，`tools.lookupOrder` 在解释器里就不存在，Python 工具更不会被调用。下面把 `lookup_order` 注册为普通 Agent 工具、只把 `ping` 放进 PTC 白名单，再由 JavaScript 尝试调用 `tools.lookupOrder`。预期 `tools.ping` 是函数、`tools.lookupOrder` 是 `undefined`，捕获到 `TypeError`，而 `lookup_order` 的宿主执行记录保持为空。


```python
@tool
def ping() -> str:
    """Return pong."""
    return "pong"


UNEXPOSED_JS = """
let callError = "none";
try {
  await tools.lookupOrder({ order_id: "A-100" });
} catch (error) {
  callError = error.name + ": " + error.message;
}
({ pingType: typeof tools.ping, lookupType: typeof tools.lookupOrder, callError });
"""

unexposed_executions = []
unexposed_lookup = make_lookup_tool(unexposed_executions)
unexposed_model = ScriptedChatModel(responses=[
    eval_call(UNEXPOSED_JS, "unexposed-1"),
    AIMessage(content="未暴露的工具无法从解释器调用。"),
])
unexposed_agent = create_deep_agent(
    model=unexposed_model,
    tools=[unexposed_lookup, ping],
    middleware=[CodeInterpreterMiddleware(ptc=["ping"], mode="call")],
)
unexposed_result = unexposed_agent.invoke({"messages": [HumanMessage(content="检查未暴露工具是否会执行宿主函数")]})

show_text("eval 返回：", tool_result(unexposed_result, "unexposed-1").content)
show_text("lookup_order 宿主执行记录：", str(unexposed_executions))
```

    
    eval 返回：
    <result>{pingType: "function", lookupType: "undefined", callError:
      "TypeError: not a function"}</result>
    
    lookup_order 宿主执行记录：
    []



```python
unexposed_return = tool_result(unexposed_result, "unexposed-1")
assert unexposed_return.status == "success"
assert 'pingType: "function"' in unexposed_return.content
assert 'lookupType: "undefined"' in unexposed_return.content
assert "TypeError" in unexposed_return.content
assert unexposed_executions == []

show_text("校验通过：", "白名单只暴露 ping；未暴露的 lookupOrder 无法调用，宿主 lookup_order 执行次数为 0。")
```

    
    校验通过：
    白名单只暴露 ping；未暴露的 lookupOrder 无法调用，宿主 lookup_order 执行次数为 0。


注意：预算超限时 `eval` 这个工具调用的 `status` 仍是 `success`——工具本身正常把错误对象返回给了模型，错误写在 `content` 的 `<error type="PTCCallBudgetExceeded">` 里。所以“工具没有抛异常”不代表 JavaScript 执行成功，必须检查返回内容。

安全边界也要说清：QuickJS 默认封闭，但一旦通过 PTC 暴露工具，解释器代码就获得了该工具的真实权限。PTC 白名单不能替代工具内部的鉴权、配额和参数校验；有副作用的高风险操作应保留普通 Tool Calling 与人工审批。WebAssembly + Wasmtime 的隔离也不是完整生产 Sandbox，多租户高风险场景仍需进程或容器隔离。

## 6. 练习：改一个变量再观察

1. 在第 **4** 节把 `CodeInterpreterMiddleware(mode="thread")` 改成 `mode="call"`，其余（`MemorySaver`、相同 `thread_id`、`thread_model`）都不变，从第 4 节第一格重跑。
   - 先预测：第二轮 `counter + 5;` 会得到 `15`、`undefined`，还是 `<error>`？
   - 在校验格看第二轮 `eval` 返回内容：`call` 模式每次 `eval` 后重置解释器，跨轮变量不存在，预期会看到 `<error type="ReferenceError">`。这说明 Checkpointer 保留的是 Graph State，能不能跨轮看到变量取决于解释器的 `mode`。
   - 恢复：把 `mode` 改回 `"thread"`，重启内核从头运行即可。
2. 在第 **5** 节把 `max_ptc_calls=2` 改成 `max_ptc_calls=3`，重跑预算格，观察第三次调用是否还会被拦截；再改成 `max_ptc_calls=1` 对比。
3. 把 PTC 的 `ptc=[order_lookup]` 换成 `ptc=[]`，重跑第 3 节，观察模型写出的 `tools.lookupOrder` 会得到什么错误（预期是 `TypeError`，因为 `tools` 命名空间没有暴露它）。

## 7. 边界、排错与清理

| 现象 | 首先检查 | 处理方式 |
|---|---|---|
| Agent 从不调用 `eval` | 模型是否支持 Tool Calling；任务是否真的需要批处理 | 换支持工具的模型，并在提示中明确要求用 `eval` 完成循环或聚合 |
| JavaScript 里没有目标工具 | `ptc` 传的是名称还是 `BaseTool` 对象；名称是否匹配 | 对象直接放进 `ptc` 列表；名称形式要与 Agent 的 `tools` 匹配 |
| 提示 `tools.lookup_order` 不存在 | 是否用了转换后的 `camelCase` 函数名 | 改成 `tools.lookupOrder` |
| 工具输入校验失败 | 参数对象是否仍按 Python Tool Schema 命名 | 保留 `order_id`，不要改成 `orderId` |
| 批处理跑到一半停止 | 是否触发 `timeout` 或 `max_ptc_calls` | 缩小批次，检查循环终止条件，按合法上限调整预算 |
| 最终结果缺少后半段 | 是否触发 `max_result_chars` | 在 JavaScript 里先筛选、计数或分组，再返回最小结果 |
| 跨轮状态丢失或恢复失败 | `mode`、`thread_id`、快照大小和运行时版本 | 复用线程配置，核对快照上限与运行时版本 |
| 恢复旧快照后外部数据没回滚 | 是否把 Snapshot 当成事务 | 为有副作用工具设计幂等键、补偿或真正的事务 |

小结：解释器把循环、分支和聚合留在 JavaScript 中，模型只接收整理后的结果；PTC 白名单决定 JavaScript 能调用哪些工具；`mode` 决定变量活多久；预算和隔离边界限制代码能造成多大影响。下一章的 Dynamic Subagents 继续使用同一个 QuickJS 运行时，把 `tools.*` 扩展为子 Agent 的 `task()`。

本实验只在内存里操作固定数据，不创建文件、进程或外部服务；`MemorySaver` 随内核结束释放。offline 通过不代表真实模型会写出同样的 JavaScript；live 时模型措辞与代码写法可以变化，仍以工具调用、状态变化和返回对象作为验证依据。
