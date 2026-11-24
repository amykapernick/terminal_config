#!/usr/bin/env python3
"""Check everything in the terminal setup for updates and explain each one, npm-check style.

Used by `outdated`, `update` and the update reminder (~/.zsh/conf/updates.zsh).
Checking needs no sudo and changes nothing. `install` is the one command that installs:
it handles the sources that have no package manager of their own (AppImages, hand-installed
.debs, GNOME and Vicinae extensions, vicinae, the Monaspace fonts, your projects).

  check_updates.py check [--quiet]   check every source, save the results, print the overview
  check_updates.py table             print the overview from the saved results
  check_updates.py pick              saved results as tab-separated lines for fzf (source, id, text)
  check_updates.py show SOURCE ID    details of one saved item (the fzf preview)
  check_updates.py toggle N [SEL...] fzf actions for Space on row N (ticks a whole section from its heading)
  check_updates.py install SOURCE ID... | all   install saved updates from one of those sources

Results are saved in ~/.local/state/terminal_config/updates.json, plus a one-line
updates.summary ("checked total security major") that the shell reads at startup.
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tempfile
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "terminal_config"
CACHE = STATE / "updates.json"
SUMMARY = STATE / "updates.summary"
LOCK = STATE / "updates.lock"

# Sources: label, Nerd Font icon, icon colour, and how `outdated -u` / `update` installs it
SOURCES = {
    "release": ("Ubuntu release", "", "38;5;202", "upgrade_ubuntu_release"),
    "apt": ("Ubuntu (apt)", "", "38;5;202", "sudo apt upgrade"),
    "debs": ("Hand-installed .debs", "", "38;5;161", "the new .deb from GitHub, then apt install"),
    "snap": ("Snaps", "", "38;5;114", "sudo snap refresh"),
    "flatpak": ("Flatpaks", "", "38;5;75", "flatpak update"),
    "appimage": ("AppImages", "", "38;5;111", "the new AppImage from GitHub; menu entries and links follow"),
    "firmware": ("Firmware", "\U000f061a", "38;5;180", "fwupdmgr update"),
    "gnome": ("GNOME extensions", "", "38;5;39", "gnome-extensions install from extensions.gnome.org"),
    "vicinae": ("Vicinae extensions", "", "38;5;141", "download from the Vicinae store"),
    "brew": ("Homebrew", "", "38;5;214", "brew upgrade"),
    "npm": ("npm globals", "", "38;5;167", "npm install -g <pkg>@latest"),
    "pip": ("pip (user)", "", "38;5;68", "pip3 install --user -U"),
    "pipx": ("pipx apps", "", "38;5;143", "pipx upgrade"),
    "node": ("Node (fnm)", "", "38;5;71", "update_node"),
    "gh": ("gh extensions", "", "38;5;252", "gh extension upgrade"),
    "shell": ("Terminal setup", "", "38;5;250", "git pull / oh-my-zsh upgrade / submodule update"),
    "projects": ("Your projects", "", "38;5;219", "git pull if behind, then its build command"),
    "tools": ("Other tools", "", "38;5;246", "the tool's own updater"),
}

# Update types, most important first: colour, section title, what it means
KINDS = {
    "security": ("1;31", "Security fixes", "fix known vulnerabilities, install soon"),
    "release": ("1;38;5;202", "Ubuntu release", "a new version of Ubuntu: upgrade separately with upgrade_ubuntu_release"),
    "major": ("1;35", "Major", "new major version: may change behaviour or break things, check the changelog"),
    "minor": ("1;33", "Minor", "new features, should be backwards compatible"),
    "patch": ("1;32", "Patch", "bug fixes"),
    "update": ("1;36", "Update", "no comparable version number (dated or unversioned builds)"),
    "commits": ("1;34", "New commits", "git repos with new commits upstream"),
    "build": ("1;38;5;219", "Your projects", "changed since they were last built: pull and/or rebuild"),
    "rebuild": ("1;90", "Rebuild", "same upstream version, repackaged by the distro"),
    "phased": ("1;90", "Phased rollout", "Ubuntu is releasing these gradually: apt installs them once this machine's turn comes"),
    "manual": ("1;90", "Manual", "not installed by update: download it from the link"),
}


# ---------------------------------------------------------------- helpers

def has(cmd):
    return shutil.which(cmd)


def run(*cmd, timeout=120, env=None, check=False):
    """stdout of a command. Raises on timeout, and on failure when check=True."""
    e = dict(os.environ, LANG="C", LC_ALL="C", **(env or {}))
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=e,
                       stdin=subprocess.DEVNULL)
    if check and p.returncode:
        msg = (p.stderr or p.stdout).strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"{cmd[0]} exited {p.returncode}")
    return p.stdout


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "terminal-config-update-check",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def numbers(v, debian=False):
    """Numeric parts of a version, without epoch or packaging revision, plus the revision."""
    v = re.sub(r"^\d+:", "", v.strip())
    rev = ""
    if debian and "-" in v:
        v, rev = v.rsplit("-", 1)
    elif "_" in v:  # Homebrew revision: 1.16.2_1
        v, rev = v.rsplit("_", 1)
    return [int(x) for x in re.findall(r"\d+", v)], rev


def classify(cur, new, debian=False):
    """major/minor/patch for normal versions, rebuild when only packaging changed, else update."""
    if not cur or not new or "git" in cur or "git" in new:
        return "update"
    a, _ = numbers(cur, debian)
    b, _ = numbers(new, debian)
    if not a or not b or (a[0] >= 1900 and b[0] >= 1900):  # date-style versions
        return "update"
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return ("major", "minor")[i] if i < 2 else "patch"
    return "patch" if len(a) != len(b) else "rebuild"


def item(id, current, latest, kind=None, name=None, note="", url="", debian=False):
    return {"id": id, "name": name or id, "current": current or "?", "latest": latest or "?",
            "kind": kind or classify(current, latest, debian), "note": note, "url": url}


def ago(seconds):
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return "just now"


# ---------------------------------------------------------------- sources
# Each returns a list of items, or None when that tool isn't installed here.

def check_apt(meta):
    if not has("apt"):
        return None
    lists = list(Path("/var/lib/apt/lists").glob("*Release"))
    if lists:
        meta["apt_lists_age"] = time.time() - max(p.stat().st_mtime for p in lists)
    reboot = Path("/var/run/reboot-required")
    if reboot.exists():
        pkgs = Path("/var/run/reboot-required.pkgs")
        meta["reboot"] = sorted(set(pkgs.read_text().split())) if pkgs.exists() else []

    # Updates Ubuntu is rolling out gradually that this machine isn't due for yet: apt upgrade
    # skips them (without failing), so they can't be installed from here
    phased, in_list = set(), False
    for line in run("apt-get", "-s", "upgrade").splitlines():
        if "deferred due to phasing" in line:
            in_list = True
        elif in_list and line.startswith(" "):
            phased.update(line.split())
        else:
            in_list = False

    items = []
    for line in run("apt", "list", "--upgradable").splitlines():
        m = re.match(r"^(\S+?)/(\S+) (\S+) \S+ \[upgradable from: ([^\]]+)\]", line)
        if m:
            name, suite, new, cur = m.groups()
            kind = "phased" if name in phased else "security" if "security" in suite else None
            items.append(item(name, cur, new, kind, debian=True))
    if items:
        out = run("dpkg-query", "-W", "-f=${Package}\t${binary:Summary}\n", *[i["id"] for i in items])
        desc = dict(l.split("\t", 1) for l in out.splitlines() if "\t" in l)
        for i in items:
            i["note"] = desc.get(i["id"], "")
    return items


def check_snap(meta):
    if not has("snap"):
        return None
    current = {f[0]: f[1] for f in (l.split() for l in run("snap", "list").splitlines()[1:]) if len(f) > 1}
    items = []
    for line in run("snap", "refresh", "--list").splitlines():
        f = line.split()
        if len(f) < 2 or f[0] == "Name":
            continue
        items.append(item(f[0], current.get(f[0]), f[1], note="base snap" if f[-1] == "base" else ""))
    if items:
        name = None
        for line in run("snap", "info", *[i["id"] for i in items]).splitlines():
            if line.startswith("name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("summary:"):
                for i in items:
                    if i["id"] == name and not i["note"]:
                        i["note"] = line.split(":", 1)[1].strip().strip("'\"")
    return items


def check_flatpak(meta):
    if not has("flatpak"):
        return None
    installed = {}  # app id -> (name, version, origin, ref)
    for line in run("flatpak", "list", "--columns=application,name,version,origin,ref").splitlines():
        f = line.split("\t") + [""] * 4
        installed.setdefault(f[0], tuple(f[1:5]))
    apps = set(run("flatpak", "list", "--app", "--columns=application").split())
    items, seen = [], set()
    for line in run("flatpak", "remote-ls", "--updates", "--columns=application,version", timeout=180).splitlines():
        f = line.split("\t") + [""]
        app, new = f[0], f[1]
        if not app or app in seen:
            continue
        seen.add(app)
        name, cur, origin, ref = installed.get(app, (app, "", "", ""))
        kind = classify(cur, new) if cur and new and cur != new else "update"
        items.append(item(app, cur or "installed", new, kind, name=name or app,
                          note="" if app in apps else "runtime", url=f"https://flathub.org/apps/{app}"))
        items[-1]["_remote"] = (origin, ref)

    # Flathub rarely publishes version numbers for updates, but each build has a commit
    # subject ("Update discord to 0.0.80") and date, which say what changed.
    def describe(i):
        origin, ref = i.pop("_remote")
        if not origin or not ref:
            return
        info = dict(l.strip().partition(": ")[::2] for l in run("flatpak", "remote-info", origin, ref, timeout=60).splitlines())
        if i["latest"] in ("", "?"):
            i["latest"] = info.get("Date", "?")[:10]
        subject = info.get("Subject", "")
        i["note"] = f"{i['note']}: {subject}" if i["note"] and subject else subject or i["note"]

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(describe, items))
    return items


def check_firmware(meta):
    if not has("fwupdmgr"):
        return None
    out = run("fwupdmgr", "get-updates", "--json", "--no-unreported-check", timeout=60)
    try:
        devices = json.loads(out).get("Devices", [])
    except ValueError:
        return []
    items = []
    for d in devices:
        rel = (d.get("Releases") or [{}])[0]
        kind = "security" if rel.get("Issues") else None
        items.append(item(d.get("DeviceId", d.get("Name", "?")), d.get("Version"), rel.get("Version"), kind,
                          name=d.get("Name"), note=rel.get("Summary") or rel.get("Name", ""),
                          url=rel.get("Homepage", "")))
    return items


def check_brew(meta, refresh=True):
    if not has("brew"):
        return None
    env = {"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_ENV_HINTS": "1"}
    if refresh:
        run("brew", "update", "--quiet", env=env, timeout=300)
    data = json.loads(run("brew", "outdated", "--json=v2", env=env) or "{}")
    info = {}
    for flag, key in (("--formula", "formulae"), ("--cask", "casks")):
        names = [p["name"] for p in data.get(key, [])]
        if names:
            for p in json.loads(run("brew", "info", "--json=v2", flag, *names, env=env) or "{}").get(key, []):
                info[p.get("full_name") or p.get("token")] = info[p.get("name", p.get("token"))] = p
    items = []
    for key in ("formulae", "casks"):
        for p in data.get(key, []):
            i = info.get(p["name"], {})
            installed = (i.get("installed") or [{}])[0]
            dep = key == "formulae" and installed.get("installed_on_request") is False
            note = (i.get("desc") or "") + (" (dependency)" if dep else "") + (" (cask)" if key == "casks" else "")
            items.append(item(p["name"], (p.get("installed_versions") or ["?"])[-1], p.get("current_version"),
                              note=note.strip(), url=i.get("homepage", "")))
    return items


def check_npm(meta):
    if not has("npm"):
        return None
    data = json.loads(run("npm", "outdated", "-g", "--json", "--long", timeout=180) or "{}")
    items = [item(n, d.get("current"), d.get("latest"), url=d.get("homepage", "")) for n, d in data.items()]

    def describe(i):
        i["note"] = run("npm", "view", i["id"], "description", timeout=30).strip()

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(describe, items))
    return items


def check_pip(meta):
    if not has("pip3"):
        return None
    out = run("pip3", "list", "--user", "--outdated", "--format=json", "--disable-pip-version-check", timeout=180)
    return [item(p["name"], p["version"], p["latest_version"]) for p in json.loads(out or "[]")]


def check_node(meta):
    if not has("fnm"):
        return None
    cur = run("fnm", "current").strip()
    remote = [l.split() for l in run("fnm", "list-remote", "--lts", timeout=60).splitlines() if l.strip()]
    if not remote or not cur.startswith("v"):
        return []
    latest = remote[-1][0]
    codename = remote[-1][1].strip("()") if len(remote[-1]) > 1 else ""
    if numbers(latest)[0] <= numbers(cur)[0]:
        return []
    kind = classify(cur, latest)
    note = f"latest LTS is {codename}" if codename else "newer LTS"
    if kind == "major":
        note = f"new LTS line ({codename}); update_node moves your global npm tools across"
    return [item("lts", cur, latest, kind, name="node", note=note, url="https://nodejs.org/en/blog")]


def https(url):
    """git@host:owner/repo -> https://host/owner/repo, so checks never need an SSH key."""
    m = re.match(r"^git@([^:]+):(.+)$", url)
    return f"https://{m[1]}/{m[2]}" if m else url


