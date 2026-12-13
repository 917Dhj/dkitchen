# Blocks for AGENTS.md, CLAUDE.md, and GEMINI.md

Every session loads these lines, so each one is a pointer to a doc under `docs/agents/`, worded by when to reach it. Add the first block to `AGENTS.md`. The standing-role block goes into `CLAUDE.md` (which imports `@AGENTS.md`) and `GEMINI.md` (for Antigravity `agy`, which loads `AGENTS.md` and `GEMINI.md` automatically, keeping Codex free of standing-role instructions). The renderer keeps only the lines whose `docs/agents/` file is installed; from `.claude/CLAUDE.md`, prefix the links with `../`.

## AGENTS.md

```markdown
- **Roles**: at session start, read [docs/agents/roles.md](docs/agents/roles.md) once.
- **Relaying**: before messaging another session, read [docs/agents/relaying.md](docs/agents/relaying.md).
- **PRs**: before handing over, reviewing, or merging a PR, read [docs/agents/reviewing.md](docs/agents/reviewing.md).
- **Contributing**: before writing a PR<!-- module:split -->, a code issue, or a reply<!-- /module:split --> for the code repo, read [docs/agents/contributing.md](docs/agents/contributing.md).
- **Code**: before writing or changing code, read [docs/agents/code.md](docs/agents/code.md).
- **Runs**: before writing or starting a run, read [docs/agents/runner.md](docs/agents/runner.md).
- **Long-running jobs** (executors): start every tmux job with `ding launch`. Codex subagents must hand the command and run requirements back to the parent session for launch. For compute, storage, and shared services see [docs/agents/long-running-jobs.md](docs/agents/long-running-jobs.md).
- **GitHub issues** (executors): append your session line to every issue body or comment you post: `Codex session: <CODEX_THREAD_ID>` with your current session's ID, or on Claude Code and `agy` the `Claude session:` or `Agy session:` line `ding claim` printed. Open each comment with the status block<!-- module:run-budgets -->, and write run requests<!-- /module:run-budgets -->, as in [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md#executor-comments).
- **Waiting on the user**: before writing it, check the night orders as in [docs/agents/unattended.md](docs/agents/unattended.md#night-orders).
```

## Standing roles

```markdown
<!-- These lines apply to standing roles (orchestrator, designers, verifier); an executor working a ticket follows AGENTS.md and its ticket instead. -->
- **Watch**: start your role's watch at session start and again after handling each batch, as a background task on its own: no `&`, no output redirection, nothing chained before it (not even `ding review`). It also brings you the messages peer roles send you. Details in [docs/agents/watch.md](docs/agents/watch.md).
- **While the user is away** (orchestrator): move work forward as in [docs/agents/unattended.md](docs/agents/unattended.md).
<!-- module:split -->
- **Code repo**: the work lands in the code repo; `CLAUDE.local.md` (Claude Code) or `ding kitchen` names its checkout on this machine. Read its own `AGENTS.md` before changing or judging its code.
<!-- /module:split -->

## Execution boundaries

- **Long jobs and compute runs** (started with `ding launch`) belong to executors; the orchestrator, designers, and verifier start none unless the user explicitly authorizes it.
```
