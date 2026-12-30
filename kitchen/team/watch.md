# Watches

## Native sessions

The orchestrator, every designer, and the verifier each keep a watch running in the background. `ding watch` polls for work without calling a model. Start it at session start and rearm it after handling each batch. On Claude Code and agy, mail from `ding send --role` wakes the watch or waits in the inbox until it restarts. Codex receives direct messages through the App Server.

| Role | Command |
| --- | --- |
| Orchestrator | `ding watch` |
| Designer | `ding watch --for Designer` |
| Verifier | `ding watch --for Verifier` |

<!-- fill: one more row per extra design line, with its role name. -->

**Codex** — Add `--background` to the command above. Run it directly at the end of each round, including rounds started by a direct message. An existing watch for this thread and role keeps running. When a watch wakes you, read the log named in the notification and handle the whole batch. If another session takes the role, the old watch stops quietly. The new holder starts its own watch.

**Claude Code and agy** — Start the watch as a background task, on its own: no `&`, no output redirection, and nothing chained before it. Otherwise the batch it prints is lost while its state file still moves forward. When woken, handle every item in the batch before starting the watch again. If a batch was lost anyway, `ding waits` lists the waits still unanswered.

A host reboot stops all watches. On Claude Code and agy, closing the session also stops its background task. On Codex, rerun the same command to check or restart the watch.

Watches on the same host share a GitHub poll cache with ETag revalidation under `~/.local/state/ding/github/`, and the orchestrator watch persists `last_idle_at` and `last_stale_at` so restarts do not repeat recent scans. On a GitHub rate limit, a watch prints one line on stderr and sleeps until the UTC reset plus jitter without counting toward `--max-errors`. Messages in its inbox still wake it at once. `ding waits` prints the remaining GitHub core API budget on stderr without changing stdout, and rate-limited `ding send` or `ding new` calls report the UTC reset time.

## Orca Bot inbox

In the owner's Home Chat, a Bot with one current role can watch and collect mail from its home directory. Choose one wake method per role.

**Daemon task (recommended for agy).** Have the operator disable any Automation for this role and stop its persistent watch before switching.

1. Use `run_command` to run only `ding watch`. Omit `cd`, shell operators and flags.
   Pass the required `WaitMsBeforeAsync` field. The dkitchen agy plugin sets it to `500` and enables `IsDaemon` automatically. Without the hook, set `IsDaemon: true` and `WaitMsBeforeAsync: 500` explicitly.
2. When the tool returns a task ID, end the turn without polling. Claim only if the task's completion notification or immediate result reports exit 0 and a line containing only `ORCA_INBOX_READY`. Otherwise stop and check the assignment and watch state.
3. After acknowledging the batch, run `ding watch` again. Never rearm after a stop or handoff.

For multiple assignments, enter the intended kitchen and check `ding status --role <role>` for the generation `<N>`. Run `ding watch --via orca-bot --for <role> --until-ready --generation <N>` there. Single-quote names with spaces or parentheses.

**Scheduled wakes.** The operator starts `ding watch --via orca-bot --for <role> --background` once from a trusted local shell. It keeps running across batches. A separate Automation targets the assigned Home Chat and runs `ding ready --role <role> --generation <N>` in the kitchen before scheduled turns. Exit 0 means work, 1 healthy idle, and 2 an error. Manual turns skip this check. After a reboot, check the watch in `ding status --role <role>` and restart it if stopped.

**Claiming mail.** Run `ding inbox` for one role. For multiple assignments or a scheduled wake, use `ding inbox --role <role> --claim --generation <N>` in the kitchen. Stop on error or a null `batch_id`. Handle the messages, including events from `ding watch`, under the usual approvals.

- For read-only work, run `ding inbox --ack <batch>` after completing the whole batch.
- Before an external action, run `ding inbox --review <batch>` once. Stop if it fails. When all outcomes are verified, run `ding inbox --ack <batch> --receipt <reference>` with a nonsecret evidence reference.
- If interrupted, inspect open IDs with `ding status --role <role>` and `ding inbox --resume <batch>`. Check external records. Report unresolved IDs and leave them open. Never repeat an action on a timeout.

