> 本次执行模式：**offline**。源码指纹：`6158a8c82269`。

# 第 16 章实验：并行核对三份活动通知

主办方定的是下午两点开场，免费入场。海报和邮件却都写成了两点半，活动网页上还标着 20 元的票价。

沿用[第 16 章第 3.2 节](../../content/ch16-dynamic-subagents.md)的办法来校对这三份通知。先让三个子 Agent 各读一份，把里面的时间、地点和票价摘出来。再把重复的条目合并，按顺序选出几条，对照主办方的定稿。

第一轮只允许复核两条。海报和邮件上那处相同的错误会占掉几个名额？

## 1. 活动通知和主办方定稿

按[运行说明](../README.md)准备 Python 3.12 环境，从第一格往下运行即可。默认的 `offline` 模式不需要 API Key。模型的回复事先写好，读文件、执行 JavaScript 和调用子 Agent 都在本地实际完成。

正文讲解接口时用的是 deepagents 0.7.8。这里和其他 Notebook 共用一份依赖锁，下面会打印本次运行的版本。

### 硅流真实模型（live）

真实模型待验证，下面的运行记录来自离线实验。

如需试用真实模型，按[模型配置说明](../README.md#live-models)填写 `SILICONFLOW_API_KEY` 和完整的 `MODEL_NAME`，设置 `COURSE_MODE=live` 后重启内核。模型需要支持工具调用和结构化输出。按默认参数跑完两轮，共会启动 11 次子 Agent，每次可能请求模型多次，请留意费用。

切换到 live 后，读通知和核对定稿的工作交给真实模型。主 Agent 仍然执行下文给出的 JavaScript，方便比较复核上限不同时的结果。本例没有测试模型自行编写工作流的能力。


```python
import json
import warnings
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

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
    langchain-quickjs 0.3.5
    poster.txt ['start=14:30', 'room=A201']
    mail.txt ['start=14:30']
    web.txt ['fee=20']
    主办方定稿 {'start': '14:00', 'room': 'A201', 'fee': '0'}


海报上有两行，邮件和网页各有一行。去掉重复的 `start=14:30`，四行就剩下三条。这里用整行文字作为每条信息的标识。假如邮件里写的是 `start=15:00`，即使同样说的是开场时间，也得分开查。

## 2. 把摘录和复核分给两个角色

每次运行时，程序会在临时目录里写入三份通知，运行结束后自动清理。

`reviewer` 只拿到文件名。它得先调用 `read_notice`，才能看到这份通知写了什么。给 Python 函数加上 `@tool`，就可以把它作为工具交给 Agent 使用。每读完一份，函数都会把文件名记在 `reads` 里。

`verifier` 拿到一行原文和主办方的定稿。这里容易把 `confirmed` 理解反。它指的是“确认这条信息有误”，所以开场时间应当返回 `true`，写对了的房间号应当返回 `false`。


```python
from langchain_core.tools import tool


def make_reader(folder, reads):
    @tool
    def read_notice(name: str) -> str:
        """按文件名读取一份活动通知，保留原文和换行。"""
        if name not in notices:
            raise ValueError("没有这份通知")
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

JSON.stringify({
  found: lines.length,
  confirmed: batch.filter((line, i) => verdicts[i].confirmed),
  rejected: batch.filter((line, i) => !verdicts[i].confirmed),
  unreviewed: unique.slice(limit)
})
"""
```

## 4. 离线时，模型怎样回应工具调用

以读海报为例，`review` 第一次收到的消息里只有文件名 `poster.txt`。它返回一条 `AIMessage`，请框架调用读文件工具。等框架把文件内容放进 `ToolMessage` 送回来，`review` 才能把两行原文交给下一步。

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


def make_agent(reader, limit):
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
        request("eval", {"code": code}, "batch"),
        AIMessage(content="本轮结束。"),
    ])
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="The class `CodeInterpreterMiddleware` is in beta")
        interpreter = CodeInterpreterMiddleware(mode="turn")
    return create_deep_agent(model=parent, subagents=members, middleware=[interpreter])
```

## 5. 第一轮为什么没查出票价有误？

活动免费，网页上却写着 20 元。第一轮核对下来，错误清单里只有开场时间。

单看这份清单，很难判断是漏读了网页，还是读到了票价却没轮到复核。把 `limit` 设为 `2` 跑一次。先在“已读取的文件”里找 `web.txt`，再看复核员收到的两条原文里有没有 `fee=20`。


```python
async def run_batch(limit):
    if type(limit) is not int or limit < 0:
        raise ValueError("复核上限应为非负整数")
    reads, events = [], []
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        for name, text in notices.items():
            (folder / name).write_text(text, encoding="utf-8")
        agent = make_agent(make_reader(folder, reads), limit)
        inputs = {"messages": [{"role": "user", "content": "按工作流核对活动通知。"}]}
        async for kind, data in agent.astream(inputs, stream_mode=["custom", "values"]):
            # 每个子任务开始、完成或出错时，框架都会发出事件。
            if kind == "custom" and data.get("type") == "subagent":
                events.append(data)
            # 每次状态更新都会带上主 Agent 的消息，这里只留最后一份。
            if kind == "values":
                messages = data["messages"]

    assert sorted(reads) == sorted(notices), "文件漏读或重复读取"
    print("已读取的文件", sorted(reads))
    calls = [call for m in messages if isinstance(m, AIMessage) for call in m.tool_calls]
    assert [(c["name"], c["id"]) for c in calls] == [("eval", "batch")]
    reply, = [m for m in messages if isinstance(m, ToolMessage)]
    assert reply.name == "eval" and reply.tool_call_id == "batch"
    assert reply.status == "success", reply.content
    # 当前 QuickJS 版本用 <result> 包裹最后一个表达式的值。
    assert reply.content.startswith("<result>") and reply.content.endswith("</result>")
    payload = reply.content.removeprefix("<result>").removesuffix("</result>")
    result = json.loads(payload)
    return events, result
```


```python
events, result = await run_batch(2)
for event in events:
    if event["phase"] == "start":
        print(event["subagent_type"], "收到", event["description"])
print("找到的原文总数", result["found"])
print("确认有误", result["confirmed"])
print("核对无误", result["rejected"])
print("尚未复核", result["unreviewed"])
```

    已读取的文件 ['mail.txt', 'poster.txt', 'web.txt']
    reviewer 收到 "poster.txt"
    reviewer 收到 "mail.txt"
    reviewer 收到 "web.txt"
    verifier 收到 "start=14:30"
    verifier 收到 "room=A201"
    找到的原文总数 4
    确认有误 ['start=14:30']
    核对无误 ['room=A201']
    尚未复核 ['fee=20']


网页读到了。复核员收到的却是 `start=14:30` 和 `room=A201`。票价排在第三位，因而留在“尚未复核”一栏。即使网页最先读完，结果也一样，因为第 3 节的代码按文件传入的顺序安排复核。

再看一个容易忽略的细节。假如海报读了两次，网页一次也没读，总次数仍然是三次。所以 `run_batch` 会核对实际读过的文件名，下面的 `check_run` 还会用任务编号把开始和结束事件一一配对，检查每个角色接到的内容。


```python
def check_run(events, result, limit):
    import json

    started = {}
    done = set()
    for event in events:
        assert event["eval_id"] == "batch", "混入另一轮调度"
        call_id = event["id"]
        if event["phase"] == "start":
            assert call_id not in started, "同一任务重复开始"
            started[call_id] = (event["subagent_type"], json.loads(event["description"]))
        else:
            assert event["phase"] == "complete", "子任务出错"
            assert call_id in started and call_id not in done, "结束事件无法配对"
            done.add(call_id)
    assert done == set(started), "有任务尚未完成"

    # 从最初的三份材料人工列出答案，与解释器的返回值分开核对。
    unique = ["start=14:30", "room=A201", "fee=20"]
    checked = unique[:limit]
    expected = [("reviewer", name) for name in ("poster.txt", "mail.txt", "web.txt")]
    expected += [("verifier", line) for line in checked]
    assert sorted(started.values()) == sorted(expected), "核对文件名和复核请求"
    assert result["found"] == 4
    assert result["confirmed"] == [item for item in checked if item != "room=A201"]
    assert result["rejected"] == [item for item in checked if item == "room=A201"]
    assert result["unreviewed"] == unique[limit:]
```


```python
check_run(events, result, 2)
print("三份通知均已读取，两条不同的信息经过复核。")
```

    三份通知均已读取，两条不同的信息经过复核。


## 6. 多复核一条

保留原来的三份通知，只把 `limit` 从 2 改成 3。对照上一次的输出，看看票价这一行去了哪里。


```python
limit = 3
more_events, more = await run_batch(limit)
check_run(more_events, more, limit)
print("确认有误", more["confirmed"])
print("核对无误", more["rejected"])
print("尚未复核", more["unreviewed"])
```

    已读取的文件 ['mail.txt', 'poster.txt', 'web.txt']
    确认有误 ['start=14:30', 'fee=20']
    核对无误 ['room=A201']
    尚未复核 []


现在“确认有误”一栏多了 `fee=20`。两轮读到的通知完全一样，第二轮多做了一次复核，才查出了网页上的错误。

你也可以把上一格的 `limit` 改成 `1` 再运行。开场时间仍会报错，房间号和票价都应该列在“尚未复核”里。试完后把它改回 `3`。

还有一种情况值得检查。假设汇总结果看起来完全正确，日志里却少了最后一条完成记录，还能确认这一批任务都完成了吗？下面沿用第一轮的结果，删掉一条事件再检查，不会再次调用模型。


```python
# 模拟日志丢失一条完成事件，保留看起来正确的汇总。
try:
    check_run(events[:-1], result, 2)
except AssertionError as error:
    print("不能确认整批完成，原因是", error)
else:
    raise AssertionError("缺失完成事件却通过了检查")
```

    不能确认整批完成，原因是 有任务尚未完成


## 如果结果和预期不同

缺少 `langchain_quickjs` 时，先核对开头打印的 Python 和依赖版本。在仓库根目录运行 `uv sync --project notebooks --locked`，然后选择 `notebooks/.venv` 对应的内核。

如果某条信息没出现在结果里，先查 `start` 事件里的文件名或原文，再用同一条 `id` 找对应的 `complete` 或 `error`。切换到真实模型后，还要留意它是否跳过了读文件这一步，或者在摘录时改写了原文。

本例的三份通知都按固定格式填写，逐行去重就够用了。实际审稿中，“下午两点”和“14:00”可能说的是同一件事，按原文比较会把它们保留为两条。遇到这种情况，可以先统一时间格式，同时保留两处原文和出处，方便复核。

<style>
body.jp-Notebook .jp-InputArea-editor pre { overflow-x: auto; }
</style>
