#!/usr/bin/env python3
"""Keep your git repos tidy: find uncommitted changes, unpushed commits, never-pushed branches,
default branches (main/prod) that are behind, old branches to delete, and repos with no remote.
Then walk through them, one repo at a time.

Used by `repos`, `repos -p`, `repos -f` and the repo reminder in ~/.zsh/conf/repos.zsh.

  check_repos.py table               overview, grouped by what needs doing
  check_repos.py summary             one-line summary for the reminder; exits 1 if nothing is due
  check_repos.py fetch [--quiet]     fetch every repo (over https with your gh login, never SSH,
                                     so 1Password never asks), then fast-forward main/prod where
                                     it's safe: not checked out, or checked out with no
                                     uncommitted changes and nothing touched for
                                     REPO_REMINDER_MIN_AGE hours
  check_repos.py pick                rows for the fzf picker (also saves the scan)
  check_repos.py toggle <n> <sel...> fzf Space action: a section heading toggles its whole section
  check_repos.py show <kind> <path> <branch>   fzf preview
  check_repos.py walk <row...>       go through the picked rows: commit, push, pull, delete

Repos scanned: ~ itself, plus anything up to 3 levels deep in REPO_DIRS (default
"dev makerx web training", relative to ~). Paths in ~/.config/repos/ignore (one per line,
relative to ~, globs allowed, # for comments) are skipped. Branches count as old after
REPO_STALE_DAYS (default 30) days without a commit.
"""
import fcntl
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
DIRS = os.environ.get("REPO_DIRS", "dev makerx web training").split()
IGNORE_CONF = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "repos/ignore"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "terminal_config"
STATE = STATE_DIR / "repos.json"
FETCHED = STATE_DIR / "repos.fetched"
SKIP_DIRS = {"node_modules", ".venv", "venv", "dist", "build", "__pycache__", ".cache", "vendor"}
MIN_AGE = float(os.environ.get("REPO_REMINDER_MIN_AGE", "2")) * 3600
STALE_AGE = float(os.environ.get("REPO_STALE_DAYS", "30")) * 86400
COLOR = (sys.stdout.isatty() or "FORCE_COLOR" in os.environ) and "NO_COLOR" not in os.environ

# kind: (colour, section title, what it means)
KINDS = {
    "commit": ("33", "Uncommitted", "changes that aren't committed yet"),
    "push": ("35", "To push", "commits that aren't on a remote yet"),
    "pull": ("36", "To pull", "main/prod has new commits and couldn't be fast-forwarded automatically"),
    "cleanup": ("34", "Old branches", "everything's pushed or merged and nothing new: delete them?"),
    "remote": ("31", "No remote", "nothing in these is backed up"),
}
ORDER = list(KINDS)


class Quit(Exception):
    pass


def c(code, text):
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def git(repo, *args, env=None):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    return r.stdout if r.returncode == 0 else ""


def ok(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode == 0


def run(repo, *args):
    """Run git with the terminal attached (pager, prompts, errors); True if it worked."""
    return subprocess.run(["git", "-C", str(repo), *args]).returncode == 0


def COLOR_ARG():
    return "--color=always" if COLOR else "--color=never"


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "es" if word.endswith("ch") else "s")


def age(secs):
    if secs is None:
        return ""
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    if secs < 14 * 86400:
        return f"{int(secs // 86400)}d"
    return f"{int(secs // 604800)}w"


def fit(text, width):
    return text if len(text) <= width else text[:width - 1] + "…"


# ---- state