def git_behind(path, url, ref="HEAD"):
    """(commits behind, current short sha, latest short sha) against url's ref."""
    run("git", "-C", str(path), "fetch", "--quiet", "--no-tags", https(url), ref, check=True, timeout=90,
        env={"GIT_TERMINAL_PROMPT": "0"})
    behind = int(run("git", "-C", str(path), "rev-list", "--count", "HEAD..FETCH_HEAD").strip() or 0)
    short = lambda r: run("git", "-C", str(path), "rev-parse", "--short", r).strip()
    return behind, short("HEAD"), short("FETCH_HEAD")


def upstream_branch(path, default):
    up = run("git", "-C", str(path), "rev-parse", "--abbrev-ref", "@{u}").strip()
    return up.split("/", 1)[1] if "/" in up else default


def check_shell(meta):
    repos = []  # (id, name, path, url, ref, url_for_humans)
    origin = run("git", "-C", str(HOME), "remote", "get-url", "origin").strip()
    if origin:
        repos.append(("repo", "terminal_config (~)", HOME, origin, upstream_branch(HOME, "prod")))
    omz = Path(os.environ.get("ZSH") or HOME / ".oh-my-zsh")
    if (omz / ".git").exists():
        repos.append(("oh-my-zsh", "oh-my-zsh", omz, run("git", "-C", str(omz), "remote", "get-url", "origin").strip(),
                      upstream_branch(omz, "master")))
    gm = HOME / ".gitmodules"
    if gm.exists():
        cfg = dict(l.partition("=")[::2] for l in run("git", "config", "-f", str(gm), "--list").splitlines())
        for key, path in list(cfg.items()):
            if key.endswith(".path"):
                name = key[len("submodule."):-len(".path")]
                repos.append((path, Path(path).name, HOME / path, cfg.get(f"submodule.{name}.url", ""),
                              cfg.get(f"submodule.{name}.branch", "HEAD")))

    def one(r):
        id, name, path, url, ref = r
        behind, cur, new = git_behind(path, url, ref)
        if not behind:
            return None
        return item(id, cur, new, "commits", name=name, note=f"{behind} new commit{'s' * (behind != 1)}",
                    url=https(url).removesuffix(".git"))

    with ThreadPoolExecutor(8) as ex:
        return [i for i in ex.map(one, repos) if i]


