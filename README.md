# prforge

Issue in, mergeable PR out. 你和 AI 把需求聊清楚、拆好 issue，然后把 issue 交给它，
等它跑出一个可合并的 PR。全程没有人工审批节点，不依赖 LoopForge 或任何公司环境。

流程来自 LoopForge 平台上一条 OpenSpec 规格驱动交付 SOP 的 v18，人工节点换成了
可验证的校验和独立评审 agent：

```
拉取 issue → 需求定型 → 目标文件预检 → OpenSpec 设计 → 严格校验 → 规格评审
→ 规格 PR（自动合并）→ 实现（提交并查范围）→ 验证 → 独立评审 → 检查命令 → 覆盖率门禁 → 归档
→ 补写规格 Purpose → 代码 PR
→ 同步主干 ─┬─ 无冲突 → 确认可合并 → 完成
            ├─ 合入新提交 → 复验 → 复审 → 推送 → 确认可合并
            └─ 冲突 → 冲突解决 ─┬─ 规格含义未变 → 复验 → 复审 → 推送 → 确认可合并
                                └─ 规格含义有变 → 规格复审 → 复验 → 复审 → 推送 → 确认可合并
```

评审不过就自动打回重做；打回次数用完、冲突无法安全解决、无法确认可合并时，运行失败停下。
prforge 永远不合并代码 PR，也永远不强制推送。

## 作为函数交给大模型调用（MCP）

这是它的主要用法。可以把 prforge 理解成一条**斩杀线**：一个任务足够具体、足够小，
主模型就可以直接把它交给 prforge，然后等一个可合并的分支或 PR 出来。全程没有人工审批。

怎么用由调用方判断，而不是写死在流程里：

- **提交后立即返回。** 主模型可以阻塞等结果，也可以先去做后面的内容、回头再取，或让它结束时来回调。
- **并行由主模型决定。** 它知道什么时候该调、什么时候不该调、同时调几个。服务对并行是安全的：
  每个运行有自己的目录和仓库克隆，互不干扰。
- **斩杀线在哪里，由实测说话。** `capability_report` 给出成功率、耗时和真实的失败原因，主模型据此判断任务在不在圈内。

一个如实的提醒：同一仓库的并行运行各自产出独立分支，合入顺序由调用方安排；后合入的那个在合入前需要重新同步主干。

在 MCP 客户端里登记一条命令：

```json
{"mcpServers": {"prforge": {"command": "prforge", "args": ["serve"]}}}
```

给模型用的工具：

| 工具 | 作用 |
|---|---|
| `capability_report` | 这个服务擅长什么、不擅长什么。拆任务之前先看它 |
| `start_run` | 交一个需求，立即返回运行编号。需求要写全目标、目标文件、行为、验收示例、测试命令 |
| `wait_run` | 阻塞到跑完或超时，可以一次等几个。等待期间不占 CPU、不耗 token；超时不会取消运行 |
| `get_run` | 当前在哪个阶段、被打回几次、原因是什么 |
| `list_runs` | 最近的运行 |
| `resume_run` | 失败或取消后，从停下的阶段继续 |
| `cancel_run` | 取消。正在跑的 agent 和它起的子进程会在数秒内被终止，运行标记为 cancelled |
| `report_feedback` | 你看过结果后的裁决。服务说完成不等于可采纳，这个信号最关键 |

**等待与回调。** 等结果用 `wait_run`：它在服务端挂起，跑完才返回，不轮询；传 `run_ids` 可以等一组运行全部结束。
跨对话、跨程序时给 `start_run` 传 `callback_url`，运行结束（完成、失败或被取消）会把结果 POST 过去。

**怎么回到对话。** MCP 工具调用本身是阻塞的：模型调用 `wait_run`，这次调用在运行结束前不会返回，一返回模型就接着往下走，
这就是“跑完自动回到对话”，不需要宿主另外开放接口。如果不想让这次调用一直占着，就把
`prforge wait <run_id>` 放到宿主的后台任务里，宿主会在命令退出时叫醒模型；两种方式都在真实运行里验证过。
命令行同样支持：`prforge run ... --callback-url http://... --task-kind feature --estimated-size small`。

**能力边界是学出来的，不是写死的。** 每次运行结束都会写一条记录：用的哪个模型、任务类型和规模、
各阶段耗时、被打回几次和原因原文、覆盖率、改了多少文件多少行、最终结果。
`capability_report` 把它们汇总成成功率和失败原因，并附上调用方的反馈原文。数据不足时明确标注为先验。
换了模型，记录按模型分开统计，新模型从先验出发重新积累，不被旧模型的记录污染。

