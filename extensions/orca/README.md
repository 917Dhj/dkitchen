# dkitchen Watch

English · [简体中文](README.zh-CN.md)

Click **Kitchen** in Orca’s status bar on your Mac to see tickets awaiting your reply and the three most recently changed tickets. Hover for a full title, click a ticket to open it on GitHub, or click the role count to see which Bots are working. The popover is in Chinese.

![Kitchen overview with sample projects and recent activity](assets/cover.jpg)

[Tickets awaiting a reply](assets/tickets.jpg) · [Bot roles](assets/roles.jpg) · All screenshots use fictional data.

## Before installing

- **Mac** — Orca desktop 1.4.248 or later, macOS 13 or later, and Apple Command Line Tools or Xcode with Swift 6. Check `xcrun swiftc --version`. If the tools are missing, run `xcode-select --install`. You do not need dkitchen on the Mac.
- **Linux** — Use the same account that runs Orca and holds the [Bot roles](https://github.com/917Dhj/dkitchen/blob/develop/docs/ding.md#taking-a-standing-role-in-an-orca-bot). Check that `~/.local/bin/ding role take --help` offers `--via {orca-bot}`. The `v0.7.1` tag lacks the Orca module. For a fresh setup, run `pipx install .` with Python 3.10+ at the root of the same dkitchen revision as this plugin. The probe uses the Python interpreter next to the resolved `ding` executable.

## Install from a checkout

1. On your Mac, verify the server's SSH host key and check that `ssh -o BatchMode=yes my-ssh-alias true` succeeds. Replace `my-ssh-alias` with your own SSH alias.
2. Create `~/.config/dkitchen-orca/config.json` outside the checkout, readable only by you. The worker reads it on startup.

   ```json
   { "host": "my-ssh-alias" }
   ```

3. Review the source and permissions. This is a **trusted worker**. It can access files and the network as your Mac account, even though it requests no additional Orca capabilities. From the dkitchen repository root, run the following commands and review the fingerprint if Orca asks for approval.

   ```sh
   cd extensions/orca
   orca plugin validate . --json
   orca plugin inspect . --json
   orca plugin install . --json
   ```

On first launch the worker compiles `native/Peek.swift` locally and caches the helper under `~/Library/Caches/dkitchen-orca/`. If the build fails, hover over **Kitchen** for details, fix the cause and click to retry.

After editing the config, run `orca plugin restart local.dkitchen-watch --json`. Use `orca plugin logs local.dkitchen-watch --json` to diagnose a problem or `orca plugin uninstall local.dkitchen-watch --json` to remove the local installation.

## Data and permissions

One persistent SSH connection runs a temporary Python process on one Linux host. Every 15 seconds it discovers that account's registered Orca Bot roles, checks local Orca state and reads dkitchen’s existing GitHub cache. It does not start watches, claim mail, send messages or call GitHub on refresh. Visiting a ticket opens GitHub in your browser.

The Mac receives role summaries, project and repository names, ticket numbers and titles, event types and timestamps. Comment bodies, chat replies and session IDs stay on the server. Missing, stale (over five minutes) or full (100 items) waiting lists show an unknown count. Activity can be incomplete. The probe uses private dkitchen interfaces including `roles._latest` and `orca._metadata`, so retest it when upgrading the server.

## Development

From this directory run `orca plugin test . --json` and `orca plugin check . --json`. You can also run `node --test src/*.test.mjs` with Node.js 22+. Tests use simulated hosts and Python 3.10+ (`python3` on PATH, or set `PYTHON` to the interpreter's absolute path).

[MIT license](LICENSE)