def newer(new, cur):
    """True if version `new` is newer than `cur`. Understands v-prefixes, tag prefixes like
    bun-v1.2.3, and pre-releases (4.1.0 is newer than 4.1.0~beta.1)."""
    def parse(v):
        v = re.sub(r"^\D*", "", v or "")
        m = re.match(r"([\d.]*\d)(.*)", v)
        if not m:
            return [], False, []
        pre = bool(re.match(r"[~.+-]?(alpha|beta|rc|pre|dev)", m[2], re.I))
        return [int(x) for x in m[1].split(".")], pre, [int(x) for x in re.findall(r"\d+", m[2])] if pre else []
    (b1, p1, n1), (b0, p0, n0) = parse(new), parse(cur)
    if not b1 or not b0:
        return False
    width = max(len(b1), len(b0))
    b1, b0 = b1 + [0] * (width - len(b1)), b0 + [0] * (width - len(b0))
    if b1 != b0:
        return b1 > b0
    if p1 != p0:
        return p0  # a release beats its pre-release
    return n1 > n0


def gh_api(path):
    """GitHub API GET, through `gh` when it's logged in (5000 requests/hour instead of 60)."""
    if has("gh"):
        try:
            return json.loads(run("gh", "api", path, timeout=30, check=True))
        except Exception:
            pass
    return get_json(f"https://api.github.com/{path}")


def github_release(repo, tag="latest", prerelease=False):
    """Newest release of owner/repo: {tag, url, assets: {name: download url}}.
    prerelease=True includes pre-releases (for things you installed from a beta)."""
    if prerelease:
        data = next(r for r in gh_api(f"repos/{repo}/releases?per_page=15") if not r.get("draft"))
    elif tag == "latest":
        data = gh_api(f"repos/{repo}/releases/latest")
    else:
        data = gh_api(f"repos/{repo}/releases/tags/{tag}")
    return {"tag": data["tag_name"], "url": data["html_url"],
            "assets": {a["name"]: a["browser_download_url"] for a in data.get("assets", [])}}


def version_of(*cmd):
    m = re.search(r"\d+\.\d+(\.\d+)?", run(*cmd, timeout=20))
    return m[0] if m else ""


def check_tools(meta):
    items = []
    if has("claude"):
        channel = "latest"
        try:
            channel = json.loads((HOME / ".claude/settings.json").read_text()).get("autoUpdatesChannel", channel)
        except (OSError, ValueError):
            pass
        cur = version_of("claude", "--version")
        new = get_json("https://registry.npmjs.org/-/package/@anthropic-ai/claude-code/dist-tags").get(channel, "")
        if newer(new, cur):
            items.append(item("claude", cur, new, name="Claude Code", note=f"{channel} channel (claude update)",
                              url="https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md"))
    # (command, its version command, GitHub repo)
    for cmd, version_cmd, repo in (("pay-respects", "--version", "iffse/pay-respects"),
                                   ("bun", "--version", "oven-sh/bun"),
                                   ("vicinae", "version", "vicinaehq/vicinae")):
        if not has(cmd):
            continue
        cur = version_of(cmd, version_cmd)
        rel = github_release(repo)
        new = re.search(r"\d+\.\d+(\.\d+)?", rel["tag"])
        if new and newer(new[0], cur):
            items.append(item(cmd, cur, new[0], url=rel["url"]))
            if cmd == "vicinae":
                items[-1]["download"] = rel["assets"].get("Vicinae-x86_64.AppImage", "")
    # Monaspace (with Nerd Font symbols), unzipped into ~/.local/share/fonts/monaspace
    font = HOME / ".local/share/fonts/monaspace/MonaspaceNeonNF-Regular.otf"
    if font.exists() and has("fc-query"):
        raw = run("fc-query", "-f", "%{fontversion}\\n", str(font)).split()
        cur = f"{int(raw[0]) / 65536:.3f}" if raw and raw[0].isdigit() else ""
        rel = github_release("githubnext/monaspace")
        if cur and newer(rel["tag"], cur):
            i = item("monaspace", cur, re.sub(r"^\D*", "", rel["tag"]), name="Monaspace fonts",
                     note="terminal font, incl. the Nerd Font (NF) versions", url=rel["url"])
            i["downloads"] = [u for n, u in rel["assets"].items()
                              if re.match(r"monaspace-(nerdfonts|static|variable)-v", n)]
            items.append(i)
    find_untracked(meta)
    # rclone from the official script; Ubuntu's own package only gets security fixes
    rclone = has("rclone")
    if rclone and subprocess.run(["dpkg", "-S", os.path.realpath(rclone)], capture_output=True).returncode:
        cur = version_of("rclone", "version")
        new = re.search(r"latest:\s+(\S+)", run("rclone", "selfupdate", "--check", timeout=30))
        if new and newer(new[1], cur):
            items.append(item("rclone", cur, new[1], url="https://rclone.org/changelog/"))
    elif rclone:
        meta.setdefault("unchecked", []).append("rclone (Ubuntu's package, security fixes only: run install_rclone)")
    return items


