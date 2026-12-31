---
name: shift-change
description: Hand a dkitchen role over to a fresh session. Run it in the outgoing session to write the handover note, then in the incoming session with "take over <note>" to pick up from it.
argument-hint: "take over <note path>, or what the next shift should focus on"
disable-model-invocation: true
---

# Shift change

A role's session gets replaced when its context fills up or the user wants a fresh one. The outgoing chef writes a handover note and leaves the role in order; the incoming chef takes over from the note and the sources it points to.

Run without an argument, or with what the next shift should focus on, to **hand over**. Run with `take over <note path>` to **take over**.

Executors keep their handover on the ticket. If an Orca Worker owns the ticket, complete the [handback steps](../../docs/ding.md#recover-a-dispatch-or-hand-it-back) first. Use `ding new --via native --issue <ticket> --replace` for a native replacement. Have the new session run the supplied claim command.

## Handing over

### 1. Gather

From the sources, not from memory:

- your role, and the peer roles: `ding role` lists each role with the id of the session holding it;
- `ding board`, and the open tickets you own or that wait on you (`gh issue list`, the `status:*` labels);
- your watch's command and state file, your other background tasks, and jobs you started;
- open night orders: `ding night show`;
- decisions the user made in this conversation, and instructions the user gave you here that no file records.

For a scheduled Bot, have the operator disable only that Automation with `orca automations edit --environment local --id <uuid> --disabled` and check for runs still in progress. In the Bot owner's Home Chat, enter the kitchen and check `ding status --role <role>`. Inspect open `batches` and `review_batches` with `ding inbox --resume <batch>`. Reconcile each external action with its recipient or record. Acknowledge completed work with `ding inbox --ack <batch>`, adding `--receipt <reference>` only for batches marked with `--review`. Leave unknown outcomes open. Never resend on a timeout.

Done when you can name every open ticket that needs your role, everything you have running, and every user decision from this conversation.

### 2. Put on the tickets what belongs there

A user decision given only in this conversation goes on its ticket now, verbatim, as the Asking the user section of `docs/agents/roles.md` says. The note then links to it rather than carrying it.

Done when every user decision from step 1 is on a ticket or listed for the note's own section below.

### 3. Write the note

Write it to `/tmp/dkitchen-handoff/<repo name>/<role>-<UTC time>.md`, outside the repo. Link to what tickets, commits, and docs already hold rather than copying it, and leave out secrets such as keys and passwords. The note holds:

- **Role**: the role, the repo, and the focus the user gave, if any.
- **Peers**: the peer roles by name, not session names or ids. The incoming session finds each holder with `ding role <peer>` when it needs it.
- **Open work**: one line per ticket: its link, its state, the next step, and who takes it.
- **Running**: the watch command, background tasks, and jobs, each with how to check it.
- For a Bot, include the assignment generation, watch state and any Automation's UUID and status. List each unresolved batch, message ID, action and available evidence separately. Open claims stay with the old generation.
- **Night orders**: the link to open orders, or "none".
- **Not yet in the rules**: standing instructions the user gave in this conversation, verbatim with their date. Suggest that the user make them rules, for example with `/improve-kitchen`.
- **Watch out**: what you learned the hard way that no file records.
- **Skills**: the skills the next shift should load.

### 4. Leave the role

Stop your watch. For a Bot watch, have the operator run `ding watch --via orca-bot --for <role> --stop` from a trusted local shell and check `ding status --role <role>`. If a daemon task reports completion during handoff, leave queued mail for the new holder and do not rearm. Preserve inbox and watch state. A running watch also exits when the holder changes.

Give the user the note's path and ask them to run `/shift-change take over <path>` in the new native session (Claude Code, Codex or `agy`) or the chosen Bot's owner Home Chat.

Done when the note exists, your watch is stopped, and the user has the path.

## Taking over

1. **Read** the note, then `docs/agents/roles.md` and the files it points to for your role. The note is a snapshot: before acting on a ticket it lists, read that ticket's latest comments.
2. **Sign in** from the kitchen. Native holders run `ding role take <role>` and handle printed unread mail. For an explicitly chosen Bot, run `ding role take <role> --via orca-bot --bot <id>` from its owner's Home Chat and check queued mail. Review the outgoing holder's unresolved actions before proceeding. A new holder cannot resume or acknowledge old claims.
3. **Start your watch** as `docs/agents/watch.md` says, and check `ding night show`. Wait for the previous watch to exit if it still holds the lock. For a Bot, verify the new Home Chat and generation with `ding status --role <role>`. If using a [daemon task](../../docs/ding.md#waking-an-orca-bot-with-a-background-command), pin that generation in the watch and claim commands. For [scheduled wakes](../../docs/ding.md#scheduling-an-orca-bot-wake), start the persistent watch and pin the new chat and generation before enabling the Automation. Manual collection needs no schedule.
4. **Pick up the open work** in the note's order, each ticket from its latest comment. Use `ding send --role <peer> --message …` to reach the current holder.

Done when `ding role` shows the intended holder, you have checked unread mail and the chosen watch or manual inbox, and you have read the latest state of every ticket the note lists.
