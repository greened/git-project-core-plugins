#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2020-present David A. Greene <dag@obbligato.org>

# SPDX-License-Identifier: AGPL-3.0-or-later

# Copyright 2026 David A. Greene

# This file is part of git-project

# git-project is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version.

# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.

# You should have received a copy of the GNU Affero General Public License along
# with git-project. If not, see <https://www.gnu.org/licenses/>.

"""A plugin to add a 'restack' command to git-project. The restack command
rebases a stack of branches, each in the worktree that has it checked out.

Summary:

git-project restack [--target <ref>] [--onto <ref>] [--upstream <commit>]
                    [--exec <cmd>] [--drop <branch>]...
                    [--not-rewritten <branch>]... [--tree]
                    [--autosquash | --no-autosquash] [--interactive]
                    [--dry-run] [--no-hook] [<branch>]
git-project restack --continue [--no-hook]
git-project restack --skip [--no-hook]
git-project restack --abort
git-project restack --check [<selection options>] [<branch>]

"""

import contextlib
import dataclasses
import datetime
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from git_project import (
    Event,
    GitProjectError,
    HookError,
    Plugin,
    add_top_level_command,
    emit,
    prepare,
)
from git_project.events import REPORTS, STOPS

from git_project_core_plugins.common import (
    _refuse_redirect_vars,
    add_plugin_version_argument,
)

EXIT_OK = 0
EXIT_DIFFERS = 1
EXIT_REFUSED = 2
EXIT_CONFLICT = 3
EXIT_FAILED = 4

_STATE_VERSION = 1
_MODE = "per-branch"
_PRUNE_DAYS = 30
_MIN_GIT = (2, 38)
_AUTOSQUASH_GIT = (2, 44)

_HEADS = "refs/heads/"
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SESSION = re.compile(r"(\d{8}T\d{6}Z)-(\d+)")
_SESSION_TIME = "%Y%m%dT%H%M%SZ"
_SQUASH = re.compile(r"(?:fixup|squash|amend)! ")

# The reflog message git's sequencer writes for each ref --update-refs moves.
_UPDATE_REFS = "rewritten during rebase"

# The user's config must not change what "same patch" means, so these set
# the prefixes, renames, colour and external drivers.
_DIFF = [
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]

# The function context after the second `@@` goes too. git takes it from
# the nearest line above the hunk, so a parent edit there changes it while
# this branch's patch stays the same.
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*")

_MOVER = "mover"
_PASSENGER = "passenger"
_DROPPED = "dropped"

_PENDING = "pending"
_REBASING = "rebasing"
_DONE = "done"


@dataclasses.dataclass(frozen=True)
class RestackPostmove(Event):
    """restack moved a branch. cwd is its worktree. passengers is a tuple of
    the short names of the branches its rebase carried.

    """

    name = "restack.postmove"
    rule = STOPS
    env_prefix = "GIT_PROJECT_RESTACK_"
    legacy_keys = ("restack.postmove", None)

    session: str
    branch: str
    worktree: str
    old_tip: str
    new_tip: str
    passengers: tuple[str, ...]

    def environ(self):
        env = super().environ()
        env["GIT_PROJECT_RESTACK_EVENT"] = "postmove"
        env["GIT_PROJECT_RESTACK_PASSENGERS"] = " ".join(self.passengers)
        return env


@dataclasses.dataclass(frozen=True)
class RestackFinish(Event):
    """restack moved every branch. report is the archived state file and
    status the exit status restack will return.

    """

    name = "restack.finish"
    rule = REPORTS
    env_prefix = "GIT_PROJECT_RESTACK_"
    legacy_keys = ("restack.finish", None)

    session: str
    report: str
    status: int

    def environ(self):
        env = super().environ()
        env["GIT_PROJECT_RESTACK_EVENT"] = "finish"
        return env