# Everything installed outside a package manager that check_tools (above) knows about.
# If you install something else by hand, add a check for it there and its name here;
# until then `outdated` lists it under "Not tracked".
TOOLS = {"claude", "pay-respects", "_pay-respects-module-100-runtime-rules", "bun", "vicinae", "rclone",
         "monaspace", "PowerlineSymbols.otf"}  # PowerlineSymbols.otf never changes


def find_untracked(meta):
    """Note things installed by hand that no check covers, so they don't go stale unnoticed."""
    covered = (str(HOME / "Applications"), str(HOME / ".local/share/claude"), "/usr/",
               *(str(HOME / a) for a in PROJECT_AREAS))
    found = []
    for f in Path("/usr/local/bin").glob("*"):
        if f.name not in TOOLS and subprocess.run(["dpkg", "-S", os.path.realpath(f)], capture_output=True).returncode:
            found.append(str(f))
    for f in (HOME / ".local/bin").glob("*"):
        if f.name in TOOLS or (f.is_symlink() and os.path.realpath(f).startswith(covered)):
            continue
        try:
            with open(f, "rb") as fh:
                if b"python" in fh.readline():  # pip / pipx console scripts
                    continue
        except OSError:
            pass
        found.append(f"~/.local/bin/{f.name}")
    for d in Path("/opt").glob("*"):
        if d.name != "containerd" and subprocess.run(["dpkg", "-S", str(d)], capture_output=True).returncode:
            found.append(str(d))
    for f in (HOME / ".local/share/fonts").glob("*"):
        if f.name not in TOOLS:
            found.append(f"~/.local/share/fonts/{f.name}")
    if found:
        meta["untracked"] = found


def check_release(meta):
    """A newer Ubuntu release (follows Prompt= in /etc/update-manager/release-upgrades)."""
    if not has("do-release-upgrade"):
        return None
    m = re.search(r"New release '([^']+)' available", run("do-release-upgrade", "-c", timeout=90))
    if not m:
        return []
    cur = run("lsb_release", "-rs").strip()
    return [item("release", cur, m[1], "release", name="Ubuntu",
                 note="upgrade with upgrade_ubuntu_release (takes a while: back up first)",
                 url="https://discourse.ubuntu.com/c/project/release/38")]


# Hand-installed apps that update themselves, so they aren't checked
SELF_UPDATING = {"parsec": "Parsec"}


def check_debs(meta):
    """.debs installed by hand (no apt repo), checked against GitHub releases when their
    Homepage is a GitHub repo."""
    if not has("apt"):
        return None
    local = [l.split("/")[0] for l in run("apt", "list", "--installed").splitlines() if ",local]" in l]
    local = [p for p in local if not p.endswith("-keyring")]
    for p in [p for p in local if p in SELF_UPDATING]:
        meta.setdefault("self_updating", []).append(SELF_UPDATING[p])
        local.remove(p)
    if not local:
        return []
    info = {}
    for line in run("dpkg-query", "-W", "-f=${Package}\t${Version}\t${Homepage}\t${binary:Summary}\n", *local).splitlines():
        f = line.split("\t") + [""] * 3
        info[f[0]] = f[1:4]

    def one(pkg):
        ver, home, summary = info.get(pkg, ("", "", ""))
        gh = re.match(r"https?://github\.com/([^/]+/[^/#?]+)", home)
        if not gh:
            meta.setdefault("unchecked", []).append(f"{pkg} (hand-installed .deb, no GitHub homepage)")
            return None
        rel = github_release(gh[1].removesuffix(".git"), prerelease=bool(re.search(r"alpha|beta|rc", ver, re.I)))
        deb = next((u for n, u in rel["assets"].items() if n.endswith(".deb") and re.search(r"amd64|x86_64", n)), "")
        if not newer(rel["tag"], ver):
            return None
        i = item(pkg, ver, re.sub(r"^\D*", "", rel["tag"]), name=pkg, note=summary, url=rel["url"])
        i["download"] = deb
        if not deb:
            i["kind"], i["note"] = "manual", "no .deb in the release: download it from the link"
        return i

    with ThreadPoolExecutor(4) as ex:
        return [i for i in ex.map(one, local) if i]


# AppImages with no update information of their own whose publisher hosts an electron-builder
# feed (latest-linux.yml) instead: file name prefix -> the folder the feed and AppImage live in
APPIMAGE_FEEDS = {"FontBase-": "https://releases.fontba.se/linux/"}


def check_appimage_feed(f, base):
    """An AppImage updated from an electron-builder latest-linux.yml feed."""
    req = urllib.request.Request(base + "latest-linux.yml", headers={"User-Agent": "terminal-config-update-check"})
    with urllib.request.urlopen(req, timeout=20) as r:
        feed = r.read().decode()
    latest = re.search(r"^version:\s*['\"]?([^'\"\s]+)", feed, re.M)
    path = re.search(r"^path:\s*['\"]?([^'\"\s]+)", feed, re.M)
    sha = re.search(r"^sha512:\s*['\"]?([^'\"\s]+)", feed, re.M)
    cur = re.search(r"[-_]v?(\d+(?:\.\d+)+)", f.name)
    if not (latest and path and cur) or not newer(latest[1], cur[1]):
        return None
    i = item(f.name, cur[1], latest[1], name=f.name[:cur.start()], url=base, note=f"feed at {base}")
    i["download"], i["asset"] = base + path[1], path[1]
    i["sha512"] = sha[1] if sha else ""
    return i


def check_appimages(meta):
    """AppImages in ~/Applications, using the update information built into each one (or the
    publisher's electron-builder feed, for those in APPIMAGE_FEEDS)."""
    from fnmatch import fnmatch
    files = sorted((HOME / "Applications").glob("*.AppImage"))
    if not files:
        return None

    def one(f):
        base = next((url for prefix, url in APPIMAGE_FEEDS.items() if f.name.startswith(prefix)), None)
        if base:
            return check_appimage_feed(f, base)
        parts = run(str(f), "--appimage-updateinformation", timeout=20).strip().split("|")
        if parts[0] != "gh-releases-zsync" or len(parts) < 5:
            meta.setdefault("unchecked", []).append(f"{f.name} (no update information)")
            return None
        owner, repo, tag, pattern = parts[1:5]
        rel = github_release(f"{owner}/{repo}", tag)
        asset = next((n for n in rel["assets"] if fnmatch(n, pattern.removesuffix(".zsync"))), None)
        cur = re.search(r"[-_]v?(\d+(?:\.\d+)+)", f.name)
        new = re.search(r"[-_]v?(\d+(?:\.\d+)+)", asset or "")
        if not asset or not cur or not new or not newer(new[1], cur[1]):
            return None
        i = item(f.name, cur[1], new[1], name=f.name[:cur.start()], url=rel["url"],
                 note=f"{owner}/{repo} on GitHub")
        i["download"], i["asset"] = rel["assets"][asset], asset
        return i

    with ThreadPoolExecutor(8) as ex:
        return [i for i in ex.map(one, files) if i]


