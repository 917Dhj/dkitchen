# dkitchen Watch

English · [简体中文](README.zh-CN.md)

When your kitchen runs on a Linux server and you use Orca on a Mac, click **Kitchen** in Orca’s status bar to see tickets awaiting your reply, the three most recently updated tickets, and which Bots are working—without switching to a terminal or refreshing GitHub. Hover for a full title, click a ticket to open it on GitHub, or click the role count to inspect each Bot’s status. The popover UI is in Chinese.

![Kitchen overview with sample projects and recent activity](assets/cover.jpg)

More previews: [Tickets awaiting a reply](assets/tickets.jpg) · [Bot roles](assets/roles.jpg) (all screenshots use fictional data).

## Before installing

- **Mac** — Orca desktop 1.4.248+, macOS 13+, and Xcode or Apple Command Line Tools with Swift 6 (check with `xcrun swiftc --version`; run `xcode-select --install` if missing). You do not need dkitchen on the Mac.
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

3. Review the source and permissions, then install from the dkitchen repository root (confirm the fingerprint if Orca asks for approval):

   ```sh
   cd extensions/orca
   orca plugin validate . --json
   orca plugin inspect . --json
   orca plugin install . --json
   ```

On first launch, the plugin compiles the native popover locally with Swift and caches it under `~/Library/Caches/dkitchen-orca/`. If the build fails, hover over **Kitchen** for details, fix the issue, and click to retry.

After editing the config, reload with `orca plugin restart local.dkitchen-watch --json`. Use `orca plugin logs`, `orca plugin update`, or `orca plugin uninstall local.dkitchen-watch --json` to inspect logs, update, or remove the plugin.

## Data and permissions

The plugin connects to one Linux host over a persistent SSH session and reads role states plus dkitchen’s existing GitHub cache every 15 seconds. It is strictly read-only: it does not start watches, send or claim mail, or call GitHub on refresh (clicking a ticket opens GitHub in your browser). If the cache is missing or stale, the waiting count is shown as unknown.

Only role summaries, project and repository names, ticket numbers and titles, and event types/timestamps are sent back to the Mac. Chat replies, comment bodies, and session IDs stay on the server. Because it runs local SSH and the Swift popover, the plugin uses the **trusted-worker** execution mode, which has your Mac user’s file and network access.

## Development

From `extensions/orca`:

- `orca plugin dev load . --json` / `orca plugin dev unload . --json` to load or unload a live dev copy.
- `orca plugin test . --json` and `orca plugin check . --json` to run Orca’s plugin checks.
- `node --test src/*.test.mjs` to run the test suite directly (requires Node.js 22+ and Python 3.10+; set `PYTHON` to override the interpreter path).

[MIT license](LICENSE)