```bash
prforge report                 # 命令行也能看
prforge feedback <run_id> --rejected --note "边界情况没处理"
```

需求文本不能授权任何事：仓库、分支、阈值、是否推送只来自配置和工具参数，需求里写了不算。

## 前置条件

- Python 3.11+
- `git`，并且配置了提交身份（`git config --global user.name` / `user.email`）
- Node（用于 OpenSpec CLI，首次运行会通过 `npx` 拉取 `@fission-ai/openspec@2.4.2`）
- GitHub 仓库需要 `gh` 并已 `gh auth login`
- 一个编码 agent 命令行：`codex`、`claude` 或 `kimi` 之一

## 安装

```bash
pipx install /path/to/prforge        # 或者 pip install -e /path/to/prforge
prforge init                         # 生成 ~/.config/prforge/config.toml
```

编辑 `~/.config/prforge/config.toml`，把 `[agent] preset` 改成你装好的那个（`codex` / `claude` / `kimi`）。

## 使用

两种用法，取决于你把代码放哪里。

**只用本地 git 仓库（不需要 GitHub）**

把需求写成 markdown，一个文件对应一个需求，放进一个文件夹；仓库是本地的 git 路径：

```bash
prforge run --requirement needs/减法支持.md --repo ~/projects/calc
prforge run --issues-dir needs/ --repo ~/projects/calc          # 文件夹里每个需求各跑一遍
```

主干分支全程不动。产出一个推送到这个仓库的分支 `prforge/code-<需求名>`，并且已经验证它能干净并入主干：

```
完成：分支 prforge/code-减法支持 已推送到 /home/you/projects/calc，可干净并入 main（未合并）
合并命令：git switch main && git merge prforge/code-减法支持
```

需求文件的第一行标题当作需求名，其余内容就是需求本身，写法和 issue 一样。

**GitHub 仓库和 issue**

```bash
prforge run https://github.com/you/your-repo/issues/42
prforge run you/your-repo/issues/42            # 仓库默认分支作为基线
prforge run '#42' --repo you/your-repo --base develop
```

issue 不在代码仓库里（比如放在单独的追踪仓库）时，用 `--repo` 指定代码仓库。

跑完后最后一行是 `完成：代码 PR 已可合并（未合并）→ <PR 链接>`。

其他命令：

| 命令 | 作用 |
|---|---|
| `prforge doctor` | 入口预检：不启动任何 agent，检查环境是否就绪 |
| `prforge list` | 列出所有运行及其状态 |
| `prforge logs <运行目录>` | 查看某个运行的事件记录 |
| `prforge resume <运行目录>` | 失败后排除问题，从停下的阶段继续 |
| `prforge resume <运行目录> --from verify` | 强制从某个阶段重新开始 |

每次运行的克隆、提示词、agent 日志、各阶段报告和 `state.json` 都在
`~/.local/state/prforge/runs/<时间>-<仓库>-<issue>/` 下，出问题时直接看那里的 `reports/` 和 `logs/`。

## 入口预检

每次运行一开始都会先做预检，任何一项不满足就不启动 agent。也可以随时单独运行：

```bash
prforge doctor --repo ~/projects/calc
```

检查的内容：agent 命令行或模型接口是否可用、密钥是否已设置、git 提交身份、仓库和基线分支能否访问、
OpenSpec 命令行、检查命令里的程序是否存在。

每项给出四种结论之一：**通过、不适用、不满足、不确定**。“不确定”不算通过，会单独列出来并说明风险。
例如用 Codex 这类命令行工具时，模型本身能不能调通只有启动后才知道，预检只能报“不确定”；
用 `preset = "api"` 时会发一条极短的探测请求，所以能给出确定结论。

预检报告保存在运行目录的 `reports/preflight.md`。它只是那一刻的快照，不证明任务能实现。

## 质量门禁

质量靠实测，不靠 agent 自述。下面几道门都由脚本执行，任何一道不过就不推送。

**覆盖率（默认开启，阈值 90%）**

量的是**本次改动新增的可执行代码行里，有多少被测试执行到**，不是全仓库的总覆盖率。一个总覆盖率只有 40% 的仓库，
这次新增的代码测到 95% 算健康；反过来总覆盖率 90% 的仓库，这次新增的代码一行没测也会被拦下。
没有可度量新增行的改动（例如只改文档）直接通过。测试文件自身的行不计入：测试代码在跑测试时当然会被执行，算进去会稀释产品代码的真实覆盖率。

不达标时会把**没被执行到的新增行逐个列出来**，退回实现去补测试。报告在运行目录的 `reports/coverage.md`。