def check_gnome(meta):
    """GNOME Shell extensions installed from extensions.gnome.org (yours, symlinked from a
    project, are covered by "Your projects")."""
    if not has("gnome-shell"):
        return None
    from urllib.parse import quote
    shell = re.search(r"\d+", run("gnome-shell", "--version"))[0]
    # Extensions that one of your projects installs are covered by "Your projects"
    from_projects = {d.name for rel in discover_projects() if (HOME / rel).is_dir() for d in (HOME / rel).iterdir()}
    exts = []
    for meta_file in (HOME / ".local/share/gnome-shell/extensions").glob("*/metadata.json"):
        folder = meta_file.parent
        if folder.is_symlink() or folder.name in from_projects:
            continue
        try:
            m = json.loads(meta_file.read_text())
        except ValueError:
            m = {}
        if isinstance(m.get("version"), int) and m.get("uuid"):
            exts.append(m)
        else:
            meta.setdefault("unchecked", []).append(f"GNOME extension {folder.name} (no version number)")

    def one(m):
        try:
            info = get_json(f"https://extensions.gnome.org/extension-info/?uuid={quote(m['uuid'])}&shell_version={shell}")
        except urllib.error.HTTPError:
            meta.setdefault("unchecked", []).append(f"GNOME extension {m['uuid']} (not on extensions.gnome.org)")
            return None
        if info.get("version", 0) <= m["version"]:
            return None
        cur = m.get("version-name") or f"v{m['version']}"
        new = info.get("version_name") or f"v{info['version']}"
        kind = classify(cur, new) if m.get("version-name") and info.get("version_name") else "update"
        i = item(m["uuid"], cur, new, kind, name=info.get("name") or m.get("name", m["uuid"]),
                 note="takes effect after you log out and back in",
                 url="https://extensions.gnome.org" + info.get("link", ""))
        i["download"] = "https://extensions.gnome.org" + info.get("download_url", "")
        return i

    with ThreadPoolExecutor(8) as ex:
        return [i for i in ex.map(one, exts) if i]


def check_vicinae_ext(meta):
    """Extensions installed from the Vicinae store, by the store's last-updated date."""
    from datetime import datetime
    from urllib.parse import quote
    base = HOME / ".local/share/vicinae/extensions"
    dirs = sorted(base.glob("store.vicinae.*")) if base.is_dir() else []
    if not dirs:
        return None

    def one(d):
        name = d.name.removeprefix("store.vicinae.")
        found = get_json(f"https://api.vicinae.com/v1/store/list?query={quote(name)}").get("extensions", [])
        e = next((x for x in found if x["name"] == name), None)
        if not e:
            return None
        updated = datetime.fromisoformat(e["updatedAt"].replace("Z", "+00:00")).timestamp()
        installed = max(p.stat().st_mtime for p in (d, d / "package.json") if p.exists())
        if updated <= installed + 60:
            return None
        i = item(name, time.strftime("%Y-%m-%d", time.localtime(installed)), e["updatedAt"][:10], "update",
                 name=e.get("title", name), note=e.get("description", ""), url=e.get("sourceUrl", ""))
        i["download"] = e.get("downloadUrl", "")
        return i

    with ThreadPoolExecutor(8) as ex:
        return [i for i in ex.map(one, dirs) if i]


def check_pipx(meta):
    if not has("pipx"):
        return None
    items = []
    for name, venv in json.loads(run("pipx", "list", "--json") or "{}").get("venvs", {}).items():
        main = venv.get("metadata", {}).get("main_package", {})
        pkg, cur = main.get("package", name), main.get("package_version", "")
        latest = get_json(f"https://pypi.org/pypi/{pkg}/json")["info"]["version"]
        if newer(latest, cur):
            items.append(item(name, cur, latest, url=f"https://pypi.org/project/{pkg}/"))
    return items


def check_gh_ext(meta):
    if not has("gh"):
        return None
    items = []
    for line in run("gh", "extension", "list").splitlines():
        f = line.split("\t")
        if len(f) < 3:
            continue
        name, repo, ver = f[0].removeprefix("gh ").strip(), f[1].strip(), f[2].strip()
        if re.fullmatch(r"[0-9a-f]{7,40}", ver):  # script extension pinned to a commit
            head = run("git", "ls-remote", f"https://github.com/{repo}", "HEAD", timeout=30).split()
            if head and not head[0].startswith(ver):
                items.append(item(name, ver[:7], head[0][:7], "commits", url=f"https://github.com/{repo}"))
        else:
            rel = github_release(repo)
            if newer(rel["tag"], ver):
                items.append(item(name, ver, rel["tag"], url=rel["url"]))
    return items


# ---- your own projects

PROJECTS_CONF = HOME / ".config/updates/projects"
PROJECT_AREAS = ("dev", "makerx", "web", "training")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__", ".cache", ".pytest_cache"}


def project_commands():
    """{relative folder: build command} from ~/.config/updates/projects."""
    out = {}
    if PROJECTS_CONF.exists():
        for line in PROJECTS_CONF.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and len(line.split(None, 1)) == 2:
                path, cmd = line.split(None, 1)
                out[re.sub(r"^(~|\$HOME)/", "", path).rstrip("/")] = cmd
    return out


def discover_projects():
    """{relative project folder: what uses it}: project folders (~/dev/<name> etc.) that
    commands, GNOME extensions, autostart entries or ~/bin launchers point into."""
    found = {}
    area_re = re.compile(rf"^{re.escape(str(HOME))}/((?:{'|'.join(PROJECT_AREAS)})/[^/]+)")
    for folder in (".local/bin", ".local/share/gnome-shell/extensions", ".config/autostart",
                   ".local/share/applications"):
        for link in (HOME / folder).glob("*"):
            if link.is_symlink():
                m = area_re.match(os.path.realpath(link)) or area_re.match(os.readlink(link))
                if m:
                    found.setdefault(m[1], f"~/{folder}/{link.name}")
    for script in (HOME / "bin").glob("*"):
        if script.is_file():
            try:
                text = script.read_text(errors="ignore")
            except OSError:
                continue
            for m in re.finditer(rf"(?:\$HOME|~|{re.escape(str(HOME))})/((?:{'|'.join(PROJECT_AREAS)})/[\w.-]+)", text):
                found.setdefault(m[1], f"~/bin/{script.name}")
    return found


def stamp_file(rel):
    return STATE / "builds" / rel.replace("/", "%")