## What wakes the orchestrator

The watch groups related changes into a batch. The default settling time for comments is 5 minutes.

- an executor comment whose Status is not `in progress`, or whose *Waiting on* names a role or the user;
- a comment from the user;
- a ticket finishing, by an executor `done` status or by being closed, while another open ticket's latest executor status names it as `#N` in its *Waiting on*. The line is "#M is waiting on #N, which just finished" with a link, once for each pair (a reopened #N that finishes again wakes no one, and a wait posted after #N already finished is not reported); a ticket closed as not planned or a duplicate reads "which was closed as not planned" instead, and a waiter whose latest status is done is skipped. Relay the result to #M's executor yourself. In a kitchen of its own, `#N` is a kitchen ticket; a PR or `owner/code#N` is not one;
- when `.dkitchen.toml` sets `[status] close_ok`, an open ticket whose latest designer comment holds that phrase. The line is "#N is ready to close: the designer wrote ..." with a link to the comment, once for each such comment. Close it unless something is still owed. A bare `waiting on design` on that ticket no longer reaches the designer;
- a `status:*` label being added;
- a new PR, a PR ready to merge, or a PR whose review failed;<!-- module:shared --> in this shared code repo, only new PRs, since verdicts go on tickets and the team merges;<!-- /module:shared -->
<!-- module:split -->
- a `PR:` line on a ticket, which `ding pr` leaves for each new PR in the code repo;
- a comment from someone else on a code repo PR or code issue the kitchen opened. It is never the user's words: write what it asks on the ticket, and route it as any request;
<!-- /module:split -->
- a verifier's `changes` verdict on a run stage (`ding review --ticket`); a `pass` is only listed;
- an executor gone quiet: `in progress` for over 6 hours without a comment, with no running `ding run` and no live tmux job whose session name contains `issue<ticket number>`;
- a `ding launch` job gone quiet or late: one with `--progress` whose progress file has not changed for 30 minutes (`[watch] stale_minutes`), once for each stall, or one with `--expect-hours H` that has run past 1.5 × H (`[watch] overrun_factor`), once. The line names the job, the ticket, and the last progress line. Look at the job; ask its executor to stop, restart, or raise the estimate;
- a stalled line, at most once a day for each: a draft PR not updated for 48 hours, or a ticket whose executor is `in progress`, waits on no one, and has not been updated for 48 hours. The orchestrator decides whether to resume it, hand it over, or close it;
- the output of a command the kitchen configured under `[watch] commands` (such as one that lists idle cards), printed as it is, once until it changes;
- a request to a designer or the verifier left unanswered for 30 minutes (`[watch] design_answer_minutes`). The orchestrator then sends that role one line, "#N is waiting on you, see <link>", without restating the request or answering it.

It skips the orchestrator log ticket set in `.dkitchen.toml`. One watch runs per state file; a second exits at once. `ding watch --help` lists the timing options.

## What wakes a designer or the verifier

- An executor comment whose *Waiting on* names the role or one of its aliases, or whose *Next* says "hand to <role>".
- An executor in `waiting on design` whose *Waiting on* names no role, which wakes the designer on the ticket's `Design:` line, or the main designer when the ticket has none.
- A comment from the verifier, the orchestrator, or the user that writes `@<role>` or "hand to <role>", or has a line starting with the role's signature. A `changes` verdict on a run stage hands the ticket to its design line this way.
- For the reviewer of a PR: a non-draft PR whose current HEAD has no review yet ([reviewing.md](reviewing.md)).<!-- module:shared --> Not in this shared code repo, where the executor's hand-over comment wakes the reviewer.<!-- /module:shared -->

A role watch ignores labels, new PRs, and quiet executors. Requests for the verifier go from the executor straight to it; the orchestrator does not forward them.