def load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def update_state(fn):
    """Change the saved state under a lock (the background fetch may be writing too)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "repos.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load()
        fn(state)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
        return state


# ---- finding repos

def ignored():
    pats = []
    if IGNORE_CONF.exists():
        for line in IGNORE_CONF.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                pats.append(line.removeprefix("~/").removeprefix("$HOME/").rstrip("/"))
    return pats


def rel(repo):
    return "~" if repo == HOME else str(repo.relative_to(HOME))


def find_repos():
    repos = [HOME] if (HOME / ".git").exists() else []
    for d in DIRS:
        base = HOME / d
        if not base.is_dir():
            continue
        for root, dirs, _ in os.walk(base):
            if (Path(root) / ".git").exists():
                repos.append(Path(root))
                dirs.clear()  # don't descend into a repo (submodules belong to it)
                continue
            if len(Path(root).relative_to(base).parts) >= 3:
                dirs.clear()
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
    pats = ignored()
    return [r for r in repos if not any(fnmatch.fnmatch(rel(r), p) for p in pats)]


# ---- what's in a repo

def status(repo):
    """Current branch, number of changed and untracked files, and their paths."""
    head, changed, untracked, paths = "", 0, 0, []
    entries = git(repo, "status", "--porcelain=v2", "--branch", "-z").split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        if e.startswith("# branch.head "):
            head = e.split(" ", 2)[2]
        elif e[:2] in ("1 ", "u "):
            changed += 1
            paths.append(e.split(" ", 8 if e[0] == "1" else 10)[-1])
        elif e.startswith("2 "):
            changed += 1
            paths.append(e.split(" ", 9)[-1])
            i += 1  # renames are followed by the original path
        elif e.startswith("? "):
            untracked += 1
            paths.append(e[2:])
        i += 1
    return head, changed, untracked, paths


def last_touched(repo, paths):
    """Seconds since any of these files changed (None if there aren't any)."""
    newest = 0
    for p in paths[:300]:
        try:
            newest = max(newest, os.lstat(repo / p).st_mtime)
        except OSError:
            pass
    return time.time() - newest if newest else None


REF_FMT = ("%(refname:short)%00%(upstream:short)%00%(upstream:track,nobracket)"
           "%00%(committerdate:unix)%00%(upstream:remotename)")


def branches(repo, ref="refs/heads"):
    """[{name, upstream, remote, ahead, behind, gone, when}] for local branches."""
    out = []
    for line in git(repo, "for-each-ref", ref, f"--format={REF_FMT}").splitlines():
        name, upstream, track, when, remote = line.split("\0")
        nums = dict((k, int(v)) for k, v in re.findall(r"(ahead|behind) (\d+)", track))
        out.append({"name": name, "upstream": upstream, "remote": remote,
                    "ahead": nums.get("ahead", 0), "behind": nums.get("behind", 0),
                    "gone": track == "gone", "when": int(when or 0)})
    return out


def branch(repo, name):
    found = branches(repo, f"refs/heads/{name}")
    return found[0] if found else None


def default_branch(repo, remotes, names):
    for r in sorted(remotes, key=lambda r: r != "origin"):
        ref = git(repo, "symbolic-ref", "--short", f"refs/remotes/{r}/HEAD").strip()
        if ref and ref.split("/", 1)[1] in names:
            return ref.split("/", 1)[1]
    return next((b for b in ("main", "prod", "master") if b in names), None)


def worktree_branches(repo):
    return {l[len("branch refs/heads/"):] for l in git(repo, "worktree", "list", "--porcelain").splitlines()
            if l.startswith("branch refs/heads/")}


def in_progress(repo):
    """A merge, rebase or cherry-pick that stopped part way (name of it, or "")."""
    for path, what in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
                       ("CHERRY_PICK_HEAD", "cherry-pick")):
        p = git(repo, "rev-parse", "--git-path", path).strip()
        if p and (Path(repo) / p if not os.path.isabs(p) else Path(p)).exists():
            return what
    return ""


def unpushed(repo, name):
    """Commits on a branch that aren't on any remote."""
    n = git(repo, "rev-list", "--count", f"refs/heads/{name}", "--not", "--remotes").strip()
    return int(n or 0)


