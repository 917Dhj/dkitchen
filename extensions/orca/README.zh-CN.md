# dkitchen Watch

[English](README.md) · 简体中文

点击 Mac 上 Orca 底栏的 **Kitchen**，查看等你回应的工单和最近动态。点右上角的 **岗位** 查看工作和收信状态。浮窗打开时会随下一轮数据更新。点外部或切换应用即可收起。

![dkitchen Watch 概览，展示待回应工单和最近动态](assets/cover.jpg)

查看[待回应工单](assets/tickets.jpg)和[岗位状态](assets/roles.jpg)的界面示例。所有展示图均使用虚构的项目和工单。

## 浮窗里的信息

- **等你回应** 统计仍开放、带有项目等待用户标签的工单，排除 PR。展开后点工单可在浏览器打开 GitHub。只有所有项目都确认没有待回应工单时，才隐藏这一行。收信队列和待核对消息单独列在岗位详情里。
- **最近动态** 汇总各项目评论和工单事件的缓存首页，按时间显示最近三张有变化的工单。按仓库和工单号合并，同一张只显示最新一条。第一行显示精简标题。悬停查看完整标题，点击打开对应工单。标题来自同一仓库的工单事件和开放工单缓存，取不到时显示动作和编号。时间取自源记录，重连不会重置时间。
- 插件每 15 秒读取一次服务器已有的 GitHub 缓存。缓存超过 5 分钟、缺失或等待列表满 100 条时，无法确定的待回应数会标为未知。动态只反映可用的近期记录，不能用来还原完整历史。查看浮窗和展开详情都不会请求 GitHub。

## 连接 Linux 主机

