# Messaging sessions (ding)

`ding` shows what executor sessions are doing, sends messages between sessions (Codex, Claude Code, and Antigravity `agy`), and starts new Codex sessions. Install it with `pipx install dkitchen`; the full guide is at https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md. Standing roles message each other with `ding send --role <role> --message …`, which finds the role's current holder with `ding role`; the message wakes the holder through its watch. `ding send` sets `--from` to your role when you hold exactly one and give none.

```bash
ding new --cwd /path/worktree --issue 42 --name 'Ablation' --message-file /path/brief.md
ding board
ding role
ding read --head '#42'
ding read --head --role Designer
ding status '#42'
ding info '#42'
ding send '#42' --from Orchestrator --message-file /path/message.md
ding send --role Designer --message '#42 has a discrepancy, see the ticket'
```

- **Targets** include a session UUID, `claude:<id>`, `agy:<id>`, a session name, `--role <role>` or a ticket. Use `OWNER/REPO#42` or the ticket URL from any directory. Quote `'#42'` for this repo. A ticket resolves to its latest `Codex owner:`, `Claude owner:` or `Agy owner:` line. The `Orca executor:` marker routes a Codex claim to its Chat. With no owner line and comments from multiple sessions, `ding` lists the candidates.
- **Native Codex** is the default. `ding new` creates a saved session in `--cwd`, names it, sends the first message and prints only the session UUID. On failure, check the reported stage, UUID if known and `ding board` before retrying. For a ticket, add `--issue N` and keep `--name` short. The repo's `.dkitchen.toml` adds the ticket prefix (by default `【#42】Ablation`). Address the session by UUID until it runs `ding claim`.<!-- module:split --> Use a worktree of the code repo for `--cwd`. `ding` tells the executor where the kitchen and its rules are.<!-- /module:split -->
- **`board`**: loaded sessions of this repo and its worktrees, with name, status, ticket, and the first paragraph of the latest reply. `--all` lists every session and is slow.
- **`read`**: the latest final reply; `--head` prints only its first paragraph. **`status`**: the session's status as JSON. **`info`**: the session's ID, name, working directory, and status as JSON; use it to check a name after `new` or `rename`, or to see which session a UUID or ticket points to.
- **Standing roles.** For an Orca Bot, exit 0 means its local inbox holds the message. For a native inbox, exit 0 means a listener is running. Exit 3 (`no_listener`) leaves the message queued for the holder's watch or its successor. Do not resend. The orchestrator's watch reports unread mail.
- **Native Codex delivery.** When the receiver is idle, `ding` confirms the message started running. When busy, it queues the message. Check the ticket for the receiver's reply. On `queued` or `unknown`, check the receipt before sending again. Use `--from` to name the sender and `--message-file` for long messages. The default send log is `~/.local/state/ding/sent.jsonl`.
- **A new decision for a busy native Codex session.** `--steer` puts the message into the current turn. `--supersede` withdraws your earlier queued messages to that receiver. `--interrupt` stops the current turn first, only when the work is known to be obsolete. `ding relay` uses `--steer --supersede` unless given `--queue`.

## Orca Codex executors

Choose the route per ticket, independently of Bot roles. Use one host and one shared `ding` state directory. Pass the root of an existing linked Git worktree recognized by local Orca. A folder workspace or main checkout cannot receive the assignment.

```bash
ding new --via orca --executor codex --issue 42 --cwd "$WT" --name 'Ablation' --message-file brief.md
```

- Keep the client message ID. Only the dispatched Chat can claim from that worktree. After the claim, use the ticket to address it. `ding relay 42 --queue --message 'Read the latest ruling'` queues a message. Leave out `--to`, `--steer`, `--supersede` and `--interrupt`. Use `--from NAME` on `ding send` to sign as a named sender.
- `accepted` means the Chat took the message. Check `ding delivery ID` for the turn result. For a job, use `ding delivery ID --record PATH` with the exit record. Check the ticket for the actual result. A missing reply is no reason to resend, repost a ruling, rerun the job or dispatch a second executor.
- Once the Chat has finished, the operator checks outstanding receipts on the original host and runs `ding release 42` before `ding close 42 --dry-run`. Closing keeps the Chat and worktree.