def scan(repo):
    """Everything that needs doing in one repo, as a list of items."""
    now = time.time()
    name = rel(repo)
    head, changed, untracked, paths = status(repo)
    items = []

    def add(kind, br, text, a=None, due=True):
        items.append({"kind": kind, "path": str(repo), "name": name, "branch": br,
                      "text": text, "age": a, "due": due})

    stuck = in_progress(repo)
    if changed or untracked or stuck:
        touched = last_touched(repo, paths)
        bits = ([f"{stuck} stopped part way"] if stuck else []) + (
            [f"{changed} changed"] if changed else []) + ([f"{untracked} untracked"] if untracked else [])
        add("commit", head, " · ".join(bits), touched, touched is None or touched >= MIN_AGE)

    remotes = git(repo, "remote").split()
    if not remotes:
        add("remote", head, "no remote: nothing here is backed up")
        return items

    refs = branches(repo)
    default = default_branch(repo, remotes, {b["name"] for b in refs})
    default_up = next((b["upstream"] for b in refs if b["name"] == default and not b["gone"]), "")
    busy = worktree_branches(repo) | {head}
    for b in refs:
        n, a = b["name"], (now - b["when"] if b["when"] else None)
        old = a is not None and a >= STALE_AGE
        idle = n not in busy and n != default
        if b["upstream"] and not b["gone"]:
            if b["ahead"]:
                text = f"{plural(b['ahead'], 'commit')} to push"
                if b["behind"]:
                    text += f" ({b['behind']} new on {b['upstream']}: pull first)"
                add("push", n, text, a, a is None or a >= MIN_AGE)
            elif n == default and b["behind"]:
                add("pull", n, f"{plural(b['behind'], 'new commit')} on {b['upstream']}")
            elif idle and old:
                merged = default_up and ok(repo, "merge-base", "--is-ancestor", n, f"refs/remotes/{default_up}")
                add("cleanup", n, "pushed, nothing new" + (f", merged into {default}" if merged else ""), a)
            if n == default and b["ahead"] and b["behind"]:
                add("pull", n, f"{plural(b['behind'], 'new commit')} on {b['upstream']}, and {b['ahead']} local")
            continue
        only_here = unpushed(repo, n)
        if b["gone"] and idle:
            add("cleanup", n, "remote branch deleted, " + (
                f"{plural(only_here, 'commit')} only here (squash-merged?)" if only_here else "everything's on a remote"), a)
        elif only_here:
            add("push", n, f"{plural(only_here, 'commit')}, " + (
                "its remote branch was deleted" if b["gone"] else "branch never pushed"), a, a is None or a >= MIN_AGE)
        elif idle and old:
            add("cleanup", n, "not tracking a remote branch, everything's on a remote", a)
    return items


def scan_all():
    with ThreadPoolExecutor(max_workers=8) as ex:
        items = [i for found in ex.map(scan, find_repos()) for i in found]
    items.sort(key=lambda i: (ORDER.index(i["kind"]), i["name"] != "~", i["name"], i["branch"]))
    return items


def save_scan(items):
    def put(state):
        state["items"] = items
        state["checked"] = time.time()
    return update_state(put)


# ---- fetching, and fast-forwarding main/prod

def https_config(repo):
    """git -c options that fetch SSH remotes over https with your gh login instead. SSH would go
    through the 1Password agent, which asks for approval: not something a background job should do."""
    gh = shutil.which("gh")
    opts = ["-c", "credential.helper=", "-c", f"credential.helper=!{gh} auth git-credential"] if gh else []
    for r in git(repo, "remote").split():
        url = git(repo, "remote", "get-url", r).strip()
        m = (re.match(r"^ssh://(?:[^@/]+@)?([^/:]+)(?::\d+)?/", url)
             or re.match(r"^(?:[\w.-]+@)?([\w.-]+):(?!//)", url))
        if m:
            opts += ["-c", f"url.https://{m.group(1)}/.insteadOf={m.group(0)}"]
    return opts


