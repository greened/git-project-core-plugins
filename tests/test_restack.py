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

import datetime
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import git_project
import pytest
from git_project import events

import git_project_core_plugins.restack as restack

# The installed program, so the tests run what a user runs.
EXE = str(Path(sys.executable).parent / "git-project")


def _git(*args, cwd, check=True):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


class _Repo:
    """A clone of a bare remote, with helpers to build a stack in it."""

    def __init__(self, base, branch="main", project=True):
        self.base = base
        self.remote = base / "remote.git"
        self.path = base / "repo"
        self.main = branch
        _git("init", "-q", "--bare", "-b", branch, str(self.remote), cwd=base)
        _git("init", "-q", "-b", branch, str(self.path), cwd=base)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        if project:
            self.git("config", "project.branch", branch)
            self.git("config", "project.remote", "origin")
        self.git("remote", "add", "origin", str(self.remote))
        self.commit("main.txt", "main\n", "main 1")
        self.git("push", "-q", "-u", "origin", branch)

    @property
    def state_dir(self):
        return self.path / ".git" / "project-restack"

    @property
    def state_file(self):
        return self.state_dir / "state.json"

    def state(self):
        return json.loads(self.state_file.read_text())

    def write_state(self, state):
        self.state_file.write_text(json.dumps(state))

    def history(self):
        files = sorted((self.state_dir / "history").glob("*.json"))
        return [json.loads(f.read_text()) for f in files]

    def git(self, *args, cwd=None, check=True):
        return _git(*args, cwd=cwd or self.path, check=check)

    def out(self, *args, cwd=None):
        return self.git(*args, cwd=cwd).stdout.strip()

    def commit(self, name, text, message, cwd=None):
        cwd = cwd or self.path
        (Path(cwd) / name).write_text(text)
        self.git("add", name, cwd=cwd)
        self.git("commit", "-q", "-m", message, cwd=cwd)
        return self.out("rev-parse", "HEAD", cwd=cwd)

    def tip(self, branch):
        return self.out("rev-parse", f"refs/heads/{branch}")

    def worktree(self, branch):
        path = self.base / f"wt-{branch.replace('/', '-')}"
        self.git("worktree", "add", "-q", str(path), branch)
        return path

    def branch(self, name, start, files=(), worktree=True):
        """Make branch name at start with one commit per file, each holding
        its own name. Return the worktree path, or None without one.

        """
        self.git("branch", name, start)
        if not files and not worktree:
            return None
        path = self.worktree(name)
        for item in files:
            file, text = item if isinstance(item, tuple) else (item, None)
            text = f"{file}\n" if text is None else text
            self.commit(file, text, f"{name}: {file}", cwd=path)
        if not worktree:
            self.git("worktree", "remove", str(path))
            return None
        return path

    def advance_main(self, name="main2.txt", text="more\n"):
        self.commit(name, text, f"main: {name}")
        self.git("push", "-q", "origin", self.main)

    def refs(self):
        return self.out("for-each-ref", "--format=%(objectname) %(refname)")

    def run(self, *args, cwd=None):
        return subprocess.run(
            [EXE, "restack", *args],
            cwd=cwd or self.path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )

    def log(self, branch, base="main"):
        return self.out("log", "--format=%s", f"{base}..{branch}").split("\n")

    def on(self, branch, base="main"):
        """Return whether branch sits on base's tip."""
        return self.out("merge-base", branch, base) == self.tip(base)

    def recovery_refs(self):
        return self.out(
            "for-each-ref", "--format=%(refname)", "refs/project-restack/"
        ).split()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_EDITOR", "true")
    return _Repo(tmp_path.resolve())


def _linear(repo, advance=True):
    """main <- A <- B <- C, each in a worktree. Then main moves."""
    paths = SimpleNamespace()
    paths.A = repo.branch("A", "main", ["a.txt"])
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    if advance:
        repo.advance_main()
    return paths