class _StopError(Exception):
    """Stop the command with an exit status and a message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


@contextlib.contextmanager
def _as_failure():
    """Turn a GitProjectError raised inside into a stop with EXIT_FAILED."""
    try:
        yield
    except GitProjectError as error:
        raise _StopError(EXIT_FAILED, str(error)) from None


def _refused(problems):
    return _StopError(
        EXIT_REFUSED, "refusing to restack:\n  " + "\n  ".join(problems)
    )


# git


def _git(cwd, *args, check=True, stdin=None):
    """Run git in cwd with an argument list and return the CompletedProcess.
    Raise _StopError with EXIT_FAILED when check is set and git fails.

    """
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise _StopError(
            EXIT_FAILED,
            f"git {' '.join(args)} failed in {cwd}:\n{proc.stderr.strip()}",
        )
    return proc


def _out(cwd, *args):
    return _git(cwd, *args).stdout.rstrip("\n")


def _rev(cwd, name):
    """Return the commit name resolves to, or None."""
    proc = _git(
        cwd,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{name}^{{commit}}",
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _is_ancestor(cwd, ancestor, descendant):
    proc = _git(
        cwd, "merge-base", "--is-ancestor", ancestor, descendant, check=False
    )
    return proc.returncode == 0


def _revs(cwd, tips, exclude):
    """Return the set of commits reachable from tips and not from exclude."""
    if not tips:
        return set()
    return set(_out(cwd, "rev-list", *tips, "--not", *exclude, "--").split())


def _update_refs_tip(cwd, ref, before):
    """Return the tip of ref when its newest reflog entry is git rebase
    --update-refs moving it from before to that tip, or None.

    """
    proc = _git(
        cwd,
        "log",
        "--walk-reflogs",
        "--no-show-signature",
        "-n",
        "1",
        "--format=%H %gs",
        ref,
        "--",
        check=False,
    )
    new, _, message = proc.stdout.rstrip("\n").partition(" ")
    if proc.returncode != 0 or message != _UPDATE_REFS:
        return None
    if new != _rev(cwd, ref):
        return None
    # ref@{1} is the previous entry's new oid, or this entry's old oid when
    # it is the only one. A gap in the reflog makes it differ, which refuses.
    if _rev(cwd, f"{ref}@{{1}}") != before:
        return None
    return new


def _update_refs_befores(worktree):
    """Return the tip that the rebase in worktree requires each ref it
    will update to be at, read from its rebase-merge/update-refs.

    """
    path = _git_paths(worktree, ["rebase-merge/update-refs"])[
        "rebase-merge/update-refs"
    ]
    text = _read(path)
    if not text:
        return {}
    # Three lines per ref: the ref, its tip when the todo list was made
    # and the tip the rebase will write.
    lines = text.split("\n")
    return dict(zip(lines[::3], lines[1::3], strict=False))


def _symbolic_head(cwd):
    proc = _git(cwd, "symbolic-ref", "-q", "HEAD", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _ref_format_ok(cwd, ref):
    return _git(cwd, "check-ref-format", ref, check=False).returncode == 0


def _worktrees(git):
    with _as_failure():
        try:
            return git.get_worktree_entries()
        except OSError as error:
            raise _StopError(EXIT_FAILED, str(error)) from None


def _git_paths(worktree, names):
    """Return each name's path in worktree's own git dir."""
    args = []
    for name in names:
        args += ["--git-path", name]
    lines = _out(worktree, "rev-parse", "--path-format=absolute", *args).split(
        "\n"
    )
    return dict(zip(names, lines, strict=True))


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _reflog_head(cwd, worktree):
    """Return the newest commit worktree's HEAD reflog moved HEAD to that
    still exists, or None when the reflog is missing, unreadable or names
    no such commit.

    """
    # git refuses to read the reflog of a HEAD whose branch is gone, so
    # this reads the file. A reftable repository has none and gets None.
    try:
        path = _git_paths(worktree, ["logs/HEAD"])["logs/HEAD"]
    except _StopError:
        return None
    text = _read(path)
    if not text:
        return None
    # Deleting the branch from inside the worktree logs a null oid, so the
    # newest entry may name no commit.
    for line in reversed(text.split("\n")):
        fields = line.split(" ", 2)
        if len(fields) < 3 or not _OID.fullmatch(fields[1]):
            continue
        if _rev(cwd, fields[1]) == fields[1]:
            return fields[1]
    return None


def _operation(git, worktree, ref):
    """Return "ours" when worktree is rebasing ref, "none" when no
    operation is under way there and "other" otherwise.

    """
    with _as_failure():
        ops = git.get_operations_in_progress(worktree)
        if not ops:
            return "none"
        # restack rebases with --merge, so a rebase-apply of ref is the
        # user's.
        if "rebase-merge" in ops and git.get_rebase_head_name(worktree) == ref:
            return "ours"
    return "other"


def _named_by_operations(git, entries):
    """Return the branch refs that an operation in some worktree names."""
    named = set()
    for entry in entries:
        path = str(entry.path)
        if entry.bare or not os.path.isdir(path):
            continue
        with _as_failure():
            head = git.get_rebase_head_name(path)
        if head is not None:
            named.add(head)
        text = _read(_git_paths(path, ["BISECT_START"])["BISECT_START"])
        if text:
            if not text.startswith(_HEADS):
                text = _HEADS + text
            named.add(text)
    return named


def _git_version(cwd):
    match = re.search(r"(\d+)\.(\d+)", _out(cwd, "version"))
    return (int(match[1]), int(match[2])) if match else (0, 0)


def _short(ref):
    return ref[len(_HEADS) :] if ref.startswith(_HEADS) else ref


def _session_id(now, pid):
    """Return the session id for a run started at now, a UTC datetime, by
    process pid.

    """
    return f"{now.strftime(_SESSION_TIME)}-{pid}"


def _session_time(session):
    match = _SESSION.fullmatch(session)
    if not match:
        return None
    return datetime.datetime.strptime(match[1], _SESSION_TIME).replace(
        tzinfo=datetime.timezone.utc
    )


def _main_branches(git, project):
    """Return the refs of the project's main branches. With none
    configured, it is the one Project.set_defaults would choose.

    """
    names = list(project.iterbranches())
    if not names:
        main = git.get_main_branch()
        names = [main] if main else []
    return [n if n.startswith(_HEADS) else _HEADS + n for n in names]


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _save(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# Verdicts


def _patch(cwd, base, tip):
    """Return the patch of base..tip, without what a pure move changes.

    ``index`` lines carry blob hashes, which move whenever an ancestor
    touched the same file. A hunk header moves whenever an ancestor edits
    the lines above the hunk. Neither is a change to this branch.

    """
    keep = []
    for line in _out(cwd, *_DIFF, base, tip, "--").split("\n"):
        if line.startswith("index "):
            continue
        keep.append(_HUNK.sub("@@", line))
    return keep


def _change_blocks(lines):
    """Return the patch as its runs of +/- lines, without context or hunk
    headers.

    A parent edit near this branch's hunk changes its context, and can merge
    or split hunks, while each run of +/- lines stays whole. A flat list of
    those lines would also pass a line moved to another place.

    """
    blocks, current = [], []
    for line in lines:
        if line.startswith((" ", "@@")):
            if current:
                blocks.append(current)
            current = []
        else:
            current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _print_table(head, rows):
    cells = [head, *rows]
    widths = [max(len(c[k]) for c in cells) for k in range(len(head))]
    for c in cells:
        print(
            "  ".join(c[k].ljust(widths[k]) for k in range(len(head))).rstrip()
        )


# The restack


class _Restack:
    """One run of the restack command."""

    def __init__(self, git, project, clargs):
        self.git = git
        self.project = project
        self.clargs = clargs
        self.ns = project.get_section()
        self.prog = Path(sys.argv[0]).name
        self.cwd = os.getcwd()
        self.lock_fd = None
        self.session = None
        self.dir = None

    # Paths

    @property
    def state_path(self):
        return os.path.join(self.dir, "state.json")

    @property
    def history_dir(self):
        return os.path.join(self.dir, "history")

    def recovery_ref(self, session, kind, ref):
        return f"refs/{self.ns}-restack/{session}/{kind}/{_short(ref)}"

    def way_out(self):
        """Return the command that ends the session by hand."""
        session = self.session
        if session is None:
            session = f"unreadable-{_session_id(_utc_now(), os.getpid())}"
        dest = os.path.join(self.history_dir, f"{session}.json")
        return f"mv -n {shlex.quote(self.state_path)} {shlex.quote(dest)}"

    # Entry

    def main(self):
        try:
            return self.dispatch()
        except _StopError as stop:
            print(f"{self.prog} restack: {stop.message}", file=sys.stderr)
            if (
                stop.code == EXIT_FAILED
                and self.dir is not None
                and os.path.lexists(self.state_path)
            ):
                self.print_way_out()
            return stop.code
        except GitProjectError as error:
            print(error.message, file=sys.stderr)
            return EXIT_REFUSED
        except KeyboardInterrupt:
            print(f"{self.prog} restack: interrupted", file=sys.stderr)
            if self.dir is not None and os.path.lexists(self.state_path):
                self.print_resume()
            return EXIT_FAILED
        except Exception as error:
            # main would exit 1 on a traceback, which reads as a verdict.
            print(
                f"{self.prog} restack: internal error: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            if self.dir is not None and os.path.lexists(self.state_path):
                self.print_way_out()
            return EXIT_FAILED
        finally:
            if self.lock_fd is not None:
                os.close(self.lock_fd)

    def print_way_out(self):
        restores, left = self.restore_lines()
        if left:
            print(
                "restack has no record of writing these tips, or the branch "
                "is deleted, checked out or named by an operation in "
                "progress, so no command below moves them. Check each one "
                "before you restore it to its snapshot:\n"
                + "\n".join(
                    f"    {_short(ref)} "
                    f"{'deleted' if tip is None else f'at {tip}'}, "
                    f"snapshot {snapshot}"
                    for ref, tip, snapshot in left
                ),
                file=sys.stderr,
            )
        lines = [*restores, self.way_out()]
        print(
            "If neither --continue nor --abort can finish, end the session "
            "by hand. The recovery refs and the snapshot table are kept:\n"
            + "\n".join(f"    {line}" for line in lines),
            file=sys.stderr,
        )

    def restore_lines(self):
        """Return a ``git update-ref`` back to its snapshot for each stack
        branch at the new tip restack recorded for it, and the ref, tip and
        snapshot of each other branch that moved, with tip None for a
        deleted one. Return nothing when the state cannot be read. A stop
        with 4 may come from a state that fails validation, so this checks
        each field it reads, and names the recovery refs itself. A branch
        with no recorded tip may hold the user's commits, and update-ref
        does no checkout check, so a held branch or one an operation names
        gets no line either. A passenger of a pending mover has no recorded
        tip, and without --interactive neither has one of a mover left at
        its snapshot tip.

        """
        try:
            with open(self.state_path, encoding="utf-8") as f:
                state = json.load(f)
            session = state["session"]
            if not _SESSION.fullmatch(session):
                return [], []
            branches = [
                b
                for b in state["branches"]
                if b["ref"].startswith(_HEADS)
                and _ref_format_ok(self.cwd, b["ref"])
            ]
            by_ref = {b["ref"]: b for b in branches}
            entries = _worktrees(self.git)
            held = {r.refname for r in entries}
            held |= _named_by_operations(self.git, entries)
            lines, left = [], []
            for b in branches:
                ref = b["ref"]
                snapshot = _rev(
                    self.cwd, self.recovery_ref(session, "snapshot", ref)
                )
                tip = _rev(self.cwd, ref)
                if snapshot is None or tip == snapshot:
                    continue
                if tip is None:
                    left.append((ref, tip, snapshot))
                    continue
                if b["kind"] == _MOVER:
                    recorded = b.get("new_tip")
                elif b["kind"] == _PASSENGER:
                    carrier = by_ref.get(b.get("mover"), {})
                    if carrier.get("status") == _PENDING or (
                        carrier.get("new_tip") == carrier.get("tip")
                        and state.get("interactive") is not True
                    ):
                        recorded = None
                    else:
                        tips = carrier.get("carried_tips") or {}
                        recorded = tips.get(ref)
                else:
                    recorded = None
                if ref in held or tip != recorded:
                    left.append((ref, tip, snapshot))
                    continue
                lines.append(
                    f"git update-ref {shlex.quote(ref)} {snapshot} {tip}"
                )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            _StopError,
        ):
            return [], []
        return lines, left

    def print_resume(self):
        print(
            f"Resume with `{self.prog} restack --continue`, or restore every "
            f"branch with `{self.prog} restack --abort`.",
            file=sys.stderr,
        )

    def dispatch(self):
        _refuse_redirect_vars()
        a = self.clargs
        modes = [
            name
            for name, on in (
                ("--continue", a.continue_),
                ("--skip", a.skip),
                ("--abort", a.abort),
                ("--check", a.check),
            )
            if on
        ]
        if len(modes) > 1:
            raise _refused([f"{' and '.join(modes)} cannot be combined"])
        mode = modes[0] if modes else None
        if mode in ("--continue", "--skip", "--abort"):
            extra = self.selection_options()
            if mode == "--abort" and a.no_hook:
                extra.append("--no-hook")
            if extra:
                raise _refused(
                    [f"{mode} takes no {', '.join(sorted(set(extra)))}"]
                )
        if mode == "--check" and a.dry_run:
            raise _refused(["--check and --dry-run cannot be combined"])

        proc = _git(
            self.cwd,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            check=False,
        )
        if proc.returncode != 0:
            raise _refused([f"{self.cwd} is not in a git repository"])
        common = proc.stdout.strip()
        self.dir = os.path.join(common, f"{self.ns}-restack")

        # Before the lock, so a bad hook refuses before anything is written.
        if mode != "--abort" and not a.no_hook:
            self.prepare_hooks()

        writes = mode != "--check" and not a.dry_run
        self.take_lock(create=writes)

        if _git_version(self.cwd) < _MIN_GIT:
            raise _refused(["git 2.38 or later is required"])

        if mode == "--abort":
            return self.abort()
        if mode in ("--continue", "--skip"):
            return self.resume(skip=mode == "--skip")
        return self.fresh(check=mode == "--check")

    def selection_options(self):
        a = self.clargs
        found = []
        for option, value in (
            ("--target", a.target),
            ("--onto", a.onto),
            ("--upstream", a.upstream),
            ("--exec", a.exec_cmd),
            ("--drop", a.drop),
            ("--not-rewritten", a.not_rewritten),
            ("--tree", a.tree),
            ("--autosquash", a.autosquash is True),
            ("--no-autosquash", a.autosquash is False),
            ("--interactive", a.interactive),
            ("--dry-run", a.dry_run),
            ("<branch>", a.branch),
        ):
            if value:
                found.append(option)
        return found

    def take_lock(self, create):
        path = os.path.join(self.dir, "lock")
        if create:
            os.makedirs(self.dir, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        elif os.path.lexists(path):
            fd = os.open(path, os.O_RDONLY)
        else:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise _refused(
                [f"another restack holds the lock {path}"]
            ) from None
        self.lock_fd = fd

    def editor_problems(self):
        """Return why git cannot open the todo list for editing, if it
        cannot.

        """
        # A closed stdin leaves sys.stdin None. git uses
        # GIT_SEQUENCE_EDITOR even when it is empty.
        tty = sys.stdin is not None and sys.stdin.isatty()
        if tty or "GIT_SEQUENCE_EDITOR" in os.environ:
            return []
        proc = _git(
            self.cwd, "config", "--get", "sequence.editor", check=False
        )
        if proc.returncode == 0:
            return []
        return [
            (
                "--interactive opens each todo list in an editor, and stdin "
                "is not a terminal, so GIT_EDITOR or core.editor alone is "
                "not enough. Run restack from a terminal, or name an editor "
                "that needs no terminal with GIT_SEQUENCE_EDITOR=<cmd> or "
                "`git config sequence.editor <cmd>`"
            )
        ]

    def prepare_hooks(self):
        for event_class in (RestackPostmove, RestackFinish):
            try:
                prepare(event_class)
            except GitProjectError as error:
                raise _refused([str(error)]) from None

    def read_autosquash(self, problems):
        key = f"{self.ns}.restack.autosquash"
        proc = _git(
            self.cwd, "config", "--type=bool", "--get", key, check=False
        )
        if proc.returncode == 1:
            return False
        if proc.returncode != 0:
            problems.append(
                f"cannot read {key}: {proc.stderr.strip()}. Set it to true "
                f"or false, or run git config --unset {key}"
            )
            return False
        return proc.stdout.strip() == "true"

    # A fresh run

    def fresh(self, check):
        a = self.clargs
        problems = []
        from_config = a.autosquash is None
        if from_config:
            a.autosquash = self.read_autosquash(problems)
        if a.autosquash and _git_version(self.cwd) < _AUTOSQUASH_GIT:
            if from_config:
                key = f"{self.ns}.restack.autosquash"
                problems.append(
                    f"{key} needs git 2.44 or later. Pass --no-autosquash, "
                    f"or run git config --unset {key}"
                )
            else:
                problems.append("--autosquash needs git 2.44 or later")
        if os.path.lexists(self.state_path):
            problems.append(
                f"a restack is in progress, see {self.state_path}. Run "
                f"{self.prog} restack --continue, --skip or --abort"
            )
        if a.interactive and not a.dry_run:
            problems += self.editor_problems()
        state = _Discovery(self, check).run(problems)

        self.print_plan(state)
        if check:
            print("restack --check: nothing refused")
            return EXIT_OK
        if a.dry_run:
            self.print_commands(state)
            return EXIT_OK

        self.prune(keep=None)
        self.session = _session_id(_utc_now(), os.getpid())
        state["session"] = self.session
        state["snapshot"] = [
            {
                "branch": b["ref"],
                "tip": b["tip"],
                "recovery": self.recovery_ref(
                    self.session, "snapshot", b["ref"]
                ),
            }
            for b in state["branches"]
        ]
        self.print_snapshot(state)
        self.update_refs(
            [f"create {s['recovery']} {s['tip']}" for s in state["snapshot"]],
            "cannot anchor the snapshot, so nothing moved",
        )
        os.makedirs(self.history_dir, exist_ok=True)
        _save(self.state_path, state)
        return self.drive(state, skip=False)

    def print_plan(self, state):
        rows = []
        for b in state["branches"]:
            note = ""
            if b["kind"] == _MOVER:
                anchor = b["anchor"]
                note = f"onto {_short(anchor) if anchor else 'the new base'}"
                if b["carries"]:
                    note += ", carries " + " ".join(
                        _short(p) for p in b["carries"]
                    )
            elif b["kind"] == _PASSENGER:
                note = f"carried by {_short(b['mover'])}"
            rows.append(
                (
                    _short(b["ref"]),
                    b["kind"],
                    b["tip"][:12],
                    _short(b["parent"]) if b["parent"] else "-",
                    note,
                )
            )
        print(f"new base {state['base'][:12]}")
        _print_table(("branch", "kind", "tip", "parent", "plan"), rows)

    def print_commands(self, state):
        by_ref = {b["ref"]: b for b in state["branches"]}
        print()
        for m in self.movers(state):
            anchor = by_ref.get(m["anchor"])
            up = anchor["tip"] if anchor else state["fork"]
            if anchor is None or anchor["kind"] == _DROPPED:
                np = state["base"]
                if self.shortcut(state, m, up, np):
                    print(f"{_short(m['ref'])}: already in place, no rebase")
                    continue
            else:
                np = f"<new tip of {_short(anchor['ref'])}>"
            print(
                "git -C "
                + " ".join(
                    [m["worktree"], *self.rebase_args(state, m, np, up)]
                )
            )

    def print_snapshot(self, state):
        print(f"\nsession {state['session']}")
        _print_table(
            ("branch", "old tip", "recovery ref"),
            [
                (_short(s["branch"]), s["tip"], s["recovery"])
                for s in state["snapshot"]
            ],
        )
        print()

    def update_refs(self, lines, failure):
        if not lines:
            return
        proc = _git(
            self.cwd,
            "update-ref",
            "--stdin",
            stdin="".join(f"{line}\n" for line in lines),
            check=False,
        )
        if proc.returncode != 0:
            raise _StopError(EXIT_FAILED, f"{failure}:\n{proc.stderr.strip()}")

    def prune(self, keep):
        """Delete the refs and history of sessions older than the cutoff,
        other than keep.

        """
        cutoff = _utc_now() - datetime.timedelta(days=_PRUNE_DAYS)
        prefix = f"refs/{self.ns}-restack/"
        lines = []
        for line in _out(
            self.cwd, "for-each-ref", "--format=%(refname)", prefix
        ).split():
            session = line[len(prefix) :].split("/", 1)[0]
            when = _session_time(session)
            if session != keep and when is not None and when < cutoff:
                lines.append(f"delete {line}")
        if lines:
            proc = _git(
                self.cwd,
                "update-ref",
                "--stdin",
                stdin="".join(f"{line}\n" for line in lines),
                check=False,
            )
            if proc.returncode != 0:
                print(
                    f"{self.prog} restack: prune skipped the old recovery "
                    f"refs: {proc.stderr.strip()}",
                    file=sys.stderr,
                )
        if not os.path.isdir(self.history_dir):
            return
        for name in os.listdir(self.history_dir):
            path = os.path.join(self.history_dir, name)
            stem = name[: -len(".json")] if name.endswith(".json") else name
            if stem == keep:
                continue
            when = _session_time(stem)
            try:
                if when is None:
                    when = datetime.datetime.fromtimestamp(
                        os.lstat(path).st_mtime, datetime.timezone.utc
                    )
                if when < cutoff:
                    os.unlink(path)
            except OSError as error:
                print(
                    f"{self.prog} restack: prune skipped {name}: {error}",
                    file=sys.stderr,
                )

    # State

    def movers(self, state):
        return [b for b in state["branches"] if b["kind"] == _MOVER]

    def load(self):
        if not os.path.lexists(self.state_path):
            raise _refused(["no restack is in progress"])
        try:
            with open(self.state_path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError) as error:
            raise _StopError(
                EXIT_FAILED, f"cannot read {self.state_path}: {error}"
            ) from None
        if isinstance(state, dict) and isinstance(state.get("session"), str):
            if _SESSION.fullmatch(state["session"]):
                self.session = state["session"]
        problems = self.validate(state)
        if problems:
            raise _StopError(
                EXIT_FAILED,
                f"{self.state_path} is not a valid restack state:\n  "
                + "\n  ".join(problems),
            )
        return state

    def validate(self, state):
        """Return every problem with state, loaded from state.json."""
        top = {
            "version",
            "mode",
            "session",
            "section",
            "exec",
            "autosquash",
            "fork",
            "base",
            "target",
            "target_ref",
            "top",
            "branches",
            "snapshot",
            "aborted",
        }
        if not isinstance(state, dict):
            return ["it is not an object"]
        if set(state) - {"report", "interactive"} != top:
            return [f"its keys are {', '.join(sorted(state))}"]
        problems = []

        def oid(value):
            return isinstance(value, str) and bool(_OID.fullmatch(value))

        def ref(value):
            return (
                isinstance(value, str)
                and value.startswith(_HEADS)
                and _ref_format_ok(self.cwd, value)
            )

        if state["version"] != _STATE_VERSION:
            problems.append(f"version {state['version']!r}")
        if state["mode"] != _MODE:
            problems.append(f"mode {state['mode']!r}")
        if self.session is None:
            problems.append(f"session {state['session']!r}")
        if state["section"] != self.ns:
            problems.append(f"section {state['section']!r}")
        if state["exec"] is not None and not isinstance(state["exec"], str):
            problems.append("exec is not a string")
        if not isinstance(state["autosquash"], bool):
            problems.append("autosquash is not a boolean")
        if not isinstance(state.get("interactive", False), bool):
            problems.append("interactive is not a boolean")
        for key in ("fork", "base"):
            if not oid(state[key]):
                problems.append(f"{key} is not an object id")
        if not isinstance(state["target"], str):
            problems.append("target is not a string")
        target_ref = state["target_ref"]
        if target_ref is not None and not (
            isinstance(target_ref, str)
            and target_ref.startswith("refs/")
            and _ref_format_ok(self.cwd, target_ref)
        ):
            problems.append(f"target_ref {target_ref!r}")
        if not ref(state["top"]):
            problems.append(f"top {state['top']!r}")
        branches = state["branches"]
        if not isinstance(branches, list) or not branches:
            return [*problems, "branches is not a list"]
        if not all(isinstance(b, dict) for b in branches):
            return [*problems, "a branch is not an object"]
        refs = [b.get("ref") for b in branches]
        if len(set(map(str, refs))) != len(refs):
            problems.append("a branch is listed twice")
        known = set(refs)
        paths = {str(r.path) for r in _worktrees(self.git)}
        common = {"ref", "kind", "tip", "parent"}
        mover_keys = common | {
            "worktree",
            "anchor",
            "carries",
            "status",
            "new_parent",
            "new_tip",
            "carried_tips",
            "hook",
        }
        expected = {
            _MOVER: mover_keys,
            _PASSENGER: common | {"mover"},
            _DROPPED: common,
        }
        for b in branches:
            name = b.get("ref")
            kind = b.get("kind")
            if kind not in expected or set(b) != expected[kind]:
                problems.append(f"branch {name!r} has the wrong keys")
                continue
            if not ref(name):
                problems.append(f"branch {name!r} is not a branch ref")
            if not oid(b["tip"]):
                problems.append(f"{name}: tip is not an object id")
            if b["parent"] is not None and b["parent"] not in known:
                problems.append(f"{name}: parent is not in the stack")
            if kind == _PASSENGER and b["mover"] not in known:
                problems.append(f"{name}: mover is not in the stack")
            if kind != _MOVER:
                continue
            if not isinstance(b["worktree"], str) or (
                os.path.realpath(b["worktree"]) not in paths
            ):
                problems.append(
                    f"{name}: worktree {b['worktree']} is not in git "
                    f"worktree list"
                )
            if b["anchor"] is not None and b["anchor"] not in known:
                problems.append(f"{name}: anchor is not in the stack")
            if not isinstance(b["carries"], list) or not all(
                p in known for p in b["carries"]
            ):
                problems.append(f"{name}: carries a branch not in the stack")
            if b["status"] not in (_PENDING, _REBASING, _DONE):
                problems.append(f"{name}: status {b['status']!r}")
            for key in ("new_parent", "new_tip"):
                if b[key] is not None and not oid(b[key]):
                    problems.append(f"{name}: {key} is not an object id")
            tips = b["carried_tips"]
            if not isinstance(tips, dict) or not all(
                p in known and oid(t) for p, t in tips.items()
            ):
                problems.append(f"{name}: carried_tips is not valid")
            if b["hook"] not in (None, _PENDING, _DONE):
                problems.append(f"{name}: hook {b['hook']!r}")
            if b["status"] == _DONE and (
                b["new_tip"] is None or b["hook"] is None
            ):
                problems.append(f"{name}: done without a new tip")
        snapshot = state["snapshot"]
        if (
            not isinstance(snapshot, list)
            or [
                s.get("branch") if isinstance(s, dict) else None
                for s in snapshot
            ]
            != refs
        ):
            problems.append("snapshot does not list the branches")
        if not isinstance(state["aborted"], list):
            problems.append("aborted is not a list")
        return problems

    def save(self, state):
        _save(self.state_path, state)

    def archive(self):
        """Move state.json into history and return the new path."""
        os.makedirs(self.history_dir, exist_ok=True)
        dest = os.path.join(self.history_dir, f"{self.session}.json")
        try:
            os.link(self.state_path, dest)
        except FileExistsError:
            if not os.path.samefile(self.state_path, dest):
                raise _StopError(
                    EXIT_FAILED,
                    f"{dest} already exists, so the session cannot be "
                    f"archived",
                ) from None
        os.unlink(self.state_path)
        return dest

    # The loop

    def anchor_tips(self, state, m):
        """Return the upstream and the new parent of mover m. The new parent
        is None while the anchor has not moved.

        """
        by_ref = {b["ref"]: b for b in state["branches"]}
        anchor = by_ref.get(m["anchor"])
        if anchor is None:
            return state["fork"], state["base"]
        if anchor["kind"] == _DROPPED:
            return anchor["tip"], state["base"]
        if anchor["kind"] == _MOVER:
            return anchor["tip"], anchor["new_tip"]
        carrier = by_ref[anchor["mover"]]
        return anchor["tip"], carrier["carried_tips"].get(anchor["ref"])

    def shortcut(self, state, m, up, np):
        """Return whether git's own fast-forward test passes for m."""
        if (
            state["exec"] is not None
            or state["autosquash"]
            or state.get("interactive")
        ):
            return False
        bases = _out(self.cwd, "merge-base", "--all", up, m["tip"]).split()
        return bases == [np] and _is_ancestor(self.cwd, np, m["tip"])

    def rebase_args(self, state, m, np, up):
        args = ["rebase", "--merge"]
        if state.get("interactive"):
            args.append("--interactive")
        args.append("--update-refs" if m["carries"] else "--no-update-refs")
        if state["exec"] is not None:
            args += ["--exec", state["exec"]]
        args.append(
            "--autosquash" if state["autosquash"] else "--no-autosquash"
        )
        return [*args, "--onto", np, up]

    def tip_class(self, m, np):
        tip = _rev(self.cwd, m["ref"])
        if tip == m["tip"]:
            return "snapshot"
        if (
            tip is not None
            and np is not None
            and _is_ancestor(self.cwd, np, tip)
        ):
            return "moved"
        return "stray"

    def in_place(self, state, m, np):
        """Return whether a rebasing m left at its snapshot tip is recorded
        there rather than rebased again.

        """
        return (
            state.get("interactive") is True
            and state["exec"] is None
            and not state["autosquash"]
            and _is_ancestor(self.cwd, np, m["tip"])
        )

    def row_stop(self, m, op, tip):
        return _StopError(
            EXIT_FAILED,
            f"{_short(m['ref'])}: status {m['status']}, operation {op}, tip "
            f"{tip}. restack cannot go on from there",
        )

    def drive(self, state, skip):
        """Take each mover through the State table, then finish."""
        no_hook = self.clargs.no_hook
        for m in self.movers(state):
            while True:
                op = _operation(self.git, m["worktree"], m["ref"])
                if m["status"] == _DONE:
                    tip = _rev(self.cwd, m["ref"])
                    if op != "none" or tip != m["new_tip"]:
                        raise self.row_stop(
                            m,
                            op,
                            "recorded" if tip == m["new_tip"] else "stray",
                        )
                    if m["hook"] == _PENDING:
                        if not no_hook:
                            self.run_postmove(state, m)
                        m["hook"] = _DONE
                        self.save(state)
                    break

                up, np = self.anchor_tips(state, m)
                if m["status"] == _REBASING:
                    np = m["new_parent"]
                if np is None:
                    raise _StopError(
                        EXIT_FAILED,
                        f"{_short(m['ref'])}: its anchor "
                        f"{_short(m['anchor'])} has no recorded new tip",
                    )
                tip = self.tip_class(m, np)

                if m["status"] == _PENDING:
                    if op != "none" or tip != "snapshot":
                        raise self.row_stop(m, op, tip)
                    if self.shortcut(state, m, up, np):
                        print(f"{_short(m['ref'])}: already in place")
                        m["status"] = _DONE
                        m["new_parent"] = np
                        m["new_tip"] = m["tip"]
                        m["carried_tips"] = {
                            p: _rev(self.cwd, p) for p in m["carries"]
                        }
                        m["hook"] = _DONE
                        self.save(state)
                        continue
                    self.check_before_rebase(state, m)
                    m["status"] = _REBASING
                    m["new_parent"] = np
                    self.save(state)
                    self.rebase(state, m, self.rebase_args(state, m, np, up))
                elif op == "ours" and tip == "snapshot":
                    # git writes the passengers it listed only as the rebase
                    # ends, and refuses one that is no longer where it
                    # recorded it when the todo list was made, which
                    # strands the rebase with nothing left to run. It never
                    # writes the rest, so they may stay wherever
                    # check_before_rebase accepted them.
                    tips = {}
                    if state.get("interactive") is True:
                        tips = self.carried_tips(state, m)
                    self.check_passengers(
                        state,
                        m,
                        tips,
                        f"cannot resume the rebase of {_short(m['ref'])}:",
                        then=(
                            f"run `{self.prog} restack --continue` (or "
                            f"`--skip`) to resume, or `{self.prog} restack "
                            f"--abort`"
                        ),
                        expected=_update_refs_befores(m["worktree"]),
                    )
                    action = "--skip" if skip else "--continue"
                    skip = False
                    self.rebase(state, m, ["rebase", action])
                elif (
                    op == "none"
                    and tip == "snapshot"
                    and self.in_place(state, m, np)
                ):
                    # An interactive rebase onto np fast-forwards each
                    # unchanged pick, so one finished by hand can leave m at
                    # its snapshot tip. So can an aborted or emptied one,
                    # which this records too, since rebasing again would
                    # reopen the todo list. A rebase that runs --exec or
                    # --autosquash is not done until git finishes it.
                    print(f"{_short(m['ref'])}: already on its new parent")
                    self.check_carried(state, m)
                    self.record_move(state, m)
                elif op == "none" and tip == "snapshot":
                    self.check_before_rebase(state, m)
                    self.rebase(state, m, self.rebase_args(state, m, np, up))
                elif op == "none" and tip == "moved":
                    print(f"{_short(m['ref'])}: the rebase finished")
                    self.check_carried(state, m)
                    self.record_move(state, m)
                else:
                    raise self.row_stop(m, op, tip)
        return self.finish(state)

    def check_before_rebase(self, state, m):
        """Stop when m or one of its passengers changed since the snapshot.
        The rebase could carry a passenger moved by hand, and recording it
        would let --abort discard the move. An interactive rebase git
        finished can leave m at its snapshot tip, so a passenger of a
        rebasing m may also be at a tip its reflog proves that rebase wrote.

        """
        head = _symbolic_head(m["worktree"])
        tip = _rev(self.cwd, m["ref"])
        if head != m["ref"] or tip != m["tip"]:
            raise _StopError(
                EXIT_FAILED,
                f"{_short(m['ref'])} changed since the snapshot: "
                f"{m['worktree']} has {head or 'a detached HEAD'} checked "
                f"out, and the branch is at {tip}, not {m['tip']}",
            )
        # Each passenger rides with the first mover whose range holds it,
        # so before m's first rebase any change to one was made by hand,
        # even one whose reflog looks like update-refs.
        tips = {}
        if m["status"] == _REBASING and state.get("interactive") is True:
            tips = self.carried_tips(state, m)
        self.check_passengers(
            state, m, tips, f"cannot rebase {_short(m['ref'])}:"
        )

    def rebase(self, state, m, args):
        """Run git rebase in m's worktree, then record the move or stop."""
        print(f"{_short(m['ref'])}: git {' '.join(args)}", flush=True)
        with _as_failure():
            rc = self.git.run_git(args, cwd=m["worktree"], attach=True)
        op = _operation(self.git, m["worktree"], m["ref"])
        if rc == 0 and op == "none":
            self.record_move(state, m)
            return
        if op == "ours":
            self.report_stop(state, m)
            raise _StopError(
                EXIT_CONFLICT, f"{_short(m['ref'])} stopped mid-rebase"
            )
        # git ends the rebase with no state when the todo list is emptied.
        if (
            state.get("interactive")
            and op == "none"
            and _rev(self.cwd, m["ref"]) == m["tip"]
        ):
            again = "rebase it again"
            if self.in_place(state, m, m["new_parent"]):
                again = "record it where it is, on its new parent"
            raise _StopError(
                EXIT_CONFLICT,
                f"{_short(m['ref'])}: git rebase exited with status {rc} "
                f"and left {_short(m['ref'])} where it was, as when the "
                f"todo list is emptied or the editor fails. Run "
                f"`{self.prog} restack "
                f"--continue` to {again}, or `{self.prog} restack "
                f"--abort` to restore every branch",
            )
        raise _StopError(
            EXIT_FAILED,
            f"{_short(m['ref'])}: git rebase failed with status {rc} in "
            f"{m['worktree']}",
        )

    def record_move(self, state, m):
        np = m["new_parent"]
        new_tip = self.check_after_rebase(state, m, np)
        m["status"] = _DONE
        m["new_tip"] = new_tip
        m["carried_tips"] = {p: _rev(self.cwd, p) for p in m["carries"]}
        m["hook"] = _PENDING
        self.save(state)

    def check_after_rebase(self, state, m, np):
        """Check that m and its passengers sit on np, and return m's tip."""
        snapshot = {b["ref"]: b["tip"] for b in state["branches"]}
        name = _short(m["ref"])
        head = _symbolic_head(m["worktree"])
        if head != m["ref"]:
            raise _StopError(
                EXIT_FAILED,
                f"{name}: {m['worktree']} has {head or 'a detached HEAD'} "
                f"checked out after the rebase",
            )
        if not _is_ancestor(self.cwd, np, m["ref"]):
            raise _StopError(
                EXIT_FAILED, f"{name} does not sit on {np} after the rebase"
            )
        held = {
            r.refname: str(r.path)
            for r in _worktrees(self.git)
            if r.refname is not None
        }
        for p in m["carries"]:
            if _is_ancestor(self.cwd, p, m["ref"]) and _is_ancestor(
                self.cwd, np, p
            ):
                continue
            again = (
                f"Run `{self.prog} restack --abort`, then the same restack "
                f"again"
            )
            if p in held:
                raise _StopError(
                    EXIT_FAILED,
                    f"{_short(p)} did not move with {name}, because "
                    f"{held[p]} now has it checked out, so {_short(p)} is "
                    f"now a mover. {again}, which rebases it there.",
                )
            raise _StopError(
                EXIT_FAILED,
                f"{_short(p)} did not move with {name}. It is at "
                f"{_rev(self.cwd, p)}, and its snapshot tip is "
                f"{snapshot[p]}. {again}.",
            )
        return _rev(self.cwd, m["ref"])

    def carried_tips(self, state, m):
        """Return the tip of each passenger of m that restack can show m's
        rebase wrote: a tip already recorded that the branch is still at,
        or one its reflog proves.

        """
        by_ref = {b["ref"]: b for b in state["branches"]}
        tips = {}
        for p in m["carries"]:
            tip = _rev(self.cwd, p)
            if tip is None or tip != m["carried_tips"].get(p):
                tip = _update_refs_tip(self.cwd, p, by_ref[p]["tip"])
            if tip is not None:
                tips[p] = tip
        return tips

    def check_carried(self, state, m):
        """Stop when a passenger of m, whose rebase finished without
        restack, is at neither its snapshot nor a tip restack can show the
        rebase wrote. Recording it would let --abort discard a move made
        by hand.

        """
        self.check_passengers(
            state,
            m,
            self.carried_tips(state, m),
            f"cannot record the rebase of {_short(m['ref'])}:",
        )

    def check_passengers(
        self, state, m, tips, heading, then=None, expected=None
    ):
        """Stop, under heading, when a passenger of m is at neither its
        snapshot tip nor its tip in tips. A passenger in expected must be
        at its tip there instead. then names the command to run after
        fixing a passenger, by default `restack --abort`. A passenger
        whose expected tip is not its snapshot gets its own commands.

        """
        snapshot = {b["ref"]: b["tip"] for b in state["branches"]}
        entries = _worktrees(self.git)
        held = {
            r.refname: str(r.path) for r in entries if r.refname is not None
        }
        named = _named_by_operations(self.git, entries)
        if then is None:
            then = f"run `{self.prog} restack --abort`"
        expected = expected or {}
        problems = []
        for p in m["carries"]:
            tip = _rev(self.cwd, p)
            if p in expected:
                accepted = (expected[p],)
            else:
                accepted = (snapshot[p], tips.get(p))
            # A deleted passenger with no proven tip matches tips.get(p).
            if tip is not None and tip in accepted:
                continue
            if p in expected and expected[p] != snapshot[p]:
                # The rebase writes p only from expected[p], and --abort
                # only from its snapshot, so no tip supports both.
                if tip == snapshot[p]:
                    name = _short(p)
                    problems.append(
                        f"{name}: at its snapshot {snapshot[p]}, but the "
                        f"rebase updates it only from {expected[p]}, so the "
                        f"rebase cannot finish. Run `{self.prog} restack "
                        f"--abort`, or put {name} at {expected[p]} and run "
                        f"`{self.prog} restack --continue` (or `--skip`):\n"
                        f"      git update-ref {shlex.quote(p)} "
                        f"{expected[p]} {snapshot[p]}"
                    )
                    continue
                problems.append(
                    self.unrecorded(
                        p,
                        tip,
                        snapshot[p],
                        held,
                        named,
                        f"run `{self.prog} restack --abort`",
                    )
                )
                continue
            problems.append(
                self.unrecorded(p, tip, snapshot[p], held, named, then)
            )
        if problems:
            raise _StopError(
                EXIT_FAILED,
                "\n  ".join([heading, *problems]),
            )

    def unrecorded(self, ref, tip, snapshot, held, named, then):
        """Return the refusal for a branch at a tip restack has no record
        of writing, or deleted, with the commands that let --abort finish
        where any are safe. then names the command to run next.

        """
        name = _short(ref)
        if tip is None:
            problem = f"{name}: deleted since the snapshot."
        else:
            problem = (
                f"{name}: at {tip}, which restack has no record of writing, "
                f"so --abort cannot restore it."
            )
        if ref in named:
            # Moving a branch an operation names would break that operation.
            return (
                f"{problem} An operation in progress names {name}, so no "
                f"command here moves it. Finish or abort that operation, "
                f"then {then}."
            )
        if tip is None and ref in held and os.path.isdir(held[ref]):
            # update-ref would leave that worktree's index and files at
            # whatever it had checked out, not at the snapshot, so recreate
            # it where its HEAD reflog points.
            problem = (
                f"{name}: deleted since the snapshot, and {held[ref]} has "
                f"it checked out."
            )
            commit = _reflog_head(self.cwd, held[ref])
            if commit is None:
                return (
                    f"{problem} Its HEAD reflog does not say which commit "
                    f"it was on. Recreate {name} at that commit, then "
                    f"{then}."
                )
            return (
                f"{problem} Recreate it at {commit}, the commit that "
                f"worktree's HEAD reflog last recorded, then {then}:\n"
                f"      git update-ref {shlex.quote(ref)} {commit} ''"
            )
        if tip is None:
            return (
                f"{problem} To let --abort finish, recreate it at its "
                f"snapshot {snapshot}, then {then}:\n"
                f"      git update-ref {shlex.quote(ref)} {snapshot} ''"
            )
        aref = self.recovery_ref(self.session, "aborted", ref)
        existing = _rev(self.cwd, aref)
        if existing is None:
            anchors = [f"git update-ref {shlex.quote(aref)} {tip} ''"]
        elif existing == tip:
            # Fails if the anchor moves before the user runs the commands.
            anchors = [f"git update-ref {shlex.quote(aref)} {tip} {tip}"]
        elif _is_ancestor(self.cwd, existing, tip):
            anchors = [f"git update-ref {shlex.quote(aref)} {tip} {existing}"]
        else:
            return (
                f"{problem} {aref} is at {existing}, not {tip}. Check what "
                f"it holds, then delete it and {then}:\n"
                f"      git update-ref -d {shlex.quote(aref)} {existing}"
            )
        wt = held.get(ref)
        if wt is None:
            back = f"git update-ref {shlex.quote(ref)} {snapshot} {tip}"
            keep = f"git update-ref {shlex.quote(ref)} {tip} {snapshot}"
            guard = ""
        else:
            back = f"git -C {shlex.quote(wt)} reset --keep {snapshot}"
            keep = f"git -C {shlex.quote(wt)} reset --keep {tip}"
            # Unlike update-ref, reset --keep takes no expected old value.
            guard = f". Run these with nothing else changing {name}"
        return (
            f"{problem} Check what {name} holds. To let --abort finish, "
            f"keep {tip} under {aref} and put {name} back at its snapshot "
            f"{snapshot}, then {then}{guard}:\n"
            + "".join(f"      {c}\n" for c in [*anchors, back])
            + f"  To keep {tip} on {name}, run this after the --abort:\n"
            f"      {keep}"
            + (
                f"\n  If you resume instead, {tip} stays under {aref}."
                if "--continue" in then
                else ""
            )
        )

    def report_stop(self, state, m):
        """Print what the resolver needs: the commit and both sides."""
        wt = m["worktree"]
        name = _short(m["ref"])
        files = _git(
            wt, "diff", "--name-only", "--diff-filter=U", check=False
        ).stdout.split()
        applying = _git(
            wt,
            "log",
            "-1",
            "--format=%h %s",
            "REBASE_HEAD",
            "--",
            check=False,
        ).stdout.strip()
        if files:
            print(f"\nCONFLICT restacking {name} in {wt}")
            print(f"applying: {applying or '?'}")
            print(f"conflicted files: {', '.join(files)}")
            for file in files:
                print(f"\n--- {file} (ours = new parent, theirs = {name}) ---")
                print(
                    _git(
                        wt, "diff", "--no-color", "--", file, check=False
                    ).stdout
                )
            print(f"\nResolve the conflict and `git add` it in {wt}.")
        else:
            print(f"\nSTOPPED restacking {name} in {wt}")
            print(f"applying: {applying or '?'}")
            print(
                "The rebase stopped with no conflicted file, as after a "
                "failed --exec command or a commit that became empty."
                if not state.get("interactive")
                else "The rebase stopped with no conflicted file, as at an "
                "edit or break in the todo list, at an invalid todo list, "
                "after a failed --exec command or at a commit that became "
                "empty."
            )
            if state.get("interactive"):
                print(
                    f"Fix an invalid todo list with `git rebase --edit-todo` "
                    f"in {wt}."
                )
        if files:
            skip = "drops the commit"
        else:
            # git rebase --skip resets the worktree hard, and at an edit or
            # break the commit is already applied.
            skip = (
                f"discards uncommitted changes in {wt} and drops the commit "
                f"only if it became empty"
            )
        print(
            f"Then run `{self.prog} restack --continue`. "
            f"`{self.prog} restack --skip` {skip}, and "
            f"`{self.prog} restack --abort` restores every branch."
        )

    def run_postmove(self, state, m):
        event = RestackPostmove(
            cwd=m["worktree"],
            session=state["session"],
            branch=_short(m["ref"]),
            worktree=m["worktree"],
            old_tip=m["tip"],
            new_tip=m["new_tip"],
            passengers=tuple(_short(p) for p in m["carries"]),
        )
        try:
            emit(event)
        except HookError as error:
            raise _StopError(
                EXIT_FAILED,
                f"{event.branch}: {error}. Fix it and run `{self.prog} "
                f"restack --continue`, which runs every postmove hook "
                f"again, or add --no-hook to skip them",
            ) from None

    # The end

    def finish(self, state):
        table = self.verdicts(state)
        print()
        _print_table(
            ("branch", "kind", "old", "new", "commits", "patch"),
            [
                (
                    _short(r["branch"]),
                    r["kind"],
                    r["old"][:12],
                    r["new"][:12],
                    r["commits"],
                    r["patch"],
                )
                for r in table
            ],
        )
        skipped = self.skipped(state)
        if skipped:
            print("branches at the fork point, not restacked:")
            for ref in skipped:
                print(f"    {_short(ref)}")
        state["report"] = table
        self.save(state)
        report = self.archive()
        print(f"\nreport: {report}")
        # An edited todo list changes patches on purpose.
        ok = {"SAME"}
        if state.get("interactive"):
            ok |= {"CONTEXT-ONLY", "DIFFERS"}
        code = (
            EXIT_OK if all(r["patch"] in ok for r in table) else EXIT_DIFFERS
        )
        if state.get("interactive") and any(
            r["patch"] in ("CONTEXT-ONLY", "DIFFERS") for r in table
        ):
            print(
                "--interactive: a changed patch does not change the exit "
                "status"
            )
        if not self.clargs.no_hook:
            event = RestackFinish(
                cwd=self.cwd,
                session=state["session"],
                report=report,
                status=code,
            )
            try:
                emit(event)
            except HookError as error:
                raise _StopError(
                    EXIT_FAILED, f"{error}. Every branch moved, see {report}"
                ) from None
        return code

    def skipped(self, state):
        """Return the other local branches at the fork point, as a merged
        bottom branch is.

        """
        refs = {b["ref"] for b in state["branches"]}
        if state["target_ref"] is not None:
            refs.add(state["target_ref"])
        refs.update(_main_branches(self.git, self.project))
        return [
            ref
            for oid, ref in (
                line.split(" ", 1)
                for line in _out(
                    self.cwd,
                    "for-each-ref",
                    "--format=%(objectname) %(refname)",
                    _HEADS,
                ).split("\n")
                if line
            )
            if oid == state["fork"] and ref not in refs
        ]

    def verdicts(self, state):
        """Compare each branch's own commits before and after the move."""
        by_ref = {b["ref"]: b for b in state["branches"]}
        table = []
        for b in state["branches"]:
            new_tip = _rev(self.cwd, b["ref"])
            row = {
                "branch": b["ref"],
                "kind": b["kind"],
                "old": b["tip"],
                "new": new_tip or "",
            }
            if b["kind"] == _DROPPED:
                table.append({**row, "commits": "-", "patch": "DROPPED"})
                continue
            parent = by_ref.get(b["parent"])
            old_base = parent["tip"] if parent else state["fork"]
            if parent is None or parent["kind"] == _DROPPED:
                new_base = state["base"]
            else:
                new_base = _rev(self.cwd, parent["ref"])
            old_n = _out(
                self.cwd, "rev-list", "--count", f"{old_base}..{b['tip']}"
            )
            new_n = _out(
                self.cwd, "rev-list", "--count", f"{new_base}..{new_tip}"
            )
            commits = old_n if old_n == new_n else f"{old_n}->{new_n}"
            if state["autosquash"] and old_n != new_n:
                subjects = _out(
                    self.cwd, "log", "--format=%s", f"{old_base}..{b['tip']}"
                ).split("\n")
                fixups = sum(
                    1
                    for s in subjects
                    if s.startswith(("fixup!", "squash!", "amend!"))
                )
                if fixups and int(old_n) - int(new_n) == fixups:
                    commits += " folded"
            old_patch = _patch(self.cwd, old_base, b["tip"])
            new_patch = _patch(self.cwd, new_base, new_tip)
            if old_patch == new_patch:
                verdict = "SAME"
            elif _change_blocks(old_patch) == _change_blocks(new_patch):
                verdict = "CONTEXT-ONLY"
            else:
                verdict = "DIFFERS"
            # Content alone cannot see a branch left on the old parent.
            if not _is_ancestor(self.cwd, new_base, new_tip):
                verdict = "NOT-STACKED"
            table.append({**row, "commits": commits, "patch": verdict})
        return table

    # Resume

    def resume(self, skip):
        state = self.load()
        if state.get("interactive"):
            problems = self.editor_problems()
            if problems:
                raise _refused(problems)
        if skip:
            found = False
            for m in self.movers(state):
                if (
                    m["status"] == _REBASING
                    and _operation(self.git, m["worktree"], m["ref"]) == "ours"
                    and _rev(self.cwd, m["ref"]) == m["tip"]
                ):
                    found = True
                    break
            if not found:
                raise _refused(["--skip: no mover is stopped mid-rebase"])
        return self.drive(state, skip=skip)

    def abort(self):
        state = self.load()
        session = self.session
        by_ref = {b["ref"]: b for b in state["branches"]}
        movers = self.movers(state)

        # Reconcile: a rebase that finished without restack recording it.
        changed = False
        for m in movers:
            if m["status"] != _REBASING:
                continue
            op = _operation(self.git, m["worktree"], m["ref"])
            if op == "none" and self.tip_class(m, m["new_parent"]) == "moved":
                m["new_tip"] = _rev(self.cwd, m["ref"])
                # Nothing recorded the end of the rebase, so only git's
                # reflog can show that it moved a passenger. A passenger
                # moved since stays unrecorded, and the check refuses it.
                m["carried_tips"] = self.carried_tips(state, m)
                changed = True
            elif (
                op == "none"
                and state.get("interactive") is True
                and self.tip_class(m, m["new_parent"]) == "snapshot"
            ):
                # -i rebases a mover already in place, so a finished rebase
                # can leave it at its snapshot tip. Only the reflog tells
                # that from a rebase that never ran.
                m["carried_tips"] = self.carried_tips(state, m)
                changed = True
        if changed:
            self.save(state)

        # Check everything before anything moves.
        problems = []
        for s in state["snapshot"]:
            anchored = _rev(self.cwd, s["recovery"])
            if anchored != s["tip"] or by_ref[s["branch"]]["tip"] != s["tip"]:
                problems.append(
                    f"{_short(s['branch'])}: the recovery ref {s['recovery']} "
                    f"is at {anchored}, and state.json records "
                    f"{by_ref[s['branch']]['tip']}"
                )
        if problems:
            raise _StopError(
                EXIT_FAILED, "\n  ".join(["cannot abort:", *problems])
            )

        entries = _worktrees(self.git)
        held = {
            r.refname: str(r.path) for r in entries if r.refname is not None
        }
        named = _named_by_operations(self.git, entries)
        alone = set()
        for m in movers:
            in_place = m["status"] == _DONE and m["new_tip"] == m["tip"]
            if m["status"] == _PENDING or (
                in_place and not state.get("interactive")
            ):
                alone.add(m["ref"])
                alone.update(m["carries"])
            elif in_place:
                # An edited todo list can move a passenger and not its
                # mover. -i never takes the shortcut, which records each
                # passenger's tip as it finds it.
                alone.add(m["ref"])
                alone.update(
                    p
                    for p in m["carries"]
                    if m["carried_tips"].get(p) == by_ref[p]["tip"]
                )
        alone.update(
            b["ref"] for b in state["branches"] if b["kind"] == _DROPPED
        )

        aborts, resets, updates = [], [], []
        for b in state["branches"]:
            if b["ref"] in alone:
                continue
            name = _short(b["ref"])
            tip = _rev(self.cwd, b["ref"])
            if b["kind"] == _MOVER:
                wt = b["worktree"]
                op = _operation(self.git, wt, b["ref"])
                if tip == b["tip"] and op == "none":
                    continue
                if (
                    b["status"] == _REBASING
                    and op == "ours"
                    and (tip == b["tip"])
                ):
                    aborts.append((b, wt, _rev(wt, "HEAD")))
                    continue
                if (
                    b["new_tip"] is not None
                    and tip == b["new_tip"]
                    and op == "none"
                    and _symbolic_head(wt) == b["ref"]
                ):
                    resets.append((b, wt, tip))
                    continue
                if tip is None:
                    again = f"run `{self.prog} restack --abort` again"
                    problems.append(
                        self.unrecorded(
                            b["ref"], tip, b["tip"], held, named, again
                        )
                    )
                    continue
                problems.append(
                    f"{name}: at {tip}, operation {op}, which --abort "
                    f"cannot restore"
                )
                continue
            if tip == b["tip"]:
                continue
            recorded = by_ref[b["mover"]]["carried_tips"].get(b["ref"])
            if recorded is not None and tip == recorded:
                wt = held.get(b["ref"])
                if wt is not None:
                    if (
                        _operation(self.git, wt, b["ref"]) == "none"
                        and _symbolic_head(wt) == b["ref"]
                    ):
                        resets.append((b, wt, tip))
                        continue
                elif b["ref"] not in named:
                    updates.append((b, tip))
                    continue
            mover = _short(b["mover"])
            if (
                recorded is None
                and tip is not None
                and _rev(self.cwd, b["mover"]) is None
            ):
                # The reconcile proves a passenger from its mover's
                # rebase, which it cannot read while the mover is gone.
                problems.append(
                    f"{name}: at {tip}. restack can check this tip only "
                    f"once {mover} exists. Restore {mover} as its own line "
                    f"says, then "
                    f"run `{self.prog} restack --abort` again."
                )
                continue
            if tip is None or recorded is None:
                again = f"run `{self.prog} restack --abort` again"
                problems.append(
                    self.unrecorded(
                        b["ref"], tip, b["tip"], held, named, again
                    )
                )
                continue
            problems.append(
                f"{name}: at {tip}, not at its recorded new tip "
                f"{recorded}, or in use in a worktree"
            )
        if problems:
            raise _StopError(
                EXIT_FAILED, "\n  ".join(["cannot abort:", *problems])
            )

        # Restore: anchor what is about to be discarded, then restore.
        discards = [(b, tip) for b, _wt, tip in aborts if tip != b["tip"]]
        discards += [(b, tip) for b, _wt, tip in resets]
        discards += updates
        lines, rows = [], []
        for b, tip in discards:
            aref = self.recovery_ref(session, "aborted", b["ref"])
            existing = _rev(self.cwd, aref)
            if existing is None:
                lines.append(f"create {aref} {tip}")
            elif existing != tip:
                if not _is_ancestor(self.cwd, existing, tip):
                    raise _StopError(
                        EXIT_FAILED,
                        f"{aref} is at {existing}, not {tip}. Check what it "
                        f"holds, then delete it with:\n"
                        f"    git update-ref -d {shlex.quote(aref)} "
                        f"{existing}",
                    )
                lines.append(f"update {aref} {tip} {existing}")
            rows.append({"branch": b["ref"], "tip": tip, "aborted": aref})
        self.update_refs(lines, "cannot anchor the tips --abort discards")
        if rows:
            print("discarded tips, kept under these refs:")
            _print_table(
                ("branch", "discarded tip", "aborted ref"),
                [(_short(r["branch"]), r["tip"], r["aborted"]) for r in rows],
            )
            kept = {r["branch"]: r for r in state["aborted"]}
            kept.update({r["branch"]: r for r in rows})
            state["aborted"] = list(kept.values())
            self.save(state)

        for b, wt, _tip in aborts:
            proc = _git(wt, "rebase", "--abort", check=False)
            if proc.returncode != 0:
                raise _StopError(
                    EXIT_FAILED,
                    f"{_short(b['ref'])}: git rebase --abort failed in "
                    f"{wt}:\n{proc.stderr.strip()}",
                )
        for b, wt, _tip in resets:
            proc = _git(wt, "reset", "-q", "--keep", b["tip"], check=False)
            if proc.returncode != 0:
                raise _StopError(
                    EXIT_FAILED,
                    f"{_short(b['ref'])}: git reset --keep failed in "
                    f"{wt}:\n{proc.stderr.strip()}",
                )
        self.update_refs(
            [f"update {b['ref']} {b['tip']} {tip}" for b, tip in updates],
            "cannot restore "
            + ", ".join(_short(b["ref"]) for b, _tip in updates),
        )
        dest = self.archive()
        print(f"every branch is back at its snapshot tip. Session: {dest}")
        return EXIT_OK