def fast_forward(repo):
    """Bring the default branch up to date when nobody's working on it. Returns what it did."""
    remotes = git(repo, "remote").split()
    refs = {b["name"]: b for b in branches(repo)}
    default = default_branch(repo, remotes, set(refs))
    b = refs.get(default)
    if not b or not b["upstream"] or b["gone"] or not b["behind"] or b["ahead"]:
        return None
    head, changed, _, paths = status(repo)
    target = f"refs/remotes/{b['upstream']}"
    if default != head:
        if default in worktree_branches(repo):
            return None  # checked out in another worktree
        old = git(repo, "rev-parse", f"refs/heads/{default}").strip()
        new = git(repo, "rev-parse", target).strip()
        if not (ok(repo, "merge-base", "--is-ancestor", old, new)
                and ok(repo, "update-ref", "-m", "repos: fast-forward", f"refs/heads/{default}", new, old)):
            return None
    else:
        touched = last_touched(repo, paths)
        if changed or in_progress(repo) or (touched is not None and touched < MIN_AGE):
            return None  # being worked on
        if not ok(repo, "merge", "--ff-only", "--quiet", target):
            return None
    return {"name": rel(repo), "branch": default, "n": b["behind"], "when": time.time()}


def fetch_one(repo):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "false"}
    try:
        r = subprocess.run(["git", "-C", str(repo), *https_config(repo), "fetch", "--all", "--prune", "--quiet"],
                           capture_output=True, env=env, timeout=90)
        fetched = r.returncode == 0
    except subprocess.TimeoutExpired:
        fetched = False
    return repo, fetched, fast_forward(repo)


def cmd_fetch(quiet):
    repos = [r for r in find_repos() if git(r, "remote").strip()]
    if not quiet:
        print(c("2", f"Fetching {plural(len(repos), 'repo')}…"), flush=True)
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(fetch_one, repos))
    pulled = [p for _, _, p in results if p]
    failed = [rel(r) for r, fetched, _ in results if not fetched]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    FETCHED.write_text(str(int(time.time())))
    if pulled:
        update_state(lambda s: s.setdefault("pulled", []).extend(pulled))
    if not quiet:
        for p in pulled:
            print(f"{c('32', '↓')} Pulled {plural(p['n'], 'commit')} into {c('36', p['branch'])} in {c('1', p['name'])}")
        if failed:
            print(c("2", "Couldn't fetch (no gh login for that host, or offline): " + ", ".join(failed)))


# ---- overview, summary, picker

def rows(items):
    """Picker/overview rows in order: ("section", kind, "", heading) and (kind, path, branch, text)."""
    out = []
    w = min(max((len(i["name"]) for i in items), default=0), 30)
    bw = min(max((len(i["branch"]) for i in items), default=0), 26)
    for kind, (code, title, means) in KINDS.items():
        group = [i for i in items if i["kind"] == kind]
        if not group:
            continue
        out.append(("section", kind, "", c(code, f"▸ {title}") + c("2", f"  {len(group)} · {means}")))
        for i in group:
            when = c("2", f"  {age(i['age'])} ago") if i["age"] is not None else ""
            name, br = f"{fit(i['name'], w):<{w}}", f"{fit(i['branch'], bw):<{bw}}"
            out.append((kind, i["path"], i["branch"], f"  {name}  {c('36', br)}  {i['text']}{when}"))
    return out


def cmd_table():
    items = scan_all()
    save_scan(items)
    if not items:
        print(c("32", "✓ Everything is committed, pushed and tidy"))
        return
    for kind, _, _, text in rows(items):
        print(text if kind != "section" else "\n" + text)
    print(c("2", "\nCompared with the last fetch (repos -f fetches first). ")
          + "repos -p" + c("2", " to go through them. Skip a repo by adding it to ~/.config/repos/ignore"))