默认用 Python 的 coverage.py。prforge 会自己下载固定版本（7.10.7）放在 `~/.local/share/prforge/tools/`，
校验并记录哈希，不动你的系统环境。其他语言有两种接法：

```toml
[quality]
coverage_mode = "command"                # 你自己写一条命令，打印新增代码的覆盖率百分比
coverage_command = "./scripts/diff-coverage.sh"
# 或者在覆盖率统计下运行测试的命令不是从检查命令推导得来时，指定它：
# test_command = "python3 -m coverage run --branch --source=. -m pytest"
```

关闭门禁：`coverage_mode = "off"`。

**改动范围**

agent 只能改这些：需求“目标文件”里列出的文件、测试文件、本次变更的 OpenSpec 文档，以及你在 `scope.allowed_paths` 里配置的路径。
越界的改动会被退回；`.github/` 这类 CI 配置属于受保护路径，即使被列进允许范围也不许改。
实现完成后查一次，推送前再查一次。

**敏感信息**

改动里出现私钥、云厂商密钥、访问令牌、写死的密码、内网地址，会直接退回，不会推送。

**评审结论分级**

评审把发现分成两级，逐条标注：`[blocking]` 是必须修的问题，`[advisory]` 是可以改进但不影响正确性的建议。
只有存在阻断级发现才会打回；只有建议级时照常通过，建议会记录在运行状态里。
结论和发现对不上的评审（给了 REJECT 却没有阻断级发现）会被退回让评审重写，不会被当成通过，也不会白白打回实现。

**CI 失败也会回流**

GitHub 仓库在 PR 建好后等 CI 结果。CI 失败不是直接终止，而是带着日志退回实现，最多 `ci_fixes` 次（默认 2 次）。

## 流程是怎么保证不跳过检查的

- **阶段名是封闭的**。流程只能在这些阶段之间跳转，写错或者指向不存在的阶段，在启动时就报错。
- **后置条件由主循环强制执行**，不靠各阶段自觉。例如实现结束后工作区必须干净（全部已提交），
  否则不进入验证；归档后，归档目录里的文档必须和归档前逐份一致，否则不继续。
- **推送绑定到通过校验的那份内容**。最后的检查通过时记下工作区内容，推送前再比一次，
  中间有任何改动就拒绝推送。推送时指定提交号，推完再核对远端指向的确实是这个提交。
- **合入主干后的推送只认评审看过的提交**。独立评审通过后如果又出现改动，拒绝推送。
- **需求文本不能授权任何事**。仓库、分支、是否推送、是否合并、质量阈值只来自配置文件和命令行。
  需求里写了“推送到主干”之类的话，不会改变工具的任何行为。
- **每次运行留下可核对的记录**：需求原文的哈希、用到的工具和模型版本、覆盖率工具的哈希、每个阶段的打回原因。
- **环境类错误不重试**。密钥无效、模型不存在、命令不存在、agent 超时，这类问题重试没有用，第一次就停下并写明原因。
  只有“评审没通过”这种靠返工能解决的问题才会打回重做。

## 检查失败时怎么区分是谁的锅

检查命令失败时，prforge 会在改动之前的主干上（一个临时工作树）把同一条命令再跑一遍，只做一次：

- 基线上通过：失败是本次改动引入的，打回实现，必须修。
- 基线上同样失败：那是仓库本来就有的问题。结果会连同基线上的失败输出一起告诉实现 agent，
  要求它不要去修无关的代码，只在报告里列出。
- 基线上也跑不起来：检查命令本身在这台机器上不可用，直接停下，提示修正配置。

平时检查全部通过的话，这一步一次都不会发生。对照的完整输出在 `reports/baseline-check.log`。

## 配置

```toml
[agent]
preset = "codex"              # codex | claude | kimi | custom
model = ""                    # 留空用命令行默认模型
sandbox = "danger-full-access"  # 仅 codex：workspace-write 会断网，依赖装不上
timeout_minutes = 60          # 单次 agent 调用的上限

[delivery]
base_branch = ""              # 留空 = 仓库默认分支
merge_spec_pr = true          # 规格文档单独提 PR 并自动 squash 合并；false 时规格 PR 留着不合并，代码 PR 自带规格提交
openspec_command = "npx -y @fission-ai/openspec@2.4.2"
openspec_init = true          # 仓库没有 openspec/config.yaml 时自动初始化
openspec_init_args = "--tools none --language zh --scope project --profile core --no-copilot-cloud"

[limits]
design_reworks = 3            # 规格被校验或评审打回设计的最多次数
implement_reworks = 3         # 实现被验证或评审打回的最多次数
conflict_attempts = 2         # 冲突解决的最多次数
sync_rounds = 5               # 与主干反复同步的最多次数

[git]
name = ""                     # 留空用 git 全局配置
email = ""

[checks]
command = ""                  # 推送前在仓库里执行的检查命令，例如 "make test"；留空则只靠验证 agent 跑 tasks.md 里的测试
wait_for_pr = true            # GitHub：PR 可合并后再等它上面的检查跑完

# 个别仓库用不同的检查命令时，按仓库名覆盖：
# [checks.repos."calc"]
# command = "python3 -m unittest discover -s tests -t ."
```

