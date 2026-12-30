<p align="center">
  <img src="https://raw.githubusercontent.com/917Dhj/dkitchen/main/docs/assets/dkitchen.png" width="200" alt="Two pixel-art robot chefs: the big one rings a service bell, the small one answers with a pan">
</p>

<h1 align="center">dkitchen</h1>

<p align="center">
  <b>English</b> | <a href="https://github.com/917Dhj/dkitchen/blob/main/README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <b>You decide what to cook. Your agents run the kitchen.</b> 🧑‍🍳
</p>

<p align="center">
  <a href="https://pypi.org/project/dkitchen/"><img src="https://img.shields.io/pypi/v/dkitchen" alt="PyPI"></a>
  <a href="https://pypi.org/project/dkitchen/"><img src="https://img.shields.io/pypi/pyversions/dkitchen" alt="Python"></a>
  <a href="https://github.com/917Dhj/dkitchen/actions/workflows/tests.yml"><img src="https://github.com/917Dhj/dkitchen/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/917Dhj/dkitchen/blob/main/LICENSE"><img src="https://img.shields.io/github/license/917Dhj/dkitchen" alt="License"></a>
  <a href="https://x.com/dahuoji09"><img src="https://img.shields.io/badge/follow-%40dahuoji09-000000?logo=x" alt="X: @dahuoji09"></a>
</p>

dkitchen is a multi-agent workflow for **Claude Code**, **Antigravity (`agy`)**, and **Codex**. It gives your sessions fixed roles, hands work between them through GitHub issues, defines exactly when they must stop and ask you, and ships the `ding` CLI that ties them together. Built for running a research repo every day, and works in any repo with parallel or long-running work.