class _Discovery:
    """Work out the stack, its parents, anchors and carry sets, and collect
    every reason to refuse.

    """

    def __init__(self, restack, check):
        self.r = restack
        self.cwd = restack.cwd
        self.check = check
        self.a = restack.clargs

    def branch_ref(self, name, what, problems):
        ref = name if name.startswith(_HEADS) else _HEADS + name
        if name.startswith("-") or not _ref_format_ok(self.cwd, ref):
            problems.append(f"{what} {name} is not a valid branch name")
            return None
        return ref

    def commitish(self, value, what, problems):
        if value.startswith("-"):
            problems.append(f"{what} {value} is not a commit")
            return None
        oid = _rev(self.cwd, value)
        if oid is None:
            problems.append(f"{what} {value} is not a commit")
        return oid

    def run(self, problems):
        a = self.a
        cwd = self.cwd
        self.heads = {}
        for line in _out(
            cwd, "for-each-ref", "--format=%(objectname) %(refname)", _HEADS
        ).split("\n"):
            if line:
                oid, ref = line.split(" ", 1)
                self.heads[ref] = oid

        # The top.
        inside = _git(
            cwd, "rev-parse", "--is-inside-work-tree", check=False
        ).stdout.strip()
        if a.branch:
            top = self.branch_ref(a.branch, "<branch>", problems)
        elif inside != "true":
            raise _refused(
                [
                    *problems,
                    "name the top <branch>, since there is no work tree here",
                ]
            )
        else:
            top = _symbolic_head(cwd)
            if top is None or not top.startswith(_HEADS):
                raise _refused(
                    [*problems, "HEAD is detached, so name the top <branch>"]
                )
        if top is not None and top not in self.heads:
            problems.append(f"{_short(top)} is not a local branch")
            top = None
        if top is None:
            raise _refused(problems)
        self.top = top

        target_ref, target_oid, target_text = self.target(top, problems)
        if target_oid is None:
            raise _refused(problems)

        # The fork point.
        if a.upstream:
            fork = self.commitish(a.upstream, "--upstream", problems)
            how = "--upstream"
            if fork is not None and not _is_ancestor(cwd, fork, top):
                problems.append(
                    f"--upstream {a.upstream} is not an ancestor of "
                    f"{_short(top)}"
                )
                fork = None
        else:
            fork, how = None, "fork-point"
            # fork_point rejects a commit id, which has no reflog to search.
            if target_ref is not None:
                with _as_failure():
                    fork = self.r.git.fork_point(target_ref, top)
            if fork is None and target_ref and target_ref.startswith(_HEADS):
                problems.append(
                    f"the fork point of {_short(top)} from {target_text} is "
                    f"not in {target_text}'s reflog. A rewritten "
                    f"{target_text} would replay its old commits, so give "
                    f"the old base with --upstream"
                )
                raise _refused(problems)
            if fork is None:
                proc = _git(cwd, "merge-base", target_oid, top, check=False)
                fork, how = proc.stdout.strip() or None, "merge-base"
        if fork is None:
            problems.append(
                f"{_short(top)} and {target_text} have no common ancestor"
            )
            raise _refused(problems)
        print(f"fork point {fork[:12]}, found by {how}")
        self.fork = fork

        base = target_oid
        if a.onto:
            base = self.commitish(a.onto, "--onto", problems)
            if base is None:
                raise _refused(problems)

        drops = {
            ref
            for ref in (self.branch_ref(d, "--drop", problems) for d in a.drop)
            if ref is not None
        }
        not_rewritten = set()
        for name in a.not_rewritten:
            ref = self.branch_ref(name, "--not-rewritten", problems)
            if ref is not None and ref not in self.heads:
                problems.append(
                    f"--not-rewritten {name} is not a local branch"
                )
            elif ref is not None:
                not_rewritten.add(ref)

        # The stack.
        excluded = {target_ref} if target_ref else set()
        commits = _revs(cwd, [top], [fork])
        stack = {
            ref
            for ref, oid in self.heads.items()
            if oid in commits and ref not in excluded
        }
        stack.add(top)
        siblings = {}
        for ref in self.heads:
            if ref in stack or ref in excluded:
                continue
            proc = _git(cwd, "merge-base", ref, top, check=False)
            base_of = proc.stdout.strip()
            if proc.returncode == 0 and not _is_ancestor(cwd, base_of, fork):
                siblings[ref] = _is_ancestor(cwd, top, ref)
        if siblings:
            whole = stack | set(siblings)
            if not self.take_tree(whole, siblings, problems):
                raise _refused(problems)
            stack = whole
            commits = _revs(cwd, [self.heads[r] for r in stack], [fork])

        if target_oid in commits:
            problems.append(
                f"the target {target_text} is inside the stack, so pass "
                f"another --target"
            )
        if a.onto and base in commits:
            problems.append(f"--onto {a.onto} is inside the stack")

        merges = _out(
            cwd,
            "rev-list",
            "--merges",
            *[self.heads[r] for r in stack],
            "--not",
            fork,
            "--",
        ).split()
        if merges:
            problems.append(
                f"the stack holds the merge commit {merges[0]}, and restack "
                f"rebases linear history only"
            )

        for main in _main_branches(self.r.git, self.r.project):
            if main in stack:
                problems.append(
                    f"the main branch {_short(main)} is in the stack. Pass "
                    f"--target to name what the stack goes onto"
                )

        for ref in sorted(drops):
            if ref not in stack:
                problems.append(f"--drop {_short(ref)} is not in the stack")
        if top in drops:
            problems.append("--drop cannot name the top")

        self.rewritten(commits, not_rewritten, target_ref, problems)

        entries = _worktrees(self.r.git)
        held = {}
        for entry in entries:
            if entry.refname in stack:
                held[entry.refname] = entry
        branches = self.order(stack, drops, held)
        if problems:
            raise _refused(problems)
        self.parents(branches, problems)
        self.check_drops(branches, problems)
        if problems:
            raise _refused(problems)
        self.carry(branches, problems)
        self.preflight(branches, held, entries, problems)
        if a.autosquash:
            self.squashes(branches, problems)
        if problems:
            raise _refused(problems)

        state = {
            "version": _STATE_VERSION,
            "mode": _MODE,
            "session": None,
            "section": self.r.ns,
            "exec": a.exec_cmd,
            "autosquash": bool(a.autosquash),
            "fork": fork,
            "base": base,
            "target": target_text,
            "target_ref": target_ref,
            "top": top,
            "branches": branches,
            "snapshot": [],
            "aborted": [],
        }
        # An older restack refuses a state with an unknown key.
        if a.interactive:
            state["interactive"] = True
        return state

    def target(self, top, problems):
        """Return the target's full ref, or None, its commit, and its name
        for messages.

        """
        cwd = self.cwd
        a = self.a
        if a.target:
            oid = self.commitish(a.target, "--target", problems)
            ref = None
            if oid is not None:
                full = _git(
                    cwd,
                    "rev-parse",
                    "--symbolic-full-name",
                    a.target,
                    check=False,
                ).stdout.strip()
                ref = full or None
            return ref, oid, a.target

        upstream = _out(
            cwd, "for-each-ref", "--format=%(upstream)", top
        ).strip()
        remote = _git(
            cwd,
            "config",
            "--get",
            f"branch.{_short(top)}.remote",
            check=False,
        ).stdout.strip()
        namesake = f"refs/remotes/{remote}/{_short(top)}"
        if upstream and upstream != namesake:
            oid = _rev(cwd, upstream)
            if oid is None:
                problems.append(
                    f"the upstream {upstream} of {_short(top)} does not "
                    f"resolve. Pass --target"
                )
            return upstream, oid, _short(upstream)

        branches = list(self.r.project.iterbranches())
        remotes = list(self.r.project.iterremotes())
        if len(branches) > 1 or len(remotes) > 1:
            problems.append(
                "the project has more than one branch or remote, so pass "
                "--target"
            )
            return None, None, ""
        if branches:
            branch = branches[0]
        else:
            main = self.r.git.get_main_branch()
            if not main:
                problems.append(
                    "cannot tell the project's main branch, so pass --target"
                )
                return None, None, ""
            branch = _short(main)
        remote = remotes[0] if remotes else "origin"
        ref = f"refs/remotes/{remote}/{branch}"
        oid = _rev(cwd, ref)
        if oid is None:
            problems.append(f"the default target {ref} does not resolve")
        return ref, oid, f"{remote}/{branch}"

    def take_tree(self, whole, siblings, problems):
        """Return whether to restack the whole tree that holds the top."""
        if self.a.tree:
            return True
        lines = []
        for ref in sorted(whole):
            note = ""
            if ref in siblings:
                note = "  (above the top)" if siblings[ref] else "  (a fork)"
            lines.append(f"    {_short(ref)}{note}")
        tree = "\n".join(lines)
        if not self.check and sys.stdin.isatty():
            print(
                f"Other branches share commits with {_short(self.top)} and "
                f"would be left on the old base:\n{tree}"
            )
            answer = input("Restack the whole tree? [y/N] ").strip().lower()
            if answer in ("y", "yes"):
                return True
            problems.append("aborted at the prompt, nothing moved")
            return False
        problems.append(
            "other branches share commits with the top and would be left on "
            f"the old base. Pass --tree to restack the whole tree:\n{tree}"
        )
        return False

    def rewritten(self, commits, not_rewritten, target_ref, problems):
        """Refuse a branch rewritten after the stack was built on it."""
        for ref, oid in sorted(self.heads.items()):
            if ref in (self.top, target_ref) or ref in not_rewritten:
                continue
            entries = _git(
                self.cwd, "rev-list", "--walk-reflogs", ref, "--", check=False
            ).stdout.split()
            for entry in entries:
                if entry in commits and not _is_ancestor(self.cwd, entry, oid):
                    name = _short(ref)
                    problems.append(
                        f"{name} once held {entry}, which the stack holds, "
                        f"and no longer does, so it was rewritten. Pass "
                        f"--target {name} to restack onto it, or "
                        f"--not-rewritten {name} when the stack should keep "
                        f"that commit"
                    )
                    break

    def order(self, stack, drops, held):
        cwd = self.cwd
        branches = []
        for ref in stack:
            tip = self.heads[ref]
            distance = int(
                _out(cwd, "rev-list", "--count", f"{self.fork}..{tip}")
            )
            if ref in drops:
                kind = _DROPPED
            elif ref in held:
                kind = _MOVER
            else:
                kind = _PASSENGER
            branches.append(
                {
                    "ref": ref,
                    "kind": kind,
                    "tip": tip,
                    "parent": None,
                    "_distance": distance,
                }
            )
        branches.sort(
            key=lambda b: (b["_distance"], b["kind"] != _DROPPED, b["ref"])
        )
        for b in branches:
            del b["_distance"]
            if b["kind"] == _MOVER:
                b.update(
                    worktree=str(held[b["ref"]].path),
                    anchor=None,
                    carries=[],
                    status=_PENDING,
                    new_parent=None,
                    new_tip=None,
                    carried_tips={},
                    hook=None,
                )
            elif b["kind"] == _PASSENGER:
                b["mover"] = None
        return branches

    def parents(self, branches, problems):
        cwd = self.cwd
        for i, b in enumerate(branches):
            for before in reversed(branches[:i]):
                if _is_ancestor(cwd, before["tip"], b["tip"]):
                    b["parent"] = before["ref"]
                    break
        tips = {b["ref"]: b["tip"] for b in branches}
        for i, b in enumerate(branches):
            for c in branches[i + 1 :]:
                if b["parent"] != c["parent"]:
                    continue
                parent_tip = tips[b["parent"]] if b["parent"] else self.fork
                fork = _out(cwd, "merge-base", b["tip"], c["tip"])
                if fork != parent_tip:
                    problems.append(
                        f"{_short(b['ref'])} and {_short(c['ref'])} fork at "
                        f"{fork}, which no branch names, so each would "
                        f"replay it. Name it with `git branch <name> {fork}`"
                    )

    def check_drops(self, branches, problems):
        by_ref = {b["ref"]: b for b in branches}
        dropped_tips = {}
        for b in branches:
            if b["kind"] != _DROPPED:
                continue
            dropped_tips[b["tip"]] = b["ref"]
            parent = by_ref.get(b["parent"])
            if parent is not None and parent["kind"] != _DROPPED:
                problems.append(
                    f"--drop {_short(b['ref'])} needs its parent "
                    f"{_short(parent['ref'])} dropped too"
                )
        for b in branches:
            if b["kind"] == _PASSENGER and b["tip"] in dropped_tips:
                problems.append(
                    f"{_short(b['ref'])} is at the tip of the dropped "
                    f"{_short(dropped_tips[b['tip']])}, so pass --drop "
                    f"{_short(b['ref'])} too"
                )

    def carry(self, branches, problems):
        by_ref = {b["ref"]: b for b in branches}
        carried = set()
        for m in branches:
            if m["kind"] != _MOVER:
                continue
            anchor = by_ref.get(m["parent"])
            while anchor is not None and not (
                anchor["kind"] in (_MOVER, _DROPPED)
                or anchor["ref"] in carried
            ):
                anchor = by_ref.get(anchor["parent"])
            m["anchor"] = anchor["ref"] if anchor else None
            up = anchor["tip"] if anchor else self.fork
            span = _revs(self.cwd, [m["tip"]], [up])
            for p in branches:
                if (
                    p["kind"] == _PASSENGER
                    and p["ref"] not in carried
                    and p["tip"] in span
                ):
                    m["carries"].append(p["ref"])
                    p["mover"] = m["ref"]
                    carried.add(p["ref"])
        for p in branches:
            if p["kind"] == _PASSENGER and p["mover"] is None:
                problems.append(
                    f"{_short(p['ref'])} has no worktree and no checked out "
                    f"branch above it to carry it. Check it out in a "
                    f"worktree"
                )

    def preflight(self, branches, held, entries, problems):
        if self.top not in held:
            problems.append(
                f"no worktree has the top {_short(self.top)} checked out"
            )
        for ref, entry in held.items():
            path = str(entry.path)
            if entry.prunable:
                problems.append(f"{_short(ref)}: {path} is prunable")
            elif not os.path.isdir(path):
                problems.append(f"{_short(ref)}: {path} is missing")
        stack = {b["ref"] for b in branches}
        for ref in sorted(_named_by_operations(self.r.git, entries) & stack):
            problems.append(
                f"{_short(ref)} is being rebased or bisected in a worktree"
            )
        for b in branches:
            if b["kind"] != _MOVER:
                continue
            path = b["worktree"]
            name = _short(b["ref"])
            if held[b["ref"]].prunable or not os.path.isdir(path):
                continue
            if _symbolic_head(path) != b["ref"]:
                problems.append(f"{name}: {path} has another HEAD")
            with _as_failure():
                ops = self.r.git.get_operations_in_progress(path)
            for op in ops:
                problems.append(
                    f"{name}: {path} has {op}, finish or abort that "
                    f"operation first"
                )
            dirty = _out(path, "status", "--porcelain", "--untracked-files=no")
            if dirty:
                problems.append(f"{name}: {path} has tracked changes")

    def squashes(self, branches, problems):
        """Refuse a fixup!, squash! or amend! commit whose target is in
        another branch's own commits.

        """
        by_ref = {b["ref"]: b for b in branches}
        owned = {}
        for b in branches:
            parent = by_ref.get(b["parent"])
            base = parent["tip"] if parent else self.fork
            log = _out(
                self.cwd,
                "log",
                "--reverse",
                "--format=%H %s",
                f"{base}..{b['tip']}",
                "--",
            )
            owned[b["ref"]] = [
                tuple(line.split(" ", 1)) if " " in line else (line, "")
                for line in log.split("\n")
                if line
            ]
        for b in branches:
            commits = owned[b["ref"]]
            for i, (_oid, subject) in enumerate(commits):
                if not _SQUASH.match(subject):
                    continue
                wanted = subject
                while _SQUASH.match(wanted):
                    wanted = _SQUASH.sub("", wanted, count=1)
                if self.find_target(wanted, commits[:i]):
                    continue
                for other, other_commits in owned.items():
                    if other != b["ref"] and self.find_target(
                        wanted, other_commits
                    ):
                        problems.append(
                            f"--autosquash: {_short(b['ref'])} has "
                            f"{subject!r}, whose target is in "
                            f"{_short(other)}"
                        )
                        break

    def find_target(self, wanted, commits):
        if not wanted:
            return False
        oid = None if wanted.startswith("-") else _rev(self.cwd, wanted)
        for commit, subject in commits:
            if (
                subject == wanted
                or subject.startswith(wanted)
                or (oid == commit)
            ):
                return True
        return False


