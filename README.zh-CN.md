<p align="center">
  <img src="https://raw.githubusercontent.com/917Dhj/dkitchen/main/docs/assets/dkitchen.png" width="200" alt="两个像素风机器人厨师：大的按响服务铃，小的端着锅应声而来">
</p>

<h1 align="center">dkitchen</h1>

<p align="center">
  <a href="https://github.com/917Dhj/dkitchen/blob/main/README.md">English</a> | <b>简体中文</b>
</p>

<p align="center">
  <b>你决定做什么菜，agent 们把厨房转起来。</b> 🧑‍🍳
</p>

<p align="center">
  <a href="https://pypi.org/project/dkitchen/"><img src="https://img.shields.io/pypi/v/dkitchen" alt="PyPI"></a>
  <a href="https://pypi.org/project/dkitchen/"><img src="https://img.shields.io/pypi/pyversions/dkitchen" alt="Python"></a>
  <a href="https://github.com/917Dhj/dkitchen/actions/workflows/tests.yml"><img src="https://github.com/917Dhj/dkitchen/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/917Dhj/dkitchen/blob/main/LICENSE"><img src="https://img.shields.io/github/license/917Dhj/dkitchen" alt="License"></a>
  <a href="https://x.com/dahuoji09"><img src="https://img.shields.io/badge/follow-%40dahuoji09-000000?logo=x" alt="X: @dahuoji09"></a>
</p>

dkitchen 是一套面向 **Claude Code**、**Antigravity（`agy`）** 和 **Codex** 的多 agent 工作流。它给不同会话分好岗位，约定它们如何通过 GitHub issue 交接工作、什么时候必须停下来问你，并配齐把这一切串起来的 `ding` 命令行工具。它诞生在我每天跑科研的仓库里，同样适用于任何有长任务或并行开发需求的代码仓库。