def changed_files(root, since):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            try:
                if os.lstat(os.path.join(dirpath, f)).st_mtime > since:
                    n += 1
            except OSError:
                pass
    return n


def check_projects(meta):
    commands = project_commands()
    used_by = discover_projects()
    rels = sorted(set(commands) | set(used_by))
    if not rels:
        return None

    def one(rel):
        root = HOME / rel
        if not root.is_dir():
            meta.setdefault("missing", []).append(f"~/{rel} (used by {used_by.get(rel, PROJECTS_CONF)})")
            return None
        stamp = stamp_file(rel)
        if not stamp.exists():  # first time: assume what's installed is current
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.touch()
        built = stamp.stat().st_mtime
        changed = changed_files(root, built)
        behind = 0
        if (root / ".git").exists() and run("git", "-C", str(root), "rev-parse", "--abbrev-ref", "@{u}").strip():
            url = run("git", "-C", str(root), "remote", "get-url", "origin").strip()
            behind = git_behind(root, url, upstream_branch(root, "HEAD"))[0]
        if not changed and not behind:
            return None
        why = []
        if behind:
            why.append(f"{behind} new commit{'s' * (behind != 1)} upstream")
        if changed:
            why.append(f"{changed} file{'s' * (changed != 1)} changed since the last build")
        cmd = commands.get(rel)
        i = item(rel, time.strftime("%Y-%m-%d", time.localtime(built)), "now", "build", name=rel.split("/")[-1],
                 note=" · ".join(why) + ("" if cmd else f" · no build command: add one to ~/.config/updates/projects"))
        if not cmd:
            i["kind"] = "manual"
        return i

    with ThreadPoolExecutor(4) as ex:
        return [i for i in ex.map(one, rels) if i]


CHECKS = {"release": check_release, "apt": check_apt, "debs": check_debs, "snap": check_snap,
          "flatpak": check_flatpak, "appimage": check_appimages, "firmware": check_firmware,
          "gnome": check_gnome, "vicinae": check_vicinae_ext, "brew": check_brew, "npm": check_npm,
          "pip": check_pip, "pipx": check_pipx, "node": check_node, "gh": check_gh_ext,
          "shell": check_shell, "projects": check_projects, "tools": check_tools}


# ---------------------------------------------------------------- check / save

def clear_lines(n):
    """Wipe the last n lines this printed to stderr and leave the cursor where they started."""
    if n:
        print("\r" + ("\033[1A" * (n - 1)) + "\033[J", end="", file=sys.stderr, flush=True)


def draw_checklist(pending, sources, drawn):
    """Every source as a checklist (✓ done, ✗ failed, ◌ still checking), wrapped to the terminal
    width and redrawn over the last one. Returns how many lines it took."""
    width = shutil.get_terminal_size((100, 20)).columns
    tokens = []
    for k in CHECKS:
        label = SOURCES[k][0]
        if k in pending:
            tokens.append((f"◌ {label}", "2"))
        elif sources.get(k, {}).get("error"):
            tokens.append((f"✗ {label}", "31"))
        else:
            n = len(sources.get(k, {}).get("items", []))
            tokens.append((f"✓ {label}" + (f" ({n})" if n else ""), "32" if n else "2;32"))
    done = len(CHECKS) - len(pending)
    lines, line, used = [], f"Checking for updates {done}/{len(CHECKS)}  ", 0
    used = len(line)
    for text, code in tokens:
        if used + len(text) + 3 > width and used:
            lines.append(line)
            line, used = "  ", 2
        line += f"\033[{code}m{text}\033[0m   "
        used += len(text) + 3
    lines.append(line)
    clear_lines(drawn)
    print("\n".join(lines), end="", file=sys.stderr, flush=True)
    return len(lines)


def check(quiet):
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if quiet:
            return None  # a check is already running
        print("Another update check is running, waiting for it...", file=sys.stderr)
        fcntl.flock(lock, fcntl.LOCK_EX)

    meta, sources = {}, {}
    progress = not quiet and sys.stderr.isatty()
    drawn = 0  # lines the checklist took up last time, so it can be redrawn in place
    if progress:
        print("\033[?25l", end="", file=sys.stderr)  # hide the cursor while it redraws
        drawn = draw_checklist(set(CHECKS), sources, 0)
    with ThreadPoolExecutor(len(CHECKS)) as ex:
        futures = {ex.submit(fn, meta): key for key, fn in CHECKS.items()}
        pending = set(CHECKS)
        for fut in as_completed(futures):
            key = futures[fut]
            pending.discard(key)
            try:
                res = fut.result()
                if res is not None:
                    sources[key] = {"items": res}
            except Exception as e:  # one broken source shouldn't hide the rest
                sources[key] = {"items": [], "error": str(e) or type(e).__name__}
            if progress:
                drawn = draw_checklist(pending, sources, drawn)
    if progress:
        clear_lines(drawn)
        print("\033[?25h", end="", file=sys.stderr, flush=True)

    data = {"checked": time.time(), "meta": meta, "sources": sources}
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(CACHE)
    # Phased updates aren't counted: there's nothing to do about them until apt offers them
    items = [i for s in sources.values() for i in s["items"] if i["kind"] != "phased"]
    SUMMARY.write_text(f"{int(data['checked'])} {len(items)} "
                       f"{sum(i['kind'] == 'security' for i in items)} {sum(i['kind'] == 'major' for i in items)}\n")
    return data


def load():
    try:
        return json.loads(CACHE.read_text())
    except (OSError, ValueError):
        sys.exit("No saved update check yet: run `outdated`")


# ---------------------------------------------------------------- output

COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def c(code, text):
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def fit(text, width, middle=False):
    """Shorten text to width with an ellipsis. middle=True keeps both ends, which suits
    versions: the start has the version number, the end the packaging revision."""
    if len(text) <= width:
        return text
    if middle:
        head = width // 2
        return text[:head] + "…" + text[-(width - head - 1):]
    return text[:width - 1] + "…"


def icon(key):
    return c(SOURCES[key][2], SOURCES[key][1])


def groups(data):
    """[(kind, [items])] in KINDS order; each item gets its source under "src"."""
    out = {k: [] for k in KINDS}
    for key in SOURCES:
        for i in data["sources"].get(key, {}).get("items", []):
            out[i["kind"]].append(dict(i, src=key))
    order = list(SOURCES)
    return [(k, sorted(v, key=lambda i: (order.index(i["src"]), i["name"].lower())))
            for k, v in out.items() if v]


def legend(data):
    used = [k for k in SOURCES if data["sources"].get(k, {}).get("items")]
    return "   ".join(icon(k) + " " + c("2", SOURCES[k][0]) for k in used)


