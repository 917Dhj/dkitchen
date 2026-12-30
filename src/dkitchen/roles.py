"""Which session holds each role of a kitchen, by session id, on this host.

- role take NAME: record the calling session (Claude Code session id, Antigravity conversation id, or Codex thread id)
  as NAME's holder, with the previous holder; refuses outside a session, and for a name other than the orchestrator,
  a designer line, or the verifier (aliases included).
  Orca Bots register explicitly from their owner Home Chat with --via orca-bot --bot ID.
  The new holder receives unread mail addressed to that role in the previous holder's local inbox.
- role [NAME]: list every role with a holder and its waiter status, or print only NAME's holder id (exit 1 when nobody
  holds it).
- role NAME --to: print the `ding send` target that reaches NAME's holder: `claude:<id>`, `agy:<id>`, `orca-bot:<id>`, or a Codex
  thread id.
Records go to ``$XDG_STATE_HOME/ding/roles/OWNER-REPO.jsonl``, appended under a lock; the latest record per role wins.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from dkitchen import config as kitchen_config
from dkitchen import ding, inbox, kitchens, orca
from dkitchen.config import Config, state_root
from dkitchen.watch import designer_roles, role_variants


def registry(repo: str) -> Path:
    return state_root() / "roles" / f"{repo.replace('/', '-')}.jsonl"


def role_lock(repo: str, role: str):
    key = hashlib.sha256(f"{repo}\0{role}".encode()).hexdigest()
    return ding.writer(registry(repo).parent / "locks" / key, blocking=True)


def _home_lock(binding: orca.Binding):
    key = hashlib.sha256(f"{binding.host}\0{binding.bot_id}\0{binding.chat_id}".encode()).hexdigest()
    return ding.writer(registry("_").parent / "locks" / f"home-{key}", blocking=True)


def standing(config: Config) -> list[str]:
    """The roles one session holds: the orchestrator, each designer line, and the verifier.

    Executors are one per ticket and found by their claim lines; the user is not a session.
    """
    roles = config.roles
    return [roles.orchestrator, *designer_roles(config), roles.verifier]


def canonical(name: str, config: Config) -> str | None:
    """The standing role NAME stands for, aliases and width normalization included; None when it names none."""
    variants = role_variants(name, config)
    return next((known for known in standing(config) if role_variants(known, config) & variants), None)


def holders(repo: str) -> dict[str, dict]:
    """The latest record per role."""
    return {record["role"]: record for record in _latest(registry(repo), repo)}


def _latest(path: Path, repo: str | None = None) -> list[dict]:
    latest = {}
    for record in inbox.events(path):
        role = record.get("role")
        if not isinstance(role, str) or not isinstance(record.get("id"), str):
            continue
        # Old rows have no repo. Different owner/repo pairs can share the same dashed filename.
        kitchen = record.get("repo")
        if kitchen is not None:
            if not isinstance(kitchen, str):
                continue
            latest.pop((None, role), None)
            if repo is not None and kitchen != repo:
                continue
        latest[kitchen, role] = record
    return list(latest.values())


def holder(role: str, repo: str) -> dict | None:
    return holders(repo).get(role)


def holder_ids(repo: str) -> set[str]:
    """Session ids currently holding any standing role for `repo`."""
    return {record["id"] for record in holders(repo).values()}


def all_holder_ids() -> set[str]:
    """Session ids currently holding a standing role in any repository's registry on this host."""
    return {record["id"] for path in sorted(registry("_").parent.glob("*.jsonl")) for record in _latest(path)}


def current_role(config: Config, caller: tuple[str, str] | None = None) -> str | None:
    """The standing role the native session uniquely holds in `config`'s repo, or None."""
    caller = inbox.current_session() if caller is None else caller
    if caller is None:
        return None
    matched = [role for role, record in holders(config.repository()).items()
               if (record.get("kind"), record.get("id")) == caller]
    return matched[0] if len(matched) == 1 else None


def bot_binding(record: dict) -> orca.Binding | None:
    if record.get("kind") != "orca-bot":
        return None
    if not all(isinstance(record.get(k), str) and record[k] for k in ("host", "bot_id", "chat_id")):
        raise ValueError("Incomplete Orca Bot role registration")
    return orca.Binding(record["host"], record["bot_id"], record["chat_id"])