def cmd_summary():
    items = scan_all()
    pulled = []

    def put(state):
        state["items"] = items
        state["checked"] = time.time()
        pulled.extend(state.pop("pulled", []))
    update_state(put)

    count = lambda k: len([i for i in items if i["kind"] == k])
    parts = []
    if count("commit"):
        parts.append(f"{count('commit')} with uncommitted changes")
    if count("push"):
        parts.append(plural(count("push"), "branch") + " to push")
    if count("pull"):
        parts.append(f"{count('pull')} to pull")
    if count("cleanup"):
        parts.append(plural(count("cleanup"), "old branch"))
    if count("remote"):
        parts.append(f"{count('remote')} with no remote")
    note = ""
    if pulled:
        names = sorted({p["name"] for p in pulled})
        note = c("2", f"  (pulled main/prod in {', '.join(names[:3])}{'…' if len(names) > 3 else ''})")
    if not any(i["due"] for i in items):
        if note:
            print(f"{c('32', '↓')} Repos up to date{note}")
        return 1
    print(f"{c('33', '⎇')} {c('1', 'Repos')}: " + c("2", " · ").join(parts) + note)
    return 0


def cmd_pick():
    items = scan_all()
    save_scan(items)
    for r in rows(items):
        print("\t".join(r))


def cmd_toggle(current, selected):
    """fzf actions for Space (and Tab): on a section heading, tick every row in it (or untick them all if
    they're already ticked); anywhere else, toggle that row as usual."""
    rs = rows(load().get("items", []))
    if os.environ.get("FZF_QUERY") or not 0 <= current < len(rs) or rs[current][0] != "section":
        print("toggle+down")
        return
    end = next((n for n in range(current + 1, len(rs)) if rs[n][0] == "section"), len(rs))
    members = range(current, end)
    action = "deselect" if all(n in selected for n in members if n != current) else "select"
    print("+".join([f"pos({n + 1})+{action}" for n in members] + [f"pos({current + 1})"]))


def unpushed_range(b):
    if b and b["upstream"] and not b["gone"]:
        return [f"{b['upstream']}..refs/heads/{b['name']}"]
    return [f"refs/heads/{b['name'] if b else 'HEAD'}", "--not", "--remotes"]


def cmd_show(kind, path, name):
    repo = Path(path)
    if kind == "section":
        code, title, means = KINDS[path]
        print(c(code, title) + c("2", f" · {means}"))
        print(c("2", "Space on this heading ticks or unticks the whole section"))
        return
    b = branch(repo, name)
    log = ["log", COLOR_ARG(), "--format=%C(yellow)%h%Creset %s %C(dim)(%cr)%Creset", "-n", "12"]
    if kind in ("commit", "remote"):
        print(git(repo, "-c", f"color.status={'always' if COLOR else 'never'}", "status", "-sb").rstrip())
    elif kind == "push":
        print(git(repo, *log, *unpushed_range(b)).rstrip())
    elif kind == "pull" and b:
        print(git(repo, *log, f"refs/heads/{name}..{b['upstream']}").rstrip())
    elif kind == "cleanup":
        print(git(repo, *log[:-2], "-n", "5", f"refs/heads/{name}").rstrip())


# ---- going through them

def key(prompt, keys):
    """Ask for one key out of `keys` (q quits everything)."""
    import termios
    import tty
    while True:
        print(f"  {prompt} ", end="", flush=True)
        if sys.stdin.isatty():
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
                ch = sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            print(ch if ch.isprintable() else "")
        else:
            ch = sys.stdin.readline().strip()[:1]
        ch = ch.lower()
        if ch == "q" or ch == "\x1b":
            raise Quit
        if ch in keys:
            return ch


def opts(*pairs):
    return c("2", " · ").join(f"{c('36', k)} {label}" for k, label in pairs) + c("2", " · ") + f"{c('36', 'q')} quit"