def table(data):
    width = shutil.get_terminal_size((100, 20)).columns
    sources, meta = data["sources"], data.get("meta", {})
    total = sum(len(s["items"]) for s in sources.values())
    when = [f"checked {ago(time.time() - data['checked'])}"]
    if "apt_lists_age" in meta:
        when.append(f"apt lists refreshed {ago(meta['apt_lists_age'])}")
    print(c("1", f"{total} update{'s' * (total != 1)} available" if total else "Everything is up to date")
          + c("2", "  · " + " · ".join(when)))
    if "reboot" in meta:
        print(c("1;33", "Restart needed") + c("2", " to finish earlier updates" +
                                              (f" ({', '.join(meta['reboot'][:4])})" if meta["reboot"] else "")))

    for kind, items in groups(data):
        code, title, means = KINDS[kind]
        print()
        print(c(code, title) + c("2", f"  {len(items)} · {means}"))
        nw = min(max(len(i["name"]) for i in items), 28)
        cw = min(max(len(i["current"]) for i in items), 16)
        lw = min(max(len(i["latest"]) for i in items), 16)
        room = width - (2 + 2 + nw + 2 + cw + 3 + lw + 2)
        for i in items:
            note = i["note"] or i["url"]
            print("  " + icon(i["src"]) + " " + f"{fit(i['name'], nw):<{nw}}" + "  "
                  + c("2", f"{fit(i['current'], cw, True):>{cw}}") + c("2", " → ") + f"{fit(i['latest'], lw, True):<{lw}}"
                  + "  " + c("2", fit(note, room) if room > 3 else ""))

    ok = [icon(k) + " " + SOURCES[k][0] for k, s in sources.items() if not s["items"] and "error" not in s]
    bad = [f"{icon(k)} {SOURCES[k][0]} ({fit(s['error'], 60)})" for k, s in sources.items() if "error" in s]
    print()
    if total:
        print(legend(data))
    if ok:
        print(c("32", "✓ Up to date: ") + "  ".join(ok))
    if bad:
        print(c("33", "! Couldn't check: ") + "; ".join(bad))
    if meta.get("missing"):
        print(c("33", "! Missing project folders: ") + "; ".join(sorted(meta["missing"])))
    if meta.get("untracked"):
        print(c("33", "! Not tracked: ") + ", ".join(meta["untracked"])
              + c("2", " (installed by hand: add them to Other tools in functions/updates/check_updates.py)"))
    if meta.get("unchecked"):
        print(c("2", "Not checked: " + "; ".join(sorted(meta["unchecked"]))))
    if meta.get("self_updating"):
        print(c("2", "Update themselves: " + ", ".join(sorted(meta["self_updating"]))))
    if total:
        print(c("2", "Pick what to install with ") + "outdated -u" + c("2", ", or run ") + "update"
              + c("2", " for everything."))


def pick_rows(data):
    """The picker's rows, in order: ("section", kind, text) headings and (source, id, text) items."""
    rows = []
    for kind, items in groups(data):
        if kind in ("manual", "release", "phased"):  # not installable from here
            continue
        code, title, means = KINDS[kind]
        rows.append(("section", kind, c(code, f"▸ {title}") + c("2", f"  {len(items)} · {means}")))
        for i in items:
            name = fit(i["name"], 30)
            rows.append((i["src"], i["id"], f"  {icon(i['src'])} {name:<30} " + c("2", fit(i["current"], 20, True))
                         + " → " + fit(i["latest"], 20, True) + "  " + c("2", fit(i["note"], 60))))
    return rows


def pick(data):
    for row in pick_rows(data):
        print("\t".join(row))


def toggle(data, current, selected):
    """fzf actions for Space (and Tab): on a section heading, tick every item in it (or untick them all
    if they're already ticked); anywhere else, toggle that row as usual."""
    rows = pick_rows(data)
    if os.environ.get("FZF_QUERY") or not 0 <= current < len(rows) or rows[current][0] != "section":
        print("toggle+down")
        return
    end = next((n for n in range(current + 1, len(rows)) if rows[n][0] == "section"), len(rows))
    members = range(current, end)
    action = "deselect" if all(n in selected for n in members if n != current) else "select"
    print("+".join([f"pos({n + 1})+{action}" for n in members] + [f"pos({current + 1})"]))


def show(data, key, id):
    if key == "section":
        code, title, means = KINDS[id]
        items = dict(groups(data)).get(id, [])
        print(c(code, title) + c("2", f"  {len(items)} updates"))
        print(means)
        print(c("2", "Space on this heading ticks or unticks the whole section"))
        return
    for i in data["sources"].get(key, {}).get("items", []):
        if i["id"] == id:
            code, title, _ = KINDS[i["kind"]]
            label, _, _, how = SOURCES[key]
            print(icon(key) + " " + c("1", i["name"]) + c("2", f"  {label}") + f"  {i['current']} → {i['latest']}  "
                  + c(code, title))
            for line in (i["note"], i["url"], c("2", f"installs with: {how}")):
                if line:
                    print(line)


# ---------------------------------------------------------------- installing

def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "terminal-config-updater"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def say(msg):
    print(c("2", f"  {msg}"), flush=True)


def sh(*cmd, cwd=None):
    """Run a command in the foreground (so it can ask for a password); raise if it fails."""
    if subprocess.run(cmd, cwd=cwd).returncode:
        raise RuntimeError(f"{' '.join(cmd[:3])} failed")


