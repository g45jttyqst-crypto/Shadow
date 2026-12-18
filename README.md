# Shadow 影子 · 科研工作助手

**昨天读完了论文草稿，今天还要逐条核对引用。隔了一个周末，怎样知道该从哪一步接着做？**

Shadow 把研究者的工作记录整理成带出处的任务清单。你可以在清单上勾选完成的步骤。Shadow 再读这份清单时，会把已经完成的工作和还需要确认的步骤分别列出来。

*Shadow turns research notes into checklists, links suggestions to their sources, and tracks progress across sessions.*

## 看一个例子

研究者在工作记录中写下这样一句话。

> 研究草稿需要核对参考文献。

下面是[离线演示](demo.py)生成的计划节选。演示模拟研究者勾选第一项，再读回修改后的清单。

- [x] 阅读草稿并记录待核对引用
- [ ] 核对原文并保留出处

| Shadow 读到的进度 | 研究者接下来可以做什么 |
| --- | --- |
| 第一步显示「动作已完成」 | 直接从整理好的引用问题清单接着做。 |
| 第二步显示「完成状态未确认」 | 逐条打开原文，核对论点，记录页码和出处。 |

这样，即使两项工作都叫“核对草稿”，研究者也能看出上次停在了哪里。每条建议附有来源提示，方便回到原记录核实。

## 哪些事可以交给 AI 做？

配置执行工具后，Shadow 可以把部分工作交给不同的 AI 助手。例如，研究者可以指定一版稿件，让助手把审阅意见另存成文件，再由研究者验收。

**普通清单上的勾选只记录进度。** 要让助手执行任务，需要另填授权卡，确认输入文件、预期成果和单次授权。Shadow 最早在次日检查时派发任务。若文件已经换版，任务会暂停，等研究者重新确认。

## 在本机试一次

在 macOS 上安装 Python 3，下载并解压仓库，在含有 `demo.py` 的文件夹里打开终端，执行下面这一行。

```bash
python3 demo.py
```

终端会显示上面的两步计划。看到末尾的「动作已完成」「完成状态未确认」和「演示通过」，就说明程序成功读回了进度。演示使用虚构记录和预设的 AI 回复，运行结束后自动清理临时文件。全程离线，无需 API 密钥。

*Run `python3 demo.py` on macOS. The offline demo uses a simulated model response, checks off one of two steps and reads back the plan. Expect one completed step and one unconfirmed step.*

## 系统如何工作

下图展示完整工作流程。示例配置默认关闭联网模型、飞书和自动派工。

```mermaid
flowchart TD
    A[工作记录] --> B[核对原文和出处]
    B --> C[生成日计划或周计划]
    C --> D[研究者勾选进度]
    D --> E[更新已完成和待确认的步骤]
    C --> F[研究者单独授权一项任务]
    F --> G{文件版本和条件符合吗}
    G -->|是| H[助手执行并另存成果]
    G -->|否| I[暂停并提示重新确认]
    H --> J[研究者验收]
```

## 给开发者

Shadow 用 Python 处理计划和任务，用 SQLite 保存运行状态。以下模块分别处理科研协作中容易出错的环节。

| 设计问题 | 实现与验证 |
| --- | --- |
| 建议怎样追溯到原文？ | [来源校验](grounding.py) 与 [计划质量检查](plan_quality.py) 对照出处和引文，检查建议依据。 |
| 如何保留人工决定权？ | [反馈读回](plan_feedback.py) 和 [授权派工](auto_dispatch.py) 区分进度勾选与执行授权，派工前重查条件。 |
| 如何控制模型调用？ | [模型路由](model_routing.py) 根据任务选择模型，在请求前检查调用次数和估算预算。 |
| 如何处理任务中断？ | [执行桥](agent_bridge.py) 与 [工作流跟踪](workflow_supervisor.py) 持久化任务状态，核对交付文件。 |

在仓库根目录运行测试和配置检查。后者会在 `state/` 下创建本地数据库。

```bash
python3 -m unittest discover -s tests
python3 secretary.py --config config.example.json doctor
```

[示例配置](config.example.json)使用空的资源清单和占位服务地址。接入实际服务需要配置资料来源、模型地址、凭据和执行工具。飞书适配器依赖见 [requirements.lock.txt](requirements.lock.txt)。预算参数用于演示计算。后台服务和执行隔离依赖 macOS 系统工具。

*The repository includes Python source, tests and an offline example. Live services require separate configuration. The configuration check creates a SQLite database under `state/`.*
