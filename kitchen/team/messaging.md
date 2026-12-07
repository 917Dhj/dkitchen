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

- **Targets**: a session UUID, `claude:<id>`, `agy:<id>`, a session name, `--role <role>` (a standing role held via `ding role take`), or a ticket: `OWNER/REPO#42` or the ticket's URL (independent of the current directory), or `'#42'` (this directory's repo; quote the `#`). A ticket resolves to its latest `Codex owner:` or `Claude owner:` line. With no owner line and comments from more than one session, `ding` refuses and lists the candidates.
- **`new`**: creates a saved Codex session in `--cwd`, names it, sends the first message, and prints only the session UUID. It does not wait for the reply. On failure it prints the failed stage and, if known, the UUID; check `ding board` before retrying, since a retry can create a second session. For a ticket's executor, add `--issue N` and keep `--name` to a few words: the repo's `.dkitchen.toml` adds the ticket prefix (by default `【#42】Ablation`), and the first message asks the session to post its `Codex owner:` line. Until it does, address it by UUID.<!-- module:split --> `--cwd` is a worktree of the code repo; `ding` tells the executor where the kitchen and its rules are.<!-- /module:split -->
- **`board`**: loaded sessions of this repo and its worktrees, with name, status, ticket, and the first paragraph of the latest reply. `--all` lists every session and is slow.
- **`read`**: the latest final reply; `--head` prints only its first paragraph. **`status`**: the session's status as JSON. **`info`**: the session's ID, name, working directory, and status as JSON; use it to check a name after `new` or `rename`, or to see which session a UUID or ticket points to.
- **`send` to a standing role**: exit 0 means the holder's watch has the message. Exit 3 (`no_listener`) means no watch reads that role's inbox right now: the message waits there, and the holder reads it when its watch starts again, or the next holder when it takes the role. Do not resend; the orchestrator's watch reports a role that leaves a message unread.
- **`send`**: when the receiver is idle, `ding` confirms the message started running; when it is busy, `ding` returns once the message is queued, and the message runs after the current turn. Started is not finished: the result is the receiver's reply on the ticket. On a nonzero exit (`queued`, `unknown`), check the send log before sending again, since a resend can make the receiver do the work twice. `--from` names the sender; long messages go in `--message-file`. Every send is logged in `~/.local/state/ding/sent.jsonl`.
- **A new decision for a busy receiver**: `--steer` puts the message into the receiver's current turn, where it is read at the next step (`steered`); `--supersede` first deletes your own earlier messages still queued for that receiver; `--interrupt` stops the current turn first, only when that work is known to be obsolete. `ding relay` uses `--steer --supersede` unless given `--queue`.