@dataclass(frozen=True)
class Assignment:
    repo: str
    role: str
    generation: int
    thread_id: str
    binding: orca.Binding | None = None
    kitchen_root: str | None = None

    @property
    def route(self) -> dict:
        return {"repo": self.repo, "role": self.role, "generation": self.generation}

    def validate(self) -> None:
        current = holder(self.role, self.repo)
        if (not current or current.get("generation", 0) != self.generation
                or address(self.role, current) != self.thread_id or bot_binding(current) != self.binding):
            raise ValueError(f"{self.role} changed hands; message not delivered")
        if self.kitchen_root is not None and current.get("kitchen_root") != self.kitchen_root:
            raise ValueError(f"{self.role} kitchen checkout changed")

    @contextmanager
    def guard_home(self):
        if self.kitchen_root is None:
            yield
            return
        with _home_lock(self.binding):
            _home_registration(self.binding)
            yield

    @contextmanager
    def locked(self):
        with self.guard_home(), ding.writer(registry(self.repo), blocking=True):
            self.validate()
            yield


@dataclass(frozen=True)
class BotHome:
    config: Config
    owner: Assignment


def _matches_home(record: dict, binding: orca.Binding) -> bool:
    return (record.get("kind") == "orca-bot" and
            (record.get("host"), record.get("bot_id"), record.get("chat_id"))
            == (binding.host, binding.bot_id, binding.chat_id))


def _home_registration(binding: orca.Binding) -> tuple[Path, dict]:
    matches = [(path, record) for path in registry("_").parent.glob("*.jsonl") for record in _latest(path)
               if _matches_home(record, binding)]
    if len(matches) != 1:
        raise ValueError("No unique standing role for this Orca Bot Home. Use an explicit command from the kitchen checkout")
    return matches[0]


def bot_home(binding: orca.Binding) -> BotHome:
    path, record = _home_registration(binding)
    repo, role, generation = record.get("repo"), record["role"], record.get("generation")
    thread_id = record["id"]
    invalid = "Invalid Orca Bot role registration. Use an explicit command from the kitchen checkout"
    if (not repo or not kitchens.REPO.fullmatch(repo) or registry(repo) != path
            or type(generation) is not int or generation < 1 or not thread_id.startswith(orca.PREFIX)):
        raise ValueError(invalid)
    try:
        if ding.run_target(thread_id) != thread_id:
            raise ValueError(invalid)
    except ValueError:
        raise ValueError(invalid) from None
    saved_root = record.get("kitchen_root")
    missing_root = ("Cannot verify the Orca Bot kitchen checkout. "
                    "Run ding role take NAME --via orca-bot --bot ID from the kitchen checkout")
    if not isinstance(saved_root, str) or not Path(saved_root).is_absolute():
        raise ValueError(missing_root)
    try:
        root = Path(saved_root).resolve(strict=True)
        if str(root) != saved_root or not root.is_dir():
            raise ValueError(missing_root)
        settings = kitchen_config.load(root)
        actual_repo = settings.repo or kitchens.origin(settings.root)
        if settings.root.resolve() != root or actual_repo != repo or canonical(role, settings) != role:
            raise ValueError(missing_root)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise ValueError(missing_root) from None
    owner = Assignment(repo, role, generation, thread_id, binding, saved_root)
    return BotHome(replace(settings, root=root, repo=repo), owner)


def assignment(name: str, config: Config) -> Assignment:
    role = canonical(name, config)
    if role is None:
        raise ValueError(f"{name!r} is not a role here; choose one of: {', '.join(standing(config))}")
    return current_assignment(config.repository(), role)


def current_assignment(repo: str, role: str) -> Assignment:
    record = holder(role, repo)
    if record is None:
        raise ValueError(f"nobody has taken {role}; its session runs `ding role take {role}`")
    binding = bot_binding(record)
    if binding and binding.host != orca.local_host():
        raise ValueError("Orca role is registered on a different host")
    return Assignment(repo, role, record.get("generation", 0), address(role, record), binding)


def bot_sender(config: Config) -> Assignment:
    binding = orca.current()
    repo = config.repository()
    matches = [record for record in holders(repo).values() if bot_binding(record) == binding]
    if len(matches) != 1:
        raise ValueError("No unique standing role for this Orca Bot in this kitchen")
    record = matches[0]
    return Assignment(repo, record["role"], record["generation"], record["id"], binding)


def by_address(target: str, config: Config) -> Assignment:
    repo = config.repository()
    for role, record in holders(repo).items():
        if record["id"] == target and bot_binding(record):
            found = current_assignment(repo, role)
            if found.thread_id == target:
                return found
    raise ValueError("Unknown or expired Orca Bot address in this kitchen")