def install_appimage(i):
    apps = HOME / "Applications"
    old, new = apps / i["id"], apps / i["asset"]
    part = new.with_name(new.name + ".part")
    say(f"downloading {new.name}")
    download(i["download"], part)
    if i.get("sha512"):
        import base64, hashlib
        h = hashlib.sha512()
        with open(part, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if base64.b64encode(h.digest()).decode() != i["sha512"]:
            part.unlink()
            raise RuntimeError("the download doesn't match the feed's checksum")
    part.chmod(0o755)
    part.replace(new)
    # Point menu entries, autostart entries and command links at the new file
    for folder in (HOME / ".local/share/applications", HOME / ".config/autostart"):
        for desktop in folder.glob("*.desktop"):
            if not desktop.is_symlink():
                text = desktop.read_text(errors="ignore")
                if str(old) in text:
                    desktop.write_text(text.replace(str(old), str(new)))
                    say(f"updated {desktop.name}")
    for link in (HOME / ".local/bin").glob("*"):
        if link.is_symlink() and os.readlink(link) == str(old):
            link.unlink()
            link.symlink_to(new)
            say(f"relinked ~/.local/bin/{link.name}")
    # The ArtCraft launcher keeps its own list of installed apps: keep it in step, so it
    # doesn't think the app went missing (or offer the update again)
    manifest = HOME / ".local/share/artcraft-launcher/installed.json"
    if manifest.exists():
        data = json.loads(manifest.read_text())
        for app in data.get("apps", {}).values():
            if app.get("path") == str(old):
                app.update(path=str(new), version=i["latest"], installed_at=int(time.time()))
                manifest.write_text(json.dumps(data, indent=2))
                say("updated the ArtCraft launcher's list")
    if old != new and old.exists():
        old.unlink()


def install_fonts(i):
    dest = HOME / ".local/share/fonts/monaspace"
    with tempfile.TemporaryDirectory() as tmp:
        for url in i["downloads"]:
            z = Path(tmp) / url.rsplit("/", 1)[-1]
            say(f"downloading {z.name}")
            download(url, z)
            with zipfile.ZipFile(z) as zf:
                for name in zf.namelist():
                    if name.lower().endswith((".otf", ".ttf")):
                        (dest / Path(name).name).write_bytes(zf.read(name))
    sh("fc-cache", "-f", str(dest))


def install_deb(i):
    with tempfile.TemporaryDirectory() as tmp:
        deb = Path(tmp) / i["download"].rsplit("/", 1)[-1]
        say(f"downloading {deb.name}")
        download(i["download"], deb)
        os.chmod(tmp, 0o755)  # so apt's sandbox user can read it
        sh("sudo", "apt", "install", "-y", str(deb))


def install_gnome(i):
    with tempfile.TemporaryDirectory() as tmp:
        z = Path(tmp) / "extension.zip"
        download(i["download"], z)
        sh("gnome-extensions", "install", "--force", str(z))
    say("installed: it takes effect after you log out and back in")


def install_vicinae_ext(i):
    dest = HOME / ".local/share/vicinae/extensions" / f"store.vicinae.{i['id']}"
    with tempfile.TemporaryDirectory() as tmp:
        z = Path(tmp) / "extension.zip"
        download(i["download"], z)
        zipfile.ZipFile(z).extractall(Path(tmp) / "x")
        src = Path(tmp) / "x" / i["id"]
        if not (src / "package.json").exists():
            raise RuntimeError("unexpected download (no package.json)")
        old = dest.with_name(dest.name + ".old")
        shutil.rmtree(old, ignore_errors=True)
        dest.rename(old)
        shutil.move(str(src), str(dest))
        shutil.rmtree(old)
    subprocess.run(["systemctl", "--user", "try-restart", "vicinae.service"])


def install_vicinae(i):
    """vicinae lives in /usr/local/lib/vicinae as an unpacked AppImage (linked from
    /usr/local/bin/vicinae): unpack the new AppImage and swap the folder over."""
    if not i.get("download"):
        raise RuntimeError("no AppImage in the release")
    with tempfile.TemporaryDirectory() as tmp:
        app = Path(tmp) / "Vicinae.AppImage"
        say("downloading the vicinae AppImage")
        download(i["download"], app)
        app.chmod(0o755)
        subprocess.run([str(app), "--appimage-extract"], cwd=tmp, capture_output=True)
        root = Path(tmp) / "squashfs-root"
        if not (root / "usr/bin/vicinae").exists():
            raise RuntimeError("the AppImage didn't unpack as expected")
        os.chmod(tmp, 0o755)
        # The unpacked AppImage is private (drwx------), and cp -a keeps that, so open it up
        # for everyone to read and run. Only drop the old version once the new one runs.
        sh("sudo", "sh", "-c", f"""set -e
            rm -rf /usr/local/lib/vicinae.new /usr/local/lib/vicinae.old
            cp -a '{root}' /usr/local/lib/vicinae.new
            chown -R root:root /usr/local/lib/vicinae.new
            chmod -R u+rwX,go+rX,go-w /usr/local/lib/vicinae.new
            if [ -e /usr/local/lib/vicinae ]; then mv /usr/local/lib/vicinae /usr/local/lib/vicinae.old; fi
            mv /usr/local/lib/vicinae.new /usr/local/lib/vicinae
            ln -sfn /usr/local/lib/vicinae/usr/bin/vicinae /usr/local/bin/vicinae""")
        try:
            works = subprocess.run(["/usr/local/bin/vicinae", "version"], capture_output=True,
                                   timeout=20).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            works = False
        if not works:
            sh("sudo", "sh", "-c", """set -e
                if [ -e /usr/local/lib/vicinae.old ]; then
                    rm -rf /usr/local/lib/vicinae
                    mv /usr/local/lib/vicinae.old /usr/local/lib/vicinae
                fi""")
            raise RuntimeError("the new vicinae didn't run, so the old version was put back")
        sh("sudo", "rm", "-rf", "/usr/local/lib/vicinae.old")
    subprocess.run(["systemctl", "--user", "try-restart", "vicinae.service"])
    say(run("vicinae", "version").strip().splitlines()[0])


def install_project(i):
    rel = i["id"]
    root, cmd = HOME / rel, project_commands().get(rel)
    if not cmd:
        raise RuntimeError(f"no build command for {rel} in ~/.config/updates/projects")
    if (root / ".git").exists() and run("git", "-C", str(root), "rev-parse", "--abbrev-ref", "@{u}").strip():
        sh("git", "-C", str(root), "pull", "--ff-only")
    say(f"running: {cmd}")
    sh("bash", "-c", cmd, cwd=root)
    stamp = stamp_file(rel)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()


INSTALLERS = {"appimage": install_appimage, "debs": install_deb, "gnome": install_gnome,
              "vicinae": install_vicinae_ext, "projects": install_project}


def install(data, src, ids):
    """Install the saved updates for these ids (or "all") of one source. Returns how many failed."""
    items = data["sources"].get(src, {}).get("items", [])
    chosen = [i for i in items if ("all" in ids or i["id"] in ids) and i["kind"] not in ("manual", "release", "phased")]
    tool_installers = {"vicinae": install_vicinae, "monaspace": install_fonts}
    if src == "tools":
        chosen = [i for i in chosen if i["id"] in tool_installers]
    if not chosen:
        print(c("2", "  nothing to install"))
    failed = 0
    for i in chosen:
        print(c("1", f"→ {i['name']}") + c("2", f"  {i['current']} → {i['latest']}"), flush=True)
        try:
            (tool_installers[i["id"]] if src == "tools" else INSTALLERS[src])(i)
        except Exception as e:
            print(c("31", f"  failed: {e}"))
            failed += 1
    return failed


def main(argv):
    global COLOR
    cmd = argv[0] if argv else "check"
    if cmd in ("pick", "show", "toggle"):  # read by fzf, which shows colours itself
        COLOR = "NO_COLOR" not in os.environ
    if cmd == "check":
        data = check("--quiet" in argv)
        if data and "--quiet" not in argv:
            table(data)
    elif cmd == "table":
        table(load())
    elif cmd == "pick":
        pick(load())
    elif cmd == "show" and len(argv) == 3:
        show(load(), argv[1], argv[2])
    elif cmd == "install" and len(argv) >= 3:
        sys.exit(1 if install(load(), argv[1], argv[2:]) else 0)
    elif cmd == "toggle" and len(argv) >= 2:
        toggle(load(), int(argv[1]), {int(n) for n in argv[2:] if n.isdigit()})
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