def ask(prompt, default=""):
    import readline  # noqa: F401  (line editing for input())
    try:
        answer = input(f"  {prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        raise Quit
    return answer or default


def shell(repo):
    sh = os.environ.get("SHELL", "zsh")
    print(c("2", f"  Opening a shell in {rel(repo)}. Type exit to come back."))
    subprocess.run([sh], cwd=repo, env={**os.environ, "REPO_REMINDER_OFF": "1", "UPDATE_REMINDER_OFF": "1"})


def pull_rebase(repo):
    """git pull --rebase; if it stops on conflicts, help sort it out rather than leave it half done."""
    if run(repo, "pull", "--rebase", "--autostash"):
        return True
    while in_progress(repo):
        print(f"  {c('33', '!')} The rebase stopped on conflicts.")
        k = key(opts(("s", "shell here to fix them (then git rebase --continue)"), ("a", "abort, back to how it was")), "sa")
        if k == "a":
            run(repo, "rebase", "--abort")
            if in_progress(repo) == "merge":
                run(repo, "merge", "--abort")
            return False
        shell(repo)
    return not in_progress(repo)


def stuck(repo):
    """Stop working on a repo that's mid-rebase/merge: say so and offer a shell."""
    what = in_progress(repo)
    if not what:
        return False
    print(f"  {c('33', '!')} A {what} is in progress here. Finish it (or abort it) first.")
    if key(opts(("s", "shell here"), ("n", "skip")), "sn") == "s":
        shell(repo)
    return bool(in_progress(repo))


def commit_msg_and_commit(repo):
    msg = ask("Commit message (empty to go back)")
    if not msg:
        return False
    return run(repo, "commit", "--quiet", "-m", msg) and run(repo, "log", "--oneline", "-n", "1")


def step_commit(repo, _):
    while True:
        head, changed, untracked, _ = status(repo)
        if not (changed or untracked):
            print(c("32", "  ✓ Nothing left to commit"))
            return "done"
        lines = git(repo, "-c", f"color.status={'always' if COLOR else 'never'}", "status", "-s").splitlines()
        for l in lines[:15]:
            print(f"    {l}")
        if len(lines) > 15:
            print(c("2", f"    + {len(lines) - 15} more"))
        k = key(opts(("c", "commit everything"), ("b", "commit on a new branch"), ("p", "pick changes"),
                     ("d", "diff"), ("s", "shell here"), ("n", "skip")), "cbpdsn")
        if k == "n":
            return "skip"
        if k == "d":
            run(repo, "diff", "HEAD")
        elif k == "s":
            shell(repo)
        elif k == "b":
            new = ask("New branch name")
            if new and run(repo, "switch", "-c", new):
                run(repo, "add", "-A")
                if commit_msg_and_commit(repo):
                    return "done"
        elif k == "c":
            msg = ask("Commit message (empty to go back)")
            if msg and run(repo, "add", "-A") and run(repo, "commit", "--quiet", "-m", msg):
                run(repo, "log", "--oneline", "-n", "1")
                return "done"
        elif k == "p":
            if untracked:
                print(c("2", "  New (untracked) files aren't included here: use s for a shell, or c for everything"))
            run(repo, "add", "-p")
            if not ok(repo, "diff", "--cached", "--quiet"):
                commit_msg_and_commit(repo)


def push_target(repo, b):
    remotes = git(repo, "remote").split()
    return b["remote"] or ("origin" if "origin" in remotes else remotes[0])


def step_push(repo, name):
    b = branch(repo, name)
    if not b:
        print(c("2", f"  {name} doesn't exist any more"))
        return "skip"
    n = b["ahead"] if b["upstream"] and not b["gone"] else unpushed(repo, name)
    if not n:
        print(c("32", f"  ✓ Nothing to push on {name}"))
        return "skip"
    remote = push_target(repo, b)
    print(git(repo, "log", COLOR_ARG(), "--format=    %C(yellow)%h%Creset %s %C(dim)(%cr)%Creset",
              "-n", "10", *unpushed_range(b)).rstrip())
    if b["upstream"] and not b["gone"]:
        what, args = f"push {plural(n, 'commit')} to {b['upstream']}", [remote, name]
    else:
        what = f"publish {name} to {remote}" + (" (its remote branch was deleted: this re-creates it)" if b["gone"] else "")
        args = ["-u", remote, name]
    print(f"  {c('35', name)}: {what}")
    while True:
        k = key(opts(("p", "push"), ("s", "shell here"), ("n", "skip")), "psn")
        if k == "n":
            return "skip"
        if k == "s":
            shell(repo)
            continue
        if run(repo, "push", *args):
            return "done"
        head = status(repo)[0]
        if name == head:
            print(c("2", "  The push was refused. If the remote has commits you don't, pull them in first."))
            k = key(opts(("r", "pull --rebase, then push"), ("s", "shell here"), ("n", "skip")), "rsn")
            if k == "r":
                if pull_rebase(repo) and run(repo, "push", *args):
                    return "done"
                return "skip"
            if k == "s":
                shell(repo)
            if k == "n":
                return "skip"
        else:
            k = key(opts(("s", "shell here"), ("n", "skip")), "sn")
            if k == "s":
                shell(repo)
            return "skip"


def step_pull(repo, name):
    b = branch(repo, name)
    if not b or not b["behind"]:
        print(c("32", f"  ✓ {name} is up to date"))
        return "skip"
    head, changed, _, _ = status(repo)
    print(git(repo, "log", COLOR_ARG(), "--format=    %C(yellow)%h%Creset %s %C(dim)(%an, %cr)%Creset",
              "-n", "10", f"refs/heads/{name}..{b['upstream']}").rstrip())
    if name != head:
        if b["ahead"]:
            print(f"  {c('36', name)} has {plural(b['ahead'], 'local commit')} too, so it can't just fast-forward."
                  " Switch to it to rebase or merge.")
            if key(opts(("s", "shell here"), ("n", "skip")), "sn") == "s":
                shell(repo)
            return "skip"
        how, args = f"fast-forward {name} (not checked out, so no files change)", ["fetch", ".", f"{b['upstream']}:{name}"]
    elif changed:
        how, args = "pull --rebase, stashing your uncommitted changes while it does", ["pull", "--rebase", "--autostash"]
    elif b["ahead"]:
        how, args = f"pull --rebase (you have {plural(b['ahead'], 'local commit')})", ["pull", "--rebase"]
    else:
        how, args = "fast-forward", ["merge", "--ff-only", b["upstream"]]
    print(f"  {c('36', name)}: {plural(b['behind'], 'new commit')} on {b['upstream']}: {how}")
    if key(opts(("p", "pull"), ("n", "skip")), "pn") == "n":
        return "skip"
    if args[:2] == ["pull", "--rebase"]:
        return "done" if pull_rebase(repo) else "skip"
    return "done" if run(repo, *args) else "skip"


def step_cleanup(repo, name):
    b = branch(repo, name)
    if not b or name == status(repo)[0]:
        print(c("2", f"  {name} is gone or checked out now, leaving it"))
        return "skip"
    print(git(repo, "log", COLOR_ARG(), "--format=    %C(yellow)%h%Creset %s %C(dim)(%cr)%Creset",
              "-n", "3", f"refs/heads/{name}").rstrip())
    only_here = unpushed(repo, name)
    remote_exists = b["upstream"] and not b["gone"]
    if only_here:
        print(f"  {c('33', '!')} {plural(only_here, 'commit')} on {c('36', name)} {'is' if only_here == 1 else 'are'}n't on any remote."
              " Its remote branch was deleted, so it was probably squash-merged.")
    choices = [("l", "delete it here")]
    if remote_exists:
        choices.append(("b", f"delete it here and on {b['remote']}"))
    choices.append(("n", "keep"))
    k = key(opts(*choices), "lbn" if remote_exists else "ln")
    if k == "n":
        return "skip"
    if k == "b" and not run(repo, "push", "--quiet", b["remote"], "--delete", name):
        return "skip"
    if ok(repo, "branch", "-d", name):
        print(c("32", f"  ✓ Deleted {name}"))
        return "done"
    if key(f"{name} isn't merged into its upstream or HEAD. Delete anyway? (y/n)", "yn") == "y":
        return "done" if run(repo, "branch", "-D", name) else "skip"
    return "skip"


def step_remote(repo, _):
    gh = shutil.which("gh")
    choices = ([("g", "create a private GitHub repo and push")] if gh else []) + [("s", "shell here"), ("n", "skip")]
    k = key(opts(*choices), "gsn" if gh else "sn")
    if k == "s":
        shell(repo)
        return "skip" if not git(repo, "remote").strip() else "done"
    if k == "g":
        name = ask("GitHub repo name (owner/name, or just name for your account)", repo.name)
        r = subprocess.run([gh, "repo", "create", name, "--private", f"--source={repo}", "--remote=origin", "--push"])
        return "done" if r.returncode == 0 else "skip"
    return "skip"


STEPS = {"commit": step_commit, "push": step_push, "pull": step_pull, "cleanup": step_cleanup, "remote": step_remote}
DONE_WORDS = {"commit": "committed in", "push": "pushed", "pull": "pulled", "cleanup": "deleted", "remote": "backed up"}


def needs_push(repo, name):
    b = branch(repo, name)
    if not b:
        return False
    return bool(b["ahead"] if b["upstream"] and not b["gone"] else unpushed(repo, name))


def cmd_walk(picked):
    todo = {}
    for line in picked:
        kind, path, name = (line.split("\t") + ["", ""])[:3]
        if kind in STEPS:
            todo.setdefault(path, []).append((kind, name))
    done = {k: 0 for k in STEPS}
    skipped = 0
    try:
        for n, (path, queue) in enumerate(todo.items(), 1):
            repo = Path(path)
            queue.sort(key=lambda t: ORDER.index(t[0]))
            head = status(repo)[0]
            print(f"\n{c('1', f'━━ {rel(repo)}')} {c('36', head)} {c('2', f'({n}/{len(todo)})')}")
            while queue:
                kind, name = queue.pop(0)
                print(c(KINDS[kind][0], f"  ▸ {KINDS[kind][1]}") + (c("2", f" · {name}") if kind != "commit" else ""))
                if stuck(repo):
                    print(c("2", "  Skipping the rest of this repo"))
                    skipped += len(queue) + 1
                    break
                result = STEPS[kind](repo, name)
                if result == "done":
                    done[kind] += 1
                else:
                    skipped += 1
                if kind == "commit" and result == "done":
                    head = status(repo)[0]  # may be a new branch now
                    if ("push", head) not in queue and needs_push(repo, head):
                        queue.insert(0, ("push", head))
    except (Quit, KeyboardInterrupt):
        print(c("2", "\n  Stopped"))
    summary = [f"{DONE_WORDS[k]} {plural(v, 'branch' if k in ('push', 'pull', 'cleanup') else 'repo')}"
               for k, v in done.items() if v]
    print("\n" + (c("32", "✓ ") + ", ".join(summary).capitalize() if summary else c("2", "Nothing changed"))
          + (c("2", f" · {skipped} skipped") if skipped else ""))
    save_scan(scan_all())


def main():
    args = sys.argv[1:] or ["table"]
    cmd = args[0]
    if cmd in ("pick", "show", "toggle"):  # read by fzf, which shows colours itself
        global COLOR
        COLOR = "NO_COLOR" not in os.environ
    if cmd == "table":
        cmd_table()
    elif cmd == "summary":
        sys.exit(cmd_summary())
    elif cmd == "fetch":
        cmd_fetch("--quiet" in args)
    elif cmd == "pick":
        cmd_pick()
    elif cmd == "toggle" and len(args) >= 2:
        cmd_toggle(int(args[1]), {int(x) for x in args[2:] if x.isdigit()})
    elif cmd == "show" and len(args) >= 3:
        cmd_show(args[1], args[2], args[3] if len(args) > 3 else "")
    elif cmd == "walk":
        cmd_walk(args[1:])
    else:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