def bot_owner(owner: Assignment, generation: int | None = None) -> None:
    if not owner.binding:
        raise ValueError(f"{owner.role} is not held by an Orca Bot")
    if generation is not None and generation != owner.generation:
        raise ValueError("Orca Bot assignment has changed. Check the role generation")


def ready(config: Config, role: str, generation: int | None) -> int:
    from dkitchen import watch

    if not config.repo:
        raise ValueError("Set repo in .dkitchen.toml for local readiness checks")
    owner = assignment(role, config)
    bot_owner(owner, generation)
    pending = orca.has_mail(owner.repo, owner.role)
    if pending and not orca.available(owner.binding):
        raise ValueError("The registered Orca Bot or its Home Chat is unavailable")
    with owner.locked():
        if pending and orca.has_mail(owner.repo, owner.role):
            return 0
        health = watch.bot_health(**owner.route)
        if health["state"] != "running":
            raise ValueError(f"{owner.role} watch is {health['state']}. Check ding status --role")
    return 1


def bot_inbox(config: Config, role: str | None, ack: str | None, resume: str | None, *,
              generation: int | None = None, review: str | None = None, receipt: str | None = None) -> dict:
    if role is not None:
        owner = assignment(role, config)
    else:
        repo = config.repository()
        batch = next(value for value in (ack, resume, review) if value is not None)
        owner = current_assignment(repo, orca.batch_role(repo, batch))
    bot_owner(owner, generation)
    return _read_bot_inbox(owner, ack, resume, review=review, receipt=receipt)


def home_inbox(ack: str | None, resume: str | None, *, review: str | None, receipt: str | None) -> dict:
    binding = orca.current()
    if any(value is not None for value in (ack, resume, review)):
        try:
            local = kitchen_config.load()
            local_repo = local.repo or kitchens.origin(local.root)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
        else:
            if local_repo and any(_matches_home(record, binding) for record in holders(local_repo).values()):
                return bot_inbox(local, None, ack, resume, review=review, receipt=receipt)
    home = bot_home(binding)
    return _read_bot_inbox(home.owner, ack, resume, review=review, receipt=receipt)


def _read_bot_inbox(owner: Assignment, ack: str | None, resume: str | None, *,
                    review: str | None, receipt: str | None) -> dict:
    orca.verify_current(owner.binding)
    with role_lock(owner.repo, owner.role), owner.locked():
        if review is not None:
            return orca.review(**owner.route, batch=review)
        if ack is not None:
            return orca.acknowledge(**owner.route, batch=ack, receipt=receipt)
        return orca.claim(**owner.route, resume=resume)


def take(name: str, config: Config, *, bot: str | None = None) -> int:
    role = canonical(name, config)
    if role is None:
        raise ValueError(f"{name!r} is not a role here; choose one of: {', '.join(standing(config))}")
    binding = orca.verify(bot) if bot is not None else None
    if not binding and orca.in_orca():
        raise ValueError("From an Orca Bot, take a role with --via orca-bot --bot ID")
    caller = ("orca-bot", orca.PREFIX + str(uuid4())) if binding else inbox.current_session()
    if caller is None:
        raise ValueError("role take runs inside the session that takes the role; "
                         "no Claude Code, Antigravity (agy), or Codex session id is set here")
    kind, session = caller
    repo = config.repository()
    with role_lock(repo, role):
        before = holder(role, repo)
        if binding and before and "repo" not in before and "-" in repo:
            raise ValueError(f"Ambiguous legacy registration. Have the native holder run ding role take {role} "
                             "in its original kitchen before switching to a Bot")
        old_bot = bot_binding(before) if before else None
        if old_bot and old_bot.host != orca.local_host():
            raise ValueError("Orca role is registered on a different host")
        same = (binding == old_bot if binding else
                before is not None and (before["kind"], before["id"]) == caller)
        if binding and same:
            session = before["id"]
        generation = before.get("generation", 0) if before else 0
        previous = ({k: before[k] for k in ("kind", "id", "taken_at")} if before else None)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        record = {"repo": repo, "role": role, "kind": kind, "id": session, "taken_at": stamp,
                  "generation": generation if same else generation + 1, "previous": previous}

        old = before["id"] if before and not same and before["kind"] in inbox.PREFIXES else None
        if binding:
            record.update(asdict(binding), kitchen_root=str(config.root.resolve()))
        if old_bot and not same:
            from dkitchen import watch
            watch.recover_bot_mail(config, repo, role, generation)
        with _home_lock(binding) if binding else nullcontext():
            publish(repo, role, record, old, from_bot=bool(old_bot and not binding))
        if old_bot and not same:
            for key in orca.outstanding(repo, role, record["generation"])["review_ids"]:
                print(f"Previous claim needs review. Check `ding delivery {key}` before resending.")
    print(f"{role} is now held by {kind} session {session}")
    if not previous:
        print("no previous holder")
    elif same:
        print("this session already held it")
    else:
        print(f"previous holder: {previous['kind']} session {previous['id']} since {previous['taken_at']}")
    if previous and not same and previous["kind"] == "codex":
        for client_id in sorted(ding.unconfirmed_sends(Assignment(repo, role, generation, previous["id"]))):
            print(f"Unconfirmed delivery to the previous holder. Check `ding delivery {client_id}` before resending.")
    return 0


