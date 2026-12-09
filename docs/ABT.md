# ABT 配对实验工作台

这个 fork 基于 UiPath/coder_eval 的 `1255c46eec3b41f038fd82a8efc21cec9b8d67fc`。它用上游 runner、原生任务格式和评分器执行每个实验臂。ABT 增加了可回放的实验快照、运行登记、任务级配对统计和本机盲审。

## 跑通第一个实验

在 Linux 或 Windows 的 WSL2 里，从仓库根目录运行。需要 Python 3.13、uv 和可用的 Docker daemon。首次构建镜像会下载两个 coding harness 和依赖。

```bash
uv sync --locked --extra codex
make docker-image
uv run abt prepare examples/abt/offline.yaml runs/policy-demo
uv run abt run runs/policy-demo --workers 2
uv run abt serve runs/policy-demo
```

浏览器打开 http://127.0.0.1:8765 。示例在两个任务上各做两次配对，共八次执行，不需要模型凭据。正向任务读取 policy.txt，无关任务输出固定答案。先在配对页阅读 A、B 产物并投票，提交后可看组别、理由、评分、轨迹和代码差异。

真实 coding 实验使用 `examples/abt/coding.yaml` 替换第一条 prepare 命令的 manifest，并选择新目录。该示例同时改变 harness、仓库指引和 skill。通过上游支持的路由为容器配置模型账号，并在各臂的 `config.agent.model` 填入账号可用的模型 ID。每臂均可选择上游已注册的 agent 类型，实际可用能力取决于对应 adapter 和镜像。[上游 Docker 说明](DOCKER_ISOLATION.md)

## 定义比较

`baseline.config` 是叠加到任务 YAML 上的 Coder Eval 配置。`change_bundle` 递归覆盖 baseline 中同名字段，列表整体替换。可设置 agent、model、权限、工具、提示、评分、timeout、网络和镜像，也可同时调整任意项。选择哪些差异属于实验由作者决定。预检针对输入能否解析、外部材料能否冻结和能否按快照执行；运行结束后的效应属于整个比较。

```yaml
baseline:
  repositories:
    app: {path: ../../app-checkout, commit: a1b2c3d}  # 使用本地能解析的真实提交
    lib: {path: ../../lib-checkout, commit: 713f8bd}
  config:
    agent: {type: codex}
    sandbox: {driver: docker, docker: {network: llm_only}}
change_bundle:
  version: team-tools-v3
  files:
    app/AGENTS.md: conventions.md
    .agents/skills: team-skills/
    knowledge: domain/
  config:
    run_limits: {max_turns: 20}
tasks:
  - file: coding-task.yaml
    artifact: answer.py
    stratum: positive
    probes:
      loaded: evidence/plugin-loaded
      triggered: evidence/tool-called
repeats: 3
seed: 42
```

仓库和 bundle 文件的源路径相对 manifest，目标路径相对任务工作区。挂载点可为 `.`。Git 仓库按 commit 导出已跟踪内容，目录递归复制，`files` 中的 null 删除对应输入。符号链接和特殊文件需要先整理成普通输入。hook、MCP、skills 的文件按所用 harness 的原生项目布局放置。需要测量触发时，让相应 hook 或工具实际创建约定的运行时标记。仅复制文件不能证明加载，缺乏观测时显示 unknown。盲审选择不带组名、路径或工具标记的中性文本产物。

任务 YAML 中的多来源、hook、skill 等工具生态需要以普通文件配置清单放入每臂的 `files` 输入，或声明为 harness 插件目录；ABT 冻结输入与差异，但是否被 harness 识别由运行证据决定。目前模板任务数据 JSONL、参考目录和本地插件目录会一并复制进冻结输入材料。

## 证据、恢复与复现

- `prepare` 固定本地仓库提交、文件 SHA-256、每个任务和两臂解析配置，将差异输出到终端并保存为 `snapshot.json`。输入被冻结后即可离线检查。远端模型别名、MCP 服务状态和镜像标签由各自提供方管理，应在需要严格复现时选择固定版本。
- `run` 每次启动前核对快照。SQLite 保存状态与尝试编号；重复执行命令会跳过已完成的运行，在新的尝试目录重试异常、超时或取消的运行。自动评分的任务失败是有效结果。用 `abt cancel RUN` 请求停止当前调度。
- `abt replay RUN NEW_RUN` 从历史快照创建新的实验记录，随后 `abt run NEW_RUN`。使用新目录分别保存两轮轨迹、投票和报告。
- `abt report RUN` 输出 JSON。以任务及重复号配对，两臂都有观测时才计算差值；先取题内重复的平均差，再等权汇总各题。95% 区间按任务进行 2,000 次有放回抽样。任务数不足两道或区间含零时报告“未证明有效”。缺测的费用和 token 保持为空。总体及各任务分层分别展示有效配对数，结合缺失和失败情况解释结论。
- `runs/<任务>/<重复>/<臂>/<尝试>/` 保留 runner.log、原始 Coder Eval 输出、评分、受评文本与 changes.diff。盲审仅对页面隐藏 A/B 映射；本机实验目录由操作者保管。结果、凭据和内部知识文件应保存在本地。

