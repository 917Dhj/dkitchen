# Messaging sessions (ding)

`ding` shows what executor sessions are doing, sends messages between sessions (Codex, Claude Code, and Antigravity `agy`), and dispatches executors. Install it with `pipx install dkitchen`; the full guide is at https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md. Standing roles message each other with `ding send --role <role> --message …`, which finds the role's current holder with `ding role`; the message wakes the holder through its watch. `ding send` sets `--from` to your role when you hold exactly one and give none.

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

- **Targets** include a session UUID, `claude:<id>`, `agy:<id>`, a session name, `--role <role>` or a ticket. Use `OWNER/REPO#42` or the ticket URL from any directory. Quote `'#42'` for this repo. A ticket resolves to its latest `Codex owner:`, `Claude owner:` or `Agy owner:` line. The `Orca executor:` marker routes a Worker claim to its Orca Dispatch. With no owner line and comments from multiple sessions, `ding` lists the candidates.
- **Dispatch.** `ding new` uses `[executor] via` (default `auto`). A verified Bot holding a unique role in this kitchen dispatches [Orca Workers](#orca-workers) from its owner's Home Chat. Native sessions and shells outside Orca dispatch natively. In other Orca chats and terminals, choose a route explicitly. Use `--via auto|native|orca` to override the route. The agent comes from `[executor] default` (initially `codex`) or `--executor codex|claude|agy`. A failed Worker launch never switches to native.
- **Native Codex.** `ding new` creates a saved session in `--cwd`, names it, sends the first message and prints only the session UUID. On failure, check the reported stage, UUID if known and `ding board` before retrying. For a ticket, add `--issue N` and keep `--name` short. The repo's `.dkitchen.toml` adds the ticket prefix (by default `【#42】Ablation`). Address the session by UUID until it runs `ding claim`.<!-- module:split --> Use a worktree of the code repo for `--cwd`. `ding` tells the executor where the kitchen and its rules are.<!-- /module:split -->
- **`board`**: loaded sessions of this repo and its worktrees, with name, status, ticket, and the first paragraph of the latest reply. `--all` lists every session and is slow.
- **`read`**: the latest final reply; `--head` prints only its first paragraph. **`status`**: the session's status as JSON. **`info`**: the session's ID, name, working directory, and status as JSON; use it to check a name after `new` or `rename`, or to see which session a UUID or ticket points to.
- **Standing roles.** For an Orca Bot, exit 0 means its local inbox holds the message. For a native inbox, exit 0 means a listener is running. Exit 3 (`no_listener`) leaves the message queued for the holder's watch or its successor. Do not resend. The orchestrator's watch reports unread mail.
- **Native Codex delivery.** When the receiver is idle, `ding` confirms the message started running. When busy, it queues the message. Check the ticket for the receiver's reply. On `queued` or `unknown`, check the receipt before sending again. Use `--from` to name the sender and `--message-file` for long messages. The default send log is `~/.local/state/ding/sent.jsonl`.
- **A new decision for a busy native Codex session.** `--steer` puts the message into the current turn. `--supersede` withdraws your earlier queued messages to that receiver. `--interrupt` stops the current turn first, only when the work is known to be obsolete. `ding relay` uses `--steer --supersede` unless given `--queue`.

## Orca Workers

Pass `--issue N` for an existing ticket or `--parent N` to create and dispatch a sub-ticket. If a sub-ticket was created, check it and any dispatch record before retrying. Use one host and one shared `ding` state directory. Pass the exact root of a Git checkout recognized by local Orca as `--cwd` (`$WT` below). Ordinary subdirectories and Folder workspaces are ineligible.

For runs that leave code unchanged, Workers on different tickets can share the main checkout. Files are shared, so keep the branch unchanged and give each run separate output and scratch paths. For code changes, use a dedicated linked worktree per ticket. `ding claim` registers only linked worktrees.

```bash
ding new --via orca --executor codex --issue 42 --cwd "$WT" --name 'Ablation' --message-file brief.md
```

- Keep the Dispatch ID. A Bot delegates directly. A native caller uses a temporary Orca terminal with no extra model. The Worker runs `ding claim` at the checkout root to receive the assignment.
- While waiting for review, approval, a decision, CI or a long-running job, follow the ticket's status rules and end only the turn. Leave the Dispatch open for notifications. Use `ding launch` for your own jobs. It retries the exit wake while Orca confirms a busy turn is preventing delivery. Send `worker_done` once the entire assignment succeeds or definitively fails.
- Address the claimed Worker by ticket. `ding relay 42 --queue --message 'Read the latest ruling'` targets that Dispatch without starting a follow-up. A busy Worker may refuse the handoff. Leave out `--to`, `--steer`, `--supersede` and `--interrupt`.
- Check an accepted handoff with `ding delivery ID`. For a job, add `--record PATH` with its exit record. A read receipt confirms delivery. Use `ding read '#42'` for the completed Worker's report. Preserve uncertain receipts and avoid resending, rerunning a job or dispatching a second executor.
- If Worker identity checks keep failing or Orca changes runtime before delivery, the orchestrator’s `ding watch` on the dispatch host reports the missed wake. Check `ding status --issue 42` and the job record before contacting the Worker. The job has already exited.
- Check outstanding receipts on the original host. After success, run `ding release 42`. For a verified failure, decide whether to continue in the same Worker Chat first. Use `ding release 42 --failed` only to acknowledge the final failure. Both forms of release list exited jobs with refused or unsent wakes, including those from verified earlier Dispatches. Review their exit codes. Unknown deliveries still block release. The ticket stays open and keeps its dispatch record. Preview closure separately with `ding close 42 --dry-run`.
