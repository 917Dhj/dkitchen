"""dkitchen-orca-stream-v1: keep identifiers and error details on the sampled host."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from select import select
import signal
import subprocess
import sys
from time import monotonic, time_ns

from dkitchen import config, ding, github, inbox, orca, roles, watch

INTERVAL = 15
ACK_TIMEOUT = 30
SESSION = re.compile(r"(?m)^[ \t]*(Codex|Claude|Agy) session:[ \t]*`?([\w-]+)`?[ \t]*\r?$")
# Non-interactive SSH sessions can omit the Orca CLI that ding uses to verify Bots.
if sys.platform != "darwin":
    os.environ["PATH"] = os.pathsep.join([os.path.expanduser("~/.orca/cli/bin"), *os.get_exec_path()])


class QueryTimeout(Exception):
    pass


def timed_out(*_):
    raise QueryTimeout


def chat_states(runtime, bindings):
    if not runtime or not bindings:
        return {}
    try:
        result, _ = orca._metadata("agent", "list", runtime_id=runtime, timeout=5)
    except ValueError:
        return {}
    if result.get("truncated") or not isinstance(result.get("agents"), list):
        return {}
    states = {}
    for agent in result["agents"]:
        if not isinstance(agent, dict) or agent.get("kind") != "chat":
            continue
        session = agent.get("orcaSessionId")
        if not isinstance(session, str):
            continue
        session = session.removeprefix("orca_session_id:")
        if session not in bindings:
            continue
        state = agent.get("state")
        if (session in states or state not in ("working", "blocked", "waiting", "done")
                or state == "done" and agent.get("mainAgentState", "done") != "done"):
            state = None
        states[session] = state
    return states


def query(binding, repo, role, generation):
    signal.alarm(5)
    try:
        data = roles.bot_status(binding, repo, role, generation)
        health = data["watch"]
        heartbeat = health.get("heartbeat_ns")
        details = {
            "kind": data["kind"], "generation": data["generation"],
            "type": data.get("type"), "state": health["state"],
            "heartbeat_ns": str(heartbeat or ""),
            "has_error": bool(health.get("last_error")),
            "needs_review": data.get("needs_review"),
        }
        for source, field in (("pending", "queued"), ("claimed", "claimed")):
            count = data.get(source)
            if type(count) is int and 0 <= count <= 2**53 - 1:
                details[field] = count
        pid = health.get("pid")
        if (health["state"] == "running" and not details["has_error"] and type(generation) is int
                and health.get("generation") == generation == data["generation"]
                and type(pid) is int and pid > 0):
            return details, pid
        return details, None
    except (QueryTimeout, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, None
    finally:
        signal.alarm(0)


def settings(repo, pid):
    # Read the active watch's own TOML. Config.repository() can call GitHub.
    try:
        if sys.platform == "darwin":
            result = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd", "-F", "pfn"],
                capture_output=True, text=True, check=True, timeout=2,
            )
            process, fd, name = result.stdout.splitlines()
            # Never treat lsof's escaped control characters as a literal path.
            if process != f"p{pid}" or fd != "fcwd" or not name.startswith("n/") or "\\" in name:
                return None
            cfg = config.load(Path(name[1:]))
        else:
            root = Path(f"/proc/{pid}/cwd").resolve(strict=True)
            cfg = config.read(root / config.FILE, root)
        if cfg.repo == repo:
            return cfg
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        return None


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError
    return int(stamp.timestamp())


def page_with_timestamp(repo, suffix):
    found = github.read_cache_with_timestamp(f"rest:repos/{repo}/issues{suffix}", ttl=300)
    if found and found[0].fresh and isinstance(found[0].body, list):
        return found[0].body, found[1]
    return None, None


def page(repo, suffix):
    return page_with_timestamp(repo, suffix)[0]


def ticket(repo, issue):
    if "pull_request" in issue:
        return None
    number = issue["number"]
    if (type(number) is not int or number <= 0
            or issue["html_url"] != f"https://github.com/{repo}/issues/{number}"):
        raise ValueError
    return number


def waiting(repo, cfg):
    if not cfg or not cfg.labels.awaiting_user:
        return None
    label = cfg.labels.awaiting_user
    issues, validated_at = page_with_timestamp(repo, f"?state=open&labels={label}&per_page=100")
    if issues is None or len(issues) >= 100:
        return None
    found = {}
    try:
        for issue in issues:
            number = ticket(repo, issue)
            if not number or issue["state"] == "closed":
                continue
            if issue["state"] != "open" or not isinstance(issue["labels"], list):
                return None
            if label not in {item["name"] for item in issue["labels"]}:
                continue
            title = " ".join(issue["title"].split())[:80]
            found[number] = {"number": number, "title": title}
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return {"waiting": list(found.values()), "waitingAt": validated_at}


def comment_event(repo, cfg, comment, states):
    number = watch.issue_number(comment["issue_url"])
    if (number <= 0 or comment["issue_url"] != f"https://api.github.com/repos/{repo}/issues/{number}"
            or comment["html_url"] != f"https://github.com/{repo}/issues/{number}#issuecomment-{comment['id']}"
            or comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}):
        return None
    body = comment["body"] or ""
    role = cfg.roles.verifier
    if body.startswith(cfg.roles.signature(role)):
        lines = body.splitlines()
        if len(lines) > 1:
            for verdict in ("pass", "changes"):
                if lines[1] == cfg.review.verdict(verdict):
                    return number, verdict, role
        return None

    status = cfg.status
    fields = watch.fields(body, cfg)
    if not body.startswith(status.fields[0]) or not all(key in fields for key in status.fields):
        return None
    role = cfg.roles.executor
    owners = ding.owner_references(body)
    if owners:
        if (len(owners) == 1 and ding.valid_owner(owners[0]) and body.partition("\n\n")[0] == ding.status_block(cfg)
                and comment["created_at"] == comment["updated_at"]):
            states.pop(number, None)
            return number, "claimed", role
        return None
    session = SESSION.search(body)
    if not session or not inbox.valid_id(session[2]) or watch.signer(body, cfg) != role:
        return None
    state = fields[status.fields[0]]
    current = (session.groups(), state)
    if states.get(number) == current:
        return None
    states[number] = current
    if state in (status.blocked, status.done):
        return number, "blocked" if state == status.blocked else "done", role


def title_sources(repo, events):
    for row in events:
        if isinstance(row, dict):
            yield row.get("issue")
    yield from page(repo, "?state=open&per_page=100&page=1") or []


def add_titles(repo, selected, events):
    missing = {event["number"]: event for event in selected}
    for issue in title_sources(repo, events):
        if not isinstance(issue, dict) or not isinstance(issue.get("title"), str):
            continue
        try:
            number = ticket(repo, issue)
        except (KeyError, ValueError):
            continue
        if number not in missing:
            continue
        title = " ".join(issue["title"].split())[:256]
        if title:
            missing.pop(number)["title"] = title
            if not missing:
                break


def recent(repo, cfg):
    events = page(repo, "/events?per_page=100&page=1")
    comments = page(repo, "/comments?sort=updated&direction=desc&per_page=100&page=1") if cfg else None
    if events is None and comments is None:
        return None, True
    partial = events is None or comments is None
    latest, states = {}, {}
    full_page_starts = []
    for rows, field in ((comments, "updated_at"), (events, "created_at")):
        oldest = None
        distinct = {}
        for row in rows or []:
            if not isinstance(row, dict) or type(row.get("id")) is not int:
                partial = True
                continue
            distinct.setdefault(row["id"], row)
        for row in reversed(distinct.values()):
            try:
                at = timestamp(row[field])
                if oldest is None or at < oldest:
                    oldest = at
                if field == "created_at":
                    kind = row["event"]
                    if kind not in ("closed", "reopened"):
                        continue
                    number, role = ticket(repo, row["issue"]), ""
                else:
                    event = comment_event(repo, cfg, row, states)
                    if not event:
                        continue
                    number, kind, role = event
                if number and (number not in latest or at >= latest[number]["at"]):
                    latest[number] = {"number": number, "kind": kind, "at": at, "role": role}
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                partial = True
        if oldest is not None and len(rows) >= 100:
            full_page_starts.append(oldest)
    selected = sorted(latest.values(), key=lambda event: event["at"], reverse=True)[:3]
    if full_page_starts and (len(selected) < 3 or selected[-1]["at"] < max(full_page_starts)):
        partial = True
    if selected:
        add_titles(repo, selected, events or [])
    return selected, partial


def discover():
    # bot_status calls Orca internally. Share only its read-only lookups in this
    # single-threaded probe, keeping dkitchen's binding and generation checks.
    read = orca._metadata
    replies = {}

    def metadata(*command, runtime_id=None, **options):
        if options or (command not in (("status",), ("bot", "list"))
                       and command[:3] != ("bot", "chats", "--bot")):
            return read(*command, runtime_id=runtime_id, **options)
        if command not in replies:
            # A timeout or failed command is unavailable for the rest of this round.
            replies[command] = None
            replies[command] = read(*command, runtime_id=runtime_id)
        result = replies[command]
        if result is None or (runtime_id is not None and result[1] != runtime_id):
            raise ValueError("Orca metadata unavailable for this runtime")
        return result

    orca._metadata = metadata
    try:
        return sample()
    finally:
        orca._metadata = read


def sample():
    host = orca.local_host()
    names = runtime = None
    rows, projects, configs, bindings = {}, {}, {}, {}
    for path in sorted(roles.registry("_").parent.glob("*.jsonl")):
        first_taken_at = {}
        for item in inbox.events(path):
            if item.get("kind") == "orca-bot" and type(item.get("generation")) is int:
                key = (item.get("repo"), item.get("role"), item["generation"])
                first_taken_at.setdefault(key, item.get("taken_at"))
        for record in roles._latest(path):
            if record.get("kind") != "orca-bot":
                continue
            role = record["role"]
            repo = record.get("repo")
            if not repo:
                rows[f"unknown-{len(rows)}"] = {"name": role}
                continue
            # Same role names in different kitchens have independent stop timers.
            key = hashlib.sha256(f"{repo}\0{role}".encode()).hexdigest()[:16]
            fallback = f"{repo.rsplit('/', 1)[-1]} · {role}"
            try:
                binding = roles.bot_binding(record)
            except ValueError:
                rows[key] = {"name": fallback}
                continue
            if binding.host != host:
                continue
            if names is None:
                try:
                    bots, runtime = orca._metadata("bot", "list")
                    names = {bot["id"]: bot["name"] for bot in bots["bots"]}
                except (ValueError, KeyError, TypeError):
                    names, runtime = {}, None
            name = names.get(binding.bot_id) or fallback
            generation = record.get("generation")
            details, pid = query(binding, repo, role, generation)
            rows[key] = {"name": name, **details}
            if (binding.bot_id in names and details.get("type") == "available"
                    and details.get("generation") == generation):
                session = binding.chat_id.removeprefix("orca_session_id:")
                bindings.setdefault(session, []).append(key)
            taken = first_taken_at.get((repo, role, generation))
            if taken and generation:
                try:
                    rows[key]["taken_at"] = timestamp(taken)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    pass
            project = projects.setdefault(repo, {"repo": repo, "name": repo.rsplit("/", 1)[-1]})
            if name != fallback and name.endswith(role):
                project["name"] = name.removesuffix(role).rstrip(" ·-") or project["name"]
            if pid and not configs.get(repo):
                configs[repo] = settings(repo, pid)
    for session, state in chat_states(runtime, bindings).items():
        if state and len(bindings[session]) == 1:
            rows[bindings[session][0]]["activity"] = state
    for repo, project in projects.items():
        cfg = configs.get(repo)
        project.update(waiting(repo, cfg) or {"waiting": None})
        project["events"], project["partial"] = recent(repo, cfg)
    # Calculate age at the end of the round, on the same clock as the watches.
    now = time_ns()
    for row in rows.values():
        heartbeat = row.get("heartbeat_ns")
        if heartbeat and heartbeat.isdecimal():
            row["heartbeat_age"] = max(0, (now - int(heartbeat)) // 10**9)
    return rows, list(projects.values())


def wait_for_next_round(deadline):
    # Bound the lifetime of a sampler even if SSH never reports a broken connection.
    expires = monotonic() + ACK_TIMEOUT
    remaining = b"ok\n"
    while remaining:
        if not select([sys.stdin], [], [], max(0, expires - monotonic()))[0]:
            return False
        chunk = os.read(sys.stdin.fileno(), len(remaining))
        if not chunk or not remaining.startswith(chunk):
            return False
        remaining = remaining[len(chunk):]
    # The only expected input between the ACK and the next sample is EOF.
    return not select([sys.stdin], [], [], max(0, deadline - monotonic()))[0]


signal.signal(signal.SIGALRM, timed_out)
while True:
    started = monotonic()
    rows, projects = discover()
    elapsed_ms = round((monotonic() - started) * 1000)
    print(json.dumps({"rows": rows, "elapsed_ms": elapsed_ms, "projects": projects}, ensure_ascii=False), flush=True)
    if not wait_for_next_round(started + INTERVAL):
        break