def _amended(repo, conflict=False):
    """main <- A <- B <- C, each in a worktree, then A amended. With
    conflict, B also edits a.txt, so it conflicts with the amend.

    """
    paths = SimpleNamespace()
    paths.A = repo.branch("A", "main", ["a.txt"])
    files = [("a.txt", "a.txt\nb\n")] if conflict else []
    paths.B = repo.branch("B", "A", [*files, "b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    (paths.A / "a.txt").write_text("A2\n")
    repo.git("commit", "-q", "-a", "--amend", "--no-edit", cwd=paths.A)
    return paths


def _conflict_on_c(repo):
    """The linear stack, with C editing main.txt as main does, so C
    conflicts.

    """
    paths = SimpleNamespace()
    paths.A = repo.branch("A", "main", ["a.txt"])
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", [("main.txt", "C\n")])
    repo.advance_main("main.txt", "main\nmore\n")
    return paths


def _resolve(repo, path, name, text):
    (path / name).write_text(text)
    repo.git("add", name, cwd=path)


def _output(result):
    return result.stdout + result.stderr


def _fail_hook(repo, branch, log=None):
    """Make the postmove hook fail for branch, logging every run to log."""
    command = f'[ "$GIT_PROJECT_RESTACK_BRANCH" != {branch} ]'
    if log is not None:
        command = (
            f'echo "$GIT_PROJECT_RESTACK_BRANCH" >> {log} && '
            f"{{ [ -e {log}.ok ] || {command}; }}"
        )
    repo.git("config", "project.restack.postmove", command)


def _clargs(**kwargs):
    values = {
        "target": None,
        "onto": None,
        "upstream": None,
        "exec_cmd": None,
        "drop": [],
        "not_rewritten": [],
        "tree": False,
        "autosquash": False,
        "interactive": False,
        "dry_run": False,
        "no_hook": False,
        "check": False,
        "continue_": False,
        "skip": False,
        "abort": False,
        "branch": None,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def _in_process(monkeypatch, cwd, subscribers=(), **kwargs):
    """Run restack in this process. subscribers holds (event class,
    callback) pairs to subscribe.

    """
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", [EXE])
    git = git_project.Git()
    project = git_project.Project.get(git, "project", set_defaults=False)
    registry = events.Registry("project", str(cwd))
    for event_class, callback in subscribers:
        registry.add(event_class, callback, "test")
    with events.active(registry):
        return restack.command_restack(git, None, project, _clargs(**kwargs))


# A linear stack


def test_linear_restack(repo):
    paths = _linear(repo)
    old = {name: repo.tip(name) for name in "ABC"}

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.on("A")
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]
    for name in "ABC":
        path = getattr(paths, name)
        head = repo.out("symbolic-ref", "HEAD", cwd=path)
        assert head == f"refs/heads/{name}"
        assert repo.tip(name) != old[name]
        assert repo.out("status", "--porcelain", cwd=path) == ""
    assert result.stdout.count("SAME") == 3
    assert not repo.state_file.exists()
    (report,) = repo.history()
    assert [r["patch"] for r in report["report"]] == ["SAME"] * 3
    # The recovery refs outlive the run.
    session = report["session"]
    for name in "ABC":
        ref = f"refs/project-restack/{session}/snapshot/{name}"
        assert repo.out("rev-parse", ref) == old[name]


def test_rerun_of_a_finished_restack_does_nothing(repo):
    paths = _linear(repo)
    assert repo.run(cwd=paths.C).returncode == 0
    refs = repo.refs()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.out(
        "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/"
    ) == "\n".join(line for line in refs.split("\n") if " refs/heads/" in line)
    assert result.stdout.count("already in place") == 3


def test_check_and_dry_run_write_nothing(repo):
    paths = _linear(repo)
    refs = repo.refs()

    check = repo.run("--check", cwd=paths.C)
    dry = repo.run("--dry-run", cwd=paths.C)

    assert check.returncode == 0, _output(check)
    assert dry.returncode == 0, _output(dry)
    assert f"git -C {paths.A} rebase --merge" in dry.stdout
    assert "<new tip of A>" in dry.stdout
    assert repo.refs() == refs
    assert not repo.state_dir.exists()


def test_branch_with_no_worktree_here_needs_a_name(repo):
    paths = _linear(repo)
    store = repo.base / "bare.git"
    repo.git("clone", "-q", "--bare", str(repo.path), str(store))

    result = repo.run(cwd=store)

    assert result.returncode == 2, _output(result)
    assert "name the top <branch>" in result.stderr
    assert repo.run("--check", "C", cwd=paths.A).returncode == 0


def test_amended_lower_branch_needs_target(repo):
    paths = _amended(repo)
    repo.git("push", "-q", "-u", "origin", "C", cwd=paths.C)
    refs = repo.refs()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "--target A" in result.stderr
    assert repo.refs() == refs

    result = repo.run("--target", "A", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.on("B", "A")
    assert repo.log("C", "A") == ["C: c.txt", "B: b.txt"]


def test_merged_bottom_branch_is_skipped(repo):
    paths = _linear(repo, advance=False)
    repo.git("merge", "-q", "--ff-only", "A")
    repo.git("push", "-q", "origin", "main")
    repo.advance_main()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "branches at the fork point, not restacked:\n    A\n" in (
        result.stdout
    )
    assert repo.log("C") == ["C: c.txt", "B: b.txt"]


def test_skipped_lists_a_local_namesake_of_a_remote_target(repo):
    paths = _linear(repo, advance=False)
    repo.git("merge", "-q", "--ff-only", "A")
    repo.git("push", "-q", "origin", "main")
    repo.git("branch", "origin/main", "A")
    repo.advance_main()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "    origin/main\n" in result.stdout


def test_skipped_leaves_out_a_local_target(repo):
    paths = _linear(repo, advance=False)
    repo.git("branch", "X", "main")
    repo.git("branch", "Y", "main")

    result = repo.run("--target", "X", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "    Y\n" in result.stdout
    assert "    X\n" not in result.stdout


def test_squash_merged_branch_is_dropped(repo):
    paths = _linear(repo, advance=False)
    repo.commit("a.txt", "a.txt\n", "main: squash of A")
    repo.git("push", "-q", "origin", "main")

    result = repo.run("--drop", "A", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert "DROPPED" in result.stdout
    assert repo.log("C") == ["C: c.txt", "B: b.txt"]
    assert repo.log("A", "main~1") == ["A: a.txt"]


def test_drop_with_fork_point_at_target(repo):
    paths = _linear(repo, advance=False)

    result = repo.run("--drop", "A", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt"]


def test_drop_needs_its_parent_dropped(repo):
    paths = _linear(repo)
    refs = repo.refs()

    result = repo.run("--drop", "B", cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "parent A dropped too" in result.stderr
    assert repo.refs() == refs


def test_onto_below_the_fork_point(repo):
    repo.advance_main()
    first = repo.out("rev-parse", "main~1")
    paths = SimpleNamespace(A=repo.branch("A", "main", ["a.txt"]))
    paths.B = repo.branch("B", "A", ["b.txt"])

    result = repo.run("--onto", first, cwd=paths.B)

    assert result.returncode == 0, _output(result)
    assert repo.out("rev-parse", "A~1") == first
    assert repo.out("rev-parse", "B~2") == first


def test_exec_runs_after_each_commit(repo):
    paths = _linear(repo)
    log = repo.base / "exec.log"

    result = repo.run(
        "--exec", f"git log -1 --format=%s >> {log}", cwd=paths.C
    )

    assert result.returncode == 0, _output(result)
    assert log.read_text().split("\n")[:-1] == [
        "A: a.txt",
        "B: b.txt",
        "C: c.txt",
    ]


def test_rerun_with_exec_and_autosquash(repo):
    paths = _linear(repo)
    assert repo.run(cwd=paths.C).returncode == 0
    log = repo.base / "exec.log"

    result = repo.run(
        "--exec", f"git log -1 --format=%s >> {log}", cwd=paths.C
    )

    assert result.returncode == 0, _output(result)
    assert len(log.read_text().split("\n")[:-1]) == 3

    repo.commit("c.txt", "c.txt\nfix\n", "fixup! C: c.txt", cwd=paths.C)
    result = repo.run("--autosquash", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]
    assert "2->1 folded" in result.stdout


@pytest.mark.parametrize(
    "message", ["squash! C: c.txt", "amend! C: c.txt\n\nC: c.txt"]
)
def test_autosquash_folds_squash_and_amend(repo, message):
    paths = _linear(repo)
    repo.commit("c.txt", "c.txt\nfix\n", message, cwd=paths.C)

    result = repo.run("--autosquash", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]
    assert "2->1 folded" in result.stdout


def test_repo_config_does_not_change_the_result(repo):
    paths = _linear(repo)
    repo.commit("c.txt", "c.txt\nfix\n", "fixup! C: c.txt", cwd=paths.C)
    repo.git("config", "rebase.updateRefs", "true")
    repo.git("config", "rebase.autoSquash", "true")
    repo.git("config", "rebase.backend", "apply")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == [
        "fixup! C: c.txt",
        "C: c.txt",
        "B: b.txt",
        "A: a.txt",
    ]


def test_autosquash_config_folds_by_default(repo):
    paths = _linear(repo)
    repo.commit("c.txt", "c.txt\nfix\n", "fixup! C: c.txt", cwd=paths.C)
    repo.git("config", "project.restack.autosquash", "true")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]
    assert "2->1 folded" in result.stdout


def test_no_autosquash_overrides_the_config(repo):
    paths = _linear(repo)
    repo.commit("c.txt", "c.txt\nfix\n", "fixup! C: c.txt", cwd=paths.C)
    repo.git("config", "project.restack.autosquash", "true")

    result = repo.run("--no-autosquash", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == [
        "fixup! C: c.txt",
        "C: c.txt",
        "B: b.txt",
        "A: a.txt",
    ]


def test_autosquash_config_false_keeps_fixups(repo):
    paths = _linear(repo)
    repo.commit("c.txt", "c.txt\nfix\n", "fixup! C: c.txt", cwd=paths.C)
    repo.git("config", "project.restack.autosquash", "false")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C")[0] == "fixup! C: c.txt"

    result = repo.run("--autosquash", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]


# Passengers


def test_passengers_ride_with_their_mover(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    repo.git("branch", "A2", "A")
    paths.B = repo.branch("B", "A", ["b.txt"])
    repo.git("branch", "backup", "B")
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.on("A")
    assert repo.tip("A2") == repo.tip("A")
    assert repo.tip("backup") == repo.tip("B")
    assert repo.out("rev-parse", "B~1") == repo.tip("A")
    assert "carried by B" in result.stdout


def test_branch_with_no_reflog_does_not_refuse(repo):
    paths = _linear(repo)
    repo.git("branch", "X", "B")
    (repo.path / ".git" / "logs" / "refs" / "heads" / "X").unlink()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("X") == repo.tip("B")


def test_passenger_above_every_mover_is_refused(repo):
    paths = SimpleNamespace(A=repo.branch("A", "main", ["a.txt"]))
    repo.branch("P", "A", ["p.txt"], worktree=False)
    repo.advance_main()
    refs = repo.refs()

    result = repo.run("--tree", cwd=paths.A)

    assert result.returncode == 2, _output(result)
    assert "P has no worktree" in result.stderr
    assert repo.refs() == refs


def test_mover_on_a_mover_at_the_same_tip(repo):
    paths = SimpleNamespace(A=repo.branch("A", "main", ["a.txt"]))
    repo.git("branch", "A2", "A")
    paths.A2 = repo.worktree("A2")
    repo.advance_main()

    result = repo.run(cwd=paths.A2)

    assert result.returncode == 0, _output(result)
    assert repo.on("A")
    assert repo.tip("A2") == repo.tip("A")


def test_passenger_checked_out_after_preflight(repo):
    paths = SimpleNamespace(A=repo.branch("A", "main", ["a.txt"]))
    repo.branch("P", "A", ["p.txt"], worktree=False)
    paths.C = repo.branch("C", "P", ["c.txt"])
    repo.advance_main()
    wt = repo.base / "wt-P"
    marker = repo.base / "added"
    repo.git(
        "config",
        "project.restack.postmove",
        f"[ -e {marker} ] || {{ git worktree add -q {wt} P && touch {marker}; }}",
    )

    result = repo.run(cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert f"{wt} now has it checked out" in result.stderr
    assert "--abort" in result.stderr

    result = repo.run("--abort", cwd=paths.C)
    assert result.returncode == 0, _output(result)

    result = repo.run(cwd=paths.C)
    assert result.returncode == 0, _output(result)
    assert repo.out("rev-parse", "P~1") == repo.tip("A")
    assert repo.on("A")


# Conflicts and resuming


def test_conflict_then_continue_rebases_the_rest(repo):
    paths = _amended(repo, conflict=True)

    result = repo.run("--target", "A", cwd=paths.C)

    assert result.returncode == 3, _output(result)
    assert "CONFLICT restacking B" in result.stdout
    statuses = [b["status"] for b in repo.state()["branches"]]
    assert statuses == ["rebasing", "pending"]

    _resolve(repo, paths.B, "a.txt", "A2\nb\n")
    result = repo.run("--continue", cwd=paths.A)

    assert result.returncode == 1, _output(result)
    assert repo.on("B", "A")
    assert repo.on("C", "B")
    assert not repo.state_file.exists()


def test_conflict_finished_by_hand_then_continue(repo):
    paths = _amended(repo, conflict=True)
    assert repo.run("--target", "A", cwd=paths.C).returncode == 3
    _resolve(repo, paths.B, "a.txt", "A2\nb\n")
    repo.git("rebase", "--continue", cwd=paths.B)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert "the rebase finished" in result.stdout
    assert repo.on("C", "B")


def test_conflict_then_skip(repo):
    paths = _conflict_on_c(repo)
    assert repo.run(cwd=paths.C).returncode == 3

    result = repo.run("--skip", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert repo.tip("C") == repo.tip("B")


def test_skip_with_no_rebase_stopped_is_refused(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4

    result = repo.run("--skip", cwd=paths.C)

    assert result.returncode == 2, _output(result)


def test_conflict_then_abort_restores_everything(repo):
    paths = _amended(repo, conflict=True)
    old = {name: repo.tip(name) for name in "ABC"}
    assert repo.run("--target", "A", cwd=paths.C).returncode == 3

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "ABC"} == old
    assert repo.out("status", "--porcelain", cwd=paths.B) == ""
    assert not repo.state_file.exists()
    assert len(repo.history()) == 1


def test_abort_after_a_mover_moved(repo):
    paths = _linear(repo)
    old = {name: repo.tip(name) for name in "ABC"}
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    assert repo.tip("B") != old["B"]

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "ABC"} == old
    for name in "AB":
        path = getattr(paths, name)
        assert repo.out("status", "--porcelain", cwd=path) == ""
        assert repo.out("diff", "--cached", cwd=path) == ""
    assert repo.run("--check", "--no-hook", cwd=paths.C).returncode == 0


@pytest.mark.parametrize(
    ("switch", "checked_out"),
    [(("-c", "other"), "refs/heads/other"), (("--detach",), "a detached")],
)
def test_worktree_switched_before_its_rebase(repo, switch, checked_out):
    paths = _linear(repo)
    dump = repo.base / "refs.txt"
    repo.git(
        "config",
        "project.restack.postmove",
        f'if [ "$GIT_PROJECT_RESTACK_BRANCH" = B ]; then '
        f"git -C {paths.C} switch -q {' '.join(switch)} && "
        f"git -C {repo.path} for-each-ref > {dump}; fi",
    )

    result = repo.run(cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "C changed since the snapshot" in result.stderr
    assert f"has {checked_out}" in result.stderr
    assert repo.out("for-each-ref") == dump.read_text().strip()


def test_done_mover_moved_by_hand_stops(repo):
    paths = _linear(repo)
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    repo.commit("b2.txt", "b2\n", "B: b2.txt", cwd=paths.B)
    refs = repo.refs()

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "B: status done, operation none, tip stray" in result.stderr
    assert repo.refs() == refs


def test_rebase_finished_by_hand_then_switched_stops(repo):
    paths = _conflict_on_c(repo)
    assert repo.run(cwd=paths.C).returncode == 3
    _resolve(repo, paths.C, "main.txt", "main\nmore\nC\n")
    repo.git("rebase", "--continue", cwd=paths.C)
    repo.git("switch", "-q", "-c", "other", cwd=paths.C)
    refs = repo.refs()

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "has refs/heads/other checked out after the rebase" in (
        result.stderr
    )
    assert repo.refs() == refs
    assert repo.state()["branches"][2]["status"] == "rebasing"


def test_conflict_with_exec_then_continue(repo):
    paths = _amended(repo, conflict=True)
    log = repo.base / "exec.log"
    result = repo.run(
        "--target",
        "A",
        "--exec",
        f"git log -1 --format=%s >> {log}",
        cwd=paths.C,
    )
    assert result.returncode == 3, _output(result)

    _resolve(repo, paths.B, "a.txt", "A2\nb\n")
    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert "C: c.txt" in log.read_text().split("\n")


def test_rebasing_with_no_rebase_runs_again(repo):
    paths = _linear(repo)
    marker = repo.base / "pass"
    assert repo.run("--exec", f"test -e {marker}", cwd=paths.C).returncode == 3
    repo.git("rebase", "--abort", cwd=paths.A)
    marker.touch()

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.on("A")


def test_crash_after_the_rebase_is_reconciled(repo):
    paths = _conflict_on_c(repo)
    assert repo.run(cwd=paths.C).returncode == 3
    state = repo.state()
    b = state["branches"][1]
    b.update(status="rebasing", new_tip=None, carried_tips={}, hook=None)
    repo.write_state(state)
    _resolve(repo, paths.C, "main.txt", "C\n")

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert "B: the rebase finished" in result.stdout
    (report,) = repo.history()
    assert report["branches"][1]["status"] == "done"


def test_abort_from_the_crash_state(repo):
    paths = _conflict_on_c(repo)
    old = {name: repo.tip(name) for name in "ABC"}
    assert repo.run(cwd=paths.C).returncode == 3
    state = repo.state()
    state["branches"][1].update(
        status="rebasing", new_tip=None, carried_tips={}, hook=None
    )
    repo.write_state(state)

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "ABC"} == old


def test_abort_keeps_commits_made_after_the_rebase(repo):
    paths = _amended(repo, conflict=True)
    old = repo.tip("B")
    assert repo.run("--target", "A", cwd=paths.C).returncode == 3
    _resolve(repo, paths.B, "a.txt", "A2\nb\n")
    repo.git("rebase", "--continue", cwd=paths.B)
    extra = repo.commit("extra.txt", "extra\n", "B: extra", cwd=paths.B)
    session = repo.state()["session"]

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("B") == old
    aborted = f"refs/project-restack/{session}/aborted/B"
    assert repo.out("rev-parse", aborted) == extra
    assert aborted in result.stdout


def _passenger_finished_by_hand(repo):
    """main <- P <- B, with P in no worktree, then main moves so that B
    conflicts. The restack stops in B, and the rebase is finished by hand,
    which moves P through --update-refs.

    """
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n")])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PB"}
    assert repo.run(cwd=path).returncode == 3
    _resolve(repo, path, "main.txt", "B\n")
    repo.git("rebase", "--continue", cwd=path)
    assert repo.tip("P") != old["P"]
    return path, old


def test_abort_restores_a_passenger_after_a_rebase_finished_by_hand(repo):
    path, old = _passenger_finished_by_hand(repo)

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_continue_records_a_passenger_a_rebase_finished_by_hand_moved(repo):
    path, _old = _passenger_finished_by_hand(repo)
    new = repo.tip("P")

    result = repo.run("--continue", cwd=path)

    # The conflict resolution changed B's patch, so B is DIFFERS.
    assert result.returncode == 1, _output(result)
    assert repo.tip("P") == new
    (history,) = repo.history()
    (b,) = [b for b in history["branches"] if b["ref"] == "refs/heads/B"]
    assert b["carried_tips"] == {"refs/heads/P": new}


def test_abort_after_a_rebase_finished_by_hand_with_one_reflog_entry(repo):
    path, old = _passenger_finished_by_hand(repo)
    repo.git("reflog", "delete", "refs/heads/P@{2}")
    repo.git("reflog", "delete", "refs/heads/P@{1}")
    assert len(repo.out("reflog", "show", "refs/heads/P").split("\n")) == 1

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_abort_again_after_a_rebase_finished_by_hand(repo):
    path, old = _passenger_finished_by_hand(repo)
    new = repo.tip("P")
    repo.git("checkout", "-q", "--detach", cwd=path)
    assert repo.run("--abort", cwd=path).returncode == 4
    (b,) = [b for b in repo.state()["branches"] if b["ref"] == "refs/heads/B"]
    assert b["carried_tips"] == {"refs/heads/P": new}
    repo.git("update-ref", "refs/heads/P", "main")
    repo.git("update-ref", "refs/heads/P", new)
    repo.git("checkout", "-q", "B", cwd=path)

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def _move_passenger(repo, change):
    if change == "moved":
        mine = repo.out("commit-tree", "P^{tree}", "-p", "P", "-m", "mine")
        repo.git("update-ref", "refs/heads/P", mine)
    elif change == "moved back":
        mine = repo.tip("main")
        repo.git("update-ref", "refs/heads/P", mine)
    elif change == "deleted":
        mine = None
        repo.git("update-ref", "-d", "refs/heads/P")
    else:
        mine = repo.tip("P")
        repo.git("reflog", "expire", "--expire=now", "refs/heads/P")
        assert repo.out("reflog", "show", "refs/heads/P") == ""
    return mine


def _put_back(repo, result, mine, snapshot):
    """Run the commands the refusal prints to put P back at its snapshot,
    and return the one that puts it back at mine after the --abort.

    """
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    anchor = f"git update-ref {aborted} {mine} ''"
    back = f"git update-ref refs/heads/P {snapshot} {mine}"
    keep = f"git update-ref refs/heads/P {mine} {snapshot}"
    assert f"P: at {mine}, which restack has no record of writing" in (
        result.stderr
    )
    assert f"    {anchor}\n      {back}\n" in result.stderr
    assert f"    {keep}\n" in result.stderr
    _run_way_out(repo, [anchor, back])
    assert repo.out("rev-parse", aborted) == mine
    return keep


@pytest.mark.parametrize("change", ["moved", "no reflog"])
def test_abort_after_a_rebase_finished_by_hand_leaves_a_moved_passenger(
    repo, change
):
    path, old = _passenger_finished_by_hand(repo)
    mine = _move_passenger(repo, change)
    refs = repo.refs()

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert _left(result)["P"] == (mine, old["P"])
    assert not [c for c in _way_out(result) if "refs/heads/P" in c]

    keep = _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old
    _run_way_out(repo, [keep])
    assert repo.tip("P") == mine


@pytest.mark.parametrize("existing", ["same", "ancestor"])
def test_abort_after_a_rebase_finished_by_hand_with_the_anchor_there(
    repo, existing
):
    path, old = _passenger_finished_by_hand(repo)
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    rebased = repo.tip("P")
    mine = _move_passenger(repo, "moved")
    there = mine if existing == "same" else rebased
    repo.git("update-ref", aborted, there)

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    back = f"git update-ref refs/heads/P {old['P']} {mine}"
    old_value = mine if existing == "same" else rebased
    commands = [f"git update-ref {aborted} {mine} {old_value}", back]
    printed = "".join(f"      {c}\n" for c in commands)
    assert f"restack --abort` again:\n{printed}  To keep" in result.stderr
    _run_way_out(repo, commands)
    assert repo.out("rev-parse", aborted) == mine

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_abort_after_a_rebase_finished_by_hand_with_another_anchor(repo):
    path, old = _passenger_finished_by_hand(repo)
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    mine = _move_passenger(repo, "moved")
    repo.git("update-ref", aborted, old["P"])
    refs = repo.refs()

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert f"{aborted} is at {old['P']}, not {mine}." in result.stderr
    delete = f"git update-ref -d {aborted} {old['P']}"
    assert f"      {delete}\n" in result.stderr
    assert "refs/heads/P" not in result.stderr
    _run_way_out(repo, [delete])

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    keep = _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old
    _run_way_out(repo, [keep])
    assert repo.tip("P") == mine


def test_abort_after_a_rebase_finished_by_hand_with_a_deleted_passenger(
    repo,
):
    path, old = _passenger_finished_by_hand(repo)
    repo.git("update-ref", "-d", "refs/heads/P")
    refs = repo.refs()

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert "None" not in _output(result)
    recreate = f"git update-ref refs/heads/P {old['P']} ''"
    assert (
        f"P: deleted since the snapshot. To let --abort finish, recreate it "
        f"at its snapshot {old['P']}, then run `"
    ) in result.stderr
    assert f"restack --abort` again:\n      {recreate}" in result.stderr
    assert "reset --keep" not in result.stderr
    assert "aborted/P" not in result.stderr
    _run_way_out(repo, [recreate])

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_abort_after_a_failed_reset_of_a_checked_out_passenger(repo):
    path, old = _passenger_finished_by_hand(repo)
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    wt = repo.worktree("P")
    mine = repo.commit("mine.txt", "mine\n", "mine", cwd=wt)

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    anchor = f"git update-ref {aborted} {mine} ''"
    back = f"git -C {shlex.quote(str(wt))} reset --keep {old['P']}"
    keep = f"git -C {shlex.quote(str(wt))} reset --keep {mine}"
    guard = "Run these with nothing else changing P:\n"
    assert f"{guard}      {anchor}\n      {back}\n" in result.stderr
    assert f"    {keep}\n" in result.stderr

    # A local change to a file the reset would rewrite makes it fail.
    (wt / "main.txt").write_text("local\n")
    _run_way_out(repo, [anchor])
    proc = subprocess.run(
        shlex.split(back), cwd=repo.path, capture_output=True, check=False
    )
    assert proc.returncode != 0
    assert repo.tip("P") == mine

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    verify = f"git update-ref {aborted} {mine} {mine}"
    printed = f"{guard}      {verify}\n      {back}\n  To keep"
    assert f"again. {printed}" in result.stderr
    repo.git("checkout", "--", "main.txt", cwd=wt)
    _run_way_out(repo, [verify, back])

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old
    assert repo.out("rev-parse", aborted) == mine
    _run_way_out(repo, [keep])
    assert repo.tip("P") == mine


@pytest.mark.parametrize(
    "change", ["moved", "moved back", "no reflog", "deleted"]
)
def test_continue_after_a_rebase_finished_by_hand_stops_on_a_moved_passenger(
    repo, change
):
    path, old = _passenger_finished_by_hand(repo)
    mine = _move_passenger(repo, change)
    refs = repo.refs()

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot record the rebase of B:" in result.stderr
    assert "restack --abort` again" not in result.stderr
    assert repo.refs() == refs
    (b,) = [b for b in repo.state()["branches"] if b["ref"] == "refs/heads/B"]
    assert b["status"] == "rebasing"

    if change == "deleted":
        assert "None" not in _output(result)
        recreate = f"git update-ref refs/heads/P {old['P']} ''"
        assert (
            f"P: deleted since the snapshot. To let --abort finish, recreate "
            f"it at its snapshot {old['P']}, then run `"
        ) in result.stderr
        assert f"restack --abort`:\n      {recreate}" in result.stderr
        _run_way_out(repo, [recreate])
    else:
        _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_continue_after_a_rebase_aborted_by_hand_stops_on_a_moved_passenger(
    repo,
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n"), "b.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PB"}
    assert repo.run(cwd=path).returncode == 3
    repo.git("rebase", "--abort", cwd=path)
    # B~1 is inside B's range, so a new rebase would carry P.
    mine = repo.out("rev-parse", "B~1")
    repo.git("branch", "-f", "P", mine)
    refs = repo.refs()

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot rebase B:" in result.stderr
    assert repo.refs() == refs

    keep = _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old
    _run_way_out(repo, [keep])
    assert repo.tip("P") == mine


def test_continue_stops_on_a_passenger_moved_before_its_mover_rebases(repo):
    paths = SimpleNamespace()
    paths.B = repo.branch("B", "main", [("main.txt", "B\n")])
    repo.branch("P", "B", ["p.txt"], worktree=False)
    paths.C = repo.branch("C", "P", ["c1.txt", "c2.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "BPC"}
    assert repo.run(cwd=paths.C).returncode == 3
    _resolve(repo, paths.B, "main.txt", "B\n")
    # C~1 is inside C's range, so C's first rebase would carry P.
    mine = repo.out("rev-parse", "C~1")
    repo.git("branch", "-f", "P", mine)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "cannot rebase C:" in result.stderr
    assert repo.tip("P") == mine
    assert repo.tip("C") == old["C"]
    (c,) = [b for b in repo.state()["branches"] if b["ref"] == "refs/heads/C"]
    assert c["status"] == "pending"

    _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old


@pytest.mark.parametrize("action", ["--continue", "--skip"])
def test_resume_stops_on_a_passenger_moved_during_the_stop(repo, action):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n"), "b.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PB"}
    assert repo.run(cwd=path).returncode == 3
    mine = _move_passenger(repo, "moved")
    _resolve(repo, path, "main.txt", "B\n")
    refs = repo.refs()

    result = repo.run(action, cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot resume the rebase of B:" in result.stderr
    assert repo.refs() == refs
    assert (repo.path / ".git/worktrees/wt-B/rebase-merge").is_dir()
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    assert f"If you resume instead, {mine} stays under {aborted}." in (
        result.stderr
    )

    keep = _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old
    _run_way_out(repo, [keep])
    assert repo.tip("P") == mine


@pytest.mark.parametrize("action", ["--continue", "--skip"])
def test_resume_after_putting_back_a_passenger_moved_during_the_stop(
    repo, action
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n"), "b.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PB"}
    assert repo.run(cwd=path).returncode == 3
    mine = _move_passenger(repo, "moved")
    _resolve(repo, path, "main.txt", "B\n")
    result = repo.run(action, cwd=path)
    assert result.returncode == 4, _output(result)
    assert (
        "then run `git-project restack --continue` (or `--skip`) to resume, "
        "or `git-project restack --abort`:\n" in result.stderr
    )
    _put_back(repo, result, mine, old["P"])

    result = repo.run(action, cwd=path)

    assert result.returncode not in (3, 4), _output(result)
    assert repo.on("B")
    # --skip drops the resolved commit, so P sits one commit lower.
    below = "B~1" if action == "--skip" else "B~2"
    assert repo.tip("P") == repo.out("rev-parse", below)
    assert repo.log("P") == ["P: p.txt"]


def _user_update_refs_moves_p(repo, start, upstream):
    """Move P with the user's own git rebase --update-refs, run in another
    worktree on a branch at start, and return P's new tip.

    """
    old = repo.tip("P")
    base = repo.out(
        "commit-tree", f"{upstream}^{{tree}}", "-p", upstream, "-m", "base"
    )
    path = repo.base / "wt-user"
    repo.git("worktree", "add", "-q", "-b", "user", str(path), start)
    repo.git(
        "rebase", "-q", "--update-refs", "--onto", base, upstream, cwd=path
    )
    repo.git("worktree", "remove", str(path))
    repo.git("branch", "-D", "user")
    mine = repo.tip("P")
    assert mine != old
    assert repo.out("rev-parse", "P@{1}") == old
    assert repo.out("log", "-g", "-n", "1", "--format=%gs", "P") == (
        "rewritten during rebase"
    )
    return mine


def test_continue_stops_on_a_user_update_refs_before_the_mover_rebases(repo):
    paths = SimpleNamespace()
    paths.B = repo.branch("B", "main", [("main.txt", "B\n")])
    repo.branch("P", "B", ["p.txt"], worktree=False)
    paths.C = repo.branch("C", "P", ["c1.txt", "c2.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "BPC"}
    assert repo.run(cwd=paths.C).returncode == 3
    _resolve(repo, paths.B, "main.txt", "B\n")
    mine = _user_update_refs_moves_p(repo, "C", old["B"])

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "cannot rebase C:" in result.stderr
    assert repo.tip("P") == mine
    assert repo.tip("C") == old["C"]


def test_continue_after_a_rebase_aborted_by_hand_stops_on_a_user_update_refs(
    repo,
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n"), "b.txt"])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PB"}
    assert repo.run(cwd=path).returncode == 3
    repo.git("rebase", "--abort", cwd=path)
    mine = _user_update_refs_moves_p(repo, "B", "main~1")

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot rebase B:" in result.stderr
    assert repo.tip("P") == mine
    assert repo.tip("B") == old["B"]


def test_continue_refuses_an_apply_rebase_of_the_mover(repo):
    path = repo.branch("B", "main", [("main.txt", "B\n")])
    repo.advance_main("main.txt", "main\nmore\n")
    assert repo.run(cwd=path).returncode == 3
    repo.git("rebase", "--abort", cwd=path)
    gitdir = Path(repo.out("rev-parse", "--absolute-git-dir", cwd=path))
    (gitdir / "rebase-apply").mkdir()
    (gitdir / "rebase-apply" / "rebasing").write_text("")
    (gitdir / "rebase-apply" / "head-name").write_text("refs/heads/B\n")
    refs = repo.refs()

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "B: status rebasing, operation other" in result.stderr
    assert repo.refs() == refs


@pytest.mark.parametrize("command", ["--abort", "--continue"])
def test_moved_passenger_an_operation_names_gets_no_command(repo, command):
    path, _old = _passenger_finished_by_hand(repo)
    mine = _move_passenger(repo, "moved")
    wt = repo.worktree("P")
    proc = repo.git(
        "rebase",
        "--force-rebase",
        "--exec",
        "false",
        "HEAD~1",
        cwd=wt,
        check=False,
    )
    assert proc.returncode != 0
    refs = repo.refs()

    result = repo.run(command, cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert f"P: at {mine}, which restack has no record of writing" in (
        result.stderr
    )
    assert "An operation in progress names P" in result.stderr
    assert "refs/heads/P" not in result.stderr
    assert "reset --keep" not in result.stderr


@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize("command", ["--abort", "--continue"])
def test_deleted_passenger_a_worktree_holds_is_recreated_where_it_was(
    repo, command, inside
):
    path, old = _passenger_finished_by_hand(repo)
    wt = repo.worktree("P")
    there = repo.tip("P")
    # From inside the worktree, git also logs the deletion to its HEAD.
    repo.git("update-ref", "-d", "refs/heads/P", cwd=wt if inside else None)
    refs = repo.refs()

    result = repo.run(command, cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    recreate = f"git update-ref refs/heads/P {there} ''"
    assert (
        f"P: deleted since the snapshot, and {wt} has it checked out. "
        f"Recreate it at {there}, the commit that worktree's HEAD reflog "
        f"last recorded, then run `"
    ) in result.stderr
    assert f":\n      {recreate}\n" in result.stderr
    assert "None" not in _output(result)
    assert "reset --keep" not in result.stderr
    _run_way_out(repo, [recreate])
    assert repo.out("status", "--porcelain", cwd=wt) == ""
    assert repo.tip("P") == there
    assert repo.out("symbolic-ref", "HEAD", cwd=wt) == "refs/heads/P"

    # restack has no record of writing the recreated ref, so the next
    # --abort asks to put it back through the worktree.
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    aborted = f"refs/project-restack/{repo.state()['session']}/aborted/P"
    anchor = f"git update-ref {aborted} {there} ''"
    back = f"git -C {shlex.quote(str(wt))} reset --keep {old['P']}"
    assert f"      {anchor}\n      {back}\n" in result.stderr
    _run_way_out(repo, [anchor, back])

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old
    assert repo.out("status", "--porcelain", cwd=wt) == ""


@pytest.mark.parametrize("command", ["--abort", "--continue"])
def test_deleted_passenger_a_worktree_holds_with_no_reflog_gets_no_command(
    repo, command
):
    path, _old = _passenger_finished_by_hand(repo)
    wt = repo.worktree("P")
    repo.git("update-ref", "-d", "refs/heads/P")
    reflog = repo.out(
        "rev-parse",
        "--path-format=absolute",
        "--git-path",
        "logs/HEAD",
        cwd=wt,
    )
    Path(reflog).unlink()
    refs = repo.refs()

    result = repo.run(command, cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert (
        f"P: deleted since the snapshot, and {wt} has it checked out. Its "
        f"HEAD reflog does not say which commit it was on. Recreate P at "
        f"that commit, then run `"
    ) in result.stderr
    assert "None" not in _output(result)
    assert "update-ref" not in result.stderr
    assert "reset --keep" not in result.stderr


@pytest.mark.parametrize("command", ["--abort", "--continue"])
def test_deleted_passenger_in_a_removed_worktree_is_recreated_at_snapshot(
    repo, command
):
    path, old = _passenger_finished_by_hand(repo)
    wt = repo.worktree("P")
    repo.git("update-ref", "-d", "refs/heads/P")
    shutil.rmtree(wt)
    refs = repo.refs()

    result = repo.run(command, cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    recreate = f"git update-ref refs/heads/P {old['P']} ''"
    assert (
        f"P: deleted since the snapshot. To let --abort finish, recreate it "
        f"at its snapshot {old['P']}, then run `"
    ) in result.stderr
    assert f":\n      {recreate}" in result.stderr
    _run_way_out(repo, [recreate])

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_abort_after_a_mover_is_deleted(repo):
    path, old = _passenger_finished_by_hand(repo)
    there = repo.tip("B")
    repo.git("update-ref", "-d", "refs/heads/B")
    refs = repo.refs()

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    assert repo.refs() == refs
    assert "None" not in _output(result)
    assert (
        f"B: deleted since the snapshot, and {path} has it checked out."
    ) in result.stderr
    assert (
        f"P: at {repo.tip('P')}. restack can check this tip only once B "
        f"exists. Restore B as its own line says, then run `"
    ) in result.stderr
    assert "aborted/P" not in result.stderr
    recreate = f"git update-ref refs/heads/B {there} ''"
    assert f":\n      {recreate}\n" in result.stderr
    _run_way_out(repo, [recreate])

    # With B back, the reconcile proves P from B's rebase.
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PB"} == old


def test_way_out_lists_a_deleted_passenger(repo):
    path, old = _passenger_finished_by_hand(repo)
    repo.git("update-ref", "-d", "refs/heads/P")

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 4, _output(result)
    assert _left(result)["P"] == (None, old["P"])
    assert not [c for c in _way_out(result) if "refs/heads/P" in c]


def test_abort_after_a_recorded_passenger_is_deleted(repo):
    # C's conflict keeps the session open after --continue records B, so
    # --abort reads B's recorded carried tip instead of reconciling it.
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", [("main.txt", "B\n")])
    c = repo.branch("C", "B", [("main.txt", "C\n")])
    repo.advance_main("main.txt", "main\nmore\n")
    old = {name: repo.tip(name) for name in "PBC"}
    assert repo.run(cwd=c).returncode == 3
    _resolve(repo, path, "main.txt", "B\nmore\n")
    repo.git("rebase", "--continue", cwd=path)
    new = repo.tip("P")
    assert repo.run("--continue", cwd=c).returncode == 3
    (b,) = [b for b in repo.state()["branches"] if b["ref"] == "refs/heads/B"]
    assert b["carried_tips"] == {"refs/heads/P": new}
    repo.git("update-ref", "-d", "refs/heads/P")

    result = repo.run("--abort", cwd=c)

    assert result.returncode == 4, _output(result)
    assert "None" not in _output(result)
    recreate = f"git update-ref refs/heads/P {old['P']} ''"
    assert "P: deleted since the snapshot. To let --abort finish" in (
        result.stderr
    )
    assert f"restack --abort` again:\n      {recreate}" in result.stderr
    _run_way_out(repo, [recreate])

    result = repo.run("--abort", cwd=c)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in "PBC"} == old


def test_abort_leaves_a_pending_mover_alone(repo):
    paths = _amended(repo, conflict=True)
    old_b = repo.tip("B")
    assert repo.run("--target", "A", cwd=paths.C).returncode == 3
    extra = repo.commit("extra.txt", "extra\n", "C: extra", cwd=paths.C)

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("B") == old_b
    assert repo.tip("C") == extra


def test_abort_resets_a_passenger_checked_out_since(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    old = repo.tip("A")
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    assert repo.tip("A") != old
    wt = repo.worktree("A")

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("A") == old
    assert repo.out("status", "--porcelain", cwd=wt) == ""


def test_abort_refuses_a_passenger_moved_since(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    repo.git("branch", "-f", "A", "main")
    refs = repo.refs()

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "A: at" in result.stderr
    assert repo.refs() == refs


def test_abort_again_after_a_failed_passenger_transaction(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    old = {"A": repo.tip("A")}
    paths.B = repo.branch("B", "A", ["b.txt"])
    old["B"] = repo.tip("B")
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    session = repo.state()["session"]
    lock = repo.path / ".git" / "refs" / "heads" / "A.lock"
    lock.touch()

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "cannot restore A" in result.stderr
    assert repo.tip("B") == old["B"]
    assert repo.tip("A") != old["A"]

    lock.unlink()
    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("A") == old["A"]
    assert repo.out("rev-parse", f"refs/project-restack/{session}/aborted/B")


def test_abort_stops_on_an_aborted_ref_at_another_commit(repo):
    paths = _linear(repo)
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    session = repo.state()["session"]
    aborted = f"refs/project-restack/{session}/aborted/B"
    repo.git("update-ref", aborted, "C")

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert f"git update-ref -d {aborted}" in result.stderr


def test_abort_stops_on_a_moved_recovery_ref(repo):
    paths = _linear(repo)
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    session = repo.state()["session"]
    repo.git(
        "update-ref", f"refs/project-restack/{session}/snapshot/A", "main"
    )

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "A: the recovery ref" in result.stderr


def _way_out(result):
    """Return the commands the manual way out prints, the mv -n last."""
    lines = result.stderr.split("\n")
    start = next(
        i
        for i, line in enumerate(lines)
        if line.endswith("the snapshot table are kept:")
    )
    commands = []
    for line in lines[start + 1 :]:
        commands.append(line.strip())
        if line.strip().startswith("mv -n "):
            return commands
    raise AssertionError(result.stderr)


def _run_way_out(repo, commands):
    for command in commands:
        subprocess.run(shlex.split(command), cwd=repo.path, check=True)


def test_removed_worktree_prints_the_way_out(repo):
    paths = _linear(repo)
    old = repo.tip("A")
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    new = repo.tip("A")
    repo.git("worktree", "remove", "--force", str(paths.A))

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    commands = _way_out(result)
    assert commands[:-1] == [f"git update-ref refs/heads/A {old} {new}"]
    _run_way_out(repo, commands)
    assert repo.run("--check", "--no-hook", cwd=paths.C).returncode == 0
    assert len(repo.recovery_refs()) == 3


@pytest.mark.parametrize("name", ["A", "-m"])
def test_way_out_restores_a_moved_passenger(repo, name):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    if name != "A":
        repo.git("update-ref", f"refs/heads/{name}", "refs/heads/A")
        repo.git("update-ref", "-d", "refs/heads/A")
    repo.advance_main()
    old = {ref: repo.tip(ref) for ref in (name, "B")}
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    new = {ref: repo.tip(ref) for ref in (name, "B")}
    assert new[name] != old[name]
    repo.git("worktree", "remove", "--force", str(paths.B))

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    commands = _way_out(result)
    assert sorted(commands[:-1]) == sorted(
        f"git update-ref {shlex.quote('refs/heads/' + ref)} {old[ref]} "
        f"{new[ref]}"
        for ref in (name, "B")
    )
    others = [
        line
        for line in repo.refs().split("\n")
        if line.split()[1] not in (f"refs/heads/{name}", "refs/heads/B")
    ]
    _run_way_out(repo, commands)
    assert {ref: repo.tip(ref) for ref in (name, "B")} == old
    assert [
        line
        for line in repo.refs().split("\n")
        if line.split()[1] not in (f"refs/heads/{name}", "refs/heads/B")
    ] == others
    result = repo.run("--check", "--no-hook", cwd=paths.C)
    assert result.returncode == 0, _output(result)


def _left(result):
    """Return each branch the way out leaves alone, as name: (tip, snapshot)."""
    lines = result.stderr.split("\n")
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if line.endswith("to its snapshot:")
        ),
        None,
    )
    if start is None:
        return {}
    left = {}
    for line in lines[start + 1 :]:
        if not line.startswith("    "):
            break
        if line.split()[1] == "deleted,":
            name, _deleted, _snapshot, snapshot = line.split()
            left[name] = (None, snapshot)
            continue
        name, _at, tip, _snapshot, snapshot = line.split()
        left[name] = (tip.rstrip(","), snapshot)
    return left


def test_way_out_leaves_a_branch_in_a_worktree(repo):
    paths = _linear(repo)
    old = repo.tip("A")
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    assert repo.on("A")
    repo.git("worktree", "remove", "--force", str(paths.B))

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    restore, _mv = _way_out(result)
    assert restore.startswith("git update-ref refs/heads/B ")
    assert _left(result) == {"A": (repo.tip("A"), old)}
    # The warning comes before the commands, which end the session.
    assert result.stderr.index("to its snapshot:") < result.stderr.index(
        "the snapshot table are kept:"
    )


def test_way_out_leaves_a_pending_branch_with_new_commits(repo):
    paths = _linear(repo)
    old = {name: repo.tip(name) for name in "AC"}
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    (recorded,) = (
        b["new_tip"]
        for b in repo.state()["branches"]
        if b["ref"].endswith("/A")
    )
    mine = repo.commit("mine.txt", "mine\n", "mine", cwd=paths.C)
    repo.git("checkout", "-q", "--detach", cwd=paths.C)
    repo.git("worktree", "remove", "--force", str(paths.A))

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    commands = _way_out(result)
    assert commands[:-1] == [
        f"git update-ref refs/heads/A {old['A']} {recorded}"
    ]
    assert _left(result) == {"C": (mine, old["C"])}
    _run_way_out(repo, commands)
    assert repo.tip("A") == old["A"]
    assert repo.tip("C") == mine


def test_way_out_leaves_a_branch_past_its_recorded_tip(repo):
    paths = _linear(repo)
    old = repo.tip("A")
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    mine = repo.commit("mine.txt", "mine\n", "mine", cwd=paths.A)
    repo.git("checkout", "-q", "--detach", cwd=paths.A)

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert _way_out(result)[:-1] == []
    assert _left(result) == {"A": (mine, old)}


def test_way_out_leaves_a_passenger_of_a_mover_in_place(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()
    old = {name: repo.tip(name) for name in "ABC"}
    _fail_hook(repo, "C")
    assert repo.run(cwd=paths.C).returncode == 4
    new = repo.tip("C")
    # Make B look like a mover the shortcut took, which records its
    # passenger's tip as it finds it.
    mine = repo.out(
        "commit-tree", f"{old['A']}^{{tree}}", "-p", old["A"], "-m", "mine"
    )
    repo.git("update-ref", "refs/heads/A", mine)
    repo.git("reset", "-q", "--keep", old["B"], cwd=paths.B)
    state = repo.state()
    for b in state["branches"]:
        if b["ref"] == "refs/heads/B":
            b["new_tip"] = old["B"]
            b["carried_tips"] = {"refs/heads/A": mine}
    repo.write_state(state)
    repo.git("worktree", "remove", "--force", str(paths.C))

    result = repo.run("--abort", cwd=paths.B)

    assert result.returncode == 4, _output(result)
    assert _way_out(result)[:-1] == [
        f"git update-ref refs/heads/C {old['C']} {new}"
    ]
    assert _left(result) == {"A": (mine, old["A"])}


def test_way_out_survives_an_unreadable_session(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    state = repo.state()
    state["session"] = "bogus"
    repo.write_state(state)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    (mv,) = _way_out(result)
    assert mv.startswith("mv -n ")
    assert _left(result) == {}


def test_way_out_leaves_a_branch_an_operation_names(repo):
    paths = _linear(repo)
    old = repo.tip("B")
    _fail_hook(repo, "B")
    assert repo.run(cwd=paths.C).returncode == 4
    tip = repo.tip("B")
    repo.git("worktree", "remove", "--force", str(paths.B))
    other = repo.worktree("B")
    proc = repo.git(
        "rebase", "-q", "--exec", "false", "HEAD~1", cwd=other, check=False
    )
    assert proc.returncode != 0, proc.stderr
    assert repo.tip("B") == tip

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert not any("refs/heads/B" in line for line in _way_out(result))
    assert _left(result)["B"] == (tip, old)


def test_archive_never_replaces_a_history_file(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    session = repo.state()["session"]
    existing = repo.state_dir / "history" / f"{session}.json"
    existing.write_text("keep\n")

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert existing.read_text() == "keep\n"


def test_tampered_state_stops(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    state = repo.state()
    state["branches"][0]["tip"] = "zz"
    repo.write_state(state)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "not a valid restack state" in result.stderr
    assert "mv -n " in result.stderr


@pytest.mark.parametrize("target_ref", ["main", "refs/a..b", 7])
def test_tampered_target_ref_stops(repo, target_ref):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    state = repo.state()
    state["target_ref"] = target_ref
    repo.write_state(state)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert f"target_ref {target_ref!r}" in result.stderr


def test_unreadable_state_names_an_unreadable_history_file(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    repo.state_file.write_text("{")

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "/history/unreadable-" in result.stderr


def test_state_lists_the_stack_from_the_start(repo):
    paths = SimpleNamespace()
    repo.branch("A", "main", ["a.txt"], worktree=False)
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    repo.advance_main()
    old = {name: repo.tip(name) for name in "ABC"}
    _fail_hook(repo, "B")

    assert repo.run(cwd=paths.C).returncode == 4

    state = repo.state()
    rows = {b["ref"]: b for b in state["branches"]}
    assert {ref: b["tip"] for ref, b in rows.items()} == {
        f"refs/heads/{name}": tip for name, tip in old.items()
    }
    assert rows["refs/heads/A"]["mover"] == "refs/heads/B"
    assert rows["refs/heads/B"]["carries"] == ["refs/heads/A"]
    assert [s["tip"] for s in state["snapshot"]] == list(old.values())


# --interactive


def _sequence_editor(repo, action=None, subject=None):
    """Return a sequence editor and its log. It logs the first subject of
    each todo list it opens, and turns each pick into action in a list
    that holds subject.

    """
    log = repo.base / "todo.log"
    script = repo.base / "sequence-editor"
    script.write_text(f"""#!{sys.executable}
import re, sys
text = open(sys.argv[1]).read()
subject = re.search(r"^pick \\S+ (?:# )?(.*)$", text, re.M)[1]
open({str(log)!r}, "a").write(subject + "\\n")
if {action!r} and {subject!r} in text:
    text = re.sub(r"^pick ", {action!r} + " ", text, flags=re.M)
open(sys.argv[1], "w").write(text)
""")
    script.chmod(0o755)
    return str(script), log


@pytest.mark.parametrize("via", ["env", "config"])
def test_interactive_changed_patch_exits_0(repo, monkeypatch, via):
    paths = _linear(repo)
    editor, log = _sequence_editor(repo, "drop", "C: c.txt")
    status = repo.base / "status"
    repo.git(
        "config",
        "project.restack.finish",
        f'echo "$GIT_PROJECT_RESTACK_STATUS" > {status}',
    )
    if via == "env":
        monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)
    else:
        monkeypatch.delenv("GIT_SEQUENCE_EDITOR", raising=False)
        repo.git("config", "sequence.editor", editor)

    result = repo.run("-i", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "C: git rebase --merge --interactive " in result.stdout
    assert log.read_text().split("\n")[:-1] == [
        "A: a.txt",
        "B: b.txt",
        "C: c.txt",
    ]
    assert repo.log("C") == ["B: b.txt", "A: a.txt"]
    (report,) = repo.history()
    assert [r["patch"] for r in report["report"]] == [
        "SAME",
        "SAME",
        "DIFFERS",
    ]
    assert "a changed patch does not change the exit status" in result.stdout
    assert status.read_text() == "0\n"


def test_interactive_rebases_a_mover_already_in_place(repo, monkeypatch):
    paths = _linear(repo)
    assert repo.run(cwd=paths.C).returncode == 0
    editor, log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)

    result = repo.run("--interactive", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "already in place" not in result.stdout
    assert len(log.read_text().split("\n")[:-1]) == 3


def test_interactive_without_a_terminal_needs_an_editor(repo, monkeypatch):
    paths = _linear(repo)
    monkeypatch.delenv("GIT_SEQUENCE_EDITOR", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    refs = repo.refs()

    result = repo.run("-i", cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "GIT_EDITOR or core.editor alone is not enough" in result.stderr
    assert "GIT_SEQUENCE_EDITOR=<cmd>" in result.stderr
    assert repo.refs() == refs
    assert not repo.state_file.exists()


def test_interactive_stop_then_continue_stays_interactive(repo, monkeypatch):
    paths = _linear(repo)
    editor, log = _sequence_editor(repo, "edit", "A: a.txt")
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)

    result = repo.run("-i", cwd=paths.C)

    assert result.returncode == 3, _output(result)
    assert "STOPPED restacking A" in result.stdout
    assert "`git rebase --edit-todo`" in result.stdout
    assert "--skip` discards uncommitted changes in" in result.stdout
    assert repo.state()["interactive"] is True
    assert log.read_text().split("\n")[:-1] == ["A: a.txt"]

    refused = repo.run("--continue", "-i", cwd=paths.C)
    assert refused.returncode == 2, _output(refused)
    assert "--continue takes no --interactive" in refused.stderr

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert log.read_text().split("\n")[:-1] == [
        "A: a.txt",
        "B: b.txt",
        "C: c.txt",
    ]
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]


def test_continue_a_state_with_no_interactive_key(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    assert "interactive" not in repo.state()
    repo.git("config", "--unset", "project.restack.postmove")

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "--interactive" not in result.stdout


def test_interactive_abort_restores_a_passenger_its_mover_left(
    repo, monkeypatch
):
    paths = SimpleNamespace()
    repo.branch("P", "main", ["p.txt"], worktree=False)
    old = {"P": repo.tip("P")}
    paths.A = repo.branch("A", "P", ["a.txt"])
    paths.B = repo.branch("B", "A", ["b.txt"])
    old.update(A=repo.tip("A"), B=repo.tip("B"))
    # Move each update-ref line to the top, so P lands on the new base
    # while every pick fast-forwards and A keeps its tip.
    editor = repo.base / "hoist"
    editor.write_text(f"""#!{sys.executable}
import sys
lines = open(sys.argv[1]).read().splitlines(keepends=True)
up = [line for line in lines if line.startswith("update-ref ")]
rest = [line for line in lines if not line.startswith("update-ref ")]
open(sys.argv[1], "w").write("".join(up + rest))
""")
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))
    _fail_hook(repo, "B")
    stopped = repo.run("-i", cwd=paths.B)
    assert stopped.returncode == 4, _output(stopped)
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")
    assert _left(stopped) == {}
    assert (
        f"git update-ref refs/heads/P {old['P']} {repo.tip('P')}"
        in _way_out(stopped)
    )

    result = repo.run("--abort", cwd=paths.B)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old


def _interactive_edit_stop(repo, monkeypatch):
    """main <- P <- A, with P in no worktree and A already in place. The
    restack runs with -i, and the editor moves the update-ref line to the
    top and turns the first pick into an edit, so the rebase of A stops
    before it writes P.

    """
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("A", "P", ["a.txt"])
    old = {name: repo.tip(name) for name in "PA"}
    editor = repo.base / "hoist-edit"
    editor.write_text(f"""#!{sys.executable}
import re, sys
lines = open(sys.argv[1]).read().splitlines(keepends=True)
up = [line for line in lines if line.startswith("update-ref ")]
rest = [line for line in lines if not line.startswith("update-ref ")]
text = re.sub(r"^pick ", "edit ", "".join(rest), count=1, flags=re.M)
open(sys.argv[1], "w").write("".join(up) + text)
""")
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))
    stopped = repo.run("-i", cwd=path)
    assert stopped.returncode == 3, _output(stopped)
    assert {name: repo.tip(name) for name in old} == old
    return path, old


def test_interactive_abort_after_a_stop_restores_everything(repo, monkeypatch):
    path, old = _interactive_edit_stop(repo, monkeypatch)

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old
    assert repo.out("symbolic-ref", "HEAD", cwd=path) == "refs/heads/A"
    assert repo.out("status", "--porcelain", cwd=path) == ""


def test_interactive_abort_after_a_stop_finished_by_hand(repo, monkeypatch):
    path, old = _interactive_edit_stop(repo, monkeypatch)
    repo.git("rebase", "--continue", cwd=path)
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")

    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old
    assert repo.out("status", "--porcelain", cwd=path) == ""


def test_interactive_conflict_then_skip(repo, monkeypatch):
    paths = _conflict_on_c(repo)
    editor, _log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)
    result = repo.run("-i", cwd=paths.C)
    assert result.returncode == 3, _output(result)
    assert "`git-project restack --skip` drops the commit" in result.stdout

    result = repo.run("--skip", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("C") == repo.tip("B")


def test_interactive_emptied_todo_list_stops(repo, monkeypatch):
    paths = _linear(repo)
    editor = repo.base / "empty"
    editor.write_text('#!/bin/sh\n: > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))
    old = repo.tip("A")

    result = repo.run("-i", cwd=paths.C)

    assert result.returncode == 3, _output(result)
    assert "as when the todo list is emptied" in result.stderr
    assert "end the session by hand" not in result.stderr
    assert repo.tip("A") == old

    noop, _log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", noop)
    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.log("C") == ["C: c.txt", "B: b.txt", "A: a.txt"]


def test_interactive_emptied_todo_list_then_continue_stops_on_a_moved_passenger(
    repo, monkeypatch
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("A", "P", ["a1.txt", "a2.txt"])
    repo.advance_main()
    old = {name: repo.tip(name) for name in "PA"}
    editor = repo.base / "empty"
    editor.write_text('#!/bin/sh\n: > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))
    assert repo.run("-i", cwd=path).returncode == 3
    # A~1 is inside A's range, so a new rebase would carry P.
    mine = repo.out("rev-parse", "A~1")
    repo.git("branch", "-f", "P", mine)
    noop, _log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", noop)
    refs = repo.refs()

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot rebase A:" in result.stderr
    assert repo.refs() == refs

    _put_back(repo, result, mine, old["P"])
    result = repo.run("--abort", cwd=path)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old


def test_interactive_continue_after_a_stop_finished_by_hand(repo, monkeypatch):
    path, old = _interactive_edit_stop(repo, monkeypatch)
    repo.git("rebase", "--continue", cwd=path)
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")
    noop, _log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", noop)

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 0, _output(result)
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")


def test_interactive_continue_needs_an_editor(repo, monkeypatch):
    paths = _linear(repo)
    editor, _log = _sequence_editor(repo, "edit", "A: a.txt")
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)
    assert repo.run("-i", cwd=paths.C).returncode == 3
    monkeypatch.delenv("GIT_SEQUENCE_EDITOR")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    refs = repo.refs()

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "stdin is not a terminal" in result.stderr
    assert repo.refs() == refs
    assert repo.state()["interactive"] is True


def test_interactive_empty_sequence_editor_counts_as_set(repo, monkeypatch):
    paths = _linear(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", "")

    result = repo.run("-i", "--check", cwd=paths.C)

    assert result.returncode == 0, _output(result)


def test_interactive_dry_run_skips_the_editor_check(repo, monkeypatch):
    paths = _linear(repo)
    monkeypatch.delenv("GIT_SEQUENCE_EDITOR", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    dry = repo.run("-i", "--dry-run", cwd=paths.C)
    check = repo.run("-i", "--check", cwd=paths.C)

    assert dry.returncode == 0, _output(dry)
    assert "rebase --merge --interactive" in dry.stdout
    assert check.returncode == 2, _output(check)
    assert "stdin is not a terminal" in check.stderr


def test_interactive_not_stacked_exits_1(repo, monkeypatch):
    paths = _linear(repo)
    editor, _log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)
    verdicts = restack._Restack.verdicts

    def not_stacked(self, state):
        table = verdicts(self, state)
        table[-1]["patch"] = "NOT-STACKED"
        return table

    monkeypatch.setattr(restack._Restack, "verdicts", not_stacked)

    assert _in_process(monkeypatch, paths.C, interactive=True) == 1


def test_abort_leaves_a_passenger_moved_before_the_shortcut(repo, monkeypatch):
    paths = SimpleNamespace()
    paths.A = repo.branch("A", "main", ["a.txt"])
    repo.branch("P", "A", ["p.txt"], worktree=False)
    old = repo.tip("P")
    paths.B = repo.branch("B", "P", ["b.txt"])
    paths.C = repo.branch("C", "B", ["c.txt"])
    shortcut = restack._Restack.shortcut

    # The user moves P, and commits on C, while restack runs.
    def moved_by_hand(self, state, m, up, np):
        if m["ref"] == "refs/heads/B":
            repo.git("branch", "-f", "P", "A")
            repo.commit("extra.txt", "extra\n", "C: extra", cwd=paths.C)
        return shortcut(self, state, m, up, np)

    monkeypatch.setattr(restack._Restack, "shortcut", moved_by_hand)
    assert _in_process(monkeypatch, paths.C) == 4
    (b,) = (b for b in repo.state()["branches"] if b["ref"].endswith("/B"))
    assert b["carried_tips"] == {"refs/heads/P": repo.tip("A")}

    result = repo.run("--abort", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("P") == repo.tip("A") != old


def test_editor_problems_with_a_closed_stdin(repo, monkeypatch):
    paths = _linear(repo)
    monkeypatch.delenv("GIT_SEQUENCE_EDITOR", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setattr(sys, "stdin", None)

    assert _in_process(monkeypatch, paths.C, interactive=True) == 2


def test_non_boolean_interactive_fails_validation(repo):
    paths = _linear(repo)
    _fail_hook(repo, "A")
    assert repo.run(cwd=paths.C).returncode == 4
    state = repo.state()
    state["interactive"] = "yes"
    repo.write_state(state)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "interactive is not a boolean" in result.stderr


# Hooks


def test_failing_postmove_hook_runs_again_on_continue(repo):
    paths = _linear(repo)
    log = repo.base / "hook.log"
    _fail_hook(repo, "A", log)

    assert repo.run(cwd=paths.C).returncode == 4
    Path(f"{log}.ok").touch()
    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert log.read_text().split() == ["A", "A", "B", "C"]


def test_continue_no_hook_marks_the_hook_done(repo):
    paths = _linear(repo)
    log = repo.base / "hook.log"
    _fail_hook(repo, "A", log)

    assert repo.run(cwd=paths.C).returncode == 4
    result = repo.run("--continue", "--no-hook", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert log.read_text().split() == ["A"]


def test_hook_data_reaches_the_hook_as_data(repo):
    name = "inj$(touch${IFS}pwned)"
    path = repo.branch(name, "main", ["a.txt"])
    repo.advance_main()
    log = repo.base / "post.log"
    finish = repo.base / "finish.log"
    repo.git(
        "config",
        "project.restack.postmove",
        f'printf "%s %s\\n" "$GIT_PROJECT_RESTACK_BRANCH" '
        f'"$GIT_PROJECT_RESTACK_NEW_TIP" >> {log}',
    )
    repo.git(
        "config",
        "project.restack.finish",
        f'printf "%s %s\\n" "$GIT_PROJECT_RESTACK_REPORT" '
        f'"$GIT_PROJECT_RESTACK_STATUS" >> {finish}',
    )

    result = repo.run(cwd=path)

    assert result.returncode == 0, _output(result)
    assert log.read_text() == f"{name} {repo.tip(name)}\n"
    report, status = finish.read_text().split()
    assert Path(report).is_file()
    assert status == "0"
    for where in (repo.base, repo.path, path):
        assert not (where / "pwned").exists()


def test_new_hook_key_wins_over_the_legacy_key(repo):
    paths = _linear(repo)
    log = repo.base / "hook.log"
    repo.git("config", "project.restack.postmove", f"echo legacy >> {log}")
    repo.git(
        "config", "project.hook.restack.postmove.command", f"echo new >> {log}"
    )

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert log.read_text().split() == ["new"] * 3


def test_an_empty_legacy_key_masks_an_inherited_hook(repo, monkeypatch):
    paths = _linear(repo)
    log = repo.base / "hook.log"
    user = repo.base / "user-config"
    repo.git(
        "config",
        "--file",
        str(user),
        "project.restack.postmove",
        f"echo inherited >> {log}",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))
    repo.git("config", "project.restack.postmove", "")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert not log.exists()


def test_bad_hook_timeout_refuses_before_the_lock(repo):
    paths = _linear(repo)
    repo.git("config", "project.hook.restack.finish.timeout", "soon")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "project.hook.restack.finish.timeout from " in result.stderr
    assert not repo.state_dir.exists()


def test_unparsable_hook_refuses_without_its_text(repo):
    paths = _linear(repo)
    repo.git("config", "project.restack.postmove", "echo 'secret")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "project.restack.postmove from " in result.stderr
    assert "secret" not in _output(result)
    assert not repo.state_dir.exists()


def test_failing_subscriber_stops_and_continue_delivers_again(
    repo, monkeypatch
):
    paths = _linear(repo)
    moved = []
    finished = []

    def postmove(event):
        moved.append(event.branch)
        if moved == ["A"]:
            raise RuntimeError("not yet")

    subscribers = [
        (restack.RestackPostmove, postmove),
        (restack.RestackFinish, lambda event: finished.append(event.status)),
    ]

    assert _in_process(monkeypatch, paths.C, subscribers) == 4
    assert repo.state()["branches"][0]["hook"] == "pending"
    assert finished == []

    resumed = _in_process(
        monkeypatch, paths.C, subscribers, continue_=True, autosquash=None
    )
    assert resumed == 0
    assert moved == ["A", "A", "B", "C"]
    assert finished == [0]


def test_no_hook_delivers_to_no_subscriber(repo, monkeypatch):
    paths = _linear(repo)
    calls = []
    subscribers = [
        (restack.RestackPostmove, calls.append),
        (restack.RestackFinish, calls.append),
    ]

    assert _in_process(monkeypatch, paths.C, subscribers, no_hook=True) == 0
    assert calls == []


def test_skip_past_a_conflict_delivers_the_hooks(repo):
    paths = _conflict_on_c(repo)
    log = repo.base / "hook.log"
    repo.git(
        "config",
        "project.restack.postmove",
        f'echo "$GIT_PROJECT_RESTACK_BRANCH" >> {log}',
    )
    repo.git("config", "project.restack.finish", f"echo finish >> {log}")
    assert repo.run(cwd=paths.C).returncode == 3
    before = log.read_text().split()

    result = repo.run("--skip", cwd=paths.C)

    assert result.returncode == 1, _output(result)
    assert log.read_text().split() == [*before, "C", "finish"]


def test_ref_moved_before_its_rebase_stops(repo):
    paths = _linear(repo)
    repo.git(
        "config",
        "project.restack.postmove",
        f'[ "$GIT_PROJECT_RESTACK_BRANCH" != B ] || '
        f"git -C {paths.C} commit -q --allow-empty -m extra",
    )

    result = repo.run(cwd=paths.C)

    assert result.returncode == 4, _output(result)
    assert "C: status pending" in result.stderr


# Refusals


def _dirty(repo, paths):
    (paths.B / "b.txt").write_text("dirty\n")


def _merge(repo, paths):
    repo.branch("side", "A", ["side.txt"], worktree=False)
    repo.git("merge", "-q", "--no-edit", "side", cwd=paths.C)


def _sequencer(repo, paths):
    gitdir = Path(repo.out("rev-parse", "--absolute-git-dir", cwd=paths.B))
    (gitdir / "sequencer").mkdir()


def _bisect(repo, paths):
    gitdir = Path(repo.out("rev-parse", "--absolute-git-dir", cwd=paths.B))
    (gitdir / "BISECT_LOG").write_text("")


def _apply_rebase_of_b(repo, paths):
    gitdir = Path(repo.out("rev-parse", "--absolute-git-dir", cwd=paths.B))
    (gitdir / "rebase-apply").mkdir()
    (gitdir / "rebase-apply" / "head-name").write_text("refs/heads/B\n")


def _bisect_start_of_b(repo, paths):
    gitdir = Path(repo.out("rev-parse", "--absolute-git-dir", cwd=paths.B))
    (gitdir / "BISECT_START").write_text("B\n")


def _prunable(repo, paths):
    shutil.rmtree(paths.B)


def _state(repo, paths):
    repo.state_dir.mkdir()
    repo.state_file.write_text("{}")


def _bad_autosquash(repo, paths):
    repo.git("config", "project.restack.autosquash", "maybe")


@pytest.mark.parametrize(
    ("make", "args", "message"),
    [
        (_dirty, (), "has tracked changes"),
        (_merge, (), "merge commit"),
        (_sequencer, (), "has sequencer"),
        (_bisect, (), "has BISECT_LOG"),
        (_apply_rebase_of_b, (), "B is being rebased or bisected"),
        (_bisect_start_of_b, (), "B is being rebased or bisected"),
        (_prunable, (), "is prunable"),
        (_state, (), "a restack is in progress"),
        (None, ("--drop", "nosuch"), "--drop nosuch is not in the stack"),
        (None, ("--not-rewritten", "nosuch"), "is not a local branch"),
        (None, ("--drop", "C"), "--drop cannot name the top"),
        (None, ("--continue", "--tree"), "--continue takes no --tree"),
        *(
            (
                None,
                (mode, "--no-autosquash"),
                f"{mode} takes no --no-autosquash",
            )
            for mode in ("--continue", "--skip", "--abort")
        ),
        (_bad_autosquash, (), "cannot read project.restack.autosquash"),
        (None, ("--abort", "--check"), "cannot be combined"),
        (None, ("--target", "nosuch"), "--target nosuch is not a commit"),
    ],
)
def test_refusals_change_nothing(repo, make, args, message):
    paths = _linear(repo)
    if make is not None:
        make(repo, paths)
    refs = repo.refs()

    result = repo.run(*args, cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert message in result.stderr
    assert repo.refs() == refs


def test_bad_autosquash_config_is_refused_with_the_others(repo):
    paths = _linear(repo)
    _state(repo, paths)
    _bad_autosquash(repo, paths)

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "cannot read project.restack.autosquash" in result.stderr
    assert "git config --unset project.restack.autosquash" in result.stderr
    assert "a restack is in progress" in result.stderr


@pytest.mark.parametrize(
    ("config", "kwargs", "message"),
    [
        (
            "true",
            {"autosquash": None},
            (
                "project.restack.autosquash needs git 2.44 or later. Pass "
                "--no-autosquash, or run git config --unset "
                "project.restack.autosquash"
            ),
        ),
        (None, {"autosquash": True}, "--autosquash needs git 2.44 or later"),
    ],
)
def test_autosquash_on_old_git_is_refused(
    repo, monkeypatch, capsys, config, kwargs, message
):
    paths = _linear(repo)
    if config is not None:
        repo.git("config", "project.restack.autosquash", config)
    monkeypatch.setattr(restack, "_git_version", lambda cwd: (2, 43))

    rc = _in_process(monkeypatch, paths.C, **kwargs)

    assert rc == 2
    assert message in capsys.readouterr().err


def test_held_lock_refuses(repo):
    paths = _linear(repo)
    assert repo.run("--check", cwd=paths.C).returncode == 0
    assert not (repo.state_dir / "lock").exists()
    repo.state_dir.mkdir()
    fd = os.open(repo.state_dir / "lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        result = repo.run(cwd=paths.C)
        check = repo.run("--check", cwd=paths.C)
    finally:
        os.close(fd)

    assert result.returncode == 2, _output(result)
    assert "holds the lock" in result.stderr
    assert check.returncode == 2, _output(check)


def test_amend_across_a_branch_boundary_is_refused(repo):
    paths = SimpleNamespace(A=repo.branch("A", "main", ["a.txt"]))
    paths.B = repo.branch("B", "A", ["b.txt"])
    paths.C = repo.branch("C", "B", [])
    repo.commit("b.txt", "b.txt\nmore\n", "amend! B: b.txt", cwd=paths.C)
    repo.advance_main()
    refs = repo.refs()

    result = repo.run("--autosquash", cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "whose target is in B" in result.stderr
    assert repo.refs() == refs


def test_local_target_without_fork_point_needs_upstream(repo):
    repo.branch("base", "main", ["t.txt"], worktree=False)
    old = repo.tip("base")
    path = repo.branch("A", "base", ["a.txt"])
    tree = repo.out("rev-parse", "main^{tree}")
    new = repo.out("commit-tree", "-p", "main", "-m", "base again", tree)
    repo.git("branch", "-D", "base")
    repo.git("branch", "base", new)
    refs = repo.refs()

    result = repo.run("--target", "base", cwd=path)

    assert result.returncode == 2, _output(result)
    assert "--upstream" in result.stderr
    assert repo.refs() == refs

    result = repo.run("--target", "base", "--upstream", old, cwd=path)

    assert result.returncode == 0, _output(result)
    assert repo.log("A", "base") == ["A: a.txt"]


def test_oid_target_uses_merge_base(repo):
    paths = _linear(repo)

    result = repo.run("--target", repo.tip("A"), cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "found by merge-base" in result.stdout


def test_local_main_reset_after_holding_a_stack_commit(repo):
    repo.commit("a.txt", "a.txt\n", "A: a.txt")
    repo.git("branch", "A")
    repo.git("reset", "-q", "--hard", "origin/main")
    repo.worktree("A")
    path = repo.branch("B", "A", ["b.txt"])
    repo.advance_main()
    refs = repo.refs()

    result = repo.run(cwd=path)

    assert result.returncode == 2, _output(result)
    assert "--not-rewritten main" in result.stderr
    assert repo.refs() == refs

    result = repo.run("--not-rewritten", "main", cwd=path)

    assert result.returncode == 0, _output(result)
    assert repo.log("B") == ["B: b.txt", "A: a.txt"]


def test_branch_moved_backward_is_refused(repo):
    a = repo.branch("A", "main", ["a.txt", "a2.txt"])
    path = repo.branch("B", "A", ["b.txt"])
    repo.git("reset", "-q", "--hard", "HEAD~1", cwd=a)
    repo.advance_main()
    refs = repo.refs()

    result = repo.run(cwd=path)

    assert result.returncode == 2, _output(result)
    assert "--not-rewritten A" in result.stderr
    assert repo.refs() == refs

    result = repo.run("--not-rewritten", "A", cwd=path)

    assert result.returncode == 0, _output(result)
    assert repo.log("B") == ["B: b.txt", "A: a2.txt", "A: a.txt"]


def test_default_target_with_two_project_branches(repo):
    paths = _linear(repo)
    repo.git("config", "--add", "project.branch", "dev")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "more than one branch or remote" in result.stderr


def test_default_target_that_does_not_resolve(repo):
    paths = _linear(repo)
    repo.git("config", "project.remote", "nosuch")

    result = repo.run(cwd=paths.C)

    assert result.returncode == 2, _output(result)
    assert "refs/remotes/nosuch/main does not resolve" in result.stderr


def test_single_branch_store_is_refused(tmp_path):
    solo = _Repo(tmp_path.resolve(), branch="solo", project=False)

    result = solo.run()

    assert result.returncode == 2, _output(result)
    assert "the main branch solo is in the stack" in result.stderr


def test_branch_above_the_top_is_named(repo):
    paths = _linear(repo)
    refs = repo.refs()

    result = repo.run(cwd=paths.B)

    assert result.returncode == 2, _output(result)
    assert "C  (above the top)" in result.stderr
    assert repo.refs() == refs


# Trees


def _tree(repo, c1_files=("c1.txt",), main=("main2.txt", "more\n")):
    """main <- P, with C1 and C2 on P. C1 comes first in stack order."""
    paths = SimpleNamespace()
    repo.branch("P", "main", ["p.txt"], worktree=False)
    paths.C1 = repo.branch("C1", "P", list(c1_files))
    paths.C2 = repo.branch("C2", "P", ["c2a.txt", "c2b.txt", "c2c.txt"])
    repo.advance_main(*main)
    return paths


def test_tree_needs_tree(repo):
    paths = _tree(repo)
    refs = repo.refs()

    result = repo.run(cwd=paths.C1)

    assert result.returncode == 2, _output(result)
    assert "--tree" in result.stderr
    assert "C2  (a fork)" in result.stderr
    assert repo.refs() == refs


def test_tree_shares_a_passenger(repo):
    paths = _tree(repo)
    # A second replay of P a second later would get a new commit id.
    repo.git("config", "project.restack.postmove", "sleep 1")

    result = repo.run("--tree", cwd=paths.C1)

    assert result.returncode == 0, _output(result)
    assert repo.on("P")
    assert repo.out("merge-base", "C1", "C2") == repo.tip("P")
    assert repo.log("C1") == ["C1: c1.txt", "P: p.txt"]
    assert repo.log("C2") == [
        "C2: c2c.txt",
        "C2: c2b.txt",
        "C2: c2a.txt",
        "P: p.txt",
    ]
    (history,) = repo.history()
    c2 = next(b for b in history["branches"] if b["ref"] == "refs/heads/C2")
    assert c2["anchor"] == "refs/heads/P"
    assert c2["new_parent"] == repo.tip("P")


def test_tree_conflict_then_continue(repo):
    paths = _tree(
        repo, c1_files=[("main.txt", "C1\n")], main=("main.txt", "x\n")
    )
    assert repo.run("--tree", cwd=paths.C1).returncode == 3
    _resolve(repo, paths.C1, "main.txt", "C1\n")

    result = repo.run("--continue", cwd=paths.C1)

    assert result.returncode == 1, _output(result)
    assert repo.out("merge-base", "C1", "C2") == repo.tip("P")
    assert repo.on("P")


def test_tree_abort_after_one_child_moved(repo):
    paths = SimpleNamespace()
    repo.branch("P", "main", ["p.txt"], worktree=False)
    paths.C1 = repo.branch("C1", "P", ["c1.txt"])
    paths.C2 = repo.branch("C2", "P", [("main.txt", "C2\n"), "c2b.txt"])
    repo.advance_main("main.txt", "x\n")
    old = {name: repo.tip(name) for name in ("P", "C1", "C2")}
    assert repo.run("--tree", cwd=paths.C1).returncode == 3

    result = repo.run("--abort", cwd=paths.C1)

    assert result.returncode == 0, _output(result)
    assert {name: repo.tip(name) for name in old} == old


def test_verdict_reads_each_branch_own_commits(repo):
    paths = _tree(repo, main=("p.txt", "main\n"))
    assert repo.run("--tree", cwd=paths.C1).returncode == 3
    _resolve(repo, paths.C1, "p.txt", "P2\n")

    result = repo.run("--continue", cwd=paths.C1)

    assert result.returncode == 1, _output(result)
    verdicts = {
        row["branch"]: row["patch"] for row in repo.history()[0]["report"]
    }
    assert verdicts == {
        "refs/heads/P": "DIFFERS",
        "refs/heads/C1": "SAME",
        "refs/heads/C2": "SAME",
    }


def test_sibling_at_the_fork_point_is_not_in_the_tree(repo):
    paths = _linear(repo, advance=False)
    repo.branch("S", "main", ["s.txt"], worktree=False)
    old = repo.tip("S")
    repo.advance_main()

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert repo.tip("S") == old


def test_branch_off_a_sibling_is_in_the_tree(repo):
    repo.branch("A", "main", ["a.txt"], worktree=False)
    path = repo.branch("B", "A", ["b.txt"])
    repo.branch("S", "A", ["s.txt"], worktree=False)
    repo.branch("S2", "S", ["s2.txt"])
    repo.advance_main()

    result = repo.run("--tree", cwd=path)

    assert result.returncode == 0, _output(result)
    assert repo.log("S2") == ["S2: s2.txt", "S: s.txt", "A: a.txt"]
    assert repo.on("S2")


def test_drop_under_two_movers(repo):
    repo.branch("A", "main", ["a.txt"], worktree=False)
    path = repo.branch("B1", "A", ["b1.txt"])
    repo.branch("B2", "A", ["b2.txt"])
    repo.commit("a.txt", "a.txt\n", "main: squash of A")
    repo.git("push", "-q", "origin", "main")

    result = repo.run("--tree", "--drop", "A", cwd=path)

    assert result.returncode == 1, _output(result)
    assert repo.log("B1") == ["B1: b1.txt"]
    assert repo.log("B2") == ["B2: b2.txt"]


def test_unnamed_fork_is_refused(repo):
    repo.branch("U", "main", ["u.txt"], worktree=False)
    fork = repo.tip("U")
    path = repo.branch("C1", "U", ["c1.txt"])
    repo.branch("C2", "U", ["c2.txt"])
    repo.git("branch", "-D", "U")
    repo.advance_main()
    refs = repo.refs()

    result = repo.run("--tree", cwd=path)

    assert result.returncode == 2, _output(result)
    assert f"git branch <name> {fork}" in result.stderr
    assert repo.refs() == refs


def test_dropped_branch_and_mover_with_an_unnamed_fork(repo):
    repo.branch("U", "main", ["u.txt"], worktree=False)
    fork = repo.tip("U")
    repo.branch("A", "U", ["a.txt"], worktree=False)
    path = repo.branch("S", "U", ["s.txt"])
    repo.git("branch", "-D", "U")
    repo.advance_main()
    refs = repo.refs()

    result = repo.run("--tree", "--drop", "A", cwd=path)

    assert result.returncode == 2, _output(result)
    assert fork in result.stderr
    assert repo.refs() == refs


@pytest.mark.parametrize("name", ["0at", "zat"])
def test_mover_at_a_dropped_tip(repo, name):
    repo.branch("A", "main", ["a.txt"], worktree=False)
    repo.git("branch", name, "A")
    path = repo.worktree(name)
    repo.advance_main()

    result = repo.run("--drop", "A", cwd=path)

    assert result.returncode == 1, _output(result)
    assert repo.tip(name) == repo.tip("main")


def test_passenger_at_a_dropped_tip(repo):
    repo.branch("A", "main", ["a.txt"], worktree=False)
    repo.git("branch", "P", "A")
    path = repo.branch("B", "A", ["b.txt"])
    repo.advance_main()
    refs = repo.refs()

    result = repo.run("--drop", "A", cwd=path)

    assert result.returncode == 2, _output(result)
    assert "--drop P too" in result.stderr
    assert repo.refs() == refs

    result = repo.run("--drop", "A", "--drop", "P", cwd=path)

    assert result.returncode == 1, _output(result)
    assert repo.log("B") == ["B: b.txt"]


# In-process


def test_session_ids_differ_in_one_second():
    now = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.UTC)

    first = restack._session_id(now, 100)
    second = restack._session_id(now, 101)

    assert first != second
    assert first == "20261130T120000Z-100"


def test_existing_snapshot_anchor_stops_before_anything_moves(
    repo, monkeypatch
):
    paths = _linear(repo)
    session = "20991231T000000Z-1"
    monkeypatch.setattr(restack, "_session_id", lambda now, pid: session)
    repo.git(
        "update-ref", f"refs/project-restack/{session}/snapshot/B", "main"
    )
    heads = repo.out("for-each-ref", "refs/heads/")

    rc = _in_process(monkeypatch, paths.C)

    assert rc == 4
    assert repo.out("for-each-ref", "refs/heads/") == heads
    assert not repo.state_file.exists()


def test_uncaught_exception_exits_4(repo, monkeypatch):
    paths = _linear(repo)

    def explode(self, state, m):
        raise RuntimeError("boom")

    monkeypatch.setattr(restack._Restack, "record_move", explode)

    assert _in_process(monkeypatch, paths.C) == 4


def test_continue_keeps_the_refs_of_an_old_session(repo, monkeypatch):
    paths = _linear(repo)
    session = "20200101T000000Z-1"
    monkeypatch.setattr(restack, "_session_id", lambda now, pid: session)
    _fail_hook(repo, "A")
    assert _in_process(monkeypatch, paths.C) == 4
    repo.git("config", "--unset", "project.restack.postmove")

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert len(repo.recovery_refs()) == 3


def test_prune_removes_old_sessions(repo):
    paths = _linear(repo)
    recent = restack._session_id(restack._utc_now(), 1)
    for session in ("20200101T000000Z-1", "20200101T000000Z-2", recent):
        repo.git(
            "update-ref", f"refs/project-restack/{session}/snapshot/A", "main"
        )
    history = repo.state_dir / "history"
    history.mkdir(parents=True)
    (history / "20200101T000000Z-1.json").write_text("{}")
    (history / f"{recent}.json").write_text("{}")
    unreadable = history / "unreadable-x.json"
    unreadable.write_text("{")
    old = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC).timestamp()
    os.utime(unreadable, (old, old))

    result = repo.run(cwd=paths.C)

    assert result.returncode == 0, _output(result)
    refs = repo.recovery_refs()
    assert not [ref for ref in refs if "/20200101T000000Z-" in ref]
    assert f"refs/project-restack/{recent}/snapshot/A" in refs
    names = sorted(p.name for p in history.iterdir())
    assert "20200101T000000Z-1.json" not in names
    assert "unreadable-x.json" not in names
    assert f"{recent}.json" in names


def test_interactive_continue_after_a_stop_finished_by_hand_does_not_rebase(
    repo, monkeypatch
):
    path, old = _interactive_edit_stop(repo, monkeypatch)
    repo.git("rebase", "--continue", cwd=path)
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 0, _output(result)
    assert "A: already on its new parent" in result.stdout
    assert "git rebase" not in result.stdout
    assert repo.tip("A") == old["A"]
    assert repo.tip("P") == repo.tip("main")


def test_interactive_emptied_todo_list_of_a_mover_in_place(repo, monkeypatch):
    paths = _linear(repo)
    assert repo.run(cwd=paths.C).returncode == 0
    old = {name: repo.tip(name) for name in "ABC"}
    editor = repo.base / "empty"
    editor.write_text('#!/bin/sh\n: > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))

    result = repo.run("-i", cwd=paths.C)

    assert result.returncode == 3, _output(result)
    assert "--continue` to record it where it is" in result.stderr
    noop, log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", noop)

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "A: already on its new parent" in result.stdout
    assert log.read_text().split("\n")[:-1] == ["B: b.txt", "C: c.txt"]
    assert {name: repo.tip(name) for name in old} == old


def test_interactive_continue_after_a_stop_aborted_by_hand_records(
    repo, monkeypatch
):
    path, old = _interactive_edit_stop(repo, monkeypatch)
    repo.git("rebase", "--abort", cwd=path)

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 0, _output(result)
    assert "A: already on its new parent" in result.stdout
    assert {name: repo.tip(name) for name in old} == old


def test_interactive_exec_stop_aborted_by_hand_runs_again(repo, monkeypatch):
    paths = _linear(repo)
    assert repo.run(cwd=paths.C).returncode == 0
    noop, log = _sequence_editor(repo)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", noop)
    marker = repo.base / "pass"
    result = repo.run("-i", "--exec", f"test -e {marker}", cwd=paths.C)
    assert result.returncode == 3, _output(result)
    repo.git("rebase", "--abort", cwd=paths.A)
    marker.touch()

    result = repo.run("--continue", cwd=paths.C)

    assert result.returncode == 0, _output(result)
    assert "already on its new parent" not in result.stdout
    assert log.read_text().split("\n")[:-1] == [
        "A: a.txt",
        "A: a.txt",
        "B: b.txt",
        "C: c.txt",
    ]


def test_interactive_resume_stops_on_a_listed_passenger_with_a_rebase_reflog(
    repo, monkeypatch
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("B", "P", ["b.txt"])
    repo.advance_main()
    old = {name: repo.tip(name) for name in "PB"}
    editor, _log = _sequence_editor(repo, "edit", "P: p.txt")
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", editor)
    assert repo.run("-i", cwd=path).returncode == 3
    update_refs = repo.path / ".git/worktrees/wt-B/rebase-merge/update-refs"
    assert update_refs.read_text().split("\n")[:2] == [
        "refs/heads/P",
        old["P"],
    ]
    # git skips a ref that another worktree's rebase lists, so forge the
    # reflog entry such a rebase would leave.
    mine = repo.out("commit-tree", "P^{tree}", "-p", "P", "-m", "mine")
    repo.git(
        "update-ref",
        "-m",
        "rewritten during rebase",
        "refs/heads/P",
        mine,
        old["P"],
    )
    refs = repo.refs()

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "cannot resume the rebase of B:" in result.stderr
    assert f"P: at {mine}, which restack has no record of writing" in (
        result.stderr
    )
    assert repo.refs() == refs
    assert update_refs.is_file()


@pytest.mark.parametrize("way", ["--abort", "--continue"])
def test_interactive_resume_with_a_listed_passenger_off_its_snapshot(
    repo, monkeypatch, way
):
    repo.branch("P", "main", ["p.txt"], worktree=False)
    path = repo.branch("A", "P", ["a.txt"])
    old = {name: repo.tip(name) for name in "PA"}
    # Sink the update-ref line below the last pick and edit the first
    # pick, so a rebase finished by hand moves P to A.
    editor = repo.base / "sink-edit"
    editor.write_text(f"""#!{sys.executable}
import re, sys
lines = open(sys.argv[1]).read().splitlines(keepends=True)
up = [line for line in lines if line.startswith("update-ref ")]
rest = [line for line in lines if not line.startswith("update-ref ")]
last = max(i for i, line in enumerate(rest) if line.startswith("pick "))
rest[last + 1 : last + 1] = up
text = re.sub(r"^pick ", "edit ", "".join(rest), count=1, flags=re.M)
open(sys.argv[1], "w").write(text)
""")
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", str(editor))
    assert repo.run("-i", cwd=path).returncode == 3
    repo.git("rebase", "--continue", cwd=path)
    assert repo.tip("P") == old["A"]
    # The user starts the same rebase again, and it stops at the edit.
    started = repo.git(
        "rebase",
        "--merge",
        "--interactive",
        "--update-refs",
        "--onto",
        "main",
        "main",
        cwd=path,
        check=False,
    )
    assert started.returncode == 0, started.stderr
    update_refs = repo.path / ".git/worktrees/wt-A/rebase-merge/update-refs"
    assert update_refs.read_text().split("\n")[:2] == [
        "refs/heads/P",
        old["A"],
    ]
    mine = _move_passenger(repo, "moved")

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    assert "then run `git-project restack --abort`:\n" in result.stderr
    assert "restack --continue" not in result.stderr
    keep = _put_back(repo, result, mine, old["P"])

    result = repo.run("--continue", cwd=path)

    assert result.returncode == 4, _output(result)
    put = f"git update-ref refs/heads/P {old['A']} {old['P']}"
    assert (
        f"P: at its snapshot {old['P']}, but the rebase updates it only "
        f"from {old['A']}, so the rebase cannot finish. Run "
        f"`git-project restack --abort`, or put P at {old['A']} and run "
        f"`git-project restack --continue` (or `--skip`):\n"
        f"      {put}" in result.stderr
    )
    assert "--abort cannot restore it" not in result.stderr

    if way == "--continue":
        _run_way_out(repo, [put])
    result = repo.run(way, cwd=path)

    assert result.returncode == 0, _output(result)
    if way == "--abort":
        assert {name: repo.tip(name) for name in old} == old
        _run_way_out(repo, [keep])
        assert repo.tip("P") == mine
    else:
        assert repo.tip("A") == old["A"]
        assert repo.tip("P") == old["A"]