检查命令在归档和推送之前执行，失败就打回实现；合入主干后又返工过的话，会再跑一次。

写检查命令时用你机器上实际存在的命令，例如只有 `python3` 就不要写 `python`。

实现完成后工具会先提交，再交给验证和评审，这样测试报告和评审针对的都是一个确定的提交，而不是未提交的工作区。

**直接调用模型接口（不需要任何命令行工具）**：`preset = "api"` 走内置执行器，任何 OpenAI 兼容接口的模型都能用，
比如 GLM、DeepSeek 或本地部署的模型：

```toml
[agent]
preset = "api"
api_base_url = "https://open.bigmodel.cn/api/paas/v4"   # 服务商给的接口地址
api_model = "glm-5.4"                                    # 服务商文档里的模型名
api_key_env = "PRFORGE_API_KEY"                          # 密钥从哪个环境变量读
```

```bash
export PRFORGE_API_KEY=你的密钥      # 密钥只放环境变量，不要写进配置文件
```

内置执行器给模型一个 shell 和一个写文件的工具，由 prforge 自己驱动循环；和命令行工具一样，
成败仍然只看它被要求产出的文件。它比不上成熟的命令行工具那么会干活，适合简单直接的需求；
复杂需求建议还是用 Codex、Claude Code 或 Kimi。

换一个别的命令行工具：`preset = "custom"` 并写一条命令模板，
可用占位符 `{workdir}`（仓库目录）和 `{prompt_file}`（提示词文件）：

```toml
[agent]
preset = "custom"
command = "your-agent --cwd {workdir} --prompt-file {prompt_file}"
```

## 每个阶段在检查什么

| 阶段 | 由谁执行 | 通过条件 |
|---|---|---|
| 目标文件预检 | 脚本 | 需求里点名要改的现有文件在基线分支上真实存在 |
| 严格校验 | 脚本 | `openspec validate --strict` 通过；无占位内容；tasks 非空；只改了本次 Change 的文档 |
| 规格评审 | 只读 agent | 需求逐条有 Requirement 和 Scenario；排除项在 Non-Goals；测试口径与改动成比例 |
| 验证 | 只读 agent | 逐项核对任务与测试证据，亲自跑 tasks.md 规定的测试；全量失败须有干净基线对照 |
| 独立评审 | 只读 agent | 无范围扩大、漏实现、证据缺失、文档与代码不一致 |
| 检查命令（可选） | 脚本 | 配置的 `[checks] command` 退出码为 0；代码没变却再次失败时直接停下，提示命令可能配错 |
| 归档 | 脚本 | tasks 全部勾选；规格文档自评审后未变；推送前确认归档目录里有 `proposal.md` |
| 补写规格 Purpose | agent（只允许改 `openspec/specs/`） | `openspec archive` 给新建的能力写的是占位 Purpose，全量严格校验会拒绝；补写后校验通过 |
| 冲突解决 | agent（只允许本地提交） | 无未解决路径、合并已提交；高风险冲突自行停止 |
| 确认可合并 | 脚本 | GitHub 仓库：GitHub 返回 `MERGEABLE`，再等 PR 上的检查通过。本地仓库：用 `git merge-tree` 试合并主干，无冲突 |

只读评审 agent 如果改动了仓库，这次评审直接判为不通过。

## 和原 SOP 的差别

- **规格 PR 由 prforge 自动合并**。原 SOP 要求人工合并并禁止自动合并；无人化后不合并规格 PR 就切不出干净的代码分支。本地仓库没有 PR 可言，规格提交直接随代码分支一起交付。
- **没有自动部署**。prforge 的终点是“可合并”，合并和部署由你自己决定。
- **两个 PR 改为先后关系**。原 SOP 为了让人慢慢审规格而让代码分支并行开发、代码 PR 先挂 Draft；这里规格 PR 合并后才切代码分支，代码 PR 直接以基线分支为目标。
- **冲突处理不再有审批**：检测到冲突直接交给冲突解决 agent，高风险冲突由它自己停下。
- **无法确认 PR 是否可合并时直接失败**，不再转人工。