- **定岗分工，不再当传话筒：** 总编排、总设计、总核查和一票一个的执行者，通过 GitHub issue 与 `ding` 直接协作，不再靠你来回粘上下文。
- **长任务结束自动叫醒：** `ding launch` 在 `tmux` 里跑实验或构建，退出、卡死或超时时自动唤醒对应会话。
- **清楚的边界，安心过夜：** 离开前用 `/goodnight` 收齐批准，各岗位后台 watch 彻夜推进，回来后 `/goodmorning` 只把需要你拍板的事带给你。
- **一个厨房可以管理[多个代码仓库](docs/ding.md#one-kitchen-for-several-code-repositories)。** 票据可以和代码放在一起，也可以放在独立的私有厨房。执行者在指定仓库里干活，回到原票汇报。

## 🍽️ 为什么是厨房

AI agent 让执行变得很便宜，瓶颈于是落到了你身上。

只开一个 agent，每一步都得你盯着。开好几个，你就成了传话筒：在会话之间来回复制上下文，查任务跑完没有，记住哪个会话在做哪件事，一整天都在批小事。上一个实验早就跑完了，没人发现，GPU 就这么空着。到了晚上，什么都碰过了，却什么都没想。

米其林餐厅的后厨解决的是同一个问题。主厨定菜单、尝味道；其他人各守一个岗位，每道菜都是一张单子，菜做好了就敲一下铃。主厨不切洋葱，也从不对厨房里的事失去掌控。

dkitchen 就这样组织你的 agent。你是主厨。

## 🧑‍🍳 厨房里的岗位

<p align="center">
  <img src="https://raw.githubusercontent.com/917Dhj/dkitchen/main/docs/assets/kitchen-zh.webp" width="100%" alt="像素风的厨房：你和总设计定下方案，总编排按铃让 Codex 执行者用上空闲 GPU，执行者直接找总设计提问，总核查审 PR、总编排合并；然后你去睡觉，厨房按夜班令照常运转，早上把一件需要你决定的事带给你">
</p>

| 岗位 | 在后厨相当于 | 做什么 | 由谁担任 |
| --- | --- | --- | --- |
| 👑 **你** | 主厨 | 定方向，批设计和预算，判断结果对工作的意义。 | 你 |
| 🤖 **总编排** | 出菜口的副主厨 | 排票、排算力和并发；合并 PR、关票，向你汇报事实。 | Codex、Claude Code 或 Antigravity（`agy`） |
| 🤔 **总设计** | 研发菜谱的厨师 | 写票，设计方法和所有模型会看到的文字，解读结果。 | Codex、Claude Code 或 Antigravity（`agy`） |
| 🔍 **总核查** | 试菜的人 | 对照代码和数据抽查跑完的运行和产物，并审 PR。只报告查到了什么，不做决定。 | Codex、Claude Code 或 Antigravity（`agy`） |
| 🔪 **执行者** | 各灶台的厨师 | 一张票一个新会话，改代码时用独立工作树。实现、运行，并在票里汇报。 | Codex、Claude Code 或 Antigravity（`agy`） |

每个岗位都有成文的规则：自己负责什么、交给谁、什么时候必须停下。哪个岗位都不归的事，agent 会来问你。

## 🚀 快速开始

**环境要求：** Linux 或 macOS（装有 `tmux`；见 [macOS 说明](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md#macos-notes)）· Python 3.10+ · 一个 GitHub 仓库与已登录的 `gh` 命令行 · **Claude Code** 或 **Antigravity（`agy`）**（若使用 Codex，需在同一用户下运行 Codex App Server）。

### 1. 安装 `ding`

```bash
pipx install dkitchen
```

### 2. 安装 Skills 插件

Claude Code：

```bash
claude plugin marketplace add 917Dhj/dkitchen
claude plugin install dkitchen@dkitchen
```

Antigravity（`agy` CLI 与 Antigravity App 通用）：

```bash
agy plugin install https://github.com/917Dhj/dkitchen
```

agy 插件会在 `run_command` 执行前运行一个本地 Python 钩子，只为 [Orca Bot 的收信监听](docs/ding.md#waking-an-orca-bot-with-a-background-command)自动设置守护模式。所有命令仍按原有规则检查权限。

### 3. 搭你自己的厨房

在你的仓库里打开 Claude Code 或 Antigravity（`agy`），运行：

```text
/setup-dkitchen
```

这个 skill 会先读你的仓库（现有 agent 说明、测试、GPU、长任务，以及是否多人协作），检查前提条件，然后按轮次向你确认：语言、放当前仓库还是独立私有厨房、需要哪几块（团队、代码规范、运行器、夜班）。打算写入的每一条规则、每个脚本和每项 GitHub 改动都会先给你看，同意后才写。之后想调整设置，随时再跑一次。

从 0.5 升级？先读 [CHANGELOG](https://github.com/917Dhj/dkitchen/blob/main/CHANGELOG.md)（英文）里的 *Upgrading*。

## 🎫 一张票怎么走完整个厨房

1. **你和总设计商量好要做什么。** 总设计把它写成一个 GitHub issue：目标、具体步骤、一张说明什么时候算做完的门槛表，以及预计的花费。
2. **总编排派发这张票**，开一个新的执行者会话，挑空闲的算力。
3. **执行者开工前核对票面的前提**，对照代码和数据；有一条不成立，就把票交回总设计。
4. **执行者干活，并在票里汇报。** 长任务用 `ding launch` 启动，任务退出时 `ding` 唤醒执行者看输出、接着干。每条状态留言开头都是同样的四行：

   ```text
   状态：进行中
   在等：无
   关键数字：412/500 样本
   下一步：跑完阶段 1，然后贴门槛结果表
   ```

5. **结果直接交给总设计解读。** 总核查按提交逐次审 PR；审查和 CI 都通过后，总编排合并（在多人仓库里则交回团队合并）。
6. **你看一眼看板或简短汇报**，做下一个决定：

   ```text
   $ ding board
   NAME              CWD                     STATUS  ISSUE  HEAD                          RUN
   eval-runner       /work/repo/.wt/issue42  active  #42    Stage 1 finished.             running
   data-cleanup      /work/repo/.wt/issue57  idle    #57    Merged the loader fix.        exited(0)
   ```

每个决定、申请和结果都留在票里。任何一个会话，或者一周后的你，都能从 GitHub 上把来龙去脉接上。

## ✋ 留给你的事

规则写明了哪些决定属于主厨：

- 项目或研究方向、数据集与评测怎么用、以你的名义对外声称或发布什么；
- 装了运行预算模块时：每张票的预算（批一次）、换模型或换端点、启动服务。

在这些事上，agent 只提建议，然后等你。批准只认你自己的原话，总编排和总设计都不能替你批。

其余的事厨房自己处理，判断标准只有一条：**换谁来做结果都一样的事，agent 直接做；有几种合理做法、选哪种会影响结果、花费或方向的，停下来等你。**

正因为这样，你才能走开。你上课、睡觉或者读论文的时候，每个岗位都有自己的 watch，活到了它手上就唤醒它：执行者做完一个阶段、卡住或者长时间没动静，你留了言，PR 可以审了。走开之前，`/goodnight` 收齐夜里可能用到的批准；总编排按这些批准推进，`/goodmorning` 把剩下要你拍板的事带给你。

## ⚖️ 一个统一的资源池

一个科研或工程仓库手里的资源，比任何单个 agent 看得到的都多：几台服务器上的 GPU、共享的模型服务、CPU 时间、API 预算、token，还有一天里的时间。在 dkitchen 里，总编排用你手上最强的模型，把它们当成一个池子统一调度。

- 🖥️ **算力。** 在空闲的 GPU 之间排票；加并发之前先看共享模型服务的负载。
- 💰 **钱。** 每张要跑模型的票都带一份批好的估算，包括调用数、费用和 GPU 卡·时。运行对照它汇报，预计花费超过估算 1.5 倍时提醒一次；只有失控的花费才会让运行停下。
- 🪙 **Token。** 一张票一个新会话，每个会话的上下文都很小；核对事实交给更便宜的模型。
- ⏱️ **时间。** 任务退出、卡死或超时都会自动唤醒负责它的会话，不用等谁想起来去看。

## 🧰 厨具

### 🛎️ `ding`，出菜铃

`ding` 用来拉起执行者会话、在会话之间传话，并在长任务结束时唤醒对应会话。

```bash
ding new --cwd . --issue 42 --name '消融实验' --message-file brief.md   # 为 #42 拉起执行者会话
ding board                                                              # 这个仓库里谁在做什么
ding send '#42' --from orchestrator --message-file note.md              # 给认领该票的会话发消息
ding launch train -- python train.py                                    # 在 tmux 里跑，退出时唤醒我
```

默认情况下，在已接岗的 Orca Bot 主聊天里运行 `ding new`，会在 `--cwd` 指定的 Git 工作树根目录启动 [Orca Worker](docs/ding.md#dispatch-an-orca-executor)。多张不改代码的运行票可以共用主工作树，改代码的票各用一棵独立工作树。原生会话继续走原生派发。用 `--via auto|native|orca` 选择派发方式，用 `--executor codex|claude|agy` 选择执行者。

指定会话可以用 ID、会话名、常驻岗位（`--role 总设计`），或者 GitHub issue（如 `'#42'`）。在 Linux 上，`ding board` 还会列出没用 `ding` 启动的长时间进程，方便你发现那些跑完了也没人会被唤醒的任务。完整用法见 [docs/ding.md](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md)（英文）。

<details>
<summary><b>展开查看厨房的全部日常命令</b>（<code>ding relay</code>、<code>review</code>、<code>watch</code>、<code>role</code>、<code>waits</code>、<code>log</code>、<code>night</code>、<code>check</code>、<code>pr</code>、<code>close</code> …）</summary>

<br>

各岗位每天要做的固定动作也做成了 `ding` 命令，每次都按同样稳妥的方式执行：

- `ding relay` 给票的执行者发消息，确认送达后才在票里留记录。
- `ding review` 将审查结论绑定到当前 PR HEAD 或某个运行阶段。配置 `[merge] review_check` 后，`ding merge`、`ding watch` 和 `ding waits` 共用 PR 就绪判断；所有合并都要求目标为默认分支。详见 [docs/ding.md](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md)。
- `ding watch` 在每个岗位后台等着，有票、同伴消息、卡住的任务或自定义检查触发时唤醒它。
- `ding role take NAME` 按会话 id 记录谁持有某个角色；`ding role NAME` 打印该 id，同伴不再靠会话名互相寻找。
- `ding waits` 列出超时未回应的等待，包括上一批 watch 之后还没处理的，以及没写等待却停滞的工作线。
- `ding close` 关闭原生票时会检查并清理符合条件的工作树和临时目录。用过 Orca 执行者的票关票后保留会话和已登记的副本。
- `ding log` 记下你不在时总编排做了什么，`ding night` 在这份日志上管理有时限的夜间指令（由 `/goodnight` 和 `/goodmorning` 驱动）。
- `ding ticket` 和 `ding check-refs` 在发票或发核查报告前核对其中引用的每个文件、行号和摘要。
- `ding check` 在每个 PR 上跑仓库布局与质量检查，`ding map` 列出库里的模块，让改动落到已有的模块上。
- `ding pr` 和 `ding code-issue` 在代码仓库里开 PR 或 issue，并记到票上。厨房单独放在一个仓库时，带有厨房内部信息的文字会被拒绝；在多人仓库里，它们还需要你的批准。`ding kitchen link` 告诉一台机器厨房和代码仓库各 checkout 在哪里。

</details>

### 👀 Orca 插件 dkitchen Watch

在 Mac 上点击 [Orca](https://github.com/stablyai/orca) 底栏的 **Kitchen**，就能看到哪些工单等你回应、最近有哪些变化、哪些 Bot 正在工作。[dkitchen Watch](https://github.com/917Dhj/dkitchen/blob/main/extensions/orca/README.zh-CN.md) 会自动发现本机的 Bot 岗位。也可以通过 SSH 连接一台 Linux 主机，在同一个浮窗里查看两边的厨房。

### 📜 厨房规矩与 Skills

每个岗位遵守的规则在 [kitchen/](https://github.com/917Dhj/dkitchen/blob/main/kitchen/README.md)（英文），拆成四个按需组合的目录：**团队**（岗位、票、审 PR、止步规则，以及运行预算和模型提示词两个可选模块）、**仓库**（代码规范与 `ding check` CI 关卡）、**运行器**（用于逐条处理任务的可续跑运行器）和 **夜班**（夜间指令与总编排日志）。

插件共安装 **11 个 skill**：`/setup-dkitchen` 和四个搭建类 skill 用来安装或原地更新各模块；日常运转则配合 `write-ticket`、`/shift-change`、`/goodnight`、`/goodmorning` 以及 `/improve-kitchen`（把反复出错的地方变成检查、工具或规则，并删掉被替代的文字）。

<details>
<summary><b>展开查看全部 11 个 Skills</b></summary>

<br>

搭建类 skill（各搭厨房的一块，以后可随时再跑原地更新）：

| Skill | 做什么 |
| --- | --- |
| `/setup-dkitchen` | 入口：检查前提条件，定好语言和你需要哪几块，再依次走下面的搭建 skill |
| `build-team` | 岗位、票、审 PR 和 watch；仓库里有几类不同的工作时，可以建议加设计线 |
| `build-repo` | 代码放哪、模块原地改，以及 CI 里的 `ding check` 关卡（Python 仓库） |
| `build-runner` | 一个可续跑的运行器，用于逐条处理的工作，比如评测和批量推理（Python 仓库） |
| `build-night` | 夜间指令和总编排日志，你不在时工作也能往前走 |

日常类 skill（在厨房运转时使用）：

| Skill | 什么时候用 |
| --- | --- |
| `write-ticket` | 每次有岗位写票；模型会自己调用 |
| `write-contribution` | 每次有岗位在代码仓库里写 PR、issue 或回复，按那个仓库自己的规范写 |
| `/shift-change` | 某个岗位换成新会话时交接 |
| `/improve-kitchen` | 每两周左右一次：把反复出错的地方做成检查、工具或规则，并删掉被它们取代的文字 |
| `/goodnight`、`/goodmorning` | 你走开之前和回来之后 |

</details>

## ❓ 常见问题

**必须同时用 Claude Code 和 Codex 吗？**
不需要。总编排、总设计、总核查和执行者都可以使用 Codex、Claude Code 或 Antigravity（`agy`）。用 Claude Code 或 `agy` 安装和配置厨房后，Codex 总编排运行 `ding role take 总编排`，再运行 `ding watch --background`。其他常驻岗位加上 `--for 岗位名`。请使用厨房配置里的实际岗位名。

**让 agent 无人值守地跑，安全吗？**
凡是会改变方向、结果或花费的事，它们都会停下；批准只认你在票里的原话。每个动作都是 GitHub 上的一条留言或一个 PR，第二天早上喝咖啡的时候就能把昨晚的事查一遍。

**适合我的仓库吗？**
这套规则诞生在计算类科研仓库里，同样适用于任何有长任务或并行工作线的仓库。`/setup-dkitchen` 会按你的仓库改写术语和规则。团队和夜班不挑编程语言；代码检查和运行器只支持 Python 仓库。

**能用在别人也在开发的仓库里吗？**
可以，把厨房放进一个单独的私有仓库。规则、票和 `.dkitchen.toml` 都留在那里；团队的仓库只收到 PR 和 issue，以你的名义、按它自己的规范写，不带任何厨房的东西。在多人仓库里，PR 转为可审、issue 发出去都要你批准，审查结论留在你的票上，合并交给团队。队友的评论会唤醒总编排，但永远不算你的原话。`/setup-dkitchen` 发现仓库里还有别人时会推荐这种方式；详见 [A kitchen in its own repo](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md#a-kitchen-in-its-own-repo)（英文）。

**我的仓库里已经有很多不合规的老代码，装了会不会 CI 一片红？**
不会。布局检查只看 PR 新加的文件，老代码永远不会让它失败。Ruff 和导入规则看整个仓库，所以对每一项已有违规的检查，`build-repo` 要么在这次安装里顺手修掉（违规少、改法机械时），要么先关掉这项检查，另开一张清理票，清理完再打开。没有基线，也没有例外清单：这两样只会越积越多。

**小项目用这么多流程，会不会太重？**
总编排、总设计和总核查总是一起装；代码规范、运行器和夜班都是可选的。规则只装每个厨房都需要的部分，其余的由 `/improve-kitchen` 根据你的厨房里真正出过的问题慢慢长出来。

## 💡 关于

*d* 是我的记号。dkitchen 是我管自己厨房的方式，写下来，好让你也能开起自己的厨房。

米其林后厨这个比喻来自 Lauren Tan，网名 [Poteto](https://github.com/poteto)。这套工作流的很多做法都受到了 Poteto 管理 agent 方式的启发。用 GitHub issue 管票的做法，最初改自 [Matt Pocock 的 skills](https://github.com/mattpocock/skills) 里的 issue tracker 配置。谢谢两位。🙏

## 许可证

[MIT](https://github.com/917Dhj/dkitchen/blob/main/LICENSE)
