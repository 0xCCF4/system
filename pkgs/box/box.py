#!/usr/bin/env python3
"""box: run a coding agent in a bubblewrap sandbox.

    box                    pi
    box --claude           claude
    box --pi --claude      pi, with claude in the box too
    box --claude --pi      claude, with pi in the box too

The first agent flag picks the agent that starts (pi without one). A second one puts
the other agent in the box as well: its state is mounted and its binary is on PATH,
so the first agent can launch it. The agents are the ones of this package (--local:
the ones from PATH).

--cmd CMD replaces the program that runs. CMD is split like a shell would
(--cmd 'npx claude'). The rest stays: the state of the agents and the arguments
after the options. The note goes out too, unless CMD runs the agent itself, because
the flag that carries it belongs to the agent: `box --claude --cmd /bin/sh` gets a
shell and no note. Without --local the bundled agents come first in PATH, so
`box --cmd bash` gets pi too.

Writable: the current directory, the scratchpad of this project, the state of the
agents (pi: ~/.pi, claude: ~/.claude and ~/.claude.json) and the paths of --rw.
A --rw or --ro spec is PATH, or SRC:DEST to put the path somewhere else in the box:
`box --rw /srv/models:/models` mounts the host folder /srv/models at /models, and
`box --ro ../data:/data` does the same read-only from a relative path. bwrap creates
DEST when it does not exist. A moved path is bound after the workspace and the state,
so a DEST inside them is not hidden.
The rest of $HOME is an empty directory that the box creates and deletes: writable,
hidden and short-lived. It has to be writable, because an agent that saves its
configuration atomically writes a lock and a temporary file beside the configuration
file, and a read-only home fails that save. With --no-home the box binds nothing
from it. Read-only: /nix, /usr, /etc, /lib and /lib64 (where NixOS puts the ELF
loader for foreign binaries), the system profile, the munge socket of slurm
(/run/munge, skipped with --no-slurm) and, with network, /run/systemd/resolve (the
target of /etc/resolv.conf).

/dev is the minimal one of bubblewrap (null, zero, random, tty, pts, ...). --dev-bind PATH
binds a device of the host into it as it is, e.g. `--dev-bind /dev/kvm` for a VM in the
box. Its permissions on the host still apply.

/tmp and $HOME are fresh directories under /tmp/box on the host, and the box deletes
them when it exits. With --tmpfs, they stay in memory instead. The network is shared,
unless --no-net.

With --tmp, the workspace is a fresh empty directory (like mktemp) instead of the
current directory. The box deletes it when it exits, so a temporary session leaves
nothing behind but the state of the agents. Relative --rw, --ro and --dev-bind paths
still resolve against the directory that box was started in, which stays out of the
box. The scratchpad is the one of that directory as well: the box creates no state for
the temporary path.

With --ssh the box has an ssh directory of its own: ~/.ssh in the box is
~/.ssh/box on the host, read-write and persistent. Keys that an agent makes there
outlive the box, and the keys and the agent of the host stay out. The box also gets
an empty /etc/ssh: ssh refuses a system config that the user namespace re-owns, and
the sshd material of the host has no business in the box. --ssh needs the state of
$HOME, so --no-home refuses it.

With --desktop, programs in the box can open windows on the Wayland desktop. The box
gets the compositor socket in a runtime directory of its own (WAYLAND_DISPLAY,
XDG_RUNTIME_DIR), the GPU (/dev/dri, /run/opengl-driver and the parts of /sys that
Mesa reads) and variables that make GTK, Qt, SDL, Firefox and Electron use Wayland.
It gets no X11 and no D-Bus: an X client can read and type into every other window,
and the session bus can start programs on the host (systemd --user), so either one
would undo the box. Without D-Bus there are no portals: xdg-open and file choosers of
the host do not work. A Wayland client can still read the clipboard while it has
focus, and a compositor that offers privileged protocols to every client (wlroots
screen capture, virtual keyboard: Hyprland does, unless its permission system
restricts them) lets it see the screen or type into other windows.

AGENT_SANDBOX=1, AGENT_SANDBOX_SCRATCHPAD and AGENT_SANDBOX_NETWORK tell an agent
inside about the box (the sandbox extension of the /pi package reads them).
AGENT_SANDBOX_SCRATCHPAD is absent with --no-home. AGENT_SANDBOX_DESKTOP=wayland
marks --desktop.

The four @...@ names are substituted at build time (see default.nix). Tests pass
their own values, so the module also runs from a checkout.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

# Substituted at build time.
BWRAP = "@bwrap@"
BUNDLED_PI = "@bundledPi@"
BUNDLED_CLAUDE = "@bundledClaude@"
SHELL = "@shell@"

# The binary of this package for each agent: box runs these without --local, whatever
# `pi` or `claude` means on the host.
BUNDLED: dict[str, str] = {"pi": BUNDLED_PI, "claude": BUNDLED_CLAUDE}

ENV_MARKER = "AGENT_SANDBOX"
ENV_SCRATCHPAD = "AGENT_SANDBOX_SCRATCHPAD"
ENV_NETWORK = "AGENT_SANDBOX_NETWORK"
# --ssh: where the box keeps its own ssh directory on the host, under $HOME.
SSH_DIR = ".ssh/box"

# Read-only paths of the host, mounted when they exist. /lib and /lib64 hold the ELF
# loader that NixOS puts there for foreign binaries (nix-ld, through environment.ldso):
# without them an installer that drops a glibc binary in $HOME cannot exec it.
SYSTEM_RO_BINDS = ("/usr", "/etc", "/lib", "/lib64", "/nix", "/run/current-system/sw")
# Read-only paths the network needs, mounted when they exist and the box has network.
# /etc/resolv.conf is a symlink into /run/systemd/resolve with systemd-resolved
# (stub-resolv.conf: nameserver 127.0.0.53, reachable through the shared network).
NET_RO_BINDS = ("/run/systemd/resolve",)
# The slurm client authenticates with munge, whose socket lives in /run/munge. The box
# mounts it read-only when the host has one, so srun and squeue reach the controller.
# --no-slurm keeps it out.
MUNGE_RO_BIND = "/run/munge"
# --desktop: what a Wayland client needs besides its socket, mounted when it exists.
# The NixOS graphics drivers, and the parts of /sys through which Mesa finds the GPU
# (without them it falls back to software rendering).
DESKTOP_RO_BINDS = (
    "/run/opengl-driver",
    "/run/opengl-driver-32",
    "/sys/dev",
    "/sys/devices",
    "/sys/bus",
    "/sys/class",
)
# --desktop: the render nodes of the GPU
DESKTOP_DEV_BINDS = ("/dev/dri",)
# --desktop: host variables that style the windows, passed in when set
DESKTOP_PASSTHROUGH_ENV = (
    "XDG_DATA_DIRS",  # icons, themes and GSettings schemas
    "XCURSOR_THEME",
    "XCURSOR_SIZE",
    "XCURSOR_PATH",
    "GTK_THEME",
    "QT_QPA_PLATFORMTHEME",
)
# --desktop: toolkits use Wayland, not X11. The box has no X server, so a toolkit that
# fell back to X11 would just fail.
DESKTOP_ENV = (
    ("XDG_SESSION_TYPE", "wayland"),
    ("GDK_BACKEND", "wayland"),
    ("QT_QPA_PLATFORM", "wayland"),
    ("SDL_VIDEODRIVER", "wayland"),
    ("CLUTTER_BACKEND", "wayland"),
    ("MOZ_ENABLE_WAYLAND", "1"),
    ("NIXOS_OZONE_WL", "1"),  # NixOS' Electron and Chromium wrappers
    ("ELECTRON_OZONE_PLATFORM_HINT", "wayland"),
    ("_JAVA_AWT_WM_NONREPARENTING", "1"),
)
ENV_DESKTOP = "AGENT_SANDBOX_DESKTOP"
# Host variables that go in without --env (LOCALE_ARCHIVE: NixOS' glibc finds the
# locales only through it). TERM has a default of its own.
PASSTHROUGH_ENV = (
    "COLORTERM",
    "LANG",
    "LC_ALL",
    "LOCALE_ARCHIVE",
    "TZ",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
)

VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The host directory of /tmp inside one box, removed when the box exits.
TMP_ROOT = "/tmp/box"


class BoxError(Exception):
    """A refusal or a wrong use of the launcher: printed as `<prog>: <text>`, exit 1."""


class BoxAction(argparse.Action):
    """A flag of the launcher. It also says what the shells complete after it.

    An agent flag (--pi, --claude) appends its agent to `agents`, so the order of the
    flags survives the parse: the first one starts.
    """

    def __init__(self, option_strings, dest, complete="", agent="", **kwargs):
        super().__init__(option_strings, dest, **kwargs)
        self.complete = complete
        self.agent = agent

    def __call__(self, parser, namespace, values, option_string=None):
        if self.agent:
            agents = list(getattr(namespace, "agents", None) or [])
            agents.append(self.agent)
            setattr(namespace, "agents", agents)
            return
        if self.nargs == 0:
            setattr(namespace, self.dest, True)
            return
        items = list(getattr(namespace, self.dest, None) or [])
        items.append(values)
        setattr(namespace, self.dest, items)


# --------------------------------------------------------------------------- flags


@dataclass(frozen=True)
class Flag:
    """One option of the interface, from the parser to the completions."""

    name: str
    help: str
    value: str = ""  # the metavar when the flag takes an argument
    complete: str = ""  # "path", "env" or "command": what the shell completions offer
    agent: str = ""  # an agent flag: the agent it picks (first flag starts, later ones join)

    @property
    def dest(self) -> str:
        return self.name.replace("-", "_")


FLAGS: tuple[Flag, ...] = (
    Flag(
        "pi",
        "pi: the first agent flag starts its agent (default: pi), a second one adds it to the box",
        agent="pi",
    ),
    Flag(
        "claude",
        "claude: the first agent flag starts its agent, a second one adds it to the box",
        agent="claude",
    ),
    Flag("local", "run the agents from PATH, not the ones of this package"),
    Flag(
        "tmp",
        "workspace: a fresh temporary directory (like mktemp), deleted when the box exits",
    ),
    Flag(
        "cmd",
        "run CMD instead of the program of the agent; state and arguments stay",
        value="CMD",
        complete="command",
    ),
    Flag(
        "rw",
        "also make PATH writable in the box, or SRC:DEST to put it elsewhere (repeatable)",
        value="PATH",
        complete="path",
    ),
    Flag(
        "ro",
        "make PATH readable in the box, or SRC:DEST to put it elsewhere (repeatable)",
        value="PATH",
        complete="path",
    ),
    Flag(
        "dev-bind",
        "bind the device PATH into the box, e.g. /dev/kvm (repeatable)",
        value="PATH",
        complete="path",
    ),
    Flag(
        "env",
        "pass the host variable VAR into the box (repeatable)",
        value="VAR",
        complete="env",
    ),
    Flag("no-home", "empty home directory: no state, no scratchpad"),
    Flag("no-net", "no network in the box"),
    Flag("no-slurm", "do not mount the munge socket of slurm (/run/munge)"),
    Flag("ssh", "give the box its own ~/.ssh, kept on the host as ~/.ssh/box"),
    Flag("tmpfs", "keep /tmp and $HOME in memory, not on disk under /tmp/box"),
    Flag(
        "desktop",
        "let programs open windows on the Wayland desktop (socket and GPU; no X11, no D-Bus)",
    ),
    Flag("print", "print the bubblewrap command line and exit"),
)


# -------------------------------------------------------------------------- agents


@dataclass(frozen=True)
class Agent:
    """What the launcher has to know about one agent, and nothing else."""

    name: str
    state_dirs: tuple[str, ...] = ()  # under $HOME: created and bound rw
    state_files: tuple[str, ...] = ()  # under $HOME: created when missing, bound rw
    command: tuple[str, ...] = ()  # from PATH inside the box (--local)
    note: str = ""  # notes/<name>.txt, appended when the command runs the agent
    note_no_home: str = ""  # the variant for --no-home
    note_flag: str = ""  # the flag the agent takes the note with
    session_dir_env: str = ""  # the variable that moves the session folder into the workspace
    env: tuple[tuple[str, str], ...] = ()  # fixed variables for the agent inside the box
    companions: tuple[str, ...] = ()  # the other agents in the box, also on PATH


AGENTS: dict[str, Agent] = {
    "pi": Agent(
        name="pi",
        state_dirs=(".pi",),
        command=("pi",),
        session_dir_env="PI_CODING_AGENT_SESSION_DIR",
        env=(("PI_TELEMETRY", "0"),),  # no install or update telemetry, no attribution headers
    ),
    "claude": Agent(
        name="claude",
        state_dirs=(".claude",),
        state_files=(".claude.json",),
        command=("claude",),
        note="claude.txt",
        note_no_home="claude-no-home.txt",
        note_flag="--append-system-prompt",
    ),
}

# The agent that starts without an agent flag.
DEFAULT_AGENT = "pi"

SUMMARY = (
    "Run a coding agent in a bubblewrap sandbox: pi by default. The first agent flag "
    "picks the agent that starts, a second one puts the other agent in the box too "
    "(its state mounted, its binary on PATH), so the first can launch it."
)


def unique(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def combined(names: Sequence[str]) -> Agent:
    """The agent that starts (the first name), with the state and setup of all of them.

    The command, the note and the bundled binary stay those of the first agent. The
    state paths, the fixed variables and the session folder come from every agent, so
    the others find their state and settings when the first one launches them. One
    name gives that agent unchanged.
    """
    agents = [AGENTS[name] for name in unique(names)]
    first = agents[0]
    return dataclasses.replace(
        first,
        state_dirs=unique([d for a in agents for d in a.state_dirs]),
        state_files=unique([f for a in agents for f in a.state_files]),
        # the first agent wins a variable that two of them set
        env=tuple(dict((k, v) for a in reversed(agents) for k, v in a.env).items()),
        session_dir_env=next((a.session_dir_env for a in agents if a.session_dir_env), ""),
        companions=tuple(a.name for a in agents[1:]),
    )


# ------------------------------------------------------------------------- the plan


@dataclass(frozen=True)
class Options:
    """What the user asked for."""

    rw: tuple[str, ...] = ()
    ro: tuple[str, ...] = ()
    dev_bind: tuple[str, ...] = ()  # --dev-bind: devices of the host
    pass_env: tuple[str, ...] = ()
    network: str = "host"
    no_slurm: bool = False  # --no-slurm: no munge socket of slurm in the box
    no_home: bool = False
    ssh: bool = False  # --ssh: the box keeps its own ~/.ssh on the host
    tmp: bool = False  # --tmp: the workspace is a fresh temporary directory
    tmpfs: bool = False
    desktop: bool = False  # --desktop: the Wayland socket and the GPU
    print_only: bool = False
    local: bool = False  # --local: the agents from PATH, not the bundled ones
    agents: tuple[str, ...] = ()  # the agent flags in order: the first one starts
    cmd: tuple[str, ...] = ()  # --cmd, split: replaces the program
    command: tuple[str, ...] = ()


@dataclass(frozen=True)
class Box:
    """The facts of one run, resolved from the options and the environment."""

    home: str
    user: str
    cwd: str  # the workspace: the current directory, or the temporary one of --tmp
    origin: str  # the directory box was started in: relative paths and the scratchpad
    project: str
    state: str | None
    scratchpad: str | None
    cache: str | None
    network: str
    temp: str | None = None


def encode_project(cwd: str) -> str:
    """The project directory as the one path component that names its scratchpad.

    "/" has no path component, so it would name the state directory itself. It becomes
    "root" instead, so that a box started from / keeps a scratchpad of its own.
    """
    return cwd.removeprefix("/").replace("/", "-").replace(":", "-") or "root"


def absolute(path: str, cwd: str) -> str:
    """A path as an absolute path, relative ones resolved against the directory `cwd`."""
    return path if path.startswith("/") else f"{cwd}/{path}"


def bind_pair(spec: str, cwd: str) -> tuple[str, str]:
    """The source and the destination of one --rw or --ro spec: PATH or PATH:DEST.

    Without a colon the path keeps its own place in the box, so source and destination
    are the same. Relative paths resolve against `cwd`, the directory box was started
    in. A colon with nothing after it is an error, because bwrap would take an empty
    destination.
    """
    source, colon, dest = spec.partition(":")
    if not colon:
        return absolute(source, cwd), absolute(source, cwd)
    if not source or not dest:
        raise BoxError(f"a bind needs both paths, SRC:DEST: {spec}")
    return absolute(source, cwd), absolute(dest, cwd)


def resolve(options: Options, environ: Mapping[str, str], cwd: str | None = None) -> Box:
    """Turn the options and the host environment into the facts of the box."""
    home = environ.get("HOME", "")
    if not home:
        raise BoxError("HOME is not set")
    user = environ.get("USER") or environ.get("LOGNAME") or ""
    if not user:
        raise BoxError("USER is not set")
    cwd = cwd or os.getcwd()
    project = encode_project(cwd)
    if options.no_home:
        state = scratchpad = cache = None
    else:
        state_root = environ.get("XDG_STATE_HOME") or f"{home}/.local/state"
        cache_root = environ.get("XDG_CACHE_HOME") or f"{home}/.cache"
        state = f"{state_root}/box"
        scratchpad = f"{state}/{project}/scratchpad"
        cache = f"{cache_root}/box/nix"
    return Box(
        home=home,
        user=user,
        cwd=cwd,
        origin=cwd,
        project=project,
        state=state,
        scratchpad=scratchpad,
        cache=cache,
        network=options.network,
    )


def check_workspace(box: Box) -> None:
    """Refuse a workspace that is the home directory, or that contains it."""
    if box.cwd in ("/", "/home", box.home):
        raise BoxError(
            f"refusing to expose '{box.cwd}' as the workspace. Run it from a project directory."
        )
    if box.home.startswith(f"{box.cwd}/"):
        raise BoxError(f"'{box.cwd}' contains the home directory. Refusing.")


def check_paths(options: Options, cwd: str, exists: Callable[[str], bool] = os.path.exists) -> None:
    """Refuse a bind whose source is not on the host. bwrap creates the destination."""
    for spec in (*options.rw, *options.ro):
        if not exists(bind_pair(spec, cwd)[0]):
            raise BoxError(f"no such path: {spec}")
    for path in options.dev_bind:
        if not exists(absolute(path, cwd)):
            raise BoxError(f"no such path: {path}")


def agent_paths(agent: Agent, home: str) -> tuple[str, ...]:
    """The state paths of the agent under $HOME, to create and to bind."""
    return tuple(f"{home}/{name}" for name in (*agent.state_dirs, *agent.state_files))


def note_text(agent: Agent, notes_dir: str, no_home: bool) -> str:
    """The note of the agent. @state@ in it lists the workspace and the state directories."""
    name = agent.note_no_home if no_home else agent.note
    if not name:
        return ""
    text = Path(notes_dir, name).read_text(encoding="utf-8").strip()
    paths = ["the current directory", *(f"~/{d}" for d in agent.state_dirs)]
    state = paths[0] if len(paths) == 1 else f"{', '.join(paths[:-1])} and {paths[-1]}"
    text = text.replace("@state@", state)
    if agent.companions:
        text += f" The sandbox also holds {' and '.join(agent.companions)}: you can run it from here."
    return text


def runs_agent(agent: Agent, command: Sequence[str]) -> bool:
    """Whether the command runs the agent itself, so that it takes the note flag.

    --cmd can replace the agent with anything (/bin/sh, npx claude, timeout 60 claude),
    and only the agent's own program knows the flag of its note. A --cmd that names the
    agent among its words keeps it: the note goes at the end of that command line.
    """
    return any(Path(word).name in agent.command for word in command)


def bundled_program(agent: Agent, options: Options, bundled: Mapping[str, str]) -> str:
    """The binary of this package for the agent, or "" when the agent comes from PATH."""
    if options.local:
        return ""
    return bundled.get(agent.name, "")


def command_for(
    agent: Agent,
    options: Options,
    notes_dir: str,
    bundled: Mapping[str, str] = BUNDLED,
) -> list[str]:
    """The command inside the box: the agent (or --cmd), its note, then its own arguments."""
    program = bundled_program(agent, options, bundled)
    if options.cmd:
        command = list(options.cmd)
    elif program:
        command = [program]
    else:
        command = list(agent.command)
    if agent.note_flag and runs_agent(agent, command):
        note = note_text(agent, notes_dir, options.no_home)
        if note:
            command += [agent.note_flag, note]
    return command + list(options.command)


def temporary_workspace(root: str | None = None) -> str:
    """--tmp: a fresh empty directory as the workspace. The box deletes it when it exits.

    mktemp semantics: the caller owns the directory from here on, and removes it.
    """
    return tempfile.mkdtemp(prefix="box-", dir=root)


def prepare(agent: Agent, options: Options, box: Box) -> str | None:
    """Create the host paths that the box binds: the agent state, the scratchpad, the cache.

    Returns the directory that becomes /tmp in the box, with the empty home beside it,
    or None with --tmpfs.
    """
    if not options.no_home:
        for name in agent.state_dirs:
            Path(box.home, name).mkdir(parents=True, exist_ok=True)
        for name in agent.state_files:
            Path(box.home, name).touch(exist_ok=True)
    if options.ssh:
        ssh_dir = Path(box.home, SSH_DIR)
        if not ssh_dir.exists():
            ssh_dir.mkdir(parents=True)
            ssh_dir.chmod(0o700)
    if box.scratchpad:
        Path(box.scratchpad).mkdir(parents=True, exist_ok=True)
    if box.cache:
        Path(box.cache).mkdir(parents=True, exist_ok=True)
    if options.tmpfs:
        return None
    Path(TMP_ROOT).mkdir(parents=True, exist_ok=True)
    temp = tempfile.mkdtemp(dir=TMP_ROOT)
    # the empty home of the box, so a write to $HOME costs disk and not memory
    Path(temp, "home").mkdir()
    return temp


@dataclass(frozen=True)
class Wayland:
    """--desktop: the compositor socket of the host and where it goes in the box."""

    socket: str  # the host path of the socket
    runtime: str  # XDG_RUNTIME_DIR in the box: a fresh directory that holds only the socket
    name: str  # WAYLAND_DISPLAY in the box


def wayland(host_env: Mapping[str, str]) -> Wayland:
    """The Wayland socket of the session that runs box. WAYLAND_DISPLAY may be absolute."""
    display = host_env.get("WAYLAND_DISPLAY", "")
    runtime = host_env.get("XDG_RUNTIME_DIR", "")
    if not display:
        raise BoxError("--desktop needs a Wayland session, and WAYLAND_DISPLAY is not set.")
    if display.startswith("/"):
        socket = display
        runtime = runtime or os.path.dirname(display)
    elif runtime:
        socket = f"{runtime}/{display}"
    else:
        raise BoxError("--desktop needs XDG_RUNTIME_DIR to find the Wayland socket.")
    return Wayland(socket=socket, runtime=runtime, name=os.path.basename(socket))


def environment(
    options: Options,
    box: Box,
    shell: str,
    host_env: Mapping[str, str],
    agent: Agent,
    bundled: Mapping[str, str] = BUNDLED,
) -> list[tuple[str, str]]:
    """The environment inside the box. The host environment does not leak in."""
    values: list[tuple[str, str]] = [(ENV_MARKER, "1")]
    # the bundled agents first in PATH: the one that starts, then the others in the box.
    # So they are what `pi` and `claude` mean in a --cmd shell, and what the first agent
    # finds when it launches another.
    programs = [
        bundled_program(AGENTS[name], options, bundled)
        for name in (agent.name, *agent.companions)
    ]
    bundled_bin = "".join(
        f"{directory}:"
        for directory in unique([os.path.dirname(p) for p in programs if p.startswith("/")])
    )
    if agent.session_dir_env:
        # sessions stay with the workspace: <workspace>/.pi/sessions
        values.append((agent.session_dir_env, f"{box.cwd}/.pi/sessions"))
    values += list(agent.env)
    if box.scratchpad:
        values.append((ENV_SCRATCHPAD, box.scratchpad))
    values += [
        (ENV_NETWORK, box.network),
        ("HOME", box.home),
        ("USER", box.user),
        ("LOGNAME", box.user),
        ("SHELL", shell),
        ("TERM", host_env.get("TERM") or "xterm-256color"),
        # agent from the user's profile, then nix and the system
        (
            "PATH",
            f"{bundled_bin}/etc/profiles/per-user/{box.user}/bin:/nix/var/nix/profiles/default/bin"
            ":/run/current-system/sw/bin:/usr/bin:/bin",
        ),
        # every XDG directory in /tmp: $HOME is read-only. Only the paths above are writable.
        ("XDG_CACHE_HOME", "/tmp/.cache"),
        ("XDG_CONFIG_HOME", "/tmp/.config"),
        ("XDG_DATA_HOME", "/tmp/.local/share"),
        ("XDG_STATE_HOME", "/tmp/.local/state"),
        ("npm_config_cache", "/tmp/.npm"),
        # NixOS' /etc/bashrc (and fish/zsh) source /etc/set-environment unless this is
        # set, and that replaces PATH: an interactive shell (--cmd bash) would lose the
        # bundled agent. The box sets its own environment, so mark it as done.
        ("__NIXOS_SET_ENVIRONMENT_DONE", "1"),
        # nix from inside the box goes through the daemon
        ("NIX_REMOTE", "daemon"),
        ("NIX_CONFIG", "extra-experimental-features = nix-command flakes"),
        ("NIX_PATH", "nixpkgs=flake:nixpkgs"),
    ]
    passthrough = PASSTHROUGH_ENV
    if options.desktop:
        display = wayland(host_env)
        values += [
            (ENV_DESKTOP, "wayland"),
            ("WAYLAND_DISPLAY", display.name),
            ("XDG_RUNTIME_DIR", display.runtime),
            *DESKTOP_ENV,
        ]
        passthrough += DESKTOP_PASSTHROUGH_ENV
    for name in (*passthrough, *options.pass_env):
        value = host_env.get(name)
        if value:
            values.append((name, value))
    return values


def plan(
    agent: Agent,
    options: Options,
    box: Box,
    shell: str,
    host_env: Mapping[str, str],
    exists: Callable[[str], bool] = os.path.exists,
    bundled: Mapping[str, str] = BUNDLED,
) -> list[str]:
    """The bubblewrap argv of this run. Pure: the same input gives the same argv."""
    argv = ["--unshare-all", "--die-with-parent"]
    if box.network == "host":
        argv.append("--share-net")
    ro_binds = SYSTEM_RO_BINDS + (NET_RO_BINDS if box.network == "host" else ())
    if not options.no_slurm:
        # the munge socket of slurm, when the host runs one
        ro_binds += (MUNGE_RO_BIND,)
    for path in ro_binds:
        if exists(path):
            argv += ["--ro-bind", path, path]
    argv += [
        "--symlink",
        shell,
        "/bin/sh",
        "--symlink",
        shell,
        "/bin/bash",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
    ]
    if options.desktop:
        display = wayland(host_env)
        # a private runtime directory with nothing but the compositor socket: no D-Bus,
        # no pipewire, no other socket of the session
        argv += ["--perms", "0700", "--dir", display.runtime]
        argv += ["--ro-bind", display.socket, f"{display.runtime}/{display.name}"]
        for path in DESKTOP_RO_BINDS:
            if exists(path):
                argv += ["--ro-bind", path, path]
        for path in DESKTOP_DEV_BINDS:
            if exists(path):
                argv += ["--dev-bind", path, path]
    for path in options.dev_bind:
        # after --dev /dev, which would hide it otherwise
        device = absolute(path, box.origin)
        argv += ["--dev-bind", device, device]
    if box.temp:
        # /tmp is a host directory, removed when the box exits
        argv += ["--bind", box.temp, "/tmp"]
        # $HOME is an empty directory beside it: writable, and gone with the box
        argv += ["--bind", f"{box.temp}/home", box.home]
    else:
        # --tmpfs: /tmp and $HOME stay in memory and never reach the host
        argv += ["--tmpfs", "/tmp", "--tmpfs", box.home]
    writable = [bind_pair(spec, box.origin) for spec in options.rw]
    readable = [bind_pair(spec, box.origin) for spec in options.ro]
    if not options.no_home:
        writable += [(path, path) for path in agent_paths(agent, box.home)]
    # a path that keeps its place goes first, so that the workspace and the state below
    # win over a --rw or --ro of one of their parents. A path that moves goes last.
    kept = [("--bind", *pair) for pair in writable if pair[0] == pair[1]]
    kept += [("--ro-bind", *pair) for pair in readable if pair[0] == pair[1]]
    moved = [("--bind", *pair) for pair in writable if pair[0] != pair[1]]
    moved += [("--ro-bind", *pair) for pair in readable if pair[0] != pair[1]]
    for mount, source, dest in kept:
        argv += [mount, source, dest]
    argv += ["--bind", box.cwd, box.cwd]
    if options.ssh:
        # the ssh directory of the box: its own keys and config, kept on the host
        argv += ["--bind", f"{box.home}/{SSH_DIR}", f"{box.home}/.ssh"]
        # an empty /etc/ssh: ssh refuses a config file re-owned by the user namespace,
        # and the sshd keys of the host do not belong in the box
        argv += ["--tmpfs", "/etc/ssh"]
    if box.state and box.cache:
        argv += ["--bind", f"{box.state}/{box.project}", f"{box.state}/{box.project}"]
        # a private nix cache, so the host's ~/.cache/nix stays hidden
        argv += ["--bind", box.cache, "/tmp/.cache/nix"]
    # a path that moves, after every mount above, so that nothing hides its destination
    for mount, source, dest in moved:
        argv += [mount, source, dest]
    argv += ["--chdir", box.cwd, "--clearenv"]
    for name, value in environment(options, box, shell, host_env, agent, bundled):
        argv += ["--setenv", name, value]
    return argv


# ---------------------------------------------------------------------------- main


def variable_name(text: str) -> str:
    if not VAR_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(f"not a variable name: {text}")
    return text


def build_parser(prog: str = "box") -> argparse.ArgumentParser:
    """The parser of box, built from FLAGS."""
    parser = argparse.ArgumentParser(prog=prog, description=SUMMARY)
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        metavar="ARG",
        help="arguments for the agent (everything after --)",
    )
    for flag in FLAGS:
        settings = {
            "action": BoxAction,
            "dest": flag.dest,
            "complete": flag.complete,
            "agent": flag.agent,
            "help": flag.help,
        }
        if flag.value:
            settings["metavar"] = flag.value
            settings["type"] = variable_name if flag.name == "env" else None
        else:
            settings["nargs"] = 0
        parser.add_argument(f"--{flag.name}", **settings)
    return parser


@dataclass(frozen=True)
class Option:
    """One option of box, as its parser holds it."""

    strings: tuple[str, ...]
    help: str
    takes_value: bool
    metavar: str = ""
    complete: str = ""  # "path", "env" or "command": what the shells offer after it


def interface(prog: str = "box") -> tuple[Option, ...]:
    """The options of box, read from the parser that defines them.

    This is the single source of the shell completions.
    """
    options = []
    for action in build_parser(prog)._actions:
        if not action.option_strings:
            continue
        options.append(
            Option(
                strings=tuple(action.option_strings),
                help=action.help or "",
                takes_value=action.nargs != 0,
                metavar=action.metavar or "",
                complete=getattr(action, "complete", ""),
            )
        )
    return tuple(options)


def options_from(namespace: argparse.Namespace) -> Options:
    command = list(namespace.command)
    # argparse leaves the "--" separator in REMAINDER. It is not part of the command.
    if command[:1] == ["--"]:
        command.pop(0)
    cmds = namespace.cmd or []
    if len(cmds) > 1:
        raise BoxError("--cmd given more than once")
    try:
        cmd = tuple(shlex.split(cmds[0])) if cmds else ()
    except ValueError as error:
        raise BoxError(f"--cmd: {error}") from None
    if cmds and not cmd:
        raise BoxError("--cmd is empty")
    return Options(
        rw=tuple(namespace.rw or ()),
        ro=tuple(namespace.ro or ()),
        dev_bind=tuple(namespace.dev_bind or ()),
        pass_env=tuple(namespace.env or ()),
        network="none" if namespace.no_net else "host",
        no_slurm=bool(namespace.no_slurm),
        no_home=bool(namespace.no_home),
        ssh=bool(namespace.ssh),
        tmp=bool(namespace.tmp),
        tmpfs=bool(namespace.tmpfs),
        desktop=bool(namespace.desktop),
        print_only=bool(namespace.print),
        local=bool(namespace.local),
        agents=unique(getattr(namespace, "agents", None) or [DEFAULT_AGENT]),
        cmd=cmd,
        command=tuple(command),
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    prog: str | None = None,
    bwrap: str = BWRAP,
    bundled: Mapping[str, str] = BUNDLED,
    shell: str = SHELL,
    notes_dir: str | None = None,
    environ: Mapping[str, str] | None = None,
    exists: Callable[[str], bool] = os.path.exists,
    cwd: str | None = None,
    run: Callable[[list[str]], int] = subprocess.call,
    out=None,
    err=None,
) -> int:
    """Parse the arguments, plan the box and either print it or exec it."""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    host_env = dict(os.environ if environ is None else environ)
    if not (host_env.get("USER") or host_env.get("LOGNAME")):
        # USER is not set in every login (ssh without SendEnv, cron, containers)
        host_env["USER"] = getpass.getuser()
    name = prog or os.path.basename(sys.argv[0])
    if notes_dir is None:
        notes_dir = str(Path(__file__).resolve().parent.parent / "share/box/notes")
    created: list[str] = []

    def cleanup() -> None:
        """Remove the host directories of this run: the workspace of --tmp, /tmp, $HOME."""
        for path in reversed(created):
            shutil.rmtree(path, ignore_errors=True)

    try:
        try:
            namespace = build_parser(name).parse_args(argv)
            options = options_from(namespace)
            if options.ssh and options.no_home:
                raise BoxError("--ssh needs the home directory, so it refuses --no-home.")
            if options.desktop and not exists(wayland(host_env).socket):
                raise BoxError(f"--desktop: no Wayland socket at {wayland(host_env).socket}.")
            agent = combined(options.agents)
            box = resolve(options, host_env, cwd)
            if options.tmp:
                # the workspace is a fresh directory, and the current one stays out
                workspace = temporary_workspace()
                created.append(workspace)
                box = dataclasses.replace(box, cwd=workspace)
            check_workspace(box)
            check_paths(options, box.origin, exists)
            temp = prepare(agent, options, box)
            if temp:
                created.append(temp)
            box = dataclasses.replace(box, temp=temp)
            command = command_for(agent, options, notes_dir, bundled)
            box_argv = plan(agent, options, box, shell, host_env, exists, bundled)
        except BoxError as error:
            print(f"{name}: {error}", file=err)
            return 1
        if options.print_only:
            print(shlex.join([bwrap, *box_argv, *command]), file=out)
            return 0
        return run([bwrap, *box_argv, *command])
    except KeyboardInterrupt:
        return 130
    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
