# dkitchen Watch

English · [简体中文](README.zh-CN.md)

When your kitchen runs on a Linux server and you use Orca on a Mac, click **Kitchen** in Orca’s status bar to see tickets awaiting your reply, recent ticket activity, and which Bots are working—without switching to a terminal or refreshing GitHub. Click a ticket to open it on GitHub, hover an item in **Recent activity** for its full title when available, or click the role count to inspect each Bot’s status. The popover UI is in Chinese.

![Kitchen overview with sample projects and recent activity](assets/cover.jpg)

More previews: [Tickets awaiting a reply](assets/tickets.jpg) · [Bot roles](assets/roles.jpg) (all screenshots use fictional data).

## Before installing

- **Mac** — A Mac that can run Orca desktop 1.4.248+ and compile with Swift 6 (check with `xcrun swiftc --version`; run `xcode-select --install` if Xcode or Apple Command Line Tools are missing). You do not need dkitchen on the Mac.
- **Linux** — Use the same account that runs Orca and holds the [Bot roles](https://github.com/917Dhj/dkitchen/blob/develop/docs/ding.md#taking-a-standing-role-in-an-orca-bot). Check that `~/.local/bin/ding role take --help` lists `--via {orca-bot}` (`v0.7.1` does not include Orca Bot support yet; for a fresh install, run `pipx install .` with Python 3.10+ from the matching dkitchen branch).

## Install and configure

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

The plugin connects to one Linux host over a persistent SSH session and reads role states plus dkitchen’s existing GitHub cache every 15 seconds. It never modifies kitchen data—tickets, role assignments, and inbox state stay untouched, and refreshes do not call GitHub (clicking a ticket opens GitHub in your browser). If the cache is missing or stale, the waiting count is shown as unknown.

Only role summaries, project and repository names, ticket numbers and titles, and event types/timestamps are sent back to the Mac. Chat replies, comment bodies, and session IDs stay on the server. Because it runs local SSH and the Swift popover, the plugin uses the **trusted-worker** execution mode, which has your Mac user’s file and network access.

## Development

From `extensions/orca`:

- `orca plugin dev load . --json` / `orca plugin dev unload . --json` to load or unload a live dev copy.
- `orca plugin test . --json` and `orca plugin check . --json` to run Orca’s plugin checks.
- `node --test src/*.test.mjs` to run the test suite directly (requires Node.js 22+ and Python 3.10+; set `PYTHON` to override the interpreter path).

[MIT license](LICENSE)
