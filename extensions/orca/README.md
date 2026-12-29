# dkitchen Watch

English · [简体中文](README.zh-CN.md)

Click **Kitchen** in Orca’s status bar on your Mac to see tickets awaiting your reply, recent ticket activity, and which Bots are working. Click a ticket to open it on GitHub, hover an item in **Recent activity** for its full title when available, or click the role count to inspect each Bot’s status. The popover UI is in Chinese.

**Local kitchens appear automatically without SSH.** You can also connect to a Linux host, with or without a local kitchen. When both are active, role details show 本机 (local) or 远程 (remote). The same ticket counts only once.

![Kitchen overview with sample projects and recent activity](assets/cover.jpg)

More previews: [Tickets awaiting a reply](assets/tickets.jpg) · [Bot roles](assets/roles.jpg) (all screenshots use fictional data).

## Before installing

- **On your Mac**, use Orca desktop 1.4.248+ and Swift 6. Check with `xcrun swiftc --version` and run `xcode-select --install` if the tools are missing. For a remote-only setup, the Mac does not need dkitchen.
- **On each kitchen host**, use the account that runs Orca and holds the [Bot roles](https://github.com/917Dhj/dkitchen/blob/develop/docs/ding.md#taking-a-standing-role-in-an-orca-bot). Check that `ding role take --help` lists `--via {orca-bot}`. The `v0.7.1` tag lacks Bot support. For a fresh install, run `pipx install .` with Python 3.10+ from the matching dkitchen branch.

Watch looks for `ding` in common Mac install locations and on Orca’s `PATH`. If you set `XDG_STATE_HOME`, use the same directory for Orca and your kitchen. The remote host needs `~/.local/bin/ding` and a Python interpreter beside the resolved executable.

## Install and configure

**For a local kitchen, skip to step 3.** Existing SSH configurations keep working.

1. On your Mac, verify the server's SSH host key and confirm non-interactive login works (replace `my-ssh-alias` with your SSH alias):

   ```sh
   ssh -o BatchMode=yes my-ssh-alias true
   ```

2. Create `~/.config/dkitchen-orca/config.json` outside the repository (mode `600` recommended) with that SSH alias:

   ```json
   { "host": "my-ssh-alias" }
   ```

3. Review the source and permissions, then install from the dkitchen repository root. On a fresh install of this trusted worker, if Orca returns `approval_required`, review the requested access and fingerprint, then rerun the exact command Orca prints with `--approve`:

   ```sh
   cd extensions/orca
   orca plugin validate . --json
   orca plugin inspect . --json
   orca plugin install . --json
   ```

On first launch, the plugin compiles the native popover locally with Swift and caches it under `~/Library/Caches/dkitchen-orca/`. While it builds, the status bar shows **Kitchen · 构建中**; click **Kitchen** once during the build to have the popover open as soon as it is ready. If the build fails, hover over **Kitchen** for details, fix the issue, and click to retry.

Common maintenance commands (a local install copies files from the checkout, so update the checkout before running `update`):

```sh
orca plugin restart local.dkitchen-watch --json    # reload after editing config
orca plugin logs local.dkitchen-watch --json       # inspect logs
orca plugin update local.dkitchen-watch --json     # recopy from the local checkout
orca plugin uninstall local.dkitchen-watch --json  # remove the plugin
```

## Data and permissions

Every 15 seconds, Watch reads role states and dkitchen’s GitHub cache independently on each host. Only the remote host uses SSH, over one persistent connection. If either host disconnects, the other keeps updating. For each repository, Watch uses the most recently validated waiting list and marks it unavailable if no valid copy exists.

Refreshes do not call GitHub or change tickets, role assignments or inbox state. Clicking a ticket opens GitHub in your browser. The popover receives role summaries, project and repository names, ticket numbers and titles, event types and timestamps. Chat replies, comment bodies and session IDs stay on their respective hosts. The plugin runs as a **trusted-worker** with your Mac user’s file and network access.

## Development

From `extensions/orca`:

- `orca plugin dev load . --json` / `orca plugin dev unload . --json` to load or unload a live dev copy.
- `orca plugin test . --json` and `orca plugin check . --json` to run Orca’s plugin checks.
- `node --test src/*.test.mjs` to run the test suite directly (requires Node.js 22+ and Python 3.10+; set `PYTHON` to override the interpreter path).

[MIT license](LICENSE)