def publish(repo: str, role: str, record: dict, old: str | None, *, from_bot: bool) -> None:
    """Allow new sends during output, then recheck for unread mail before publishing the holder."""
    path = registry(repo)
    with inbox.reader_lock(old) if old else nullcontext():
        while True:
            with ding.writer(path, blocking=True):
                messages = []
                if old:
                    keep = any(r != role and other["id"] == old for r, other in holders(repo).items())
                    messages = [m for m in inbox.pending(old) if inbox.for_role(m, repo, role, legacy=not keep)]
                elif from_bot:
                    transfer = orca.claim(repo, role, record["generation"] - 1, handoff=True)
                    messages = transfer["messages"]
                if not messages:
                    ding.append_jsonl(path, record)
                    return
            print(f"{len(messages)} unread message(s) the previous holder never read, now yours:")
            print(inbox.render(messages), flush=True)
            if from_bot:
                orca.handed_over(repo, transfer["batch_id"])
            else:
                inbox.mark_read(old, messages)


def address(role: str, record: dict) -> str:
    kind = record.get("kind")
    if kind in inbox.PREFIXES:
        return inbox.target(record["id"], kind)
    return record["id"]


def bot_status(binding: orca.Binding, repo: str, role: str, generation: int) -> dict:
    state = "available" if orca.available(binding) else "unavailable"
    with ding.writer(registry(repo), blocking=True):
        current = holder(role, repo)
        if not current or current.get("generation") != generation or bot_binding(current) != binding:
            raise ValueError(f"{role} changed hands during the availability check. Check its status again")
        counts = orca.outstanding(repo, role, generation)
        from dkitchen import watch
        health = watch.bot_health(repo, role, generation)
    return {"type": state, "kind": "orca-bot", "generation": generation, "watch": health, **asdict(binding), **counts}


def holder_status(record: dict) -> str:
    kind = record.get("kind")
    if kind in inbox.PREFIXES:
        return "waiting" if inbox.listener(record["id"]) is not None else "no-waiter"
    if kind == "orca-bot":
        status = bot_status(bot_binding(record), record["repo"], record["role"], record["generation"])
        return (f"{status['type']} pending={status['pending']} claimed={status['claimed']} "
                f"needs_review={status['needs_review']} watch={status['watch']['state']}")
    return kind or "unknown"


def target(name: str, config: Config) -> str:
    return assignment(name, config).thread_id


def show(name: str | None, config: Config, *, to: bool = False) -> int:
    found = holders(config.repository())
    if name is None:
        if to:
            raise ValueError("--to needs a role: ding role NAME --to")
        for role, record in found.items():
            print(f"{role}\t{record.get('kind')}\t{record['id']}\t{holder_status(record)}\t{record.get('taken_at')}")
        return 0
    role = canonical(name, config)
    if role is None:
        raise ValueError(f"{name!r} is not a role here; choose one of: {', '.join(standing(config))}")
    if role not in found:
        print(f"ding: nobody has taken {role}; its session runs `ding role take {role}`", file=sys.stderr)
        return 1
    print(address(role, found[role]) if to else found[role]["id"])
    return 0


def role(args, config: Config) -> int:
    words, to = args.words, getattr(args, "to", False)
    via, bot = getattr(args, "via", None), getattr(args, "bot", None)
    if (via or bot is not None) and not (via == "orca-bot" and bot and words and words[0] == "take"):
        raise ValueError("usage: ding role take NAME --via orca-bot --bot ID")
    if words and words[0] == "take":
        if len(words) != 2 or to:
            raise ValueError("usage: ding role take NAME")
        return take(words[1], config, bot=bot)
    if len(words) > 1:
        raise ValueError("usage: ding role [NAME [--to]] | ding role take NAME")
    return show(words[0] if words else None, config, to=to)
