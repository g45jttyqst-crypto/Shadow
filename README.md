# Shadow · 影子

**A local-first research assistant for evidence-backed planning and human-approved agent workflows.**

Shadow 将科研工作的原始记录整理成带出处的行动建议，读取用户对计划的反馈，并跟踪授权任务的执行和交付。项目用 Python 和 SQLite 实现。这个版本提供一套可离线复现的示例，适合在 macOS 上运行。

## 三分钟体验 · Quick start

在仓库根目录执行以下命令。离线演示使用 Python 标准库和模拟模型响应，全部数据写入独立临时目录。

```bash
python3 demo.py
python3 -m unittest discover -s tests
python3 secretary.py --config config.example.json doctor
```

The demo turns a synthetic note into a Markdown plan, checks off one step, then reads the edited file back. Look for one completed action and one unconfirmed action. The configuration check creates a local SQLite database under `state/`.

示例记录要求核对草稿引用。演示生成两步计划，勾选第一步，再从 Markdown 读回反馈。输出会分别显示“动作已完成”和“完成状态未确认”。这两个状态可以区分已有进展与待核实的工作。

## 工作流程

```mermaid
flowchart LR
    A[来源与版本] --> B[证据核对]
    B --> C[日计划与周计划]
    C --> D[用户反馈]
    D -->|进展更新| B
    D -->|单次授权| E[条件和版本复核]
    E --> F[执行与跟踪]
    F --> G[成果验收]
```

| 设计问题 | 实现与验证 |
| --- | --- |
| 建议怎样追溯到原文？ | [来源校验](grounding.py) 与 [计划质量检查](plan_quality.py) 对照出处和引文，检查建议依据。 |
| 如何保留人工决定权？ | [反馈读回](plan_feedback.py) 和 [授权派工](auto_dispatch.py) 区分进度勾选与执行授权，派工前重查条件。 |
| 如何控制模型调用？ | [模型路由](model_routing.py) 根据任务选择模型，在请求前检查调用次数和估算预算。 |
| 如何处理任务中断？ | [执行桥](agent_bridge.py) 与 [工作流跟踪](workflow_supervisor.py) 持久化任务状态，核对交付文件。 |

## 运行范围 · Scope

The example configuration uses an empty resource registry and placeholder service URLs. Live model access, messaging and automated dispatch are disabled. The test suite uses fixtures for external services. The macOS service manager and execution isolation depend on platform tools.

示例配置默认关闭联网模型、飞书和自动派工。模型价格与调用额度用于演示预算计算。接入实际服务时需要自行配置服务地址、凭据、资料来源及执行器。飞书适配器的可选依赖见 [requirements.lock.txt](requirements.lock.txt)。仓库提供核心源码、测试和示例配置，运行数据库、私人资料、原部署配置和专用交接导入器均留在本地。
