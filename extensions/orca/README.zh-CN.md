# dkitchen Watch

[English](README.md) · 简体中文

点击 Mac 上 Orca 底栏的 **Kitchen**，就能看到等你回应的工单、最近的工单动态，以及各 Bot 岗位的工作状态。点击工单可在浏览器打开 GitHub，悬停在**最近动态**上可查看完整标题，点右上角岗位数查看谁在忙、谁在等你。

**本机厨房会自动出现，无需配置 SSH。** 也可以只连一台 Linux 服务器，或同时查看两边的厨房。混用时，岗位详情会标明「本机」或「远程」，同一张工单只计一次。

![dkitchen Watch 概览，展示待回应工单和最近动态](assets/cover.jpg)

更多界面示例：[待回应工单](assets/tickets.jpg) · [岗位状态](assets/roles.jpg)（展示图均使用虚构数据）。

## 准备条件

- **看浮窗的 Mac** 需要 Orca 桌面端 1.4.248+ 和 Swift 6。用 `xcrun swiftc --version` 检查，缺少开发工具时运行 `xcode-select --install`。只看远程厨房时，Mac 无需安装 dkitchen。
- **运行厨房的机器** 需要用同一账户运行 Orca 并登记 [Orca Bot 岗位](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md#taking-a-standing-role-in-an-orca-bot)。用 `ding role take --help` 确认支持 `--via {orca-bot}`（需要 dkitchen 0.8.0+；用 Python 3.10+ 运行 `pipx install dkitchen` 或 `pipx upgrade dkitchen`）。

插件会在 Mac 的常用安装位置和 Orca 的 `PATH` 中查找 `ding`。若自定义了 `XDG_STATE_HOME`，请确保 Orca 和厨房使用同一目录。远程主机需要有 `~/.local/bin/ding`，以及它指向的虚拟环境中的 Python。

## 安装与配置

**只看本机可直接跳到第 3 步。** 已有远程配置可以继续使用。

1. 在 Mac 上确认服务器 SSH 主机指纹，并验证免交互登录可用（把 `my-ssh-alias` 换成你自己的 SSH 别名）：

   ```sh
   ssh -o BatchMode=yes my-ssh-alias true
   ```

2. 在仓库外创建 `~/.config/dkitchen-orca/config.json`（建议权限 `600`），写入该 SSH 别名：

   ```json
   { "host": "my-ssh-alias" }
   ```

3. 确认源码与权限后，在 dkitchen 仓库根目录安装插件。首次安装这类 `trusted-worker` 插件时，如果 Orca 返回 `approval_required`，请核对它列出的访问权限和指纹，再按 Orca 打印的完整命令加上 `--approve` 重新执行一次：

   ```sh
   cd extensions/orca
   orca plugin validate . --json
   orca plugin inspect . --json
   orca plugin install . --json
   ```

首次启用时，插件会在后台用本机 Swift 编译浮窗并缓存到 `~/Library/Caches/dkitchen-orca/`。构建期间底栏显示 **Kitchen · 构建中**，可以先点一次 **Kitchen**，准备好后浮窗就会打开；若构建失败，悬停查看原因，修复后点击重试。

常用维护命令（本地安装会复制目录里的文件，更新前请先更新本地仓库）：

```sh
orca plugin restart local.dkitchen-watch --json    # 修改配置后重载
orca plugin logs local.dkitchen-watch --json       # 查看日志
orca plugin update local.dkitchen-watch --json     # 从本地目录重新同步更新
orca plugin uninstall local.dkitchen-watch --json  # 卸载
```

## 数据与权限

每 15 秒，插件在 Mac 本机和已配置的远程主机上分别读取岗位状态和已有的 GitHub 缓存。只有远程查询使用 SSH，且复用同一条连接。某一端断开时，另一端仍会更新。同一仓库的待回应列表以最近核实的有效缓存为准，缺少有效缓存时会提示暂不可用。

刷新不会请求 GitHub，也不会修改工单、岗位绑定或收信状态。点击工单时会在浏览器打开 GitHub。浮窗接收岗位摘要、项目信息、工单编号和标题、动态及时间。聊天回复、评论正文与会话 ID 留在各自的主机上。插件以 **trusted-worker** 权限运行，拥有当前 Mac 用户的文件与网络访问能力。

## 开发与测试

在 `extensions/orca` 目录下可运行：

- `orca plugin dev load . --json` / `orca plugin dev unload . --json`：开发模式加载与卸载。
- `orca plugin test . --json` 和 `orca plugin check . --json`：运行 Orca 插件校验与测试。
- `node --test src/*.test.mjs`：直接跑单测（需要 Node.js 22+ 和 Python 3.10+，可用 `PYTHON` 指定解释器绝对路径）。

[MIT 协议](LICENSE)
