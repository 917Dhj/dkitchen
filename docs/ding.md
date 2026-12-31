# 🛎️ ding

`ding` is the bell in the kitchen. It creates Codex sessions, lets one agent session message another, and wakes a session when the long job it started has finished.

It talks to native Codex sessions through the Codex App Server. A ticket can also go to a [Worker in Orca](#dispatch-an-orca-executor). Claude Code and Antigravity (`agy`) sessions can message Codex sessions and each other with `ding send` (including `--role NAME` for standing roles), and receive messages and wake-ups through a file inbox: a Claude Code executor listens on it with `ding inbox --wait`, a standing role with its `ding watch` (see [Claude Code executors](#claude-code-executors-claim-and-inbox) and [Role holders](#role-holders-role)).

- [Before you start](#before-you-start)
- [A quick tour](#a-quick-tour)
- [Create a session: `new`](#create-a-session-new)
- [Choosing a session](#choosing-a-session)
- [Dispatch an Orca executor](#dispatch-an-orca-executor)
- [Closing a ticket: `own` and `close`](#closing-a-ticket-own-and-close)
- [Rename a session: `rename`](#rename-a-session-rename)
- [See what everyone is doing: `board`](#see-what-everyone-is-doing-board)
- [Read a session: `read`, `status`, and `info`](#read-a-session-read-status-and-info)
- [Send a message: `send`](#send-a-message-send)
- [Run a long job: `launch`](#run-a-long-job-launch)
- [Wrap a command yourself: `run`](#wrap-a-command-yourself-run)
- [Kitchen commands](#kitchen-commands)
- [Taking a standing role in an Orca Bot](#taking-a-standing-role-in-an-orca-bot)
- [Waking an Orca Bot with a background command](#waking-an-orca-bot-with-a-background-command)
- [Scheduling an Orca Bot wake](#scheduling-an-orca-bot-wake)
- [One kitchen for several code repositories](#one-kitchen-for-several-code-repositories)
- [A kitchen in its own repo](#a-kitchen-in-its-own-repo)
- [Files `ding` keeps](#files-ding-keeps)
- [When a wake-up does not arrive](#when-a-wake-up-does-not-arrive)

## Before you start

You need:

- Linux or macOS (`ding` uses Unix sockets and file locks), with `tmux` for `launch` and Codex `watch --background`
- Python 3.10 or later
- For native Codex, an App Server running under your user. `ding` uses its experimental queue API, tested with `codex-cli 0.162.0` and `0.177.4`; other Codex versions may behave differently.
- The `gh` CLI, logged in, if you want to address sessions by GitHub issue

Install with pipx:

```bash
pipx install dkitchen
```

Or into a virtual environment:

```bash
python3 -m venv ~/.venvs/dkitchen
~/.venvs/dkitchen/bin/python -m pip install dkitchen
export PATH="$HOME/.venvs/dkitchen/bin:$PATH"
```

Use `--socket PATH` to select one local App Server explicitly. For `run` and `launch`, put it before the `--`. For a session on another machine, SSH there and run `ding` on that machine.

Without an override, `ding` asks `codex app-server daemon version` for the running daemon's socket. `new` and `board` use that daemon. If the CLI cannot report a running daemon, `ding` falls back to scanning `/tmp/codex-daemon-<your uid>`.

For an existing session, `ding` also checks other live sockets in that directory. It counts symlinks to the same socket once. When Codex reports a running daemon, a separate `desktop-*.sock` that rejects the WebSocket handshake with HTTP 401 does not block routing. A 401 from the default daemon or any other probe failure still blocks automatic routing.

A name must identify one session UUID. If several daemons share the same session store, exactly one must have that UUID loaded (`idle` or `active`) and the others must report `notLoaded`. To resolve an ambiguity, specify the UUID or select the daemon with `--socket PATH`.

### macOS notes

- Install `tmux` and `gh` with `brew install tmux gh`, and install `ding` with `pipx install dkitchen` or `python3 -m pip install dkitchen`.
- When using Codex, start its daemon with `codex app-server daemon start`.
- `ding board`'s unwrapped-process audit ([below](#jobs-nobody-will-be-woken-for)) uses `/proc` and runs only on Linux; on macOS it is skipped quietly. `ding close` checks live processes holding a scratch directory with `lsof` on macOS.
- For long watches or unattended overnight runs (`/goodnight`), macOS sleep pauses tmux jobs and watches: keep the Mac on AC power with the lid open (or use a desktop Mac), keep `caffeinate -i -m -s` running in its own terminal/tmux session (or wrap a foreground session or foreground `ding watch` — not `ding watch --background`, which exits immediately), and keep your login Keychain unlocked so `gh` and agent credentials stay accessible.

### Check a Codex upgrade

From a dkitchen checkout with the development dependencies installed, run:

```bash
DKITCHEN_CODEX_COMPAT=1 python -m pytest -q tests/test_codex_compat.py
```

The suite uses `codex` on PATH or the executable specified by `CODEX_BIN`. It needs tmux. The tests start a private App Server with a temporary home, a loopback model stub, and isolated tmux sessions. They exercise queueing, steering, cancellation, a Desktop peer returning HTTP 401, notification receipts, and restart recovery. The watch test drives repeated batches with simulated GitHub activity and overlapping direct messages. The test harness rearms the watch after each batch. It does not test whether a model remembers to rearm it.

## A quick tour

```bash
ding new --cwd /work/repo --name 'Evaluation runner' --message 'Review the evaluation config.'
ding board                                           # sessions in this repo, their tickets and jobs
ding read --head '#42'                               # first paragraph of the latest reply on ticket #42
ding send '#42' --from orchestrator --message 'GPU 5 is free now; go ahead with stage 2.'
ding launch eval-42 -- python evaluate.py            # run in tmux; wake me when it exits
```

## Create a session: `new`

In the `[executor]` section of [.dkitchen.toml](#dkitchentoml), `via` selects where executors run and `default` selects the agent. Override either setting for one dispatch with `--via` or `--executor`.

| Route (`--via`) | What happens |
| --- | --- |
| `auto` (default, including after an upgrade) | From an Orca Bot's owner Home Chat, `ding` verifies that the Bot holds exactly one standing role in this kitchen and starts an [Orca Worker](#dispatch-an-orca-executor). A native session or shell outside Orca uses the native route. |
| `native` | Use the agent's native workflow, even from an Orca Bot. |
| `orca` | Dispatch an Orca Worker, even from a native session. |

In an ordinary Orca chat or Orca terminal, `auto` cannot verify a standing Bot. Choose `--via native` or `--via orca` explicitly. If verification or Worker launch fails, `ding` stops without switching routes. Check any [unconfirmed dispatch](#recover-a-dispatch-or-hand-it-back) before retrying.

The following examples assume native Codex. For an unticketed session from an Orca Bot, add `--via native`.

```bash
session_id=$(ding new --cwd /work/repo --name 'Evaluation runner' --message 'Review the evaluation config.')
printf '%s\n' 'Review the evaluation config.' | ding new --cwd /work/repo --name 'Evaluation runner' --message -
ding new --cwd /work/repo --name 'Evaluation runner' --message-file brief.md
ding new --cwd /work/worktree-57 --issue 57 --name 'Ablation' --message-file brief.md   # named 【#57】Ablation
```

For native Codex, `new` creates a saved, interactive session through the existing Codex Desktop SSH App Server. Run it on the same host and under the same user as that App Server. The session appears in Desktop and can be continued there.

`--cwd`, `--name`, and one of `--message` or `--message-file` are required. The working directory must exist. `ding` resolves its path and uses that directory, including a subdirectory or a directory outside Git. The title and first message must contain non-whitespace text; their text is sent unchanged. `--message -` reads the first message from stdin, and `--message-file PATH` reads it from a UTF-8 file. `--socket PATH` selects an existing App Server socket.

`--issue N` starts the session for ticket `#N` in the kitchen that owns `--cwd`. For a [linked code repository](#one-kitchen-for-several-code-repositories), the ticket stays in its kitchen repository. `--name` is still required and should be a short title; `ding` fills it into the `[sessions] name` template from [.dkitchen.toml](#dkitchentoml), by default `【#{issue}】{name}`, so `--issue 57 --name 'Ablation'` names the session `【#57】Ablation`. `ding` writes nothing to GitHub for it. Instead, the first message opens with one paragraph asking the new session to claim the ticket with [`ding claim`](#claude-code-executors-claim-and-inbox):

```text
You own ticket 917Dhj/my-repo#57. Before anything else, run `ding claim 917Dhj/my-repo#57` and do what it prints.
```

Until the session has claimed it, `'#57'` does not resolve to the new session; pass its UUID instead.

**Dependencies.** A ticket body may hold one line that starts with `[watch] depends_line` (default `Depends on:`), naming the tickets that must finish first as `#N` or `OWNER/REPO#N`. `--issue N`, `--parent N` (which reads the parent's body), and [`ding claim`](#claude-code-executors-claim-and-inbox) look each one up with `gh` and refuse while any is open, listing them; a ticket with no such line, or no references on it, is never held. A lookup that fails refuses too. `--deps-open REASON` goes ahead anyway and leaves the reason on the ticket: `claim` puts it in its claim comment, `--parent` in the new sub-ticket's body, and `--issue` adds `--deps-open REASON` to the `ding claim` command in the first message, so the executor's claim passes and records it. The check runs before anything is opened.

A ticket has one executor. `--issue N` reads the ticket's owner lines first and refuses while any of those sessions is still working: a Codex session that is not archived, or a Claude Code / Antigravity (`agy`) session whose inbox waiter is running, or that claimed the ticket, started a waiter, or read its inbox in the last 30 minutes (an `agy` session already marked `archived` in Antigravity Desktop counts as stopped). When the Codex App Server cannot be reached, `ding` warns and checks only the inbox owners. Give each run its own sub-ticket instead, or pass `--via native --replace` to hand a native ticket to a new owner (the new owner line then wins).

`--parent N` opens that sub-ticket for you: a new ticket titled `--title` (default: `--name`), whose body is the `[sessions] parent` line (default `Parent: #N`), attached to `#N` as a GitHub sub-issue. The new session then owns the sub-ticket exactly as with `--issue`. This is the one form of `new` that writes to GitHub. If the ticket opens but cannot be attached, no session starts, and the error names the new ticket. Pass `--show-recent` (off by default) to print open issues created or updated in the last 24 hours on stderr before opening a session or sub-ticket.

```bash
ding new --cwd /work/worktree-57 --parent 57 --title '27B v9 run' --name '27B v9' --message-file brief.md
```

**Which executor.** Both routes use `[executor] default` (initially `codex`). Use `--executor codex|claude|agy` to choose an agent for one dispatch. The following behaviors apply to the native route.

- **`claude`** (and any dispatch with `--print`): `ding` cannot open a Claude Code session, so `new` runs the owner check, prints the complete first message to stdout, and creates nothing. `--cwd` and `--name` are then optional; with `--cwd`, the message also says which directory to work in.
- **`agy`**: inside Antigravity Desktop SSH (when `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are set), `new` creates a live Desktop sidebar conversation via `ConversationService/CreateConversation`, sets its title, optional model (`--model` or `[executor] agy_model`), and project (`--project`, `[executor] agy_project`, or `$ANTIGRAVITY_PROJECT_ID`), and prints `agy:<id>`. Outside Antigravity (for example from a Claude Code orchestrator), `new` follows `[executor] agy_fallback`: by default `"tmux"`, which needs `--issue` or `--parent` and launches an unattended `agy --mode auto --dangerously-skip-permissions -i` session in a dedicated tmux session (trusting `--cwd` and any `--add-dir <kitchen>` for that session only via `--settings`, and passing `--project` when one is set). It names the tmux session on stderr and prints nothing on stdout: the session has no `ding` address until it runs `ding claim`, so send to the ticket (`'#57'`), whose `Agy owner:` line then names it. The prompt reaches `agy` through a private file the session deletes once read; set `agy_fallback = "print"` (or pass `--print`) to print the first message instead.

```bash
ding new --issue 57 --message-file brief.md                     # [executor] default = "claude": prints the message
ding new --issue 57 --executor claude --cwd /work/wt-57 --message-file brief.md
ding new --issue 57 --executor agy --cwd /work/wt-57 --name 'Ablation' --message-file brief.md
```

For native Codex, after the App Server accepts the first turn, `new` prints only the session UUID to stdout and exits with code 0. It does not wait for the reply. Use that UUID to continue or inspect the session:

```bash
ding status "$session_id"
ding read "$session_id"
ding send "$session_id" --message 'Also check the dataset paths.'
```

On failure, `new` exits with a nonzero code and prints the failed stage to stderr, along with the UUID if creation was confirmed. A lost or malformed creation reply can leave a session whose UUID is unknown. Inspect Desktop or `ding board` before retrying. If naming or the first turn fails, the created session remains available. `ding` never retries these requests or deletes the session.

## Choosing a session

Every command that talks to one session (`read`, `status`, `info`, `rename`, `send`, `run`) takes a target in any of these forms:

| Target | Example |
| --- | --- |
| Session UUID | `019a2b3c-...` |
| Claude Code session id | `local_…`, or `claude:<id>` for any id |
| Antigravity (`agy`) session id | `agy:<conversation_id>` |
| Standing role (`send`, `read`, `status`, `info`, `run`) | `--role Designer` |
| Exact session name, as shown by `board` | `'Evaluation runner'` |
| Issue in the current repo | `'#42'` or `--issue 42` |
| Issue in any repo | `917Dhj/my-repo#42` |
| Issue or PR link | `https://github.com/917Dhj/my-repo/issues/42` |

Quote `'#42'`, or your shell will treat it as a comment. Links to `/pull/42` work too; query strings and `#issuecomment-...` fragments are ignored.

**How an issue finds its session.** Executors sign their issue comments with a line naming their session:

```text
Codex owner: 019a2b3c-...      # "this ticket is mine"
Codex session: 019a2b3c-...    # "this comment came from me"
Claude owner: local_…          # the same, for a Claude Code executor
Agy owner: 5f2a2ff6-...        # the same, for an Antigravity (agy) executor
```

`ding claim` posts the owner line, so executors do not write it by hand. `ding` looks at the issue body and every comment:

1. If any owner line exists (`Codex owner:`, `Claude owner:`, or `Agy owner:`), the **latest** one wins. When a ticket changes hands, the new executor posts its own owner line.
2. Otherwise, all `Codex session:` lines must name the same session.
3. If they name different sessions, `ding` refuses and lists the candidates with their status and latest comment. Pick one by UUID or name.

When a name matches several sessions, or none, `ding` shows the candidates instead of guessing.

A bare UUID is a Codex session unless an inbox waiter (Claude Code or `agy`) has run under that id or recorded it as its transcript id. `rename` works on Codex sessions and (inside Antigravity Desktop SSH) on `agy:<id>` sessions via `ConversationService/UpdateConversation`; `read`, `status` and `info` also read Claude Code and `agy` sessions (with `agy` sessions enriched with Desktop title, `runState`, and `archived` when `ConversationService` is reachable), as [below](#read-a-session-read-status-and-info).

## Claude Code executors: `claim` and `inbox`

`ding` cannot push a message into a Claude Code or Antigravity (`agy`) session, so the session pulls. It keeps `ding inbox --wait` running as a background task; when a message arrives, the waiter prints it and exits, and the host wakes the session. The session starts the waiter again at once, then handles what it read; a message that arrives meanwhile wakes it again. A standing role (Claude Code or `agy`) needs no separate waiter: its `ding watch` holds the same listener, so it keeps one background task ([below](#role-holders-role)).

```bash
ding claim '#57'            # run by the executor itself: Codex, Claude Code, or agy
ding inbox --wait           # Claude Code / agy executor: a background task, on its own
ding inbox                  # print unread messages without waiting
ding inbox --all            # every message, read or not
```

**`claim`** reads the calling session's identity (`CODEX_THREAD_ID`, `CLAUDE_CODE_HOST_SESSION_ID`/`CLAUDE_CODE_SESSION_ID`, or `ANTIGRAVITY_CONVERSATION_ID`) and posts on the ticket a status block saying work has started, the owner line, and the session line. It refuses while another working executor owns the ticket, unless `--replace`, and while a ticket on its [dependency line](#create-a-session-new) is open, unless `--deps-open REASON`. When the session's directory is a git worktree other than the repository's main checkout, `claim` also registers it for the ticket, so [`ding close`](#closing-a-ticket-own-and-close) can check whether to remove it. Then it prints the next step: for a Claude Code or `agy` session, starting the waiter.

`claim` accepts a bare positive ticket number (`ding claim 57`, normalized to `'#57'`), `'#57'`, `OWNER/REPO#57`, or the issue URL.

**Delivery.** `send`, `relay`, the notifications of `rule` and `review --ticket`, and the exit wake of `launch` reach a Claude Code session by appending to its inbox:

| Outcome | Meaning | Exit |
| --- | --- | --- |
| `inbox_queued` | A waiter is running; the session reads the message when the waiter wakes it | 0 |
| `no_listener` | No waiter or watch is running; the message stays in the inbox for the next `ding inbox --wait` or `ding watch`, or for the next holder of a standing role. Do not resend: the orchestrator's `ding watch` reports the missing waiter | 3 |

Any other failure exits 1. Pass `--allow-no-listener` on `ding send` when a durable inbox write with no live waiter is acceptable: `ding` reports `inbox_queued` on stderr and exits 0 while still recording `outcome: "no_listener"` in `sent.jsonl`. `relay` and `rule` treat both outcomes as delivered: the comment is left, the command exits 0, and after `no_listener` it says so on stderr. `--supersede` withdraws the sender's earlier unread messages. A Claude Code session reads its inbox between turns, so `--steer` queues there, and `--interrupt` is refused.

Run the waiter alone: no `&`, no redirection, nothing chained before it, the same as `ding watch`. Only one waiter runs per session; a second exits at once. The waiter marks messages read only after printing them, so a waiter killed in between prints them again rather than losing them.

**Seeing Claude Code executors.** `claim` records the ticket and working directory, and each waiter its transcript id, start, a heartbeat every minute, and its stop. From these, `board` lists a Claude Code session ([below](#see-what-everyone-is-doing-board)) while its waiter runs and for 24 hours after its last activity, `read` prints the last reply in its transcript, and the orchestrator's `ding watch` reports an in-progress executor whose waiter has been gone for `[watch] executor_listener_minutes`. All of this reads files on the host where the session runs.

## Dispatch an Orca executor

With [automatic routing](#create-a-session-new), an agy Bot holding a standing role can dispatch a Codex Worker by running `ding new` with the defaults. A native Claude Code orchestrator can choose an agy Worker with `--via orca --executor agy`.

Use one host, one local Orca runtime and the same `ding` state directory (`${XDG_STATE_HOME:-~/.local/state}/ding`) for dispatch, claim and handback. Upgrade every client that handles these tickets first. Enable and sign in to the chosen agent in Orca. The local account, its tools and the checkout must be trusted. A Worker runs with the permissions you give it in Orca.

Use `--issue N` for an open ticket with no active or unverified owner, or `--parent N` to create and dispatch a sub-ticket. Register the **code repository** as a Git project in Orca, even if you already registered a separate kitchen repository.

Set `WT` to the exact root of an existing Git checkout recognized by local Orca. Ordinary subdirectories and Folder workspaces are ineligible. `ding` determines how to use the checkout from `--cwd`.

- **Main checkout.** Workers on different tickets can run concurrently in separate sessions with distinct Dispatch IDs. `ding` provides no filesystem isolation. Leave the source and branch unchanged and use separate output and scratch paths for each run.
- **Linked worktree.** Use a dedicated worktree for a ticket that changes code. It stays exclusive to that ticket. You can create it with your usual tools, including under the main checkout.

```bash
WT=/work/my-project    # main checkout for a run that leaves the code unchanged
orca worktree show --worktree "path:$WT" --environment local --json
ding new --via orca --executor codex --issue 42 --cwd "$WT" \
  --name 'Ablation' --message-file brief.md
```

For a new sub-ticket, substitute `--parent 42` for `--issue 42`. `ding` checks the worktree before creating the sub-ticket. On shared main, a recorded dispatch awaiting claim blocks a repeat with the same parent, title and message. If the child exists but dispatch fails, inspect the child and any dispatch record before proceeding. Repeating `--parent` can create another ticket, especially if GitHub created the child before `ding` could record the dispatch.

Use the kitchen's default agent or override it with `--executor codex|claude|agy`. `--executor agy` selects Orca's `antigravity` agent. Orca controls the Chat or terminal surface and model. Omit `--replace`, `--print`, `--socket`, `--model` and `--project`. To reduce sidebar clutter, enable the relevant external worktree source in Orca and hide sleeping workspaces. Dispatch does not change visibility settings.

1. `ding` reserves the ticket and, for a linked worktree, the checkout. It then calls `orca orchestration worker-start` with the exact path and `--keep-open`. A Bot or Orca terminal owns its Run directly. From outside Orca, a fresh background terminal coordinates the Run without starting another model. It returns the launch receipt promptly and waits up to 24 hours for `worker_done`. Its exit never stops or restarts the Worker.
2. Keep the Run, Task and record path from stderr. Stdout prints `dispatch:<id>` on acceptance. Orca sees the title and claim instructions at startup. The full assignment stays in the private dispatch record until the Worker claims it.
3. The Worker runs the supplied `ding claim OWNER/REPO#42 --orca-worker UUID` command at the worktree root. This checks the live Dispatch, provider, caller and checkout, posts an `Orca executor: worker <uuid>` marker and prints the assignment. The UUID names the local binding. Host paths and Orca IDs stay off the ticket. Stop on a failed claim.
4. When a review, approval, decision, CI check or long-running job is pending, the Worker follows the ticket's status rules and ends its turn. The Dispatch stays open for the next notification. `ding status` reports `working` even between turns.
5. The Worker sends `worker_done` only when the whole assignment succeeds or definitively fails. Either outcome ends the Dispatch. A Bot receives the result in Orca. For an outside coordinator, inspect a verified success with `ding read` on the dispatch host.

### Inspect an Orca executor

Address the claimed Worker by ticket.

```bash
ding status --issue 42
ding info '#42'
ding read --head '#42'
ding relay 42 --queue --message 'Check the latest decision on the ticket.'
```

`status` reports `transport`, `type` and any `blocker`. An open Dispatch or a Worker still finishing its last turn is `working`. A verified successful Dispatch and one matching `worker_done` in the latest 1,000 Run messages are required for `done`. A settled failure with the same checks and a matching failed report is `failed`. Missing, conflicting or stale evidence gives `unknown`. `read` prints the verified completion report. Set `repo` for `board --no-issue-lookup`.

`send`, `relay --queue`, rulings, review verdicts and job notifications target the claimed Dispatch. Only [explicit recovery](#recover-a-dispatch-or-hand-it-back) can change the target. Here `--queue` disables relay's supersede and steer behavior. The Orca handoff requests immediate delivery so a settled Worker cannot spawn a follow-up. A busy or unavailable Worker may refuse it. Only a [job exit wake](#when-a-wake-up-does-not-arrive) can retry a confirmed busy refusal. A caller outside Orca or a Worker notifying itself uses a separate one-shot terminal. Omit `--steer`, `--supersede`, `--interrupt` and relay's `--to`. `rename` is unavailable.

### Recover a dispatch or hand it back

After an Orca restart, check `ding status --issue 42` first. A structured Worker that already finished can still report `done`. Read its report with `ding read '#42'` and use normal handback. The current runtime can read a matching completion receipt without changing the original claim or sending new work.

Continuing a failed or completed assignment in the same Worker Chat can create a new Task and Dispatch. Run `ding recover 42` on the dispatch host to preview the chain. If Orca has no follow-up and the assignment is unfinished, continue it in that same Chat and preview again. Check that every follow-up belongs to this ticket before confirming the final Dispatch ID.

```bash
ding recover 42 --dispatch ctx_example
ding status --issue 42
```

Recovery requires an open ticket with the original claim and a structured Worker. Every handoff must identify the preceding Dispatch, the same Run, Chat and retained terminal resource. A live Worker also needs the original checkout instance. Several handoffs can share one runtime. A gap, a released resource or a different Worker blocks recovery. Keep the checkout until the ticket closes.

Confirmation updates the local address and keeps the original launch receipt and message history. Repeating the same confirmation is safe. Recovery never launches a Worker, resends a message or releases the ticket. For a pending handoff from before the restart, `ding delivery ID` checks the original recipient in the same Run.

- If launch is unconfirmed, inspect the local record and the existing Orca Run. Use `orca orchestration worker-show --dispatch ID --environment local --full --json` when the Dispatch ID is known. Preserve the record. The dispatch record blocks a second launch for that ticket.
- If a claim was interrupted, check the owner marker. The same Worker can repeat `ding claim` to verify a posted claim without posting twice. A missing marker needs manual reconciliation.
- If a handoff lacks confirmation, check [`ding delivery`](#check-a-message-with-ding-delivery) with the client message ID. Never repeat a job to recover a notification.
- If status shows `failed`, decide whether to continue in the same Worker Chat before handing back. For a follow-up, preview and confirm the chain first. To acknowledge the final failure, run `ding release 42 --failed`. This requires a matching failed Dispatch, settled Worker, projection and unique failed `worker_done`, plus the usual job and delivery checks. It records the receipt ID locally and leaves the ticket open. The status stays `failed`. No successful reply is available through `ding read`, and the original dispatch record still prevents a second Orca dispatch on that ticket.
- After success, run `ding release 42` on the dispatch host. Preview closure with `ding close 42 --dry-run`. Both operations preserve the session and worktree.

Both forms of release require a verified final `worker_done` and no running jobs or uncertain deliveries. Check pending IDs with `ding delivery`. If Orca refused a wake or ding can prove it never submitted one, release lists the exited job and its exit code. This includes earlier Dispatches in the same verified `ding recover` history. Review any nonzero exits. Release makes the binding read-only and preserves the original job records.
- To keep future dispatches native, set `via = "native"` under `[executor]` or pass `--via native` for one ticket. Keep using the original host and state for existing Workers and older Codex Chat bindings through handback.

After handback, a native executor can take the ticket with `ding new --issue 42 --via native --replace --cwd PATH --name NAME --message TEXT`. The new session runs the supplied `ding claim OWNER/REPO#42 --replace` command. Both steps verify the original Worker, the handback and the job records. The new owner receives ticket messages. The original Worker stays read-only and its dispatch history remains available for closure checks.

During handback and closure, ding can skip a Codex socket that refuses the WebSocket handshake with HTTP 401 or 403 only when every Codex owner was found elsewhere and every observed state was `idle` or `notLoaded`. Check the skipped endpoints printed on stderr. Their own session states remain unverified. An active or missing owner, a timeout or a protocol error still blocks the operation.

### Missing Worker job records

Worker jobs keep a private [receipt](#when-a-wake-up-does-not-arrive) in the dispatch host's ding state. You can still use `--record` in a scratch directory. If that copy disappears, handback reports the saved exit code. For a pending delivery, use the original record path with `ding delivery ID --record PATH` even after cleanup.

If neither copy has exit evidence, `ding release` lists the lost run IDs and record paths. Verify the results, launch logs and stopped processes independently. Name each lost job explicitly with a reason that covers them all.

```bash
ding release 42 --lost-job "$first_run_id" --lost-job "$second_run_id" --reason "Verified both outputs against the launch logs"
ding close 42 --dry-run
```

Only jobs of this Worker qualify. Each wrapper must have stopped, its lock must be free, and all normal Worker completion, owner, tmux and pending-message checks still apply. The binding keeps each ID, timestamp and reason with the exit code unknown. Repeat the command with additional IDs if records disappear after handback. Keep `--failed` for a verified failed Worker. A corrupt record or uncertain delivery still blocks handback. Never edit the records to force a release.

### Native jobs after Worker handback

After a native Codex, Claude Code or agy session takes over, both `ding close` and another takeover check the successor's jobs. The Worker stays released. Use `--lost-job` only for the original Worker's missing records.

`ding claim` records the native session's latest ticket on this host. `ding launch` and direct `ding run` jobs save that ticket at startup, even in a different working directory. A later claim leaves existing jobs on their original ticket. To target a specific ticket with `ding run`, use the issue address, for example `ding run 'OWNER/REPO#42' ...`. If the claim changes before the tmux wrapper starts, check the ticket before launching again.

1. Run `ding close 42 --dry-run` to see the blocking run IDs. A private receipt preserves the exit code and wake if the scratch record disappears.
2. For an uncertain Codex wake, run `ding delivery "$client_message_id" --record "$original_path"`. A confirmed completed turn clears the delivery check once the wake leaves the queue. For Claude Code or agy, let the session read its inbox. A notification queued for a live listener clears when read. A missed wake with `no_listener` still needs review.
3. If `lost`, `notify_failed` or `notify_unknown` remains, independently check the stopped job, its logs and the result on the ticket. Name every unresolved native run with `--ack-job` and a reason covering them all.

```bash
ding release 42 --ack-job "$run_id" --reason "Checked the exit log and verified the output on the ticket"
ding close 42 --dry-run
```

The acknowledgement records the ticket, owner, run ID, wake state, exit code (or `unknown`), time and reason separately from the Worker binding. Repeating it with the same evidence and reason is safe. If an original Worker record also disappeared after handback, include its own `--lost-job "$worker_run_id"` in the same command.

Running jobs, busy owners, pending wakes, unverifiable receipts and uncertain Worker deliveries still block the operation. A shared directory alone cannot authorize an acknowledgement. For a pre-upgrade job without a ticket, ding requires both a native owner from the ticket history and a copy registered exclusively to this ticket. If a lost job also lacks a message ID, its owner's queue must be empty.

### If the linked worktree was removed too early

On the dispatch host, run `ding status --issue 42` from the kitchen. If Orca restarted and assigned a new Dispatch, [preview and confirm the follow-up](#recover-a-dispatch-or-hand-it-back) first. With the worktree gone, this can only recover a completed Worker for handback.

When the status shows `"type": "done"` and `"worktree_missing": true`, check the result with `ding read '#42'`. Run `ding release 42` and then `ding close 42 --dry-run`. You can check earlier messages with `ding delivery ID`. You cannot send new work to the missing checkout.

The claim and local copy registry must identify the same linked worktree and executor. The parent directory must still be accessible at its original path. A missing main checkout, a symlink, a replacement checkout or an ambiguous completion blocks handback. Release and close still check jobs and preserve the local records.

## Closing a ticket: `own` and `close`

`ding claim` registers the executor's linked worktree in the ticket's local copy registry ([`copies.jsonl`](#files-ding-keeps)). The shared main checkout stays out of this registry and `ding close` never removes it. A tool that makes another copy for a ticket, such as a run snapshot or a scratch folder, registers it:

```bash
ding own /work/scratch/57 --ticket 57      # an existing directory or worktree, not a symbolic link or a main checkout
ding close 57 --comment 'Merged in #60.'   # the orchestrator, instead of `gh issue close`
ding close 57 --dry-run                    # print the plan; change nothing
```

`close` reads the full owner history before it writes to GitHub. If the lookup fails, the ticket stays open. Use `--dry-run` to see the decision without changing anything.

**With an [Orca executor](#inspect-an-orca-executor) anywhere in the history**, each bound executor needs a verified terminal outcome and explicit release. A failed Worker requires `ding release 42 --failed`. A pending dispatch, an unresolved run, a live tmux job for the ticket or an unverified owner blocks closure. On success, only the GitHub issue closes. All sessions and registered copies stay in place.

Keep the worktree until `ding close` succeeds. The Orca close report lists every registered path. For a clean, exclusive linked worktree it can suggest a quoted `git worktree remove` command. Check that the commits are saved elsewhere, retention rules allow removal and no processes need the path before running it. The preview omits removal commands. Both paths use the same scratch approval manifest as native tickets.

For a shared main checkout, `release` and `close` check the executor's own runs and look for tmux jobs whose session names contain `issue<N>` (such as `issue42`) or whose working directories fall under a path registered to that ticket. An unrelated job in the same main checkout can keep running.

Closing another ticket preserves copies that overlap a locally bound linked worktree. A shared main checkout protects its own root and parent directories. A linked worktree or scratch folder beneath it follows its own ticket's cleanup rules.

**For native tickets**, `close` closes the issue with `gh` (with `--comment` when given), even if a native owner is working. After a successful close it archives the ticket's idle/unloaded Codex owners (`thread/archive`) and idle Antigravity owners (leaving active sessions alone; with `--dry-run`, it prints what would be closed and archived without changing anything). It then handles each copy registered to that ticket:

- if an owner is still working right now (Codex `status.type == "active"`, or active Claude Code / Antigravity), or if the Codex App Server cannot be reached or a socket probe fails while any Codex owner is not found on reachable sockets, the copy stays (with one line naming the owner or failed sockets and the kept path);
- a worktree is removed with `git worktree remove`, never with `--force`, so a worktree with uncommitted or untracked files stays;
- a registered directory is deleted recursively;
- a path already gone is dropped from the registry;
- a path also registered to another ticket stays, for that ticket's close to remove;
- a symbolic link, a main checkout, or a directory holding the current directory stays.

It prints each copy as `removed`, `kept` with the reason, or `dropped`, and drops what it removed from the registry. It never deletes an unregistered path. If `gh` cannot close the ticket, nothing is removed.

With `[storage]` configured in [`.dkitchen.toml`](#dkitchentoml), `close` also:

- treats built-in disposable untracked noise (`.pytest_cache`, `__pycache__`, symlinks pointing to the main checkout's counterpart) and `[storage] ignore_dirty` patterns as disposable when checking whether a registered worktree is dirty (tracked modifications and other untracked files still keep the worktree);
- scans `[storage] retention_file` first for `until:` rows referencing `#N` or lines referencing the ticket's scratch directory, prints matching lines on stderr, and skips any referenced scratch directory from the cleanup manifest;
- inspects `<scratch_root>/<owner>/<repo>/<N>` (namespaced by kitchen repo `owner/repo` and ticket number so repositories sharing a `scratch_root` never collide) and **never deletes it** — instead, if it exists, is not protected/held/in use, and is not referenced by `retention_file`, `close` prints an approval manifest containing `ticket`, `path`, `bytes`, deterministic `manifest_sha256`, and the approval line (`批准清理 / 清单 SHA-256: <sha256> / 目录: <path>`). If live processes cannot all be inspected (for example, unreadable `/proc` entries on Linux or `lsof` errors on macOS), `close` reports `unreadable_procs: N` alongside the manifest rather than claiming no process uses the directory.

## Rename a session: `rename`

```bash
ding rename 019a2b3c-0000-4000-8000-000000000001 --name 'Evaluation runner'
ding rename 'Evaluation runner' --name 'Evaluation complete'
ding rename --issue 42 --name 'Ticket 42 executor'
ding rename https://github.com/917Dhj/my-repo/issues/42 --name 'Ticket 42 executor' --socket /path/to/app-server.sock
```

The new name must contain non-whitespace text. `ding` sends the supplied name unchanged, including Unicode and leading or trailing spaces. The session keeps its UUID and history, and no model turn starts. On confirmed success, stdout contains only the session UUID followed by a newline.

Targets use the same rules as other session commands. Ambiguous names or issues are refused before renaming. `--socket PATH` selects an existing App Server socket as usual.

If the connection fails before confirmation, the name may already have changed. `ding` reports an error and does not retry. Inspect the current name with `ding board --all` before deciding whether to try again.

## See what everyone is doing: `board`

```bash
ding board
```

```text
NAME              CWD                     STATUS  ISSUE  HEAD                          RUN
eval-runner       /work/repo              active  #42    Stage 1 finished.             running
data-cleanup      /work/repo/.wt/issue57  idle    #57    Merged the loader fix.        exited(0)
```

| Column | What it shows |
| --- | --- |
| `NAME` | Session name, or its UUID if it has none; `claude:<id>` for a Claude Code session |
| `CWD` | The session's working directory |
| `STATUS` | `active` (working), `idle`, `notLoaded`, or `unavailable` if the App Server cannot be reached; for a Claude Code session, `waiting` while its `ding inbox --wait` runs, else `no-waiter` |
| `ISSUE` | The ticket parsed from `[sessions] name`, or the one a Claude Code session claimed, otherwise tickets this session owns or has signed comments on |
| `HEAD` | The first paragraph of its latest final reply; for a Claude Code session, of the last reply in its transcript |
| `RUN` | The state of its most recent wrapped job ([states below](#job-states)) |

By default the board shows loaded sessions and sessions with registered jobs in the current Git repo and its worktrees (or the current directory outside Git), and executor inbox sessions there: those whose waiter runs, and those active (claimed, waiting, or reading) in the last 24 hours. Standing role holders without a claimed ticket are omitted from `board` and shown by `ding role` instead. Inbox sessions show even when the App Server cannot be reached. Options:

- `--all` shows every non-archived session in every directory. It is slower.
- `--status` replaces `HEAD` with the status block from the session's latest issue comment. Otherwise it falls back to the final reply.

### Status blocks

A status block is the first few lines of an executor's comment, one field per line, in a fixed order:

```text
Status: running
Waiting on: none
Key numbers: 412/500 samples
Next: finish stage 1, then post results
```

`board --status` shows it only when every field is present, in order, with a non-empty value. The default fields are `Status`, `Waiting on`, `Key numbers`, and `Next`. To use your own, set them once for your environment, or per command:

```bash
export DING_STATUS_FIELDS='状态,在等,关键数字,下一步'
ding board --status --status-fields 'State,Blocked by,Next'
```

With `[status] close_ok` set, the board marks an open ticket in the `ISSUE` column as `#42 (ready to close)` when its latest designer comment holds that phrase ([below](#ready-to-close)). It reads each shown ticket's comments once, so `--no-issue-lookup` skips it.

`board` only reads. It never restores a session or retries a message.

### Jobs nobody will be woken for

On Linux, `board` ends with a second table of long-running processes on this machine that were started without `ding`:

```text
UNWRAPPED_PID  CPU%   AGE_SECONDS  TMUX_SESSION  TMUX_WINDOW  COMMAND
48211          97.3   5420         exp           0            python train.py --config big.yaml
```

When a job finishes, nobody gets woken for it. Restart it with `ding launch`, or tell the session that owns it to check on it.

What counts:

- **Inside tmux**, each pane contributes its main workload once it is older than 10 minutes, whatever its CPU use. Idle shells are skipped.
- **Outside tmux**, a process must also average at least 10% of one CPU core over its lifetime.
- Tune both with `--min-age SECONDS` and `--min-cpu PERCENT` (values over 100 are fine for multicore jobs).

Editors, language servers, Codex, Claude, Antigravity (`agy`), tmux itself, and SSH tunnels are ignored, as is the tmux session named `ssh_tunnel`.

This is a heuristic. Outside tmux it can miss GPU jobs that use little CPU, and it never looks at GPUs or other machines.

## Read a session: `read`, `status`, and `info`

```bash
ding read '#42'            # the latest final reply, in full
ding read --head '#42'     # only its first paragraph
ding status '#42'          # the session's status as JSON
ding info '#42'            # the session's ID, name, working directory, and status, as JSON
```

`info` prints one line of JSON, for example after `new` or `rename` to check the name, or to see which session a UUID or ticket points to:

```json
{"id": "019a2b3c-...", "name": "【#42】Ablation", "cwd": "/work/worktree-42", "status": {"type": "idle", "activeFlags": []}}
```

`name` is `null` for a session that has never been named. `info` only reads: it starts no model turn and writes nothing to GitHub.

For a Claude Code session (`claude:<id>`, a bare id with an inbox record, or a ticket whose latest owner line is `Claude owner:`), the three read its inbox record and transcript instead of the App Server. `read` prints the text of the last assistant message in the transcript (`$CLAUDE_CONFIG_DIR`, default `~/.claude`, under `projects/*/<transcript id>.jsonl`), which needs a waiter to have recorded the transcript id. `status` prints `{"type": "waiting", "waiter_pid": …}` while a waiter runs, otherwise `{"type": "no-waiter", "minutes_without_waiter": …}`, both with `last_read`, the UTC time it last read its inbox. `info` adds the claimed ticket and the transcript id; its `name` is `null`, since `ding` cannot see a Claude Code session's title:

```json
{"id": "claude:local_…", "name": null, "cwd": "/work/wt-42", "status": {"type": "waiting", "waiter_pid": 4242, "last_read": "2026-11-12T08:15:02Z"}, "ticket": "OWNER/REPO#42", "transcript_id": "…"}
```

## Send a message: `send`

```bash
ding send '#42' --from orchestrator --message 'Stage 2 is approved within the ticket budget.'
ding send '#42' --from orchestrator --message-file note.md
printf '%s\n' 'Short note' | ding send '#42' --message -
```

The message can also be passed as a positional argument, intermixed with flags (`ding send '#42' 'Short note'`, or `ding send --role Designer 'Short note'` when `--role` or `--issue` names the target); it cannot be combined with `--message` or `--message-file`.

`--from NAME` adds a first line `[from NAME]` so the receiver knows who is talking. Without `--from`, a native session holding exactly one standing role sends as that role. Other native sessions and verified Orca executors send unnamed. An Orca Bot needs a unique registered role in the current kitchen to sign automatically. Message files are read as UTF-8.

What happens depends on what the receiver is doing:

| Receiver | Result | Exit code | Meaning |
| --- | --- | --- | --- |
| Orca Bot role | `inbox_queued` | 0 | The local inbox holds the message until the Bot claims it manually, on [command completion](#waking-an-orca-bot-with-a-background-command) or on a [scheduled wake](#scheduling-an-orca-bot-wake). |
| [Orca executor](#dispatch-an-orca-executor) | `accepted` | 0 | Orca accepted the handoff. Check the read receipt with `ding delivery`. |
| Idle (or not loaded) | `started` | 0 | `ding` restored the session if needed, and the message began running within 60 seconds. |
| Busy | `queued_behind_active` | 0 | The queue accepted the message behind active work. Its position may already have changed. |
| Became active during submission | `accepted` | 0 | Codex accepted the message. Its queue entry is gone and the matching turn is still unconfirmed. |
| Unclear | `queued` or `unknown` | non-zero | Delivery could not be confirmed. **Do not resend yet.** |
| Error | `failed` | non-zero | Nothing was delivered. |

A successful send confirms acceptance. Look for the receiver's reply on the ticket.

For native Codex, three options change how a busy receiver gets a new decision.

- `--steer` inserts the message into the receiver's current turn (App Server `turn/steer`), so it is read at the model's next step instead of after the turn ends. The result is `steered` (exit 0). Long shell commands are polled every few seconds, so the message usually lands within seconds even mid-command; the receiver may then abandon that command. If the turn ends just before the insertion, the message is queued as usual. Without `--steer` or `--interrupt`, a `queued_behind_active` send prints a neutral `--steer` hint on stderr.
- `--supersede` (needs `--from`) removes this sender's earlier queued messages to the same destination. A direct send replaces earlier direct messages to that session. A role send replaces messages for the same repository, role, and holder generation. For a Codex role, `ding` waits for the App Server to accept the replacement before it removes earlier messages still in the queue. Each deletion appears in a `superseded` event.
- `--interrupt` first stops the current turn, waits for the session to become idle, then starts the message as a new turn. Use it only when the current work is known to be obsolete.

A queued message only runs after a normal turn end. If the receiver is waiting for user input, it runs once that turn completes; if the turn is interrupted or paused for budget, the message stays in the queue.

**Before resending,** check the send log and the receiver's history. Each `send` gets a new message ID, so a blind resend can make the receiver do the work twice. `ding send` makes one attempt.

Every send is written to `~/.local/state/ding/sent.jsonl` before delivery, with its ID, time, sender, target, and full text. The result is appended when known. Issue targets are logged as `OWNER/REPO#42`.

## Check a message with `ding delivery`

Use the client message ID printed by `ding send`. For a job notification, take `client_message_id` from the job's exit record and pass that file too.

```bash
ding delivery "$message_id"
ding delivery "$message_id" --record "$exit_record"
```

For an Orca Bot, the command uses the kitchen recorded in the host’s send log, even if the working directory has changed. A message starts as `queued`, becomes `claimed` when the Bot takes its batch and becomes `acknowledged` when the Bot confirms handling it. `handed_over` means a native holder received the message at handoff. `needs_review` flags an external action, an interrupted transfer or a previous holder's open claim. Check the evidence with the holder before acting. A missing inbox entry gives `unknown`.

For a Worker, `ding delivery` checks the recorded Run and recipient for a matching handoff. A successful check means Orca marked the handoff read. Check `ding status` for assignment completion. Existing standalone Chat receipts still use the original Orca request. For a job, pass its exit record to reconcile the notification. A `refused` result means Orca confirmed no delivery. A `not_sent` result means the wake stopped before submission. A query never sends a message or reruns a job.

- `timed_out` means the turn may still be queued or running. Repeat the same query later.
- Only `state: done` with `outcome: success` confirms a successful turn. Check the ticket for the actual result of the assignment.
- If the receipt remains uncertain, check the original Chat, ticket and record before acting. A ruling or verdict may already be posted.

For native Codex, the command checks the local receipt and, when needed, the thread history and queue. For a registered job with an uncertain wake, it appends proof only when the original client ID and text match a completed turn and the wake is no longer queued. It never resumes a thread or sends a message. Use `--socket PATH` to select an App Server.

The native Codex result includes `state` and, for a matching turn, `turn_id`. Turn states are `in_progress`, `completed`, `interrupted`, or `failed`. A completed turn can still leave work outstanding. Other results are `queued` (still in the queue), `superseded` (confirmed deletion), `failed` without a turn ID (delivery failed), and `unknown` (insufficient evidence). Check before resending. Exit code 0 means the query succeeded.

## Run a long job: `launch`

Codex subagents should return the command, working directory, and run requirements to their parent session. The parent runs `ding launch` and receives the exit notification. Codex rejects direct notifications to spawned subagents.

For native Codex, `launch` checks the caller before preflight with a read-only `thread/read`, including when you pass `--socket`. It refuses a Codex launch only on a confirmed `source.subAgent.thread_spawn.parent_thread_id`. If the lookup fails or the field is missing, launch proceeds as usual.

For an Orca executor, run `launch` from the claimed session in its worktree root. Both `launch` and `run` pin the executor before starting the job and check the binding again at exit. A changed binding or missing confirmation leaves the original exit code intact. Check [the notification receipt](#check-a-message-with-ding-delivery) before starting any further work.

From inside a Codex or Claude Code session:

```bash
ding launch train -- python train.py --config big.yaml
```

```text
ding: created ding-train/train; log: /home/you/.local/state/ding/launch-records/train-<id>.log; record: /home/you/.local/state/ding/launch-records/<id>.jsonl
```

This:

1. creates a new tmux session `ding-train` in your current directory;
2. runs the command there, wrapped by [`ding run`](#wrap-a-command-yourself-run), and copies everything the pane shows to a log;
3. when the command exits, wakes the Codex session that launched it with `Task train exited; log: <log path>; record: <record path>`, and the tmux session closes.

Then end your turn. If the wake-up is missing, check [the record](#when-a-wake-up-does-not-arrive).

Options:

- `--message TEXT`, `--message-file PATH`, or `--message -` set your own wake-up text. `--from NAME` works as in `send`.
- `--progress PATH` names the task's `progress.json` (schema `progress-v1`: `current` stage with `done`/`total`, `rate_per_hour`, `eta`, `updated`). `ding board` then adds a PROGRESS column, such as `answer 120/500 34/h ETA 10-20 05:10`, and marks a running task whose file has not been updated for 10 minutes `STALE 14m`. `ding` only reads the file; the task writes it. The orchestrator's `ding watch` also wakes on a task whose running file has not changed for `[watch] stale_minutes`.
- `--expect-hours H` records how long you expect the task to take, in the run registry. The orchestrator's `ding watch` wakes once when the task has run longer than `[watch] overrun_factor` (default 1.5) times H, so a job far past its estimate is not left unnoticed. `run` takes the same option.
- `--no-progress REASON` says the task has no progress file (a download, a one-shot copy). It exempts the `--progress` requirement of `[launch] require` (below) and records the reason in the launch record; it needs a nonempty reason and excludes `--progress`. `launch` only.
- `--record PATH` writes the job's record somewhere you choose.
- `--socket PATH` pins the exit notification to that App Server.

With automatic routing, `launch` saves the socket when it can verify that the caller's thread is loaded there. On exit, `run` checks the same thread ID again. If the socket disappeared or the thread is no longer loaded, it repeats discovery before sending. A failed acknowledgement never triggers a second send.

Things to know:

- **Names** are 1 to 64 letters, digits, `_`, or `-`, starting with a letter or digit. A name in use by a running job is an error; `ding` never reuses or replaces a tmux session. Once the job exits, its name is free again.
- **The environment** inside tmux carries `PATH`, `HOME`, `XDG_STATE_HOME`, `PYTHONPATH`, the session ID, and (for Codex) `CODEX_HOME` when set. Anything else may come from tmux's own environment, so pass what the job needs explicitly:

  ```bash
  ding launch train -- env CUDA_VISIBLE_DEVICES=0 OMP_NUM_THREADS=8 python train.py
  ```

- **The session closes when the job exits**, whether it finished, failed, or was killed. Watch it while it runs with `tmux attach -t ding-train`; afterwards, read the log. The log is the pane's raw output, so progress bars appear as the carriage returns they print.
- **Old logs are deleted** at the next `launch` once untouched for 14 days, except a log whose `ding-NAME` session is still open. Set `[launch] keep_days` in `.dkitchen.toml` to change that, or `0` to keep every log. Records and message files are kept, so `ding board` still shows how old jobs ended.
- **A successful launch** means the tmux session was created, not that the job finished.
- **If `launch` times out,** creation is unconfirmed. Check `tmux ls` and the record before trying again.
- `launch` needs `CODEX_THREAD_ID`, which Codex sets in its shells. From anywhere else, use `run`.

### Requiring `--progress` and `--expect-hours`

The stall and overrun wakes of `ding watch` only cover a launch that passed `--progress` or `--expect-hours`. To make a kitchen pass them, list them in `.dkitchen.toml`:

```toml
[launch]
require = ["progress", "expect_hours"]
```

`ding launch` then exits 1 with a message naming the missing flags and starts nothing (no tmux session, no registry row) when a listed flag is absent. A task with no progress file passes `--no-progress REASON` instead of `--progress`; `ding` appends a `no_progress` event with the `reason`, the launch name and the `launch_id` to the launch record, so a later review can count the exemptions. `--expect-hours` has no exemption. The default is an empty list, which requires nothing. `ding run` does not read this key: `launch` is the command a kitchen's executors use to start jobs, and it wraps `run` itself.

### Optional repository preflight

Configure a command in the repository root's `.dkitchen.toml` to check a launch before its tmux session is created:

```toml
[launch]
preflight = ["python", "/abs/path/check.py"]
preflight_timeout = 300  # seconds; default 300
keep_days = 14           # days a launch log is kept; 0 keeps every log; default 14
require = []             # flags every launch must carry: "progress", "expect_hours"; default none
```

`preflight` is an argv list, executed without a shell in the launch working directory. Its stdout and stderr pass through. It inherits the caller's environment plus:

| Variable | Value |
| --- | --- |
| `DING_LAUNCH_NAME` | The launch name |
| `DING_LAUNCH_COMMAND` | The task argv encoded as JSON |
| `DING_LAUNCH_CWD` | The absolute launch working directory |
| `DING_PREFLIGHT_RECEIPT` | An absolute `<launch-id>.preflight.json` path beside the launch record |

The hook may write a receipt at that path. `ding` treats its bytes as opaque and prints its path and SHA-256 when it exists. For example, `check.py` can use:

```python
import os
from pathlib import Path

# Exit nonzero when a repository check fails.
Path(os.environ["DING_PREFLIGHT_RECEIPT"]).write_text('{"ok": true}\n')
```

Exit 0 permits the launch. A nonzero exit or timeout refuses it without creating a tmux session, and reports `preflight refused (exit N); receipt: <path>`. Timeouts are recorded with exit code 124 and `timed_out: true`; a missing executable is recorded with exit code 127.

The launch JSONL contains a `preflight` event with the hook's `argv`, `exit_code`, `duration_seconds`, `receipt_path`, `receipt_sha256` (null if absent), and `launch_id`. This event remains available even when the hook refuses the launch. `ding board` continues to read the job's exit and notification events from the same record.

To bypass the check, supply a nonempty reason:

```bash
ding launch train --skip-preflight "Approved maintenance exception" -- python train.py
```

The `preflight` event records `skip_reason` and a null exit code. Without a configured hook or an override, launch behavior is unchanged.

## Wrap a command yourself: `run`

`run` is what `launch` uses inside tmux. Use it directly when you want to manage the terminal yourself, or to wake a session other than your own:

```bash
ding run '#42' --message 'Training finished; see exit.jsonl' --record "$PWD/exit.jsonl" -- python train.py
```

Keep the job in the foreground of `run`. When it exits, `run`:

1. writes a `task_exit` event to the record, with the exit code;
2. notifies the target, with [busy-turn retries](#when-a-wake-up-does-not-arrive) for Orca Worker jobs.
3. writes a `notification` event with the delivery result;
4. exits with the job's own exit code, whether or not the notification worked.

It never reruns the job. The wrapped job and everything it starts see `DING_RUN_ID`, the ID of this run.

### Job states

`board` reads these records to fill its `RUN` column:

| `RUN` | Meaning |
| --- | --- |
| `running` | The wrapper is alive and the job has not exited. |
| `exited(CODE)` | The job exited with `CODE`, and the wake-up started, was queued behind active work, or is still being sent. |
| `notify_failed` | The job exited and the notification failed or had no inbox listener. |
| `notify_unknown` | The job exited without a conclusive wake-up receipt. For an Orca executor this includes a handoff awaiting a read receipt. Check `ding delivery ID --record PATH`. |
| `lost` | The wrapper lock is free and exit evidence is missing. Check [Worker records](#missing-worker-job-records) or [native jobs after handback](#native-jobs-after-worker-handback). |
| `unknown` | The record could not be read. `board` prints a warning. |

## Kitchen commands

These commands carry out the kitchen's routine steps, as the house rules in [kitchen/](../kitchen/) describe them. They read the repo's vocabulary from [`.dkitchen.toml`](#dkitchentoml).

| Command | Who runs it | What it does |
| --- | --- | --- |
| `ding relay 42 --message TEXT [--comment TEXT]` | Orchestrator | Sends to the executor, then posts a signed ticket comment on acceptance. `--no-comment` skips the comment. For an Orca executor use `--queue` and omit `--to`. For native executors the default relay opens with the `[relay] superseding` line and uses `--steer --supersede`. Use `--queue` for plain delivery, `--interrupt` to stop the current turn first or `--to SESSION` to pick an executor when there is no owner line. |
| `ding recover 42 [--dispatch ID]` | Operator on the dispatch host | Previews a verified [Orca follow-up chain](#recover-a-dispatch-or-hand-it-back). Pass the final Dispatch ID to confirm. |
| `ding release 42 --failed` | Operator on the dispatch host | Acknowledges a verified terminal failure. Review unfinished work before closing the ticket. |
| `ding release 42` | Operator on the dispatch host | Records [Orca handback](#recover-a-dispatch-or-hand-it-back) after checking the executor, jobs and pending messages. Keeps the ticket open and preserves the session and worktree. |
| `ding review 57 a1b2c3d pass --body-file review.md` | Reviewer | Posts the review comment and a commit status on the full PR HEAD, using `[merge] review_check`. Use `changes` for a failed review. |
| `ding review --ticket 42 pass\|changes --body-file verdict.md` | Verifier | Posts a verdict on a run stage of ticket #42 and tells its executor. See [Stage verdicts](#stage-verdicts). |
| `ding review 57 a1b2c3d pass --ticket 42 --body-file review.md` | Reviewer, in a shared code repo | Posts the PR review as a verdict on ticket #42, whose `PR:` line names the PR, and leaves the PR alone. See [A kitchen in its own repo](#a-kitchen-in-its-own-repo). |
| `ding pr 42 --title T --body-file pr.md --draft`<br>`ding pr 42 --ready 57` | Executor, or a role with `--from` | Opens a PR in the code repo from the current, pushed branch and records `PR: owner/code#N` on ticket #42; `--ready` marks the ticket's PR ready for review. See [A kitchen in its own repo](#a-kitchen-in-its-own-repo). |
| `ding ticket draft.md --title T [--parent 42] [--show-recent]` | Any role | Opens a ticket in the kitchen repo from the draft, after `check-refs` finds nothing wrong in it (it takes `--ref`, `--root`, `--tolerance`, `--repo`, `--offline`, and opt-in `--show-recent` to print open issues from the last 24h on stderr); a wrong reference is printed and nothing is created. With `--parent 42` the body starts with the `[sessions] parent` line and the ticket is attached to #42 as a sub-issue. Prints the ticket's URL on stdout. |
| `ding code-issue 42 --title T --body-file issue.md` | Any role | Opens an issue in the code repo and records `Code issue: owner/code#N` on ticket #42. |
| `ding close 42 [--comment TEXT] [--dry-run]`<br>`ding own PATH --ticket 42` | Orchestrator closes; a tool or executor registers | `own` registers a copy made for the ticket. `close` checks copies for cleanup on native tickets and preserves them on Orca tickets. See [Closing a ticket](#closing-a-ticket-own-and-close). |
| `ding kitchen`<br>`ding kitchen link CODE_CHECKOUT` | Anyone; once per machine | Prints the kitchen this directory belongs to, its kitchen and code repos, and how it was found; `link`, run in a kitchen repo's checkout, records where the code repo is checked out on this machine. |
| `ding merge 57 a1b2c3d` | Orchestrator | Merges PR #57 only if its HEAD is still the reviewed `a1b2c3d`, it is open and not a draft, its base is the default branch, and the required checks and the review status pass on that HEAD. Then it confirms the merge and prints the merge commit. |
| `ding log --item TEXT [--pending TEXT]` | Orchestrator | Posts a signed, UTC-stamped entry to the orchestrator log ticket: one line per `--item`, then the matters waiting for the user. With `[log] issue` set, `--issue N` for any other ticket is refused (use `gh issue comment` for a note on a work ticket, or `ding relay --comment` when its executor should hear it too) unless `--force`. An entry with no items and nothing pending (no `--pending`, or only the configured "none" word) is not posted; `ding` says so on stderr and exits 0. |
| `ding night open\|show\|close` | Orchestrator opens/closes; any role reads | Records night orders on `[log] issue`, shows the open orders and their link, or closes them. Orders expire at `--until`. Calls no model. |
| `ding watch [--background] [--for NAME]` | A native role, in the background | Waits for GitHub activity, prints it as one batch, and exits. `--for NAME` selects requests and explicit handoffs to that role. See [Watches](../kitchen/team/watch.md). |
| `ding watch --via orca-bot --for NAME [--background]` | Local operator | Keeps collecting matching events into the Bot's role inbox. Use `--stop` to request a graceful stop. |
| `ding watch` | Bot owner Home Chat with one current role | Waits for mail from any directory. Run `ding inbox` to claim it. |
| `ding watch --via orca-bot --for NAME --until-ready --generation N` | Assigned Bot's owner Home Chat | Exits with `ORCA_INBOX_READY` when the role has queued mail. The Bot claims the batch separately. |
| `ding ready --role NAME [--generation N]` | Scheduled [Bot precheck](#scheduling-an-orca-bot-wake) | Checks for claimable work without claiming it. |
| `ding role take NAME`<br>`ding role [NAME]`<br>`ding role NAME --to` | The holder or a peer | `take` records the holder for this host and repository. Use `--via orca-bot --bot ID` for a Bot. List holders with `ding role`, print one holder's id with NAME (exit 1 if vacant), or get its send target with `--to`. See [Role holders](#role-holders-role). |
| `ding waits [--for NAME] [--minutes N] [--stalled-hours H] [--json]` | Any role | Lists overdue unanswered waits from the latest executor comment on each open ticket, oldest first, then under `stalled:` the lines that name no wait yet have not moved for H hours. Read-only; no model calls or watch state changes. |
| `ding check [--base REF]` | Executor before hand-over; CI on every PR | Runs the repo checks set in `[check]`, or in the checkout's `pyproject.toml` `[tool.dkitchen.check]`: layout rules on the files added since `--base` (default `origin/main`), then Ruff, import-linter and the repo's own checks on the whole tree, the guard-change trailer rule, and the byte caps on the rule files. See [Repo checks](#repo-checks). |
| `ding map [FOLDER…]` | Any role | Lists each Python module under the library areas, or the given folders, with the first line of its docstring. |
| `ding check-refs draft.md` | Verifier | Checks every `file:line` in a draft comment, in backticks or not (a name written right next to it must appear on that line), and every `sha256`, against `origin/main` or `--root DIR`. It also asks GitHub that each `#N` ticket, `PR#N`, issue or PR link, and comment link exists, that a `PR#N` or `/pull/` link is a PR, and that a comment link's comment belongs to the ticket in the link (`--repo` for bare `#N`, `--offline` to skip). It prints how many references of each kind it checked, and lists every wrong one and every one it could not check, also in its JSON line. Exits 1 when something is wrong. Give several drafts to check them one by one: each line then names its file, the JSON lines carry a `draft` key, and the exit status is nonzero (1 for a wrong reference, 2 for an unreadable file) if any draft fails. |
| `ding rule 42 draft.md [--reply-to LINK_OR_ID] [--notify SESSION \| --notify-role ROLE \| --no-notify] [--force]`<br>`ding rule 42 body.md --edit-body --base base.md` | Designer | Posts the designer's ruling on ticket #42. Nothing is sent unless the draft's line 1 starts with one of `[rule] signatures`, line 2 with the `[rule] type_label` and one of `[rule] types`, and `check-refs` finds nothing wrong (it takes `--ref`, `--root`, `--tolerance`, `--repo`, `--offline`). With `--reply-to`, it stops and lists the link and first line of every comment that came after the one answered; `--force` posts anyway. Without it, it shows the latest comment's time and first line as a hint. It posts with `gh issue comment` and prints only the comment URL on stdout. Then it sends `[rule] notify` plus the draft's complete stripped first nonempty line with `ding send`: to `--notify-role ROLE` (checked before posting, with the holder looked up again after posting), to `--notify SESSION` (a Codex session or a Claude Code / `agy` inbox), or, when the comment's type is in `[rule] notify_types` (default: the first type), to `'#42'`, the ticket's executor, unless `--no-notify` is given. `--notify`, `--notify-role`, and `--no-notify` exclude each other. If the notification fails, it exits 1, the error says so, and the comment stays. After `no_listener` it exits 0 and says on stderr that the message waits in the session's inbox. A `SendMessage` address (`uds:`, `bridge:`, `did:`) is not a `ding` session, so `--notify` refuses it before posting. `--edit-body` replaces the ticket body instead: it stops unless the current body equals the `--base` file (line endings and trailing newlines aside), edits with `gh issue edit`, then reads the body back and fails unless it matches the draft byte for byte, ignoring trailing newlines. The line 1 and 2 check applies to comments only, and a body edit tells someone only with `--notify` or `--notify-role`. |

Every merge checks the repository's current default branch against the PR base. A stacked PR targeting another branch is refused with both branch names; there is no bypass.

To require CI checks before merging, set this optional key in `.dkitchen.toml`:

```toml
[merge]
required_checks = ["ci"]
```

The default is `[]`. With no `review_check` either, there are no check API calls; the HEAD, draft and base gates still apply. Names match exactly, including spaces and case; the value must be a list of nonempty strings. After the draft, reviewed-HEAD and base gates pass, `ding merge` reads all pages of the latest check runs and commit statuses on the full reviewed HEAD. Every configured name must have a result, and every matching result must be `success`. This includes same-name results from different apps or from both APIs. `neutral` and `skipped` refuse, as do failures, cancellations, timeouts and other non-success results. Missing or pending checks refuse with `check NAME has not finished on HEAD`. Refusals report every blocking name, its result and its URL when available. API/read errors also refuse. Checks for another SHA do not count. The command never waits or polls and has no bypass flag; The merge still uses `--match-head-commit` to reject a HEAD that moves after these reads.

### Refreshing stale checks before a merge

Checks that went green on the HEAD were computed against the default branch as it was then. Once other PRs merge, the combination is untested. To have `ding merge` refresh them first, set:

```toml
[merge]
refresh = "scripts/refresh_checks.sh {pr} {tip}"
```

The default is `""` (off). The value is one command line, split like a shell would split it but not run through a shell. In each word, `{pr}` becomes the PR number, `{sha}` the full reviewed HEAD, and `{tip}` the full SHA of the default branch's tip that `ding merge` read for this run. After every other gate passes, `ding merge` reads that tip and runs the command in the repository root. The command must validate against `{tip}`, not its own idea of the default branch, such as a local `origin/main` that may not have been fetched: the merge is safe only because the commit the command checked is still the tip when `ding merge` merges. The command decides whether anything is stale: it should exit 0 at once when the checks were computed against `{tip}`, and otherwise test the merge with `{tip}` and write a fresh status on the same HEAD.

Before each run `ding merge` prints `ding: refresh against <branch> <tip8>: <command>` on stderr; after a zero exit it prints `ding: refresh passed: ` and the command's last line of standard output, also on stderr. Stdout keeps only the `PR #N merged as <sha>` result. A nonzero exit, or a command that cannot start, refuses the merge and prints its last 20 lines of output. After a zero exit, `ding merge` reads the required and review checks on the HEAD again, since the command may have replaced a status, and reads the tip again. If the tip moved during the run, the command runs again with the new `{tip}`; if it moved during each of 3 runs, the merge is refused with `<branch> kept moving`. There is no timeout: a refresh that hangs keeps `ding merge` waiting in the foreground until it is interrupted. Which checks to re-run is the repository's knowledge, kept behind this one command; `ding watch` and `ding waits` never run it.

### Commit-bound review and PR readiness

```toml
[merge]
required_checks = ["ci"]
review_check = "review"
```

```bash
ding review 57 a1b2c3d pass --body-file review.md
ding review 57 a1b2c3d changes --body-file findings.md
```

`review_check` defaults to `""` (disabled); a configured value must be a nonempty check name. `ding review` requires it, resolves the supplied SHA or prefix against the current PR HEAD, and refuses a mismatch before posting. The comment starts with `[merge] review_pass` or `review_changes`, `{sha}` replaced by the first 8 digits of the HEAD (by default `Reviewed <sha8>: pass` or `Reviewed <sha8>: changes requested, see below`), followed by the UTF-8 file. It then writes `success` or `failure` to the full SHA under that context, linking the status to the comment. Failure exits nonzero and identifies the failed call; if the status write fails, the comment remains and its URL is printed. A new HEAD has no inherited verdict.

### Stage verdicts

```bash
ding review --ticket 42 pass --body-file verdict.md
ding review --ticket 42 changes --body-file findings.md
```

A verdict on a run stage of a ticket, such as a first batch or a final state, goes on the ticket, not on a PR, and writes no commit status. The file's line 1 must start with the verifier's signature (`[roles] verifier` plus the separator, by default `Verifier: `), and N must be a ticket, not a PR (a PR number is refused with a pointer to `ding review PR SHA`), or nothing is posted. The comment is the file with `[review] verdict_pass` or `verdict_changes` inserted as line 2. On `changes` a third line hands the ticket to its design line, the first `[watch] handoff` word followed by its name (by default `hand to Designer`): the first designer role or alias named in the ticket body's first three nonempty lines, or, when they name none and the first is the `[sessions] parent` line, in the parent's; otherwise `[roles] designer`. It prints only the comment URL on stdout, then sends `[review] notify` plus the file's first nonempty line, unless the template holds `{first_line}`, to `'#42'`, the ticket's executor, with `ding send --from` the verifier. As with `ding rule`, `no_listener` exits 0 and says not to resend, and any other failed delivery exits 1 and keeps the comment.

The orchestrator's `ding watch` wakes on a comment whose line 2 is `verdict_changes`, and the design line's `ding watch --for` wakes on its handoff. A `pass` verdict, like any other verifier comment, is listed in the orchestrator's next batch for reference without waking it. The verdict carries no release: whether the executor goes on after a pass is the repository's rule.

With `review_check` configured, `merge`, `watch` and `waits` share the same readiness function: the PR must be open, non-draft, target the repository's default branch, and have every configured check plus the review check succeed on its exact HEAD. `merge` never reads executor comments. To hold a PR, mark it draft.

PR watches read open PR facts and HEAD check rollups in one paginated GraphQL request (up to 100 PRs per page), sharing those checks with the readiness function. A rollup exceeding 100 contexts falls back to the paginated REST check reads. PR watches report `ready`, `review-failed`, and reviewed non-draft PRs blocked by failed checks or a wrong base to the orchestrator, and `review-missing` (including a pending review check) to the reviewer. The reviewer is the first nonempty `review:<NAME>` label, or the verifier role when absent. `ding watch --for NAME` accepts that name even when it is not a configured role. With `review_check` set, a first line matching `review_pass` or `review_changes` is recognised as a verifier comment, never a user approval; PR readiness events carry the verdict. Each event is reported once per PR, HEAD and event kind, persisted in `pr_reported`; a new HEAD can wake again. A PR blocked only by pending or missing checks waits for the backstop. An unreviewed PR, a reviewed blocked PR, or a ready but unmerged PR wakes the orchestrator once after `[watch] design_answer_minutes`. These timers start when that watch first observes the condition, persist in `pr_observed`, and do not reset on unrelated PR comments. Setting the threshold to 0 disables these delayed reminders, not the immediate PR events. Without `review_check`, PR status polling is disabled.

**Codex standing roles.** After taking the role, run `ding watch --background` for the orchestrator or `ding watch --background --for Designer` for a designer. Use the configured role name. The command returns after starting a tmux session. Repeat it at the end of every round. The same thread reuses its active watch on that tmux server, including when a direct message started the round. The running watch keeps its original options. Configured aliases share the canonical role's state file. Use `--state PATH` to select a particular file.

A batch or poll failure wakes the launching thread through the Codex App Server. Read the log named in the wake, handle the batch or fix the error, then rearm. The optional `--socket PATH` selects the server. A role transfer stops the old watch with a local `role_moved` receipt and no notification. The new holder runs the command again. If a different watch still owns the state, the command reports the conflict. Check the old watch before retrying.

The managed watch runs only the built-in poller. Job-specific `[launch]` progress, time estimates and preflight hooks apply to `ding launch`. Claude Code and agy keep using plain `ding watch` as a host background task.

`ding watch` keeps its place in `~/.local/state/ding/watch/OWNER-REPO.json`, so rerunning the same command after handling a batch loses nothing. Only one watch runs per state file. It always skips the orchestrator log ticket; add `--skip-issue N` for others. On an independent schedule, it also checks for executors still marked in progress whose attributed board sessions are all `idle` or `notLoaded`, with no running `ding run` or live tmux job (named `issue<N>`, or launched by the session that owns the ticket; only runs started in this kitchen's checkout, its code checkout, or their worktrees count). After `[watch] idle_minutes` (default 45), it reports the ticket once per executor comment. The check interval is `idle_minutes / 3`, capped at 15 minutes; a longer `--interval` is shortened to meet that deadline. `--stale-every` controls only the existing stale check. Awaiting-user tickets, `--skip-issue`, and the log ticket are excluded; another `status:` label suppresses idle/stale checks only when its latest addition is after the executor comment; a ticket without an attributed session uses only the existing stale check.

`ding board` does not expose session update times. Watch therefore saves when it first observes all the idle conditions, and waits from the later of that observation and the executor comment's update. This observation survives restarts. A new executor comment or a failed idle condition resets the period. Setting `[watch] idle_minutes = 0` disables this wake; the stale check remains enabled.

Watch calls `ding board --no-issue-lookup`: only session names matching the configured `[sessions] name` template are attributed to tickets. Other session names remain unattributed, and watch never requests the whole-repository ownership scan. Plain `ding board` retains GitHub owner/candidate attribution for unmatched names. Nonzero board exits, failed GitHub calls, and timeouts, including a re-collect after `--settle`, use the same bounded retry loop. Only `--max-errors` consecutive failed polls stop it with exit 2; its reporting cursor is not advanced. A failed re-collect prints no partial batch and retries from the same cursor.

**Shared GitHub cache, periodic cadence, and rate limits.** Watches on the same host share GitHub REST and PR GraphQL poll responses under `~/.local/state/ding/github/cache/`, so the default `--interval` of 30 seconds costs no quota while nothing changes. `--settle` waits to batch more comments only when comments are the poll's sole wakes; a poll that also finds a PR, finished wait, closable ticket, or stalled or overrun job re-reads the listing once and wakes at once. A fresh entry within `min(0.8 * interval, 60)` seconds is reused without spawning `gh`. Stale entries and post-`--settle` re-collects revalidate with `If-None-Match` ETags so unchanged endpoints return HTTP 304 without spending core quota. The orchestrator watch also persists `last_idle_at` and `last_stale_at` in its state file so restarts skip idle and stale scans whose cadence has not elapsed. When GitHub reports a rate limit, the watch records the reset time under `~/.local/state/ding/github/`, prints one line on stderr, and sleeps until the reset plus 2 to 15 seconds of jitter without counting toward `--max-errors` or advancing its state. The session inbox and role handovers stay active during the sleep. Direct GitHub lookups in `ding send '#N'` and `ding new --issue N` exit 1 and print `GitHub core API rate limited until HH:MMZ` on stderr when rate limited.

A designer or another role can run its own watch:

```bash
ding watch --for Designer
ding watch --for '总设计（训练）'
```

Using the orchestrator's name or any of its aliases selects the complete orchestrator watch, including comment collection, stale/idle checks and all backstops, with the same default state file as bare `ding watch`. Other targets use the role watch described below.

Use the role's name or a `review:<NAME>` label target. This mode wakes for executor comments whose waiting-on field names the role, including on awaiting-user tickets, or whose Next field contains a `[watch] handoff` word followed by NAME (by default `hand to NAME`). An executor marked `[status] waiting_on_design` whose waiting field names no role at all (no designer, verifier, orchestrator, executor, user, or alias) wakes the ticket's design owner: the designer named on the first line of the ticket body that starts with `[watch] design_line` (default `Design:`, read up to a `;`, matched through the aliases and width-normalized), or `[roles] designer` when that line is missing or names no designer. A waiting field that names another role wakes only that role. A ticket whose latest designer comment holds `[status] close_ok` ([below](#ready-to-close)) is skipped by this fallback. The ticket body, and then its comments, are read only for this fallback, once per poll.

Verifier, orchestrator, and user comments wake the role only when they contain `@NAME`, a handoff word followed by NAME, or a line starting with `NAME` followed by the configured separator. Designer comments, including the role's own rulings, never trigger a role watch. A configured `[status] paused` executor never triggers `--for`; the orchestrator treats that status like in progress.

A role watch skips issue-label events, newly opened PR events, stale/idle checks, ticket backstops, board, and tmux. With `review_check` configured it also polls PR readiness and reviewer labels. `--settle`, `--skip-issue`, the log-ticket exclusion, and bounded error retries still apply.

Names are compared after width normalization, so `总设计(训练)` matches `总设计（训练）`. Matching includes `[roles.aliases]` and excludes occurrences inside longer configured names or aliases; trailing signature separators are removed before comparison. For example, when `总设计（训练）：` is configured, `--for 总设计` does not wake for a comment waiting only on `总设计（训练）`; `--for '总设计（训练）'` does.

Aliases are optional and apply to both role watches and the orchestrator's waiting-field test:

```toml
[roles.aliases]
"总设计（训练）" = ["训练设计"]

[status]
paused = "暂停"

[watch]
design_answer_minutes = 30
```

Each alias value must be a nonempty list of nonempty names. Thus `训练设计` also matches `训练设计师`, while a general `总设计` watch does not match a training-designer request.

The orchestrator's watch checks each ticket's latest executor comment for unanswered designer or verifier requests on the idle-check cadence, using the same query as `ding waits`. After `[watch] design_answer_minutes` (default 30), it reports that comment if its waiting field names a designer or verifier, or its state is waiting on design and its waiting field names no role, which counts as a request to the ticket's design owner, as in the role watch, unless the ticket's latest designer comment holds `[status] close_ok`. Verifier requests clear when a verifier comment follows; existing designer reminders still clear on a reply from any designer role. The line names the unanswered roles and links to the executor comment. Configured paused requests are excluded. Reported comment IDs remain in `design_reported`, including verifier requests, so restarting does not repeat them. Set the threshold to 0 to disable the backstop; it remains enabled when only idle wakes are disabled. Existing open requests can be reported even when older than `--since`.

The orchestrator's watch also wakes when a ticket that another ticket waits on finishes. It reads the *Waiting on* field of the latest executor status on each open ticket, skipping `none` and any ticket whose status is `[status] paused`, for `#N` references; `PR #N`, a pull URL, and `owner/repo#N` are not tickets, and in a kitchen of its own `#N` always names a kitchen ticket. When #N gets an executor `done` status or is closed, it prints `#M is waiting on #N, which just finished <link>` once for each pair, and the pair stays in `wait_reported`, so a restart does not repeat it and a reopened #N that finishes again wakes no one. A ticket closed as not planned or as a duplicate is reported as `which was closed as not planned` (or `as a duplicate`). A waiter whose latest status is `[status] done` is skipped; `blocked` still fires. A wait posted after #N already finished is not reported by this check. The orchestrator decides whether to relay the result; nothing is sent to #M's executor. The finish is read from the comment and event listings the poll already fetches, so a poll in which nothing finished costs no extra GitHub calls; a finished ticket costs one list of open tickets and one comment read per open ticket, once for each finished ticket (and again after a restart while the finish is still inside the watch window). `--for NAME` watches do not run it.

The orchestrator also reports an unknown-role wait once per executor comment after `[watch] unrouted_wait_minutes` (default 30; 0 disables it), on the idle-check cadence. The latest executor status must be in progress, its waiting field nonempty and not `none`, and no configured role or alias may match. Any newer comment restarts the silence interval; a live `ding run` or tmux job suppresses the reminder, using the same job test as stale checks. Reported IDs persist in `unrouted_reported`.

It also reports a Claude Code executor that has kept no `ding inbox --wait` running for `[watch] executor_listener_minutes` (default 30; 0 disables it), on the same cadence, once per executor comment: without a waiter, messages wait unread and task-exit wakes reach no one. Only sessions that ran `ding claim` on this host are checked, through the ticket the claim recorded; the ticket must be open and not awaiting the user, its latest owner line must name the session, and its latest executor comment must be in progress. The silence counts from the waiter's stop or last heartbeat, or from the claim when no waiter has run. Reported IDs persist in `waiter_reported`.

On the same cadence and threshold, it reports another standing role on Claude Code or `agy` whose inbox has held an unread message for longer than `[watch] executor_listener_minutes` while no watch or waiter reads it, naming the role, its holder, the number of unread messages, and the oldest one's sender. It tells the orchestrator, which asks the user to restart that role's watch or hand the role over; it is reported once per oldest unread message, kept in `role_inbox_reported`. The orchestrator's own inbox is not checked: its watch is what reads it.

<a id="ready-to-close"></a>The orchestrator's watch also wakes when the designer clears an open ticket for closing. Set `[status] close_ok` to the phrase the designer writes when it accepts a result and the orchestrator may close the ticket; it is unset by default, which turns all of this off. A ticket is cleared when its latest comment signed with one of `[rule] signatures` contains the phrase (width-normalized); a later designer comment without it withdraws the clearance, and a comment by anyone else never counts. The watch prints `#N is ready to close: the designer wrote 'PHRASE'` with a link to that comment, once for each such comment, kept in the state file as `close_reported`, so an edit or a restart does not repeat it and a ticket cleared again after a reopening wakes again. It reads the comment listing the poll already fetches, so a poll with no such comment costs no GitHub call; the ticket itself is read once, to see that it is open and not a PR, for each comment not yet reported. Nothing is sent to anyone; the orchestrator decides. `--for NAME` watches do not run it. `ding board` shows the same mark ([above](#see-what-everyone-is-doing-board)).

It reports two things about a running `ding launch` job started in this kitchen's checkout or its code checkout (or a worktree of either), read from the run registry and the job's progress file with no GitHub calls until one is reported. A **stall**: a job launched with `--progress` whose file still says `running` but has not changed for `[watch] stale_minutes` (default 30; 0 disables it; never less than the board's 10-minute STALE mark). It is reported once for each stall: the key is the run and the file's last update time, so a job that moves and then stalls again is reported again. An **overrun**: a job launched with `--expect-hours H` that has run longer than `[watch] overrun_factor` × H (default 1.5; 0 disables it), once for each run. Both lines name the job by its progress file (or its run id without one), the ticket, and the job's last progress line. The ticket is the one whose latest owner line names the launching session, as for the idle check's launched jobs; with none, the line says `no ticket found`. An ended job is never reported, and a job that died hard (progress still `running`, no process) is left to the task-exit wake. The overrun clock starts at each launch, so a relaunched run starts a new one. A progress file with no usable update time is aged by its modification time. If the ticket lookup fails, the job is not reported that poll and is retried on the next. Reported keys persist in `job_stall_reported` and `job_overrun_reported`.

`ding watch` refuses to start with stdout redirected to `/dev/null`: it prints an error on stderr and exits 3 before polling, creating locks/directories, or reading/writing the state file. Pipes and regular files are allowed, including the files used by background tasks. Keep the printed batch until every item is handled; `ding waits` can recover unanswered waits after a prior batch has already advanced the watch cursor.

Configured aliases share a cursor with their standing role. A single existing alias cursor is reused when no canonical cursor exists. The default state file is `OWNER-REPO.for-NAME.json` under the watch state directory, with `NAME` percent-encoded for filenames. It is separate from `OWNER-REPO.json`, so role and orchestrator watches can run concurrently. An explicit `--state` overrides this choice; the same file still permits only one watch. Omitting `--for` selects the orchestrator watch and retains its default state path.

Terminal comment hints keep the first 100 characters and add `…` when shortened. Watch summaries keep the first 160 characters and PR titles the first 80, also adding `…` when shortened. Notification text, including `{first_line}`, carries the complete stripped first nonempty line.

**Waking on a command.** Some wake conditions belong to one kitchen, such as an idle GPU card while a ticket waits. `[watch] commands` lists commands the kitchen writes for them. A watch runs each command whose `for` names the watched role (`ding watch` is the orchestrator; `--for NAME` matches names and aliases the same way) from the kitchen's checkout, once at start and then every `every_minutes`, with a 120-second timeout and no stdin. A command that prints anything on stdout ends the watch: the batch is that text, with no prefix, so make the script say what it found and what to do. The command's last output is kept in the state file as `command_output`, so the same output does not wake twice in a row, across restarts too; empty output clears it, and the same text after that wakes again. A command that exits nonzero, cannot start, or times out is reported once on stderr (`watch command ... failed: ...`) and retried on its interval; it never ends the watch, and the report repeats only after a run that succeeded. Output printed by a failing command is ignored.

Run `ding watch --help` for the timing options.

### Role holders: `role`

Session names are not identities: a fork copies the name, and a handover leaves two sessions under it. `ding role take NAME`, run inside the session that takes the role, records that session's id instead (Claude Code session id, Antigravity `agy` conversation id, or Codex thread id). NAME is a standing role, held by one session: the orchestrator, a designer line, or the verifier, by its `[roles]` name or an alias from `[roles.aliases]`. It is stored under its configured name, so `ding role ALIAS` finds the same holder. The executor and the user are refused: executors are one per ticket and found by their claim lines, and the user is not a session. An Orca Bot takes a role explicitly from its owner Home Chat as described below.

To message a standing role, run `ding send --role NAME --message …`. It looks the holder up on each send and routes through the holder's file inbox for Claude Code and `agy` sessions, the App Server for native Codex, or the local role inbox for Orca Bots. `--from` defaults as in [`send`](#send-a-message-send). `ding read`, `ding status`, `ding info`, and `ding run` also accept `--role NAME`, and `ding rule` accepts `--notify-role NAME`.

- **`ding role`** lists each holder's `role`, `kind`, `id`, `status` and `taken_at`, separated by tabs. Native status is `codex`, `waiting` or `no-waiter`. Bots show availability, inbox counts and watch state.
- **`ding role NAME`** prints the holder's bare session id or its Orca Bot address.
- **`ding role NAME --to`** prints the `ding send` target for the holder: `claude:<id>`, `agy:<id>`, `orca-bot:<id>`, or a Codex thread id.

For a native Claude Code or `agy` role, `ding watch` holds the session's inbox listener and checks it every second, even during a GitHub poll. When a message arrives, the watch prints it, marks it read and exits 0. An interrupted poll leaves the cursor in place so the next watch can collect the same GitHub activity. Messages already waiting when it starts end it at once, and messages that arrive with a GitHub batch are printed after it. While no watch runs, messages wait unread and `ding send` exits 3. When a separate `ding inbox --wait` already holds the listener, the watch leaves the inbox to it and says so on stderr.

On a handoff, `ding role take` prints and marks as read the previous holder's unread inbox messages for that role and repository. Direct messages and mail for other roles stay in the original inbox. Older messages without a role field transfer only when the previous holder has no other role here.

Each change of holder increments the role's generation. Taking the same role again in the same session keeps its generation. A watch from an earlier generation exits even if the role returns to the same session. If a handoff wins the race with an inbox write, `ding send --role` exits 1 and reports that the message was not delivered.

For a Codex role, a handoff can overlap an App Server request. The new holder sees a `ding delivery` command for each pending or unconfirmed send. Check those IDs before resending. The handoff never sends a second copy.

`ding run --role` keeps the repository and role it started with. It looks up the current holder when the task exits. The notification record keeps the original `thread_id` and names the recipient in `delivery_thread_id`.

`ding read --role` on an `agy` holder reads Antigravity's internal transcript (`brain/<id>/.system_generated/logs/transcript.jsonl` under its app data directory). That file is not a published interface; when its place or format changes, `read` says it found no reply, and nothing else depends on it.

Records are appended under a lock to `~/.local/state/ding/roles/OWNER-REPO.jsonl` as `{repo, role, kind, id, taken_at, generation, previous}`; the latest record per role wins and earlier ones stay as history. The ids are only valid on this host, and each repository keeps its own file.

`ding watch`, and `ding watch --for NAME` for a standing role, read the holder at start and on each poll. When another session holds the role, the watch refuses to start (exit 3, on stderr), or a running watch prints `role NAME is held by ID since TIME` and exits 3 without advancing its state, which wakes the old session. When nobody has taken the role, or the watch runs with no session id (in tmux, say), it runs as before and says so once on stderr.

### Taking a standing role in an Orca Bot

Native Claude Code, Codex and `agy` sessions can share a kitchen without Orca. Opt in independently for each standing role. A Bot backed by any of the three uses the same local inbox. By default, `ding new` from that Home Chat starts an [Orca Worker](#dispatch-an-orca-executor) once the Bot holds a unique role in this kitchen. Everyone must share a host, a kitchen and a ding state directory. Run these commands in the kitchen checkout from the Bot owner's Home Chat.

```bash
ding role take Designer --via orca-bot --bot "$BOT"
ding role
ding status --role Designer
```

Use a Bot ID or a unique display name for `BOT`. The Orca CLI must be on PATH and able to identify the caller, an active local Bot and its open owner Home Chat. The registration pins the hostname digest, Bot ID and chat ID. It also stores the kitchen directory on this host. After an upgrade from an older registration or a checkout move, repeat the same `role take` command once in the kitchen. The same holder keeps its address and generation. A side chat, group chat, paused Bot or incompatible CLI cannot take the role. A hostname change breaks the binding. Hand the role back before renaming the host. These checks select a mailbox. Project approval rules still apply.

From a native role or another registered Bot, run `ding send --role Designer 'Please check the migration'`. Keep the message ID from stderr for `ding delivery`. Sending can succeed while Orca is offline. `ding role` shows availability and message counts. `ding status --role Designer` also lists open batch IDs and message IDs that need review. Availability means the CLI can find the registered chat.

In the owner's Home Chat, run `ding inbox` to claim pending mail. With one current role, the Bot can claim, resume, review and acknowledge a batch from its home directory. For multiple assignments, enter the intended kitchen and run `ding inbox --role Designer --claim --generation 1` with the role and generation from `ding status --role Designer`.

The claim returns JSON with `batch_id` and `messages`. Stop on error or a null ID (empty inbox). Set `BATCH` to the returned ID. For read-only work, finish the whole batch and run `ding inbox --ack "$BATCH"`.

Before an authorized external action, such as sending a reply, mark the batch for review. Proceed only if this command succeeds.

```bash
ding inbox --review "$BATCH"
```

This moves the batch to `needs_review`. Repeating `--review` fails. Once it succeeds, you can send an approved reply such as `ding send --role Verifier 'I checked the migration'`. Check each outcome, then acknowledge the whole batch with a short, nonsecret evidence reference such as a ticket comment URL.

```bash
ding inbox --ack "$BATCH" --receipt "$REFERENCE"
```

Claims skip open batches. If interrupted, find the ID in `batches` or `review_batches` in `ding status --role Designer` and inspect it with `ding inbox --resume "$BATCH"`. Check the external record or recipient before resolving a review. Leave unknown results open and report their IDs. A timeout never authorizes a retry.

Older registrations omit the repository name. If the owner or repository contains a hyphen, two kitchens can share the same legacy filename. In that case the native holder must run `ding role take NAME` once in the original kitchen with this version before a Bot can take over.

If a native handoff fails during output, the current Bot can inspect the transfer in `review_batches` with `--resume`. Resolve it with the recipient before acknowledging. Use `--receipt` only for batches explicitly marked with `--review`. An ordinary claim never repeats a transfer that may already have printed.

Bot mail is collected manually by default. `ding read` cannot read Bot transcripts. Bot inboxes refuse `--steer`, `--interrupt` and `--supersede`. A Bot can hold a standing role. Only the dispatched Worker can claim its ticket.

For an existing default watch cursor from an older installation, start the updated native watch once in the original kitchen before switching, so it records the repository. This is required when the old filename is ambiguous because the owner or repository contains a hyphen or `.for-`. New watches record their kitchen and use separate paths if two kitchens share the same legacy filename. Native and Bot watches reuse a single default cursor across aliases and width variants. If several matching cursors exist, reconcile the last handled items before choosing one. Keep backups of the other cursors outside the watch directory.

Both Bot watch modes use the native role filters and batching rules. The watch saves each batch with its cursor and queues it as mail from `ding watch`. Direct role mail joins the same inbox. Check a watch message ID with `ding delivery` from the kitchen that received it. Only one watch can run per kitchen and role. [Stop the previous watch](#pausing-and-handing-back-a-bot-role) and disable any Automation for this role before switching modes.

### Waking an Orca Bot with a background command

For an `agy` Bot, use a daemon task to leave the chat idle between batches. Its completion notification can start a new turn without a scheduled Automation or a new user message. For another provider, first verify that its background task survives the turn and wakes the idle chat on exit. Otherwise use manual collection or [scheduled wakes](#scheduling-an-orca-bot-wake).

1. In the owner's Home Chat, use `run_command` to run this command alone, even when each call starts in the Bot's home directory.

   ```bash
   ding watch
   ```

   Supply the tool's required `WaitMsBeforeAsync` field. With `python3` on PATH, the dkitchen agy plugin sets it to `500` and sets `IsDaemon: true`. Without the hook, set both values explicitly. Chaining shell commands or redirecting output prevents the hook from matching. Normal permission checks still apply.
2. When the tool returns a task ID, end the turn. Wait for a completion notification without polling. If the command exits immediately, check its result directly. Only on exit 0 with `ORCA_INBOX_READY` on its own line, claim the mail in the same chat.

   ```bash
   ding inbox
   ```

3. [Handle and acknowledge the batch](#taking-a-standing-role-in-an-orca-bot), then run `ding watch` again. On a missing marker, error, empty claim or change of holder, stop and check `ding status --role Designer` in the kitchen.

Each short command checks the live Bot and owner Home Chat and uses the unique current role and generation. If the Bot holds several roles, choose the kitchen and run `ding watch --via orca-bot --for Designer --until-ready --generation 1` there with the current role and generation. The hook also recognizes this standalone form. Single-quote names with spaces or parentheses.

To verify the setup, check that the chat turn ends while `watch.state` is `running`. After the next approved message, check its ID with `ding delivery` and confirm the Bot starts another watch.

### Scheduling an Orca Bot wake

For scheduled wakes, run a persistent watch and a separate Automation. The watch continues across batches. The Automation starts Bot turns, subject to the usual approvals and costs.

Set the top-level `repo = "owner/name"` in `.dkitchen.toml` so the precheck can identify the kitchen offline. Use a trusted local Bash shell in the kitchen root, outside Orca. The shell, Automation and Home Chat need the same `ding`, local `orca` and state directory (`XDG_STATE_HOME` if set).

```bash
ding watch --via orca-bot --for Designer --background
ding status --role Designer
```

Omit `--background` for a foreground watch. Only one watch runs per repository and role. It uses the role's default cursor and refuses `--state`. Check `watch.state` for `running`, `stopping`, `stopped`, `stale` or `error`. Inspect `heartbeat_ns`, `pid`, `generation` and `last_error` when present. After reboot or failure, confirm the old process has exited and restart in the same kitchen with the same state directory.

Set `BOT`, `CHAT` and `GEN` from the verified role's `bot_id`, `chat_id` and numeric `generation`. Check the open owner Home Chat with `orca bot chats --environment local --bot "$BOT"`. Create one disabled Automation. This example checks every two minutes. Adjust the schedule as needed.

```bash
printf -v kitchen '%q' "$(pwd -P)"
orca automations create --environment local --disabled \
  --name "Designer inbox" --bot "$BOT" --runs-in "chat:$CHAT" \
  --trigger '*/2 * * * *' \
  --precheck "cd $kitchen && ding ready --role Designer --generation $GEN" \
  --prompt "Run cd $kitchen && ding inbox --role Designer --claim --generation $GEN
Stop on error or null batch_id. Stay in that kitchen and follow docs/agents/roles.md.
Handle only this batch under existing approvals. Before external action, run
ding inbox --review BATCH once with its ID. Stop on failure. Never retry unknown outcomes.
When all items are complete, run ding inbox --ack BATCH, adding --receipt REF
with a verified evidence reference for a reviewed batch. Report the batch ID and outcome."
```

Use the full Automation UUID as `AUTO`. Inspect `orca automations show --environment local --id "$AUTO" --json` for the intended Bot, chat, kitchen, generation and disabled state. Keep secrets out of the prompt, precheck and receipts. Once approved, run `orca automations edit --environment local --id "$AUTO" --enabled`.

`ding ready --role Designer [--generation N]` neither claims work nor calls GitHub or a model. It checks local Orca availability only for queued work.

| Exit | Meaning |
| --- | --- |
| 0 | The current binding is valid and work is queued, even if the watch stopped. |
| 1 | The watch is healthy and there is nothing to claim. |
| 2 | Check the configuration, binding or generation. An empty inbox with a missing or unhealthy watch also returns 2. |

Inspect `orca automations runs --environment local --id "$AUTO" --json`. Scheduled runs proceed only on 0. Both idle and failed prechecks can appear as `skipped_precheck`, so check the exit code. **Run now** and `orca automations run` bypass the precheck and can start a model turn even when idle. The prompt pins the generation again and claims atomically, so overlapping runs cannot claim the same messages.

### Pausing and handing back a Bot role

For a scheduled Bot, disable just this schedule with `orca automations edit --environment local --id "$AUTO" --disabled`. Check for runs already in progress. Queued mail survives a pause. To resume the same assignment, check the binding and watch, then re-enable the existing Automation.

To pause a daemon task or hand off either watch, run `ding watch --via orca-bot --for Designer --stop` from the local shell and confirm the stop in `ding status --role Designer`. A stop can trigger a completion notification. Leave the watch stopped. The watch also exits on a change of holder. Reconcile open actions before the transfer. Preserve the state directory and list unresolved IDs and evidence separately.

To return to a native holder, run `ding role take Designer` there and restart its normal watch. Read any mail printed during the handoff and check `ding role`. When a different Bot takes the role, unclaimed messages stay queued for it. Neither handoff replays previously claimed mail. An old batch cannot be resumed or acknowledged by a new holder, even if the original Bot later takes the role back. `ding role Designer --to` returns an address that expires at handoff. Verify the new chat and generation before starting a new daemon task or updating the Automation's precheck and prompt.

### Unanswered waits: `waits`

```bash
ding waits
ding waits --for '总设计（训练）' --minutes 45
ding waits --json
```

For each open ticket, `ding waits` considers only the latest executor comment. It lists each role named by that comment's waiting field when more than N minutes have passed without a subsequent comment from that role. Names include the configured orchestrator, designers, verifier, executor, user, and `[roles.aliases]` keys. Matching shares watch's aliases, width normalization, and longest-name precedence. A user reply is a comment whose role is user; designer replies are matched to the named designer/signature or alias. Configured paused states are excluded from ticket waits. PRs use the separate readiness query when `review_check` is set. No labels or running-job checks hide waits, and no watch cursor or reported-ID state is read or changed.

The threshold defaults to `[watch] design_answer_minutes`; `--minutes` accepts a nonnegative finite number. For `waits`, 0 lists any positive-duration wait, including when the periodic backstop is disabled. `--for NAME` keeps only waits on that role or its aliases. A design-state comment with no role named in its waiting field belongs only to the existing watch fallback, not this list.

Text output is one line per unanswered role, with ticket, role, minutes, summary, and comment URL, oldest first. Empty text output is blank; both empty and nonempty lists exit 0. `--json` emits an array (empty: `[]`) whose objects contain `ticket`, `role`, `minutes`, `summary`, `url`, `comment_id`, and `created_at`. Each object also carries `station`, equal to `role`; it is deprecated and will be removed in 0.7.0. GitHub/query errors exit nonzero rather than returning an empty list. When an unexpired GitHub rate-limit snapshot exists, `ding waits` prints the remaining core API calls and UTC reset time on stderr without changing stdout. It appends the GraphQL budget when an unexpired GraphQL snapshot exists.

**Waits on finished PRs.** The waiting field can name PRs of this repository as `PR #N`, `PRN` (any width of `#`, spaces allowed), or a `/pull/N` link. If every PR it names is merged or closed and belongs to the ticket, the rows for the roles that review and merge it are dropped: the orchestrator, the verifier, and each PR's `review:<NAME>` reviewer. Rows for other roles the same status names, such as the user, stay. A PR belongs to ticket N when its body cites `#N` or the ticket's link, or its head branch contains `issueN`. A finished PR of another ticket is a dependency that is now ready, so the rows stay and the summary ends with `(PR #M merged)` or `(PR #M closed)`. A `PR #N` that GitHub does not know as a PR keeps its rows. The orchestrator's unanswered-request backstop uses the same rule. Waits on an open PR, and waits that name no PR, are listed as before.

**Stalled lines.** After the waits, a `stalled:` section lists, oldest first, what names no wait but has not moved for `--stalled-hours` (default 48; 0 disables the section):

- each open draft PR not updated for that long, with its title;
- each open ticket, not labelled awaiting-user, whose latest executor status is in progress with an empty or `none` waiting field, which has had no comment or other update for that long, and which has no running `ding run` or live tmux job (named `issue<N>`, or launched by the session that owns the ticket; only runs started in this kitchen's checkout, its code checkout, or their worktrees count) (the stale check's test, since a long job is quiet by design), with that status's summary and link.

Each row shows the ticket or PR, the status line or title, and the hours since the last update. The section belongs to the orchestrator: `--for` another role leaves it out. In `--json` its objects carry `"kind": "stalled"`, `pr` (true for a draft PR), `role` (the orchestrator, also as the deprecated `station`), and the usual `ticket`, `minutes`, `summary`, `url`, and `created_at`.

The orchestrator's `ding watch` runs the same check on its stale cadence (`--stale-every`) with its own `--stalled-hours` (default 48; 0 disables it), and wakes once per stalled item per 24 hours, so the orchestrator decides whether to resume, hand it over, or close it. Report times persist in `stalled_reported`; an item that moves again is forgotten, so it is reported at once if it stalls later.

With `review_check`, PR rows exclude drafts unless their review failed. PR rows use the same `ready`, `review-failed`, `review-missing`, or `blocked` terms and reasons as the watch and merge checks. `--for` also accepts reviewer-label names. PR JSON rows include `head`, `kind`, and `reasons` instead of `comment_id`. Their `minutes` and `created_at` describe time since the PR's last GitHub update; unlike watch's persistent backstop timers, this read-only listing does not measure continuous observed readiness. The minute filter applies to both ticket and PR rows.

### Night orders: `night open`, `night show`, `night close`

Night orders live on `[log] issue`. The orchestrator collects the user's approvals with `/goodnight` before the user leaves, and closes and reports them with `/goodmorning` when the user returns. Both skills are user-invoked and run in the orchestrator session; their role names and rules come from the current repo.

```bash
ding night open --until 2026-10-31T08:00:00Z --body-file orders.md
ding night show
ding night close
```

`open` takes a nonempty UTF-8 file containing the user's reply verbatim and the numbered list it answers. The CLI adds the first line, `[night] heading` followed by `, until <time>)`; put only the reply and list in the file. `--until` must be a future ISO time with an explicit timezone; it is recorded in UTC. Open orders block another `open`; `--replace` posts a closing line first, then the new orders. The posted comment URLs are printed. A failed close prevents the replacement; if posting the replacement fails after closing, the old orders remain closed.

`show` prints the open orders unchanged, followed by their comment link. Orders are open only until their end time and while no later closing line exists. With no open orders, it prints exactly `no night orders open` and exits 0. Every role runs it before writing "waiting on the user", then acts only on orders that cover the case. The command reads only the log ticket's comments, newest first in pages of 100, stopping at the latest opening or closing marker. Usually this takes one request; older pages are read only when the latest page contains no marker. No local state is kept, and no model is called.

`close` posts `[night] closed` followed by ` at <time UTC>` for the open orders. If they have expired or are already closed, it prints `no night orders open` and posts nothing. GitHub read failures return nonzero rather than treating the orders as absent. `[night] heading` and `closed` must be nonempty single-line strings; without `[night]`, the English defaults below apply. Changing these words also changes which existing markers can be recognized.

### Repo checks

```bash
ding check --base origin/main
ding map
```

`ding check` needs a `[check]` table in `.dkitchen.toml`, or a `[tool.dkitchen.check]` table in the `pyproject.toml` of the checkout being checked; without either it prints how to set it up and exits 2. The table maps each **area** kind to the repo paths that hold that kind of thing:

```toml
[check]
library = ["src/mypkg"]
tools = ["scripts"]
experiments = ["experiments"]
tests = ["tests"]
docs = ["docs"]
outputs = ["outputs"]
assets = ["configs", "prompts"]
vendor = ["third_party"]
root_files = ["Makefile.local"]     # top-level files allowed beyond the usual names
ruff = true                         # ruff check and ruff format --check on the whole tree
imports = true                      # lint-imports with the contracts in pyproject.toml
commands = [["python", "scripts/check_gpu_ids.py"]]   # the repo's own checks
rules = "CONTRIBUTING.md#layout"     # printed after `rules in` on a failure; default docs/agents/code.md
rule_bytes_total = 80000            # cap on the UTF-8 bytes of all rule files together; 0 (default) = off
rule_bytes_file = 10000             # cap on the UTF-8 bytes of any one rule file; 0 (default) = off
```

**Settings in `pyproject.toml`.** A code repo can keep the same table, with the same keys, as `[tool.dkitchen.check]` in its own `pyproject.toml`. `ding check` and `ding map` read it from the checkout being checked, whether or not the machine is linked to a kitchen and with or without any `.dkitchen.toml`, so CI and people who do not use dkitchen need only `pip install dkitchen`. When the kitchen's `[check]` is also set, the `pyproject.toml` table wins and `ding` warns once that `[check]` is ignored. `rules` names the path or URL a failing run points at; set it to the team's own docs, since the kitchen's `docs/agents/code.md` is not in the code repo.

Paths are relative and inside the repo; a path belongs to one kind only; a file belongs to the longest area path that holds it. Hidden top-level folders such as `.github` are outside the layout rules.

**Layout rules** apply to the files the working tree adds against `--base`: files added by the commits since `--base`, staged or not, and untracked files Git does not ignore. A file that was already on `--base` never fails them, so installing the checks into an older repo does not turn it red.

| Rule | Fails when an added file … |
| --- | --- |
| `root-file` | sits at the top level and is neither one of the usual names (`README*`, `LICENSE*`, `COPYING*`, `NOTICE*`, `CHANGELOG*`, `CONTRIBUTING*`, `CODE_OF_CONDUCT*`, `SECURITY*`, `CITATION*`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `GLOSSARY.md`, `GLOSSARY-MAP.md`, `pyproject.toml`, `setup.py`, `setup.cfg`, `MANIFEST.in`, `requirements*.txt`, `*.lock`, `Makefile`, `Dockerfile`, `environment.yml`, `tox.ini`, `noxfile.py`, `conftest.py`) nor in `root_files` |
| `top-level-dir` | sits in a top-level folder no area names |
| `no-area` | sits in a folder an area names part of, outside every area path |
| `ticket-in-path` | has `issue12`, `ticket-12` or the like in its path (any area but vendor) |
| `version-copy` | is in the library or tools and has a version in its name, such as `_v2` |
| `code-in-docs` | is a code file in docs or assets |
| `test-placement` | is a test file (`test_*.py`, `*_test.py`) outside `<tests area>/<package>/test_<behaviour>.py` |
| `study-layout` | starts a new study folder in experiments that is not snake_case or has no `__init__.py` |
| `module-docstring` | is a nonempty library `.py` file without a docstring whose first line says something |
| `output-tracked` | is in an outputs area, so Git tracks an output |

Vendor areas are never checked.

**Whole-tree tools** run from the repo root: `ruff check` and `ruff format --check` with the vendor and outputs areas excluded, and `lint-imports`, each with the settings in `pyproject.toml`. Each can be switched off in `[check]`, for example until a cleanup ticket lands. A tool that is not installed is a failure, not a skip. Each `commands` entry runs from the repo root with `--base <commit>` appended; a nonzero exit fails the check and its output is shown.

**Guard changes.** When this change touches `[check]` or `[merge]` in `.dkitchen.toml`, `[tool.ruff]`, `[tool.importlinter]` or `[tool.dkitchen.check]` in `pyproject.toml`, a file under `.github/workflows/`, or a file a `commands` entry runs, some commit since `--base` must carry a trailer `Guard-change: #<ticket> <reason>`. Installing the checks, when no check settings were in force on `--base`, is not a guard change; moving settings already in force, such as a kitchen's `[check]`, into `[tool.dkitchen.check]` is one. Raising a rule cap is one too. The trailers found are printed for the reviewer.

**Guard exits (`guard-exit`).** A change that adds a mechanism also states when it can go: some valid trailer carries an `exit:` clause with text, such as `Guard-change: #12 block version copies; exit: when the generator is vendored`. A change adds a mechanism when it has a `commands` entry that `--base` did not, a check script or workflow file that is new (not merely modified), or `ruff` or `imports` switched from false to true. A change that only modifies, loosens or removes checks needs no exit.

**Rule size (`rule-size`).** The rule files are every file an agent reads as instructions: `AGENTS.md`, `CLAUDE.md`, `.claude/CLAUDE.md`, `docs/agents/**/*.md`, `.agents/skills/**/SKILL.md` and `.claude/skills/**/SKILL.md`, read from the kitchen's checkout (the kitchen repo, in a kitchen kept apart from the code repo). `rule_bytes_file` fails any one of them over the cap, and `rule_bytes_total` fails the sum over the cap. The unit is UTF-8 bytes, so text in a non-Latin script counts several bytes a character. Only `docs/agents/improve-kitchen-history.md`, which is read only during improve passes, is left out; there is no exclusion list, because one lets text move instead of being deleted. A rule added retires text of equal size.

`ding check` exits 0 when everything passes, 1 on any problem, and 2 when it cannot run, such as an unknown `--base` or a missing `[check]`. `--json` prints the findings, the guard changes, the additions among them (`added_guards`), the trailers, and `rule_bytes`: each rule file's bytes and the total.

### .dkitchen.toml

Put this file at the repo root to change the kitchen's words. Every key is optional; these are the defaults:

```toml
repo = "owner/name"                  # the kitchen repo, holding the tickets; default: the repository gh sees here
# code = "owner/code"               # default code repository when separate from the kitchen
# code_repositories = ["owner/tool"] # optional additional code repositories, requires repo
# shared = false                    # true when other people work in the code repo; needs a code other than repo

[roles]
orchestrator = "Orchestrator"
designer = "Designer"
verifier = "Verifier"
executor = "Executor"
user = "User"
separator = ": "                     # written after a role name to sign a comment

# [roles.aliases]
# "Training designer" = ["Training"]  # optional equivalent names

[status]
fields = ["Status", "Waiting on", "Key numbers", "Next"]   # first: the state; second: who it waits on
in_progress = "in progress"
waiting_on_design = "waiting on design"
# paused = "paused"                 # optional; no paused word is assumed when absent
# close_ok = "OK to close"          # optional; a designer comment holding it clears its ticket for closing
blocked = "blocked"
done = "done"
none = "none"                        # a "Waiting on" value that names nobody

[labels]
prefix = "status:"
awaiting_user = "status:awaiting-user"

[log]
issue = 1                            # the pinned orchestrator log ticket
pending = "Waiting for the user"

[night]
heading = "Orchestrator: user decision (night orders"   # followed by ", until <time>)"
closed = "Orchestrator: night orders closed"

[sessions]
name = "【#{issue}】{name}"           # session name for `ding new --issue N --name NAME`
parent = "Parent: #{parent}"         # first line of a sub-ticket from `ding new --parent N`

[relay]
superseding = "New decision; it replaces earlier relays not yet carried out."   # first line of a `ding relay` message

[rule]                               # `ding rule`: a ruling is the designer's signature, then this line
# signatures = ["Designer: ", "Training designer: "]  # default: designer + separator
type_label = "Type"                  # line 2 reads `<type_label><separator><one of types>`
types = ["actionable", "proposal, awaiting user", "record"]
notify = "#{ticket} answered, see the ticket {url}"   # the notification's message; `{first_line}` is also available
# notify_types = ["actionable"]     # types whose ruling tells '#N' without --notify; default: the first type

[merge]
required_checks = []                # e.g. ["ci"]; only success permits merging
review_check = ""                   # e.g. "review": the status `ding review` writes and `ding merge` requires
review_pass = "Reviewed {sha}: pass"                              # first line of a passing review
review_changes = "Reviewed {sha}: changes requested, see below"   # first line of a failing review
refresh = ""                        # e.g. "scripts/refresh_checks.sh {pr} {tip}": `ding merge` runs it first; nonzero refuses
# by = "orchestrator"               # who merges: "orchestrator" (`ding merge`) or "team" (`ding merge` refuses);
                                    # default: "team" in a shared code repo, else "orchestrator"

[outbound]                           # `ding pr` and `ding code-issue`, which write into the code repo
user_decision = "user decision"     # follows a role's signature on a user decision's first line; `--approval` links one

[review]                             # `ding review --ticket N`: a verdict on a ticket's run stage
verdict_pass = "Verdict: pass"                   # line 2 of a passing verdict
verdict_changes = "Verdict: changes requested"   # line 2 of a failing one; wakes the orchestrator and the design line
notify = "#{ticket} {verdict}, see the ticket {url}"   # message to the executor; `{first_line}` is also available

[executor]
default = "codex"                    # agent for either route ("codex", "claude", "agy"), overridden by --executor
via = "auto"                         # route for ding new ("auto", "native", "orca"), overridden by --via
agy_model = ""                       # optional model ID for `agy` executors (e.g. "gemini-4-neon-high")
agy_project = ""                     # optional Antigravity Desktop projectId (default: $ANTIGRAVITY_PROJECT_ID)
agy_fallback = "tmux"                # outside Antigravity Desktop SSH: "tmux" (auto launch agy CLI) or "print"

[launch]                             # `ding launch`
require = []                         # flags it must be given: "progress", "expect_hours"; [] requires none

[watch]
idle_minutes = 45                    # 0 disables idle-executor wakes
design_answer_minutes = 30           # 0 disables unanswered-role and PR backstops
unrouted_wait_minutes = 30           # 0 disables unknown-role wait reminders
executor_listener_minutes = 30       # 0 disables wakes for a Claude Code executor without `ding inbox --wait`
stale_minutes = 30                   # 0 disables wakes for a `ding launch --progress` job whose progress stopped moving
overrun_factor = 1.5                 # wake once a `ding launch --expect-hours H` job runs past factor x H; 0 disables
handoff = ["hand to "]               # written right before a role name to hand it work, e.g. ["交"]
design_line = "Design:"              # a ticket body line naming the designer that owns it, e.g. "设计："
depends_line = "Depends on:"         # a ticket body line naming the tickets that must close first, e.g. "依赖："; `ding new` and `ding claim` refuse while one is open
# commands = [{ run = "python scripts/idle_cards.py --minutes 20", every_minutes = 10, for = "Orchestrator" }]   # kitchen-specific wakes; see Watches

[check]                              # repo checks for `ding check` and `ding map`; see Repo checks. Absent by default; a code repo's pyproject.toml [tool.dkitchen.check] wins over it.

[build]                              # notes the build skills keep for each other; `ding` skips this table

[storage]                            # `ding close` storage lifecycle settings
scratch_root = ""                    # optional absolute path (not `/`, `~`, `$HOME`, or relative); resolves <scratch_root>/<owner>/<repo>/<N> for manifest-only approval (never auto-deleted)
ignore_dirty = []                    # optional extra untracked paths/globs treated as disposable in dirty worktrees
retention_file = ""                  # optional retention manifest path; checked first to warn on `until: "#N"` or scratch path references and skip referenced scratch
```

Earlier versions named `[roles]` `[stations]`. A file with only `[stations]` still loads, as `[roles]`, and each `ding` command prints `.dkitchen.toml: [stations] is now [roles]; rename the section` on stderr; 0.7.0 drops the old name. A file with both sections is refused.

`[sessions] name` may use `{issue}`, `{name}` (the `--name` text), and `{repo}` (`OWNER/REPO`), with an optional format spec such as `{issue:04d}`. Any other field is an error when the file is read. The `--name` text is filled in as is, so braces in it are kept. `ding new` without `--issue` and `ding rename` use `--name` unchanged.

`[watch] idle_minutes`, `design_answer_minutes`, `unrouted_wait_minutes`, `executor_listener_minutes`, and `stale_minutes` must be nonnegative finite numbers of minutes, and `overrun_factor` 0 (off) or a finite number of at least 1; `design_line` and `depends_line` must each be one nonempty line, matched width-normalized; unknown `[watch]` keys are errors. `commands` is a list of tables; each needs `run` (one command line, split like a shell would but run without one) and `every_minutes` (a positive finite number), and may name the role it wakes in `for` (default the orchestrator); no other keys.

`[rule] signatures` lists the full first-line prefixes accepted as designer signatures by both `ding rule` and `ding watch`. It must be a nonempty list of nonempty strings. `ding rule` matches prefixes verbatim, including spaces; `ding watch` also recognizes width-normalized forms and configured aliases. When omitted, it defaults to `[roles] designer` plus `[roles] separator`.

`[rule] notify_types` lists the types whose ruling `ding rule` sends to the ticket's executor (`'#N'`) when neither `--notify` nor `--no-notify` is given. Each entry must be one of `[rule] types`. When omitted, it is the first entry of `types`, the actionable type; `[]` makes every notification explicit, as before 0.6.3.

For example, a repository with two designers can set:

```toml
[rule]
signatures = ["总设计：", "总设计（训练）："]
```

`ding watch` recognizes either prefix as the designer; verifier and orchestrator matching is unchanged. With no list configured, it requires the full default signature, so a line beginning with only the designer's name no longer counts as a designer comment.

`[status] close_ok` must be one nonempty line; absent, the ready-to-close mark, wake and fallback skip are all off.

`ding board --status` also uses `[status] fields`, after `--status-fields` and `DING_STATUS_FIELDS`. A misspelled key is an error, so a typo cannot silently fall back to a default.

## One kitchen for several code repositories

A project can keep its tickets and rules in one repository while moving part of its code into a second repository. For example, `org/project` holds the tickets and some code, and `org/renderer` holds the rendering library. Put these keys at the top of the kitchen's `.dkitchen.toml`, before any tables.

```toml
repo = "org/project"
code_repositories = ["org/project", "org/renderer"]
```

The default code repository is always included, even if you omit it from `code_repositories`. It defaults to `repo`. In a [separate kitchen](#a-kitchen-in-its-own-repo), keep the existing `code` value as the default and list additional repositories in `code_repositories`. A kitchen with one code repository needs no changes.

On each machine, run `ding kitchen link` from the kitchen checkout once for each external code repository. Use the path to an existing clone. Check the result from the executor's intended worktree before dispatch.

```bash
cd ~/work/project
ding kitchen link ~/work/renderer
(cd ~/work/renderer-42 && ding kitchen)
```

For an existing worktree of `org/renderer` at `~/work/renderer-42`, expect `kitchen repo: org/project` and `code repo: org/renderer`. If the pair is wrong, check the clone's `origin` and the local link before proceeding.

Each external repository has one linked clone on this machine, including its Git worktrees. A second clone does not inherit that link. After moving a checkout, rerun `ding kitchen link` from the kitchen with the current path. The command refuses to replace a link to a different kitchen that still has its configuration file.

```bash
ding new --cwd ~/work/renderer-42 --issue 42 --name 'Renderer' --message-file brief.md
```

Both native executors and Orca Workers claim and report on `org/project#42`. For Orca, also register `org/renderer` as a Git project on the dispatch host. Run `ding pr` and `ding code-issue` from the renderer worktree. They publish to `org/renderer` and record the fully qualified link on the original ticket. The kitchen's approval and outbound rules still apply.

On a kitchen ticket, `PR #7` refers to the default code repository. Write `PR org/renderer#7` or the pull request URL for another repository. `ding watch` and `ding waits` distinguish PRs by repository and number. From the kitchen checkout, pass `--repo org/renderer` to `ding review` or `ding merge` to select that repository.

## A kitchen in its own repo

A private **kitchen repo** can serve one or more **code repos**. The kitchen repo holds the house rules, `.dkitchen.toml` and the tickets. Each code repo receives only PRs and code issues, written in the user's name. Nothing of the kitchen lands in the code repo, so it suits a repo other people work in, and also a personal repo you want free of kitchen files. [ADR 0003](adr/0003-kitchen-repo-apart-from-code-repo.md) records why.

```toml
# .dkitchen.toml in the kitchen repo
repo = "me/project-kitchen"          # the kitchen repo: tickets, labels, the log
code = "team/project"                # the code repo: PRs and code issues
shared = true                        # other people work in team/project
```

`code` needs `repo`, and `shared = true` needs a `code` other than `repo`: a shared code repo always gets a kitchen of its own. Without `code`, the kitchen is the repo it sits in, as before.

**Linking a machine.** Each machine that runs sessions records where the two checkouts are:

```bash
cd ~/work/project-kitchen
ding kitchen link ~/work/project     # records the pair in ~/.config/dkitchen/kitchens.toml
ding kitchen                         # prints the kitchen, the code repo, and how it was found
```

The registry is keyed by the code repo's `owner/name`, read from `origin`, so `ding` run anywhere in the code repo's checkout or any of its worktrees finds the kitchen and its `.dkitchen.toml`. When a code checkout also has a `.dkitchen.toml` of its own, the registry wins and `ding` warns once. A machine with no registry runs no extra git command.

**Where sessions run.** The orchestrator, designers and verifier work in the kitchen's checkout and read the code repo's checkout beside it. Executors work in worktrees of the code repo: in a kitchen of its own, `ding new` refuses a `--cwd` that is not a code repo checkout, and gives the executor the kitchen's location. A native Codex session gets it as developer instructions, alongside its own: read the kitchen's `AGENTS.md` first, `#N` means a ticket in the kitchen repo, and PRs and code issues go out through `ding pr` and `ding code-issue` as the kitchen's `docs/agents/contributing.md` says. For a native Claude Code executor the same paragraph opens the printed first message, and `ding` reminds you on stderr to open the session with `--add-dir <kitchen>`.

**Commands and repository selection.** Tickets, labels, the log and night orders are read and written in the kitchen repo, wherever `ding` runs. `ding merge`, `ding review PR SHA` and the PR checks of `ding watch` and `ding waits` use the code repo. `ding check` and `ding map` run in a code repo checkout, with the kitchen's `[check]`, or with the code repo's own `[tool.dkitchen.check]` once the team adopts the checks; the guard-change rule then covers the code repo's tool settings and CI files, since `.dkitchen.toml` is not there. `ding check-refs` run in the kitchen's checkout reads `file:line` references from the linked code checkout. `ding board` lists sessions in the kitchen and its linked code checkouts, including their worktrees.

**`ding pr` and `ding code-issue`.** `ding pr 42 --title T --body-file pr.md [--draft] [--base B]` opens a PR in the code repo from the current branch, which `origin` must already hold at HEAD, then comments `PR: owner/code#N` on ticket #42. That line ties the PR to the ticket for the watches, `ding waits` and shared reviews. `ding pr 42 --ready 57` marks the ticket's PR 57 ready for review. `ding code-issue 42 --title T --body-file issue.md` opens a code issue and comments `Code issue: owner/code#N`; a ticket that starts from a code issue carries the same line in its body. The ticket comment is signed by `--from ROLE`, or else by the calling executor session, after a status block. Both commands also work in a single-repo kitchen, where the PR goes to the same repo.

Before anything is posted from a kitchen of its own, the title and body are scanned, and refused when a line opens with a role signature (also behind a markdown heading or quote), names a role or alias written in a non-Latin script anywhere in the line (an ASCII name such as `Executor` is also an everyday word, so only its signature counts), carries a session or owner line, `PR:` or `Code issue:`, names the kitchen repo, or has a bare `#N` other than a code issue the ticket records: the code repo would read `#N` as its own issue. Two or more status-field lines count as a status block. `ding review PR SHA` runs the same scan on the comment it would post to the code repo, with the review line included, and a leak posts no comment and writes no commit status; there `--ticket N` names the ticket whose recorded code issues a bare `#N` may cite, and without it none are allowed. In a shared code repo the verdict goes on the ticket instead, so nothing reaches the code repo. Fix the text and run the command again; there is no bypass.

**A shared code repo.** With `shared = true`:

- `ding pr` runs `ding check` against the PR's base first when check settings exist, in the kitchen's `[check]` or the code repo's `[tool.dkitchen.check]`, and refuses on a problem.
- A PR that is not a draft, `--ready`, and every code issue need `--approval URL`: a link to a user decision on the same ticket, a comment whose first line opens with the orchestrator's or a designer's signature followed by `[outbound] user_decision` (by default `Orchestrator: user decision`), or the night orders open now. A decision may approve a PR's handing over ahead of time; each code issue and each reply to someone in the code repo is approved on its own. The ticket comment records the approval as an `Approval:` line, and `ding code-issue` refuses a user decision that already approved a code issue.
- `ding review PR SHA pass|changes --ticket N` posts the verdict on ticket N instead of the PR, with a line naming the reviewed HEAD and the PR, and writes no commit status. N's `PR:` line must name the PR. The verdict reaches the executor as a [stage verdict](#stage-verdicts) does.
- `ding merge` refuses: the team merges. `[merge] by` says who merges, `orchestrator` or `team`; it defaults to `team` in a shared code repo and `orchestrator` elsewhere, so a personal code repo kept apart from its kitchen still merges with `ding merge`.
- `ding watch` and `ding waits` leave PR waits alone, since the team, not a role, answers them.

**Watching linked repositories.** A `PR:` line in a new ticket comment reads as `PR owner/code#N opened, recorded on #T`. The orchestrator's watch also wakes for comments by other people on code repo PRs and issues that your account opened, such as `team/project#57 code repo comment by @alice`. Such a comment never counts as your words, even from your own login; an answer goes back through the ticket. Reviews submitted with no line comments are not seen, since GitHub lists them per PR only. Stalled drafts are those you opened in the code repo.

## Files `ding` keeps

Everything lives under `${XDG_STATE_HOME:-~/.local/state}/ding/`, readable only by you.

| Path | Contents |
| --- | --- |
| `sent.jsonl` | Every `send`: what was sent, to whom, and the result |
| `runs.jsonl` | One `run_start` line per wrapped job, used by `board` to find jobs |
| `run-receipts/<run_id>.jsonl` | Private Worker and native job events including exit code, wake message and delivery evidence. Keep these through ticket closure. |
| `native-claims/<session digest>.json` | Latest local native claim for choosing the ticket at job startup |
| `native-acknowledgements/<ticket digest>.json` | Operator decisions for stopped native jobs after Worker handback |
| `launch-records/<id>.jsonl` | Default record for each `launch`: optional `preflight`, then `task_exit` and `notification` events |
| `launch-records/<id>.message.txt` | The wake-up message for that launch |
| `launch-records/<name>-<id>.log` | Everything the launch's pane showed; deleted after `[launch] keep_days` |
| `watch/OWNER-REPO.json` | Where `ding watch` left off, including `last_idle_at` and `last_stale_at` |
| `github/cache/<hash>.json` | Shared GitHub REST (with ETags) and GraphQL poll cache |
| `github/rate-limit-<resource>.json` | Latest GitHub rate-limit snapshot per resource, such as `core` or `graphql` |
| `run-locks/<run id>.lock` | Held while a wrapper is alive; this is how `board` tells `running` from `lost` |
| `copies.jsonl` | Worktrees and directories registered to each ticket. [Close checks](#closing-a-ticket-own-and-close) determine which copies stay. |
| `orca/dispatch/<owner>/<repo>/<ticket>.json` | Dispatch phase, worktree identity, assignment text, digest and receipt IDs |
| `orca/executors/<thread-id>.json` | Local executor binding, pending claim and handback flags. Older bindings without a worktree instance ID are read-only. |
| `orca/bridges/<executor-id>/` | One-shot terminal identity, permits and receipts for external coordination |
| `orca/<repository digest>.sqlite3` | Local Bot mail and watch events, including full text, batch IDs, acknowledgement state and review receipts |
| `orca/watch/` | Bot watch status, locks, stop requests and background logs by repository and role |
| `inbox/<session>.jsonl` | A Claude Code session's inbox: `message`, `read`, and `withdrawn` events |
| `inbox/<session>.lock`, `inbox/<session>.waiter.json` | Held by the live `ding inbox --wait`; and what `claim` and the waiters recorded: ticket, claim time, pid, transcript id, working directory, start, heartbeat, stop |

One file lives elsewhere: `${XDG_CONFIG_HOME:-~/.config}/dkitchen/kitchens.toml`, written by `ding kitchen link`, pairs each code repo with the checkouts of its kitchen repo and of the code repo on this machine. Remove an entry by hand to unlink a kitchen.

A `runs.jsonl` line looks like this:

```json
{"event":"run_start","run_id":"…","thread_id":"…","record":"/abs/exit.jsonl","pid":1234,"started_ns":1791799200000000000,"cwd":"/abs/launch/dir"}
```

### Before upgrading ding

Let jobs started by `ding launch` or `ding run` finish before replacing the installation. Each Worker wrapper loads its wake and alert code before starting the command. A running older wrapper or a separate Orca bridge process can still see different installed versions. Run this on the dispatch host under the same account to list held run locks, including wrappers still sending their final notification.

```bash
python3 - <<'PYTHON'
import fcntl, os
from pathlib import Path
state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
for lock in (state / "ding/run-locks").glob("*.lock"):
    with lock.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            print(lock.stem)
PYTHON
```

## When a wake-up does not arrive

Unexpected wake errors leave a notification event and a traceback in the wrapper log. The wrapper returns the job's exit code. A proven refusal or failure before submission can be reconciled on handback. Once submission may have started, check delivery before taking further action.

Keep the Worker Dispatch open until the job finishes. End the turn while waiting. When Orca confirms that a busy turn prevented delivery and nothing was sent, ding retries the wake until the turn ends. The delay grows to 30 seconds between attempts. Each attempt uses the original Dispatch and the same message ID. A changed assignment, unavailable recipient or uncertain result stops retries. The job itself runs once.

Before sending a wake, ding verifies the original Worker. If the identity check times out, a local read fails temporarily, or Orca reports a temporary connection failure during `worktree show` or `orchestration worker-show`, ding repeats the check after 1, 2 and 4 seconds. Each retry checks the current claim against the original assignment. A different runtime ID or changed binding stops the wake immediately. A failure during submission or receipt lookup can leave delivery uncertain and never triggers an automatic resend.

If all four checks fail temporarily, the job record shows `probe_exhausted: true`. If Orca reports a different runtime ID before the wake can be sent, the record shows `runtime_changed: true`. Both preserve the last delivery evidence (`not_sent` or `refused`). The orchestrator’s `ding watch` on the same host reports the reason, ticket, job ID and exit code once per run per watch cursor. This local alert survives a restart and does not advance the GitHub cursor. Check `ding status --issue 42` and the job record before contacting the Worker. Do not rerun the job to deliver a notification.

Use `ding launch` for a Worker’s own job. A foreground `ding run` addressed to the calling Worker makes one attempt because the current turn may be waiting for that command to return.

If the wake is missing, check the job record and run `ding delivery ID --record PATH` for the original notification. An unknown delivery or a job still running blocks handback. If the Worker has already finished, follow the [handback instructions](#recover-a-dispatch-or-hand-it-back).

Check these cases when reading the board.

- the wrapper itself was killed with `kill -9`, or the machine rebooted (`board` shows `lost`);
- the job is stuck and never exits (`board` still shows `running`);
- delivery failed (`board` shows `notify_failed`; the record says why).

Don't schedule follow-up messages in advance to cover these cases. Check `ding board`, read the record, and decide from there.