Linux 端需要运行 Orca，并使用同一账户登记 [Orca Bot 岗位](https://github.com/917Dhj/dkitchen/blob/develop/docs/ding.md#taking-a-standing-role-in-an-orca-bot)。请在服务器上运行 `~/.local/bin/ding role take --help`，确认支持 `--via {orca-bot}`。仅看版本号无法确认兼容性，`v0.7.1` 标签缺少 Orca 模块。全新环境可在与插件相同的 dkitchen 源码版本根目录运行 `pipx install .`，需要 Python 3.10 或更高版本。

Mac 无需安装 dkitchen。先用 SSH 确认主机指纹，再用 `ssh -o BatchMode=yes my-ssh-alias true` 检查免交互登录。

在 `~/.config/dkitchen-orca/config.json` 填写一个可以免交互登录的 SSH 别名。配置留在插件目录外，建议权限 600。Worker 启动时读取一次，修改后可用 `orca plugin restart local.dkitchen-watch --json` 重启插件。

```json
{ "host": "my-ssh-alias" }
```

- 每 15 秒扫描远端当前用户的 dkitchen 岗位登记表，按 Kitchen 和岗位取最新绑定。仅统计当前主机的 `orca-bot` 岗位。新绑定、换岗和切回原生岗位随下一轮生效。未绑定的普通 Orca Bot 不计入。仅覆盖配置的这一台服务器。
- 名称来自远端本机 Orca Bot 列表。名称不可用时显示仓库短名和岗位。查询调用与 `ding status --role` 相同的 `roles.bot_status`。项目名只用于显示。
- 采样器从健康岗位进程的 `/proc/<pid>/cwd` 读取项目的 `.dkitchen.toml`，核对配置和登记的仓库名。若所有岗位都在重挂或仓库名不匹配，该项目的待回应工单和评论动态暂不可用。关闭和重开记录仍可显示。
- 每轮共用一份 `status` 和 `bot list`，每个不同的本机 Bot 单独用 `bot chats` 核验主会话，最后用一次 `agent list` 匹配工作状态。4 个不同的正常 Bot 每轮共调用 7 次 Orca CLI。同一轮中失败的查询不会被其他岗位重复触发，下一轮重新查询。运行实例不一致时不使用对应的会话状态。
- 这些查询仅在独立采样进程内按轮复用。返回的会话列表可能附带末条回复，采样器不使用该字段。会话标识、回复和评论正文均不传回 Mac，也不写入插件日志。
- 传回 Mac 的内容包括岗位摘要、项目和仓库名、工单号、工单标题及动态的动作、岗位和时间。插件不收发或确认信件、不接岗、不启停监听。
- 插件使用 Linux 端 `~/.local/bin/ding` 解析符号链接后同目录的 Python 解释器。远端非交互 PATH 会补上 `~/.orca/cli/bin`。插件依赖内部接口 `roles._latest`、`orca._metadata`，升级后需要复测。
- `trusted-worker` 以用户权限运行 Node.js、系统 SSH 和本地 Swift 辅助进程。只有一个底栏项、一个点击命令和空的 Orca 能力列表。辅助进程用鼠标位置和 Orca 窗口边界定位浮窗，可见时监听外部点击关闭。日志只含连接次数、耗时、监听状态、颜色和浮窗运行情况。

## 安装与首次启动

在 Mac 上使用 Orca 桌面端 1.4.248 或更高版本。浮窗需要 macOS 13 或更高版本，以及支持 Swift 6 的 Apple 命令行工具或 Xcode。可用 `xcrun swiftc --version` 检查版本。如果尚未安装开发工具，在终端运行 `xcode-select --install` 并完成系统安装。插件不会代为安装工具或下载可执行文件。

首次启用时，Worker 在后台用 `/usr/bin/xcrun swiftc` 编译随包提供的 `native/Peek.swift`。底栏显示 **Kitchen · 构建中**，可提前点击，完成后会自动打开一次。SSH 查询独立运行。若显示 **构建失败**，悬停查看提示，修复后点击重试。

编译结果位于 `~/Library/Caches/dkitchen-orca/`，不会写进插件目录。再次启动时直接使用缓存。Swift 源码、编译参数或处理器架构变化，或缓存被清除时，下次启用会重新构建。插件日志仅记录构建状态、耗时或错误码。

### 从本地目录安装

在 Mac 的 dkitchen 仓库根目录执行以下命令。先检查代码、配置和授权范围，若 Orca 要求审批，按本次返回的指纹确认。

```sh
cd extensions/orca
orca plugin validate . --json
orca plugin inspect . --json
orca plugin install . --json
```

正式安装复制本地目录，源码改动后用 `orca plugin update local.dkitchen-watch --json` 更新。用 `orca plugin logs local.dkitchen-watch --json` 查看日志，`orca plugin disable local.dkitchen-watch --json` 停用，`orca plugin uninstall local.dkitchen-watch --json` 卸载。开发调试可改用 `orca plugin dev load . --json` 和 `orca plugin dev unload . --json`，开发目录改动会自动运行。

开发者可在插件目录运行 `orca plugin test . --json` 和 `orca plugin check . --json`。也可用 Node.js 22 或更高版本运行 `node --test src/*.test.mjs`。测试使用模拟主机和临时 dkitchen 模块，需要 Python 3.10 或更高版本，可通过 `PYTHON` 指定解释器的绝对路径。

## 状态和连接

- 岗位显示 Orca 的工作状态。蓝色「工作中」和橙色「等待回应」可以与收信进程的正常退出同时出现。只有会话处于 `done` 且收信正常才显示绿色「待命」。会话缺失、匹配不唯一或状态无法核实时显示「状态待确认」。
- 唤醒后的工作时间不计入收信恢复的等待时间。已结束工作的岗位连续 60 秒未恢复收信时，详情会提示「收信未恢复」。心跳过期和收信错误单独提示。
- 底栏综合提示待回应工单、等待人工回应的岗位、待核对消息和异常。岗位开始工作本身不会触发收信告警。
- 灰色表示尚未取得有效状态、连接失败或暂时没有绑定。空名单持续自动检测，断连后移除旧状态并提示上次完整刷新时间。
- 一条 SSH 长连接启动临时远端 Python 进程，开启主机密钥检查，无远端部署。连接超时 8 秒，每岗查询上限 5 秒，轮次不重叠。每轮后 Mac 发送 `ok` 确认连接存活，与信件无关。
- 断连、格式错误或 35 秒没有有效结果会触发重连。连续失败依次等待 2、4、8、16、32、60 秒，有效结果重置间隔。Worker 退出时关闭 SSH 与浮窗。远端在输入关闭时退出，若无法感知断连，推送后最多等 30 秒回执。