- **Roles instead of babysitting:** an orchestrator, designer, verifier, and per-ticket executors talk directly through GitHub issues and `ding`, instead of using you as the message bus.
- **Long jobs wake their owner:** `ding launch` runs experiments or builds in `tmux` and wakes the owning session when a job exits, stalls, or overruns.
- **Unattended with clear lines:** `/goodnight` collects approvals before you step away, watches keep tickets moving overnight, and `/goodmorning` brings you only the calls that stay with you.
- **One kitchen can serve [several code repositories](docs/ding.md#one-kitchen-for-several-code-repositories).** Keep tickets alongside your code or in a private kitchen. Executors work in the selected repository and report back on the original ticket.

## 🍽️ Why a kitchen

AI agents made execution cheap. The bottleneck moved to you.

With one agent, you supervise every step. With several, you become the message bus: copying context between sessions, checking whether a job finished, remembering which session owns which task, approving small things all day. Your GPUs sit idle between runs because nobody noticed the last one ended. By evening you have touched everything and thought about nothing.

A Michelin kitchen solves the same problem. The head chef designs the menu and tastes the dishes. Everyone else has a station, every order is a ticket, and a bell rings when a dish is ready. The head chef never chops onions, and never loses track of the kitchen.

dkitchen sets up your agents the same way. You are the head chef.

## 🧑‍🍳 The kitchen

<p align="center">
  <img src="https://raw.githubusercontent.com/917Dhj/dkitchen/main/docs/assets/kitchen.webp" width="100%" alt="A pixel-art kitchen: you agree a plan with the designer, the orchestrator rings the bell to start a Codex executor on free GPUs, an executor asks the designer directly, the verifier reviews a PR and the orchestrator merges it; then you go to bed, the kitchen keeps cooking on your night orders, and in the morning it brings you one decision">
</p>

| Role | In a kitchen | What it does | Runs on |
| --- | --- | --- | --- |
| 👑 **You** | Head chef | Choose the direction, approve designs and budgets, decide what the results mean for your work. | You |
| 🤖 **Orchestrator** | Sous chef at the pass | Schedules tickets, compute, and concurrency. Merges PRs, closes tickets, reports facts to you. | Codex, Claude Code, or Antigravity (`agy`) |
| 🤔 **Designer** | Recipe developer | Writes tickets, designs methods and every piece of text a model will see, interprets results. | Codex, Claude Code, or Antigravity (`agy`) |
| 🔍 **Verifier** | Taster | Spot-checks finished runs and outputs against code and data, and reviews PRs. Reports what it found and never makes the call. | Codex, Claude Code, or Antigravity (`agy`) |
| 🔪 **Executors** | Line cooks | Implements, runs, and reports in a fresh session per ticket. Uses a dedicated worktree for code changes. | Codex, Claude Code, or Antigravity (`agy`) |

Each role has written rules for what it owns, what it hands off, and when it must stop. When something fits no role, the agents ask you.

## 🚀 Quick start

**Requirements:** Linux or macOS (with `tmux`; [macOS notes](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md#macos-notes)) · Python 3.10+ · a GitHub repo and logged-in `gh` CLI · **Claude Code** or **Antigravity (`agy`)** (plus **Codex** with its App Server running under the same user if you use Codex).

### 1. Install `ding`

```bash
pipx install dkitchen
```

### 2. Install the skills

For Claude Code:

```bash
claude plugin marketplace add 917Dhj/dkitchen
claude plugin install dkitchen@dkitchen
```

For Antigravity (`agy` CLI and Antigravity App):

```bash
agy plugin install https://github.com/917Dhj/dkitchen
```

The agy plugin runs a local Python hook before `run_command`. It sets daemon mode only for the [Orca Bot inbox watch](docs/ding.md#waking-an-orca-bot-with-a-background-command). All commands still go through the usual permission checks.

### 3. Set up your kitchen

Inside your repo, open Claude Code or Antigravity (`agy`) and run:

```text
/setup-dkitchen
```

The skill reads your repo (existing agent docs, tests, GPUs, long jobs, and whether other people work there), checks prerequisites, and asks what you need in short rounds: language, single repo vs. private kitchen repo, and which parts to install (team, code checks, runner, night shift). It shows you every rule, script, and GitHub change before writing anything. Run it again any time to change the setup.

Upgrading from 0.5? Read *Upgrading* in the [changelog](https://github.com/917Dhj/dkitchen/blob/main/CHANGELOG.md) first.

## 🎫 How a ticket moves through the kitchen

1. **You and the designer agree on what to do.** The designer writes it up as a GitHub issue: the goal, the exact steps, a gate table that says when the work is done, and an estimate of what it will spend.
2. **The orchestrator dispatches it** to a new executor session and picks free compute.
3. **The executor checks the ticket's premises** against the code and data before starting, and hands the ticket back to the designer when one does not hold.
4. **The executor works and reports on the ticket.** Long jobs start with `ding launch`; when a job exits, `ding` wakes the executor so it can read the output and continue. Every status comment opens with the same four lines:

   ```text
   Status: in progress
   Waiting on: none
   Key numbers: 412/500 samples
   Next: finish stage 1, then post gate table
   ```

5. **Results go straight to the designer** for interpretation. The verifier reviews the PR commit by commit; once review and CI pass, the orchestrator merges it (or hands it to your team in a shared repo).
6. **You check the board or read a short report** and make the next call:

   ```text
   $ ding board
   NAME              CWD                     STATUS  ISSUE  HEAD                          RUN
   eval-runner       /work/repo/.wt/issue42  active  #42    Stage 1 finished.             running
   data-cleanup      /work/repo/.wt/issue57  idle    #57    Merged the loader fix.        exited(0)
   ```

Every decision, request, and result lives on a ticket, so any session — or you, a week later — can pick up the story from GitHub.

## ✋ What stays with you

The rules write down which calls belong to the head chef:

- the project's direction, how datasets or benchmarks are used, and what is claimed or shipped in your name;
- with the run-budgets module, each ticket's budget (approved once), a change of model or endpoint, and service starts.

Agents propose on these and wait. An approval only counts when it is in your own words. Neither the orchestrator nor the designer can approve on your behalf.

Everything else the kitchen handles on its own, by one rule: **if anyone would do it the same way, the agents do it. If the choice changes the results, the cost, or the direction, they stop and wait for you.**

This is what lets you walk away. While you are in class, asleep, or reading papers, each role's watch wakes it when work reaches it: an executor finishes a stage, gets stuck, or goes quiet; you leave a comment; a PR is ready. Before you leave, `/goodnight` collects the approvals the night may need; the orchestrator moves forward what they cover, and `/goodmorning` brings you the decisions that are left.

## ⚖️ One pool of resources

A research or engineering repo has more resources than any single agent sees: GPUs across servers, a shared model server, CPU time, an API budget, tokens, and hours in the day. In dkitchen the orchestrator, running on the strongest model you have, manages them as one pool.

- 🖥️ **Compute.** Schedules tickets across free GPUs and checks a shared model server's load before raising concurrency.
- 💰 **Money.** Each ticket that runs models carries one approved estimate for calls, cost, and GPU hours. Runs report against it and warn once when the projection passes 1.5 times the estimate; only runaway spend stops a run.
- 🪙 **Tokens.** One fresh session per ticket keeps each context small, and fact-checking runs on a cheaper model.
- ⏱️ **Time.** Jobs wake their owner when they exit, stall, or overrun, so nothing waits for someone to look.

## 🧰 The tools

### 🛎️ `ding`, the bell

`ding` starts executor sessions, passes messages between sessions, and wakes a session when its long job ends.

```bash
ding new --cwd . --issue 42 --name 'Ablation' --message-file brief.md   # start an executor for #42
ding board                                                              # who is working on what, in this repo
ding send '#42' --from orchestrator --message-file note.md              # message a ticket's owner
ding launch train -- python train.py                                    # run in tmux, wake me when it exits
```

By default, `ding new` from a registered Orca Bot's owner Home Chat starts an [Orca Worker](docs/ding.md#dispatch-an-orca-executor) at the Git checkout root you pass to `--cwd`. Workers on different tickets can share the main checkout for runs that leave the code unchanged. Use a separate linked worktree for each ticket that changes code. Native sessions keep native dispatch. Choose the route with `--via auto|native|orca` and the agent with `--executor codex|claude|agy`.

You can address a session by its ID, its name, a standing role (`--role Designer`), or a GitHub issue such as `'#42'`. On Linux, `ding board` also lists long-running processes started without `ding`, so you can spot jobs nobody will be woken for. The full CLI guide is in [docs/ding.md](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md).

<details>
<summary><b>All kitchen routines</b> (<code>ding relay</code>, <code>review</code>, <code>watch</code>, <code>role</code>, <code>waits</code>, <code>log</code>, <code>night</code>, <code>check</code>, <code>pr</code>, <code>close</code> …)</summary>

<br>

The roles' everyday steps are `ding` commands too, so they run the same careful way every time:

- `ding relay` sends a message to a ticket's executor, and records it on the ticket only once delivery is confirmed.
- `ding review` records a verdict on the current PR HEAD or a run stage. With `[merge] review_check`, `ding merge`, `ding watch`, and `ding waits` share PR readiness checks; every merge requires the default target branch. See [docs/ding.md](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md).
- `ding watch` waits in each role's background and wakes it when a ticket, peer message, stalled job, or configured check needs it.
- `ding role take NAME` records which session holds a role, by session id; `ding role NAME` prints it, so peers stop finding each other by name.
- `ding waits` lists overdue unanswered waits, including ones still pending after a prior watch batch, and stalled lines that name no wait.
- `ding close` checks registered copies for cleanup on native tickets. It keeps sessions and copies on tickets with an Orca executor.
- `ding log` keeps the orchestrator's log of what it did while you were away, and `ding night` manages time-limited night orders on that log (driven by `/goodnight` and `/goodmorning`).
- `ding ticket` and `ding check-refs` verify every file, line, and digest cited in a ticket or verifier report before posting.
- `ding check` runs the repo's layout and quality checks on every PR, and `ding map` lists the library's modules, so changes go to the module that already exists.
- `ding pr` and `ding code-issue` open a PR or an issue in the code repo and record it on the ticket. When the kitchen lives in its own repo, they refuse text that carries kitchen internals, and in a shared repo they require your approval. `ding kitchen link` tells a machine where the kitchen and the code repo are checked out.

</details>

### 👀 dkitchen Watch for Orca

Click **Kitchen** in [Orca](https://github.com/stablyai/orca)’s status bar on your Mac to see which tickets need your reply, what changed recently, and which Bots are working. [dkitchen Watch](https://github.com/917Dhj/dkitchen/tree/main/extensions/orca) finds Bot roles on your Mac automatically. You can also connect a Linux host over SSH and see both in the same popover. The interface is in Chinese.

### 📜 House rules & skills

The rules live in [kitchen/](https://github.com/917Dhj/dkitchen/blob/main/kitchen/README.md) as four modular folders: **team** (roles, tickets, reviews, stop rules, plus optional run-budget and model-text modules), **repo** (code layout and `ding check` CI gates), **runner** (one resumable runner for item-by-item jobs), and **night** (night orders and the orchestrator log).

The plugin installs **11 skills** — `/setup-dkitchen` and four build skills to set up or update each part in place, plus everyday skills like `write-ticket`, `/shift-change`, `/goodnight`, `/goodmorning`, and `/improve-kitchen` (which turns recurring failures into checks, tools, or rules and retires the prose they replace).

<details>
<summary><b>See all 11 installed skills</b></summary>

<br>

Build skills (run once to set up, or again to update in place):

| Skill | What it does |
| --- | --- |
| `/setup-dkitchen` | Entry point: checks prerequisites, settles language and needs, and walks through the build skills below |
| `build-team` | Roles, tickets, PR review, and watches; can suggest extra design lines for repos with several kinds of work |
| `build-repo` | Where code goes, changing modules in place, and the `ding check` gates in CI (Python repos) |
| `build-runner` | One resumable runner for item-by-item work such as evaluations and batch inference (Python repos) |
| `build-night` | Night orders and the orchestrator's log, so work keeps moving while you are away |

Everyday skills (used while the kitchen runs):

| Skill | When |
| --- | --- |
| `write-ticket` | Every time a role writes a ticket; the model reaches for it on its own |
| `write-contribution` | Every time a role writes a PR, a code issue, or a reply in the code repo, in that repo's own conventions |
| `/shift-change` | When a role's session is replaced by a fresh one |
| `/improve-kitchen` | Every couple of weeks: turns what keeps going wrong into checks, tools, or rules, and retires the text they replace |
| `/goodnight`, `/goodmorning` | Before you leave and when you are back |

</details>

## ❓ FAQ

**Do I need both Claude Code and Codex?**
No. You can mix Codex, Claude Code, and Antigravity (`agy`) across all roles. Use Claude Code or `agy` for plugin setup. In a Codex orchestrator thread, run `ding role take Orchestrator`, then `ding watch --background`. Other standing roles add `--for NAME` to the watch command. Use the role names configured in your kitchen.

**Is it safe to let agents run unattended?**
They stop for anything that changes direction, results, or spending, and approvals only come from your own words on a ticket. Every action is a comment or a PR on GitHub, so you can audit the night's work over coffee.

**Will it fit my repo?**
The rules grew out of computational research, and carry over to any repo with long-running jobs or parallel workstreams. `/setup-dkitchen` adapts them to your repo's own terms. The team and the night shift fit any programming language; the code checks and the runner are for Python repos.

**Can I use it in a repo other people work in?**
Yes, with the kitchen in a private repo of its own. The rules, tickets, and `.dkitchen.toml` stay there; your team's repo receives only PRs and issues, written in your name and in its own conventions, with nothing of the kitchen in them. In a shared repo, a PR goes ready for review and an issue goes out only with your approval, verdicts stay on your tickets, and the team merges. Comments from your teammates wake the orchestrator but never count as your words. `/setup-dkitchen` recommends this setup when it finds other people in the repo; see [A kitchen in its own repo](https://github.com/917Dhj/dkitchen/blob/main/docs/ding.md#a-kitchen-in-its-own-repo).

**My repo already has plenty of code that breaks the rules. Will CI turn red?**
No. The layout checks look only at the files a PR adds, so existing code never fails them. Ruff and the import rules look at the whole tree, so for each one with existing violations, `build-repo` either fixes them in the same run (when they are few and mechanical) or leaves that check off and opens a cleanup ticket that switches it on. There is no baseline and no exception list: both only grow.

**Isn't this too much process for a small project?**
The orchestrator, designer, and verifier always come together; the code rules, the runner, and the night shift are each optional. The rules cover only what every kitchen needs, and `/improve-kitchen` grows the rest from what actually goes wrong in yours.

## 💡 About

The *d* is my mark. dkitchen is how I run my own kitchen, written down so you can run yours.

The Michelin kitchen metaphor comes from Lauren Tan, known online as [Poteto](https://github.com/poteto). Poteto's way of running agents inspired much of this workflow. The way tickets live on GitHub issues started from the issue tracker setup in [Matt Pocock's skills](https://github.com/mattpocock/skills). Thank you both. 🙏

## License

[MIT](https://github.com/917Dhj/dkitchen/blob/main/LICENSE)
