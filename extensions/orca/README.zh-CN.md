# dkitchen Watch

[English](README.md) · 简体中文

厨房跑在 Linux 服务器、日常在 Mac 上用 Orca 时，不用切回终端敲 `ding board` 或刷 GitHub。点击 Mac 上 Orca 底栏的 **Kitchen**，就能看到等你回应的工单、最近有变化的三张工单，以及各 Bot 岗位的工作状态。悬停可看完整标题，点击工单在浏览器打开 GitHub，点右上角岗位数查看谁在忙、谁在等你。

![dkitchen Watch 概览，展示待回应工单和最近动态](assets/cover.jpg)

更多界面示例：[待回应工单](assets/tickets.jpg) · [岗位状态](assets/roles.jpg)（展示图均使用虚构数据）。

## 准备条件

- **Mac** — Orca 桌面端 1.4.248+、macOS 13+，以及支持 Swift 6 的 Xcode 或 Apple 命令行工具（用 `xcrun swiftc --version` 检查；未安装时运行 `xcode-select --install`）。Mac 上无需安装 dkitchen。
- **Linux** — 使用同一账户运行 Orca 并登记 [Orca Bot 岗位](https://github.com/917Dhj/dkitchen/blob/develop/docs/ding.md#taking-a-standing-role-in-an-orca-bot)。运行 `~/.local/bin/ding role take --help`，确认输出包含 `--via {orca-bot}`（`v0.7.1` 尚未包含该支持；全新环境可在本仓库对应分支根目录用 Python 3.10+ 运行 `pipx install .`）。

## 安装与配置

1. 在 Mac 上确认服务器 SSH 主机指纹，并验证免交互登录可用（把 `my-ssh-alias` 换成你自己的 SSH 别名）：

   ```sh
   ssh -o BatchMode=yes my-ssh-alias true
   ```

2. 在仓库外创建 `~/.config/dkitchen-orca/config.json`（建议权限 `600`），写入该 SSH 别名：

   ```json
   { "host": "my-ssh-alias" }
   ```

3. 确认源码与权限后，在 dkitchen 仓库根目录安装插件（若 Orca 提示审批，核对本次指纹即可）：

   ```sh
   cd extensions/orca
   orca plugin validate . --json
   orca plugin inspect . --json
   orca plugin install . --json
   ```

首次启用时，插件会在后台用本机 Swift 编译浮窗并缓存到 `~/Library/Caches/dkitchen-orca/`。期间底栏显示 **Kitchen · 构建中**，构建完成后会自动打开；若失败，悬停查看原因，修复后点击重试。

修改配置后用 `orca plugin restart local.dkitchen-watch --json` 重载插件；需要查看日志、更新或卸载时，分别运行 `orca plugin logs`、`orca plugin update` 或 `orca plugin uninstall local.dkitchen-watch --json`。

## 数据与权限

插件通过一条 SSH 连接连到配置的 Linux 主机，每 15 秒读取一次岗位状态和服务器上已有的 GitHub 缓存。它全程只读：不收发消息、不接岗、不启停监听，刷新时也不会请求 GitHub（仅在点击工单时用浏览器打开）。若缓存过期或缺失，对应项目的待回应数量会标为未知。

传回 Mac 的内容仅限于岗位摘要、项目与仓库名、工单编号和标题，以及动态动作和时间；聊天回复、评论正文与会话 ID 均留在服务器上。由于需要调用本机 SSH 和 Swift 浮窗，插件以 **trusted-worker** 权限运行，拥有当前 Mac 用户的文件与网络访问能力。

## 开发与测试

在 `extensions/orca` 目录下可运行：

- `orca plugin dev load . --json` / `orca plugin dev unload . --json`：开发模式加载与卸载。
- `orca plugin test . --json` 和 `orca plugin check . --json`：运行 Orca 插件校验与测试。
- `node --test src/*.test.mjs`：直接跑单测（需要 Node.js 22+ 和 Python 3.10+，可用 `PYTHON` 指定解释器绝对路径）。

[MIT 协议](LICENSE)