def command_restack(git, gitproject, project, clargs):
    """Implement git-project restack."""
    return _Restack(git, project, clargs).main()


class RestackPlugin(Plugin):
    """
    The restack command rebases a stack of branches, each in the worktree
    that has it checked out.

    Summary::

      git <project> restack [--target <ref>] [--onto <ref>]
                            [--upstream <commit>] [--exec <cmd>]
                            [--drop <branch>]... [--not-rewritten <branch>]...
                            [--tree] [--autosquash | --no-autosquash]
                            [--interactive] [--dry-run] [--no-hook] [<branch>]
                            [--dry-run] [--no-hook] [<branch>]
      git <project> restack --continue [--no-hook]
      git <project> restack --skip [--no-hook]
      git <project> restack --abort
      git <project> restack --check [<selection options>] [<branch>]

    A stack is a series of branches, each built on the one below it. Plain
    ``git rebase --update-refs`` skips a branch that a worktree has checked
    out, so it cannot move a stack whose branches live in worktrees.
    restack rebases each checked out branch, a mover, in its own worktree
    onto the new tip of the branch below it. A branch that no worktree has
    checked out, a passenger, rides along on the rebase of the mover above
    it.

    <branch> is the top of the stack, by default the current branch. It
    must be given where the current directory has no work tree, as in an
    umbrella. ``--target`` is what the stack goes onto. By default it is
    the top's upstream. When the top has no upstream, or its upstream is
    its own namesake on the remote, as after ``push -u``, it is
    ``<remote>/<branch>`` from the project's remote and branch, or
    ``origin`` and the repository's main branch when those are unset.
    restack refuses when either has more than one value.

    The stack starts at the fork point, the commit ``--upstream`` names,
    or else ``git merge-base --fork-point`` of the target and the top, or
    else their merge base. restack prints which one it used. When the
    target is a local branch and the fork point is not in its reflog,
    restack refuses unless ``--upstream`` is given, since a rewritten
    target would make the merge base replay its old commits. Every local
    branch whose tip is above the fork point and below the top is in the
    stack. ``--onto`` gives a new base other than the target.

    restack refuses, before anything moves, when:

    - the stack holds a merge commit or the project's main branch
    - another local branch once held a commit of the stack and was
      rewritten since, as after an amend or a ``reset --hard``. Pass
      ``--target`` to restack onto that branch, or ``--not-rewritten``
      to keep the commit
    - other branches share commits with the stack, which shows the tree.
      On a terminal restack asks whether to restack the whole tree, and
      ``--tree`` answers yes
    - two branches fork at a commit no branch names
    - a passenger has no mover above it
    - a mover's worktree has tracked changes or an operation under way,
      a worktree is prunable or missing, or no worktree has the top
    - a restack is already in progress, or another holds the lock

    ``--drop <branch>`` leaves a squash-merged branch's commits out. The
    parent of a dropped branch must be dropped too. ``--exec <cmd>`` runs
    a command after each rebased commit, as ``git rebase --exec`` does.
    ``--autosquash`` folds ``fixup!``, ``squash!`` and ``amend!`` commits
    and refuses one whose target is on another branch. The config
    boolean ``<project>.restack.autosquash`` gives the default, and
    ``--no-autosquash`` overrides it. git's own ``rebase.autoSquash`` has
    no effect. ``--check`` runs the checks alone, and
    ``--dry-run`` also prints each ``git rebase``. Neither writes
    anything.

    ``--interactive`` (``-i``) runs each mover's rebase with
    ``--interactive``, so git opens its todo list for editing, and every
    mover is rebased, even one already in place. A stop at an ``edit``
    or ``break`` line exits with status 3, as a conflict does, and
    ``--continue`` rebases the rest interactively too. A rebase that
    ends with no rebase in progress and the branch unmoved, as when the
    todo list is emptied or the editor fails, also exits with status 3.
    Run ``restack --continue`` to open it again, or ``restack --abort``.
    When stdin is not a terminal, restack refuses unless
    ``GIT_SEQUENCE_EDITOR`` or ``sequence.editor`` names the editor.
    Under ``--interactive``, a changed patch does not change the exit
    status.

    restack anchors each branch's old tip under
    ``refs/<project>-restack/<session>/snapshot/`` and keeps its state in
    ``<project>-restack/state.json`` in the git common directory. A
    conflict stops the rebase and restack exits with status 3. Resolve it
    in that worktree, then run ``restack --continue`` from any worktree,
    or ``restack --skip`` to drop the commit. ``restack --abort`` puts
    every branch that moved back at its old tip, and keeps each tip it
    discards under ``.../<session>/aborted/``. Finished and aborted
    sessions move to ``<project>-restack/history/``, and their refs and
    history files are deleted after 30 days.

    At the end restack compares each branch's own commits before and after
    the move. ``SAME`` means the patch is unchanged, ``CONTEXT-ONLY`` that
    only its context moved, ``DIFFERS`` that it changed and
    ``NOT-STACKED`` that the branch is not on its new parent.

    The exit status is 0 when every branch is ``SAME``, or with
    ``--interactive`` ``SAME``, ``CONTEXT-ONLY`` or ``DIFFERS``, 1 when
    some branch is not, 2 for a refusal, 3 for a conflict, a stopped
    ``--exec``, any other stop mid-rebase or, under ``--interactive``, a
    rebase that left its branch unmoved, and 4 for a git, hook or
    internal failure.

    restack emits two events. ``restack.postmove`` fires in each mover's
    worktree after it moves, and ``restack.finish`` fires once at the end.
    Plugins may subscribe to them, and each also runs a config command
    through ``sh -c``. The command is in
    ``<project>.hook.restack.postmove.command`` or
    ``<project>.hook.restack.finish.command``. When that key is unset,
    restack reads the older ``<project>.restack.postmove`` or
    ``<project>.restack.finish``. A key set to the empty string runs no
    command. The command reads ``GIT_PROJECT_RESTACK_*`` environment
    variables: ``EVENT``, ``SESSION``, and for postmove ``BRANCH``,
    ``WORKTREE``, ``OLD_TIP``, ``NEW_TIP`` and ``PASSENGERS``, and for
    finish ``REPORT`` and ``STATUS``. It uses the terminal, unless
    ``<project>.hook.<event>.timeout`` gives it a number of seconds. Then
    it runs in its own session with no standard input, and is stopped
    when the time runs out.

    restack checks each command and timeout before it changes anything,
    and refuses a command that does not parse or a timeout that is not a
    whole number from 1 to 86400. A failed postmove subscriber or command
    stops restack with status 4 and runs no later one. ``--continue``
    delivers that postmove event to every subscriber again, so a
    subscriber must be safe to run twice. Every finish subscriber runs,
    and any failure gives status 4. ``--no-hook`` delivers neither event,
    to plugins or to config commands.

    See also::

      multirepo
      worktree

    """

    def __init__(self):
        super().__init__("restack")

    def add_arguments(
        self, git, gitproject, project, parser_manager, plugin_manager
    ):
        """Add arguments for 'git-project restack.'"""
        parser = add_top_level_command(
            parser_manager,
            "restack",
            "restack",
            help="Rebase a stack of branches in their worktrees",
        )

        add_plugin_version_argument(parser)

        parser.set_defaults(func=command_restack, write_project_defaults=False)

        parser.add_argument(
            "--target",
            complete="committish",
            help="What the stack goes onto, by default the top's upstream",
        )
        parser.add_argument(
            "--onto",
            complete="committish",
            help="A new base other than the target",
        )
        parser.add_argument(
            "--upstream",
            complete="committish",
            help="The old base, when the fork point cannot be found",
        )
        parser.add_argument(
            "--exec",
            dest="exec_cmd",
            metavar="CMD",
            help="Run CMD after each rebased commit",
        )
        parser.add_argument(
            "--drop",
            action="append",
            default=[],
            complete="branch",
            metavar="BRANCH",
            help="Leave the commits of a squash-merged branch out",
        )
        parser.add_argument(
            "--not-rewritten",
            action="append",
            default=[],
            complete="branch",
            metavar="BRANCH",
            help="Pass over BRANCH in the rewritten-branch check",
        )
        parser.add_argument(
            "--tree",
            action="store_true",
            help="Restack every branch that shares commits with the stack",
        )
        # None leaves the choice to <project>.restack.autosquash.
        parser.add_argument(
            "--autosquash",
            action="store_true",
            default=None,
            help="Fold fixup!, squash! and amend! commits while rebasing",
        )
        parser.add_argument(
            "--no-autosquash",
            dest="autosquash",
            action="store_false",
            default=None,
            help=(
                "Do not fold fixup!, squash! and amend! commits, whatever "
                "<project>.restack.autosquash says"
            ),
        )
        parser.add_argument(
            "-i",
            "--interactive",
            action="store_true",
            help="Open each mover's rebase todo list for editing",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the plan and each git rebase, and change nothing",
        )
        parser.add_argument(
            "--no-hook", action="store_true", help="Run no restack hook"
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Run the checks alone and change nothing",
        )
        parser.add_argument(
            "--continue",
            dest="continue_",
            action="store_true",
            help="Go on after a conflict was resolved",
        )
        parser.add_argument(
            "--skip",
            action="store_true",
            help="Drop the commit that stopped the rebase and go on",
        )
        parser.add_argument(
            "--abort",
            action="store_true",
            help="Put every branch back at its old tip",
        )
        parser.add_argument(
            "branch",
            nargs="?",
            complete="branch",
            help="The top of the stack, by default the current branch",
        )
