> 本次执行模式：**offline**。源码指纹：`561cd2d7c4c5`。

# 第 16 章实验：并行核对三份活动通知

主办方定的是下午两点开场，免费入场。海报和邮件却都写成了两点半，活动网页上还标着 20 元的票价。

沿用[第 16 章第 3.2 节](../../content/ch16-dynamic-subagents.md)的办法来校对这三份通知。先让三个子 Agent 各读一份，把里面的时间、地点和票价摘出来。再把重复的条目合并，按顺序选出几条，对照主办方的定稿。

第一轮只允许复核两条。海报和邮件上那处相同的错误会占掉几个名额？

第一轮应该能看到三次摘录和两次复核都已完成。只要有一个任务缺少完成记录，即使汇总看起来正确，也不能确认整轮已经完成。

## 1. 活动通知和主办方定稿

按[运行说明](../README.md)准备 Python 3.12 环境，选好内核（执行各个代码格的 Python 进程）后，从第一格往下运行。默认的 `offline` 模式不需要 API Key。模型的回复事先写好，读文件、执行 JavaScript 和调用子 Agent 都在本地实际完成。

请先在仓库根目录运行 `uv sync --project notebooks --locked --extra quickjs`。正文讲解接口时用的是 deepagents 0.7.8。这里和其他 Notebook 共用一份依赖锁，下面会打印本次运行的版本。

### 硅流真实模型（live）

真实模型待验证，下面的运行记录来自离线实验。

如需试用真实模型，先按[模型配置说明](../README.md#live-models)在本地 `.env` 中填写 `SILICONFLOW_API_KEY` 和完整的 `MODEL_NAME`。然后在仓库根目录执行以下命令。只填写密钥不会自动切换模式。

```bash
uv run --project notebooks --locked --extra quickjs python -m course_notebooks.run ch16-dynamic-subagents \
  --mode live --output-dir artifacts/notebooks-live
```

模型需要支持工具调用和结构化输出。按默认参数跑完两轮，共会启动 11 次子 Agent。一次子任务可能多次请求模型，费用按服务商的规则计算。

切换到 live 后，读通知和核对定稿的工作交给真实模型。主 Agent 仍按脚本调用解释器，执行下文给出的 JavaScript，方便比较复核上限不同时的结果。本例没有测试模型自行编写工作流的能力。


```python
import json
import warnings
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from course_notebooks.nbtools import show_runtime

show_runtime()
print("langchain-quickjs", version("langchain-quickjs"))

notices = {
    "poster.txt": "start=14:30\nroom=A201",
    "mail.txt": "start=14:30",
    "web.txt": "fee=20",
}
approved = {"start": "14:00", "room": "A201", "fee": "0"}
for name, text in notices.items():
    print(name, text.splitlines())
print("主办方定稿", approved)
```

    运行模式： offline （脚本模型）
    Python： 3.12.16 平台： Darwin arm64
    deepagents==0.7.22
    langchain==1.4.3
    langchain-core==1.6.6
    langgraph==1.2.13
    langchain-openai==1.6.7
    langchain-quickjs 0.3.8
    poster.txt ['start=14:30', 'room=A201']
    mail.txt ['start=14:30']
    web.txt ['fee=20']
    主办方定稿 {'start': '14:00', 'room': 'A201', 'fee': '0'}


海报上有两行，邮件和网页各有一行。去掉重复的 `start=14:30`，四行就剩下三条。这里用整行文字作为每条信息的标识。假如邮件里写的是 `start=15:00`，即使同样说的是开场时间，也得分开查。

## 2. 把摘录和复核分给两个角色

每次运行时，程序会在临时目录里写入三份通知，运行结束后自动清理。

`reviewer` 只拿到文件名。它得先调用 `read_notice`，才能看到这份通知写了什么。给 Python 函数加上 `@tool`，就可以把它作为工具交给 Agent 使用。这里多记一件事。假如负责邮件的成员误读了海报，事后只查文件清单，未必能看出来。工具会从 `ToolRuntime` 里取出当前子任务的消息，核对分派给它的文件名。这个参数由框架传入，模型只需填写 `name`。

`verifier` 拿到一行原文和主办方的定稿。这里容易把 `confirmed` 理解反。它指的是“确认这条信息有误”，所以开场时间应当返回 `true`，写对了的房间号应当返回 `false`。


```python
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import HumanMessage


def make_reader(folder, reads):
    @tool
    def read_notice(name: str, runtime: ToolRuntime) -> str:
        """读取分派给本次任务的活动通知，保留原文和换行。"""
        # 子 Agent 收到的任务说明放在 HumanMessage 里。
        messages = runtime.state["messages"]
        assignment = next(m.content for m in messages if isinstance(m, HumanMessage))
        if name not in notices or name != json.loads(assignment):
            raise ValueError("文件名和本次任务不符")
        text = (folder / name).read_text(encoding="utf-8")
        reads.append(name)
        return text

    return read_notice
```

## 3. 并行读取，按文件顺序去重

三个文件可以同时读，但每次读完的先后顺序可能不同。我们希望每次运行时，复核员拿到的前两条信息都一样。

第一处 `Promise.all` 会等三份摘录都返回，再按文件传入的顺序排列结果。因此，海报上的时间和房间号始终排在前面。接着，`Set` 保留每行原文第一次出现的位置，`slice(0, limit)` 取出这一轮要复核的条目。第二处 `Promise.all` 把它们并行交给复核员。

代码里每调用一次 `task()`，就会启动一个子 Agent。读这两处调用时，可以对照看三个参数。

| 参数 | 摘录 | 复核 |
| --- | --- | --- |
| `subagentType` 选择角色 | `reviewer` | `verifier` |
| `description` 交代本次任务 | 一份通知的文件名 | 一行待核对的原文 |
| `responseSchema` 约定返回格式 | 字符串列表 `lines` | 布尔值 `confirmed` |

本例把整行原文当作稳定 ID。把 `start=14:30`、`room=A201`、`fee=20` 分别记作 A、B、C，三个文件依次给出 A/B、A、C。两处 A 只占一个名额。同一字段若写了不同的值，就保留两条，避免漏掉矛盾。

返回值中还保留了每个文件各自的摘录 `byFile`。即使某行抄错后恰好和另一行重复，也能查出错在哪份文件。

还要注意，字符串 `"false"` 在 JavaScript 的条件判断里会被当成真值。因此，即使已经约定了返回格式，汇总前也要检查 `confirmed` 确实是布尔值。

这一格只保存代码。到第 5 节运行主 Agent 时，QuickJS 才会执行它。


```python
workflow = """
const reports = await Promise.all(files.map(file => task({
  subagentType: "reviewer",
  description: JSON.stringify(file),
  responseSchema: {
    title: "Findings", type: "object",
    properties: { lines: { type: "array", items: { type: "string" } } },
    required: ["lines"], additionalProperties: false
  }
})));

const lines = reports.flatMap(report => report.lines);
const unique = [...new Set(lines)];
const batch = unique.slice(0, limit);
const verdicts = await Promise.all(batch.map(line => task({
  subagentType: "verifier",
  description: JSON.stringify(line),
  responseSchema: {
    title: "Verdict", type: "object",
    properties: { confirmed: { type: "boolean" } },
    required: ["confirmed"], additionalProperties: false
  }
})));

if (verdicts.some(v => typeof v?.confirmed !== "boolean")) {
  throw new Error("confirmed 必须是布尔值");
}
JSON.stringify({
  byFile: Object.fromEntries(files.map((file, i) => [file, reports[i].lines])),
  found: lines.length,
  confirmed: batch.filter((line, i) => verdicts[i].confirmed),
  rejected: batch.filter((line, i) => !verdicts[i].confirmed),
  unreviewed: unique.slice(limit)
})
"""
```

## 4. 离线时，模型怎样回应工具调用

以读海报为例，`review` 第一次被调用时，最后一条消息是用 JSON 编码的文件名 `poster.txt`。它返回一条 `AIMessage`，请框架调用读文件工具。等框架把文件内容放进 `ToolMessage` 送回来，`review` 才能把两行原文交给下一步。

复核用的 `verify` 更简单。它把 `start=14:30` 拆成两部分，用 `start` 查到定稿里的 `14:00`，再比较两个时间。

前面定义的两种返回格式，在离线模式下分别对应 `Findings` 和 `Verdict` 两个结构化输出工具。每个子 Agent 都根据自己收到的消息决定下一步，不依赖其他子任务的完成顺序。


```python
from langchain_core.messages import AIMessage, ToolMessage
from course_notebooks.model_config import create_model
from course_notebooks.testing import ScriptedChatModel


def request(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def review(messages, tool_names):
    last = messages[-1]
    if isinstance(last, ToolMessage):
        assert last.name == "read_notice" and last.status == "success"
        return request("Findings", {"lines": last.content.splitlines()}, "report")
    return request("read_notice", {"name": json.loads(last.content)}, "read")


def verify(messages, tool_names):
    field, value = json.loads(messages[-1].content).split("=", 1)
    return request("Verdict", {"confirmed": value != approved[field]}, "verdict")
```

现在把这两个角色交给主 Agent。每次运行都会重新创建模型和解释器。`create_model` 按运行模式选择子 Agent 使用的模型。

主 Agent 先请求 `eval` 执行第 3 节的代码，随后按脚本回复“本轮结束”。要知道到底查出了什么，得看 `eval` 返回的那条工具消息。

`CodeInterpreterMiddleware` 仍处于 Beta 阶段。创建解释器时仅略去这条已知提示，避免导出的阅读版包含本机临时路径。


```python
from deepagents import create_deep_agent
from langchain_quickjs import CodeInterpreterMiddleware


def make_agent(reader, limit, batch_id):
    members = [
        {
            "name": "reviewer", "description": "逐行读取一份通知",
            "system_prompt": "输入是 JSON 字符串形式的文件名。调用 read_notice 一次，"
                             "把每一行原样、按顺序放入 lines，保留重复行。",
            "model": create_model(ScriptedChatModel(responder=review)),
            "tools": [reader],
        },
        {
            "name": "verifier", "description": "对照主办方定稿核实一条信息",
            "system_prompt": "输入是 JSON 字符串，内容为 字段=值。只有与定稿不一致时，"
                             f"confirmed 才为 true。定稿为 {json.dumps(approved)}",
            "model": create_model(ScriptedChatModel(responder=verify)),
            "tools": [],
        },
    ]
    code = f"const files = {json.dumps(list(notices))}, limit = {limit};\n" + workflow
    parent = ScriptedChatModel(responses=[
        request("eval", {"code": code}, batch_id),
        AIMessage(content="本轮结束。"),
    ])
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="The class `CodeInterpreterMiddleware` is in beta")
        interpreter = CodeInterpreterMiddleware(mode="turn")
    return create_deep_agent(model=parent, subagents=members, middleware=[interpreter])
```

## 5. 第一轮为什么没查出票价有误？

活动免费，网页上却写着 20 元。第一轮核对下来，错误清单里只有开场时间。

单看这份清单，很难判断是漏读了网页，还是读到了票价却没轮到复核。这次把 `limit` 设为 `2`。先在“已读取的文件”里找 `web.txt`，再看两条 `verifier` 记录里有没有 `fee=20`。

`limit` 是应用层的复核预算，只管选几条给复核员。上限为 2 时，三次摘录加两次复核，共调度 5 次 `task()`。上限为 3 时，共调度 6 次。解释器的 `max_ptc_calls` 限制一次 `eval` 中通过 `tools.*` 发起的工具调用（PTC）。这里的 `task()` 和子 Agent 内部的读文件操作都不占这个额度。

每个子任务开始时，框架会记下编号、角色和输入。任务结束时，框架用同一个编号报告结果。下面的 `show_tasks` 按编号把这两条记录放在一起，方便查看。


```python
def show_tasks(events):
    starts = {e["id"]: e for e in events if e["phase"] == "start"}
    for event in events:
        if event["phase"] != "start":
            assert event["id"] in starts, "找不到对应的开始记录"
            task = starts[event["id"]]
            print(task["id"][-8:], task["subagent_type"], task["description"], event["phase"])
```

下面用 `async def` 定义 `run_batch`，执行这一格只会定义函数。到下一格执行 `await run_batch(2)` 时，主 Agent 才会调用解释器。运行期间，`async for` 每收到一条消息就处理一条。

`show_tasks` 输出的最后一列是子任务的状态。看到 `error` 时，可以直接在同一行找到出错的角色和输入。


```python
async def run_batch(limit):
    if type(limit) is not int or limit < 0:
        raise ValueError("复核上限应为非负整数")
    batch_id = uuid4().hex
    reads, events = [], []
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        for name, text in notices.items():
            (folder / name).write_text(text, encoding="utf-8")
        agent = make_agent(make_reader(folder, reads), limit, batch_id)
        inputs = {"messages": [{"role": "user", "content": "按工作流核对活动通知。"}]}
        async for kind, data in agent.astream(inputs, stream_mode=["custom", "values"]):
            # 每个子任务开始、完成或出错时，框架都会发出事件。
            if kind == "custom" and data.get("type") == "subagent":
                events.append(data)
            # 每次状态更新都会带上主 Agent 的消息，这里只留最后一份。
            if kind == "values":
                messages = data["messages"]

    calls = []
    for message in messages:
        if isinstance(message, AIMessage):
            calls.extend(message.tool_calls)
    assert [(c["name"], c["id"]) for c in calls] == [("eval", batch_id)]
    reply, = [m for m in messages if isinstance(m, ToolMessage)]
    assert reply.name == "eval" and reply.tool_call_id == batch_id
    print("已读取的文件", sorted(reads))
    print("主调用", calls[0]["name"], batch_id[:8], "工具状态", reply.status)
    show_tasks(events)
    if any(e["phase"] == "error" for e in events):
        raise RuntimeError("本轮有子任务出错，请查看上方的 error 记录")
    # 解释器报错时也可能收到工具消息，必须检查返回的内容。
    if reply.status != "success" or not reply.content.startswith("<result>"):
        raise RuntimeError("解释器未返回有效结果，请检查工具调用和模型配置")
    assert reply.content.endswith("</result>")
    assert sorted(reads) == sorted(notices), "文件漏读或重复读取"
    payload = reply.content.removeprefix("<result>").removesuffix("</result>")
    return batch_id, events, json.loads(payload)
```


```python
batch_id, events, result = await run_batch(2)
print("找到的原文总数", result["found"])
print("确认有误", result["confirmed"])
print("核对无误", result["rejected"])
print("尚未复核", result["unreviewed"])
```

    已读取的文件 ['mail.txt', 'poster.txt', 'web.txt']
    主调用 eval 183accfe 工具状态 success
    4024dced reviewer "poster.txt" complete
    3c182efe reviewer "mail.txt" complete
    a70ba22b reviewer "web.txt" complete
    217b1350 verifier "start=14:30" complete
    9bb5de68 verifier "room=A201" complete
    找到的原文总数 4
    确认有误 ['start=14:30']
    核对无误 ['room=A201']
    尚未复核 ['fee=20']


第一行列出的三个文件里有 `web.txt`。再看两条 `verifier` 记录，复核员收到的是 `start=14:30` 和 `room=A201`。票价排在第三位，所以留在“尚未复核”一栏。即使网页最先读完，结果也一样。

还有一种错误，单看汇总很难发现。假设邮件里的时间被误抄成了海报上的房间号，四行原文去重后仍然是同样的三条。为此，下面的检查会把每份摘录和对应的文件逐行比较。

每轮的 `eval` 请求都有自己的编号。核对时先确认所有事件都来自这轮请求，再看每个子任务的开始和结束是否成对。输出里只显示编号的一部分，检查时用的是完整编号。


```python
def check_run(batch_id, events, result, limit):
    import json

    started = {}
    done = set()
    for event in events:
        assert event["eval_id"] == batch_id, "混入另一轮调度"
        call_id = event["id"]
        if event["phase"] == "start":
            assert call_id not in started, "同一任务重复开始"
            started[call_id] = (event["subagent_type"], json.loads(event["description"]))
        else:
            assert event["phase"] == "complete", "子任务出错"
            assert call_id in started and call_id not in done, "结束事件无法配对"
            done.add(call_id)
    assert done == set(started), "缺少子任务的完成记录"

    # 从最初的三份材料人工列出答案，与解释器的返回值分开核对。
    unique = ["start=14:30", "room=A201", "fee=20"]
    checked = unique[:limit]
    expected = [("reviewer", name) for name in ("poster.txt", "mail.txt", "web.txt")]
    expected += [("verifier", line) for line in checked]
    assert sorted(started.values()) == sorted(expected), "核对文件名和复核请求"
    expected_lines = {name: text.splitlines() for name, text in notices.items()}
    assert result["byFile"] == expected_lines, "逐份核对摘录和原文"
    assert result["found"] == 4
    assert result["confirmed"] == [item for item in checked if item != "room=A201"]
    assert result["rejected"] == [item for item in checked if item == "room=A201"]
    assert result["unreviewed"] == unique[limit:]
```


```python
check_run(batch_id, events, result, 2)
print("三份通知均已读取，两条不同的信息经过复核。")
```

    三份通知均已读取，两条不同的信息经过复核。


## 6. 多复核一条

保留原来的三份通知，只把 `limit` 从 2 改成 3。对照上一次的输出，看看票价这一行去了哪里。


```python
limit = 3
more_id, more_events, more = await run_batch(limit)
check_run(more_id, more_events, more, limit)
print("确认有误", more["confirmed"])
print("核对无误", more["rejected"])
print("尚未复核", more["unreviewed"])
```

    已读取的文件 ['mail.txt', 'poster.txt', 'web.txt']
    主调用 eval ff81a42a 工具状态 success
    e6e8227a reviewer "poster.txt" complete
    336b1346 reviewer "web.txt" complete
    5f3df249 reviewer "mail.txt" complete
    0105297f verifier "start=14:30" complete
    572772f6 verifier "room=A201" complete
    eb44578d verifier "fee=20" complete
    确认有误 ['start=14:30', 'fee=20']
    核对无误 ['room=A201']
    尚未复核 []


现在“确认有误”一栏多了 `fee=20`。两轮读到的通知完全一样，第二轮多做了一次复核，才查出了网页上的错误。

你也可以把上一格的 `limit` 改成 `1` 再运行。“确认有误”里应该只剩开场时间，房间号和票价都列在“尚未复核”里。试完后把它改回 `3`。

还有一种情况值得检查。假设汇总结果看起来完全正确，日志里却少了最后一条完成记录，还能确认这一批任务都完成了吗？下面沿用第一轮的结果，用 `events[:-1]` 取出除最后一条以外的事件再检查，不会再次调用模型。


```python
# 模拟日志丢失一条完成事件，保留看起来正确的汇总。
try:
    check_run(batch_id, events[:-1], result, 2)
except AssertionError as error:
    print("这份日志不完整，原因是", error)
else:
    raise AssertionError("缺失完成事件却通过了检查")
```

    这份日志不完整，原因是 缺少子任务的完成记录


少一条记录不能说明任务失败。第一轮的任务已经完成，切片也没有改动原来的 `events`。这次检查指出的是，单凭删减后的日志无法证实所有任务都已完成。

## 如果结果和预期不同

缺少 `langchain_quickjs` 时，先核对开头打印的 Python 和依赖版本。在仓库根目录运行 `uv sync --project notebooks --locked --extra quickjs`，然后选择 `notebooks/.venv` 对应的内核。

如果本轮出现 `error`，先看同一行的角色和输入。需要查看事件原文时，可以在成功运行后新建一个代码格，输入 `events` 查看第一轮，或输入 `more_events` 查看第二轮。运行中途报错时，这个变量可能还保留着上一次的结果。切换到真实模型后，还要留意它是否跳过了读文件这一步，或者在摘录时改写了原文。

本例的三份通知都按固定格式填写，逐行去重就够用了。实际审稿中，“下午两点”和“14:00”可能说的是同一件事，按原文比较会把它们保留为两条。遇到这种情况，可以先统一时间格式，同时保留两处原文和出处，方便复核。

<style>
body.jp-Notebook .jp-InputArea-editor pre { overflow-x: auto; }
</style>
