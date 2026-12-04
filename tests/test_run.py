#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2020-present David A. Greene <dag@obbligato.org>

# SPDX-License-Identifier: AGPL-3.0-or-later

# Copyright 2024 David A. Greene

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

import os
import re
import shlex
import subprocess
from pathlib import Path

import git_project
import pytest
from git_project.test_support import check_config_file

from git_project_core_plugins import ConfigPlugin, RunPlugin, WorktreePlugin
from git_project_core_plugins import config as config_module
from git_project_core_plugins import run as run_module
from git_project_core_plugins.run import RunConfig


def make_script(*paths, status=0):
    """Create an executable script at each of paths, exiting with status. Create
    each script's parent directory as well if it does not exist.

    A test that invokes a run command has to create the script the command runs,
    because run propagates the exit code and a missing script fails the run.

    """
    for path in paths:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as script:
            script.write(f"#!/bin/sh\nexit {status}\n")
        os.chmod(path, 0o755)


def test_run_add_arguments(reset_directory, project, git_project_runner):
    project.add_item("run", "release")
    project.add_item("run", "debug")

    git_project_runner.run(
        r"(\s*debug\s*release|\s*release\s*debug)", "", "run", "--help"
    )


def test_run_get_no_repo(reset_directory, git, project):
    plugin = RunPlugin()
    run_class = plugin.get_class_for("run")
    run = run_class.get(git, project, "test")

    assert not hasattr(run, "command")
    assert not hasattr(run, "description")


def test_run_get_with_repo(reset_directory, run_git, project):
    plugin = RunPlugin()
    run_class = plugin.get_class_for("run")
    run = run_class.get(run_git, project, "test")

    assert run.command == "make test"
    assert run.description == "Run tests"


def test_run_get_managing_command():
    plugin = RunPlugin()
    run_class = plugin.get_class_for("run")
    assert run_class.get_managing_command() == "run"


def test_run_get_kwargs(reset_directory, run_git, project):
    plugin = RunPlugin()
    run_class = plugin.get_class_for("run")
    run = run_class.get(run_git, project, "test", command="test command")

    assert run.command == "test command"
    assert run.description == "Run tests"


def test_run_add_and_run(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/doit")

    git_project_runner.run(
        ".*", "", "add", "run", "test", "{git_workdir}/doit {branch}"
    )

    git_project_runner.run(
        re.escape(f"{workdir}/doit master"), ".*", "run", "test"
    )


def test_run_exit_code(git_project_runner, git, script_runner):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    # 3 is not a status anything else in the pipeline produces, so it cannot be
    # confused with a shell, argparse, crash or git-project error.
    make_script(f"{workdir}/doit", status=3)

    git_project_runner.run(
        ".*", "", "add", "run", "test", "{git_workdir}/doit {branch}"
    )

    ret = script_runner.run(["git-project", "run", "test"], cwd=workdir)

    assert ret.returncode == 3


def test_run_recursive_sub(git_project_runner, git):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/master/doit")

    git_project_runner.run(
        ".*", "", "config", "rundir", "{git_workdir}/{branch}"
    )

    git_project_runner.run(
        ".*", "", "add", "run", "test", "{rundir}/doit {branch}"
    )

    git_project_runner.run(
        re.escape(f"{workdir}/master/doit master"), ".*", "run", "test"
    )


def test_run_no_dup(reset_directory, git_project_runner, git):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/master/doit", f"{workdir}/master/check-doit")

    git_project_runner.run(
        ".*", "", "config", "rundir", "{git_workdir}/{branch}"
    )

    git_project_runner.run(
        ".*", "", "add", "run", "devrel", "{rundir}/doit {branch}"
    )

    git_project_runner.run(
        ".*", "", "add", "run", "check-devrel", "{rundir}/check-doit {branch}"
    )

    os.chdir(git._repo.path)

    check_config_file("project", "run", {"devrel", "check-devrel"})

    git_project_runner.run(
        re.escape(f"{workdir}/master/doit master"), ".*", "run", "devrel"
    )

    check_config_file("project", "run", {"devrel", "check-devrel"})

    git_project_runner.run(
        re.escape(f"{workdir}/master/check-doit master"),
        ".*",
        "run",
        "check-devrel",
    )

    check_config_file("project", "run", {"devrel", "check-devrel"})


def test_run_add_alias(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add aliases.
    git_project_runner.run(".*", "", "run", "--make-alias", "build")

    git_project_runner.run(".*", "", "run", "--make-alias", "check")

    check_config_file("project.run", "alias", {"build", "check"})

    # Add a build.
    git_project_runner.run(
        ".*", "", "add", "build", "test", "{git_workdir}/buildit {branch}"
    )

    # Check build invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit master"), ".*", "build", "test"
    )


def test_run_substitute_alias(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit", f"{workdir}/checkit")

    # Add aliases.
    git_project_runner.run(".*", "", "run", "--make-alias", "build")

    git_project_runner.run(".*", "", "run", "--make-alias", "check")

    check_config_file("project.run", "alias", {"build", "check"})

    # Add a build.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "build",
        "test",
        "{git_workdir}/buildit {branch} {build}",
    )

    # Add a check.
    git_project_runner.run(
        ".*", "", "add", "check", "test", "{git_workdir}/checkit {build}"
    )

    # Check build invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit master test"), ".*", "build", "test"
    )

    # Check check invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/checkit test"), ".*", "check", "test"
    )


def test_run_substitute_options(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*", "", "add", "run", "test", "{git_workdir}/buildit {options} {run}"
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit master test"),
        ".*",
        "run",
        "test",
        "{branch}",
    )


def test_run_substitute_empty_options(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*", "", "add", "run", "test", "{git_workdir}/buildit {options} {run}"
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit  test"), ".*", "run", "test"
    )


def test_run_substitute_option_names(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "run",
        "test",
        "{git_workdir}/buildit {option_names} {run}",
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit branch git_workdir test"),
        ".*",
        "run",
        "test",
        "{branch}",
        "{git_workdir}",
    )


def test_run_substitute_empty_option_names(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "run",
        "test",
        "{git_workdir}/buildit {option_names} {run}",
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit  test"), ".*", "run", "test"
    )


def test_run_substitute_option_name_key(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit-branch-git_workdir")

    # Add a run.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "run",
        "test",
        "{git_workdir}/buildit{option_keysep}{option_key} {run}",
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit-branch-git_workdir test"),
        ".*",
        "run",
        "test",
        "{branch}",
        "{git_workdir}",
    )


def test_run_substitute_empty_option_name_key(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "run",
        "test",
        "{git_workdir}/buildit{option_keysep}{option_key} {run}",
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit test"), ".*", "run", "test"
    )


def test_run_substitute_option_positions(git_project_runner, git, capsys):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    make_script(f"{workdir}/buildit")

    # Add a run.
    git_project_runner.run(
        ".*",
        "",
        "add",
        "run",
        "test",
        "{git_workdir}/buildit {options_1} {run} {options_0}",
    )

    # Check run invocation.
    git_project_runner.run(
        re.escape(f"{workdir}/buildit foo test master"),
        ".*",
        "run",
        "test",
        "{branch}",
        "foo",
    )


def test_run_rm(git_project_runner, git):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    git_project_runner.run(".*", "", "add", "run", "gone", "echo gone")

    git_project_runner.run(
        "Removing project run gone", "", "rm", "run", "gone"
    )

    git.reload_config()
    project = git_project.Project.get(git, "project")
    assert "gone" not in list(project.iter_multival("run"))
    assert not git_project.ConfigObject.exists(git, "project", "run", "gone")

    # Running it now fails, because it is no longer a run.
    git_project_runner.expect_fail = True
    git_project_runner.run(".*", ".*", "run", "gone")


def test_run_rm_name_is_not_a_pattern(git_project_runner, git):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    git_project_runner.run(".*", "", "add", "run", "build", "echo build")
    git_project_runner.run(".*", "", "add", "run", "build-debug", "echo debug")

    git_project_runner.run(
        "Removing project run build", "", "rm", "run", "build"
    )

    git.reload_config()
    project = git_project.Project.get(git, "project")
    assert list(project.iter_multival("run")) == ["build-debug"]
    assert git_project.ConfigObject.exists(
        git, "project", "run", "build-debug"
    )


def test_run_options_are_not_shell(git_project_runner, git):
    workdir = Path(git.get_working_copy_root())

    git_project_runner.chdir(workdir)

    git_project_runner.run(".*", "", "add", "run", "all", "echo {options}")
    git_project_runner.run(".*", "", "add", "run", "one", "echo {options_0}")
    git_project_runner.run(
        ".*", "", "add", "run", "key", "echo x{option_keysep}{option_key}"
    )

    # Each word reaches the command quoted, as one argument, never as shell.
    # The runner sees the command git-project prints, not the shell's output.
    git_project_runner.run(
        re.escape("echo 'a;touch ran_all'"),
        ".*",
        "run",
        "all",
        "a;touch ran_all",
    )
    git_project_runner.run(
        re.escape("echo '$(touch ran_one)'"),
        ".*",
        "run",
        "one",
        "$(touch ran_one)",
    )
    git_project_runner.run(
        re.escape("echo x-'k|touch ran_key'"),
        ".*",
        "run",
        "key",
        "k|touch ran_key",
    )

    for marker in ("ran_all", "ran_one", "ran_key"):
        assert not (workdir / marker).exists()


def test_run_option_braces_are_not_evaluated(git_project_runner, git):
    workdir = Path(git.get_working_copy_root())

    git_project_runner.chdir(workdir)

    git_project_runner.run(".*", "", "add", "run", "all", "echo {options}")

    # A plain name is still substituted.
    git_project_runner.run(
        re.escape("echo master"), ".*", "run", "all", "{branch}"
    )

    # Anything else in braces stays text and is never run as Python.
    code = "{__import__('os').system('touch ran_eval')}"
    git_project_runner.run(".*", ".*", "run", "all", code)

    assert not (workdir / "ran_eval").exists()


def test_run_alias_named_like_a_plugin_is_skipped(script_runner, git):
    workdir = git.get_working_copy_root()

    project = git_project.Project.get(git, "project")
    RunConfig.get(git, project).add_item("alias", "restack")

    warning = (
        'warning: run alias "restack" is not available because a command of '
        "that name exists. Remove it with: "
    )

    # The built-in keeps the name.
    result = script_runner.run(
        ["git-project", "restack", "--help"], cwd=workdir
    )
    assert result.success, result.stderr
    assert "usage: git-project restack" in result.stdout
    assert result.stderr.startswith(warning), result.stderr

    # The printed command names the file that sets the alias, and removes it.
    command = shlex.split(result.stderr[len(warning) :])
    assert command[:3] == ["git", "config", "--file"]
    assert Path(command[3]).is_absolute()
    assert command[4:] == ["--unset-all", "project.run.alias", "^restack$"]
    subprocess.run(command, cwd=workdir, check=True)

    result = script_runner.run(
        ["git-project", "restack", "--help"], cwd=workdir
    )
    assert result.success, result.stderr
    assert "warning" not in result.stderr


@pytest.mark.parametrize("include", [False, True])
def test_run_alias_unset_hint_from_a_subdirectory(script_runner, git, include):
    workdir = Path(git.get_working_copy_root())
    subdir = workdir / "sub"
    subdir.mkdir()

    if include:
        # git reports a relative include's origin relative to the top level.
        (workdir / ".git" / "inc.cfg").write_text(
            '[project "run"]\n\talias = restack\n'
        )
        with open(workdir / ".git" / "config", "a") as config:
            config.write("[include]\n\tpath = inc.cfg\n")
    else:
        project = git_project.Project.get(git, "project")
        RunConfig.get(git, project).add_item("alias", "restack")

    warning = (
        'warning: run alias "restack" is not available because a command of '
        "that name exists. Remove it with: "
    )

    result = script_runner.run(
        ["git-project", "restack", "--help"], cwd=subdir
    )
    assert result.success, result.stderr
    assert result.stderr.startswith(warning), result.stderr

    command = shlex.split(result.stderr[len(warning) :])
    assert Path(command[3]).is_file(), command
    subprocess.run(command, cwd=subdir, check=True)

    result = script_runner.run(
        ["git-project", "restack", "--help"], cwd=subdir
    )
    assert result.success, result.stderr
    assert "warning" not in result.stderr


@pytest.mark.parametrize(
    "alias", ["add", "mr", "worktree-add", "worktree-config"]
)
def test_run_alias_named_like_a_command_is_skipped(
    git_project_runner, git, alias
):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    project = git_project.Project.get(git, "project")
    RunConfig.get(git, project).add_item("alias", alias)

    warning = re.escape(f'warning: run alias "{alias}" is not available')

    # An unrelated command still works and warns.
    git_project_runner.run(".*", warning, "add", "run", "hi", "echo hi")
    git_project_runner.run("echo hi", warning, "run", "hi")


def test_run_alias_unset_hint_without_origin(monkeypatch):
    def fail(*args, **kwargs):
        raise Exception("git config failed")

    monkeypatch.setattr(run_module, "capture_command", fail)

    assert RunPlugin._unset_hint("project.run.alias", "mr") == (
        "Remove it with: git config --unset-all project.run.alias '^mr$', "
        "adding --global, --system or --file <path> when the repository's "
        "config does not set it, or dropping the -c that gives it."
    )


def test_run_alias_unset_hint_in_a_bare_repository(tmp_path, monkeypatch):
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    with open(bare / "config", "a") as config:
        config.write('[project "run"]\n\talias = mr\n')

    monkeypatch.chdir(bare / "refs")
    hint = RunPlugin._unset_hint("project.run.alias", "mr")

    command = shlex.split(hint[len("Remove it with: ") :])
    assert command[:3] == ["git", "config", "--file"]
    assert Path(command[3]).samefile(bare / "config"), command


@pytest.mark.parametrize("name", ["restack", "add", "mr", "worktree-add"])
def test_run_make_alias_refuses_a_command_name(git_project_runner, git, name):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    git_project_runner.expect_fail = True
    git_project_runner.run(
        re.escape(f'Cannot make alias "{name}" because a command'),
        ".*",
        "run",
        "--make-alias",
        name,
    )

    check_config_file("project.run", "alias", set(), section_present=False)


def test_run_make_alias_names_an_existing_alias(git_project_runner, git):
    workdir = git.get_working_copy_root()

    git_project_runner.chdir(workdir)

    git_project_runner.run("", "", "run", "--make-alias", "build")
    git_project_runner.run(
        re.escape('"build" is already a run alias'),
        "",
        "run",
        "--make-alias",
        "build",
    )

    check_config_file("project.run", "alias", {"build"})


def test_run_alias_named_like_a_later_plugin_is_skipped(
    git, gitproject, project, parser_manager, plugin_manager, capsys
):
    class LatePlugin(git_project.Plugin):
        def __init__(self):
            super().__init__("zzlate")

        def add_arguments(
            self, git, gitproject, project, parser_manager, plugin_manager
        ):
            parser = git_project.add_top_level_command(
                parser_manager,
                "zzlate",
                "zzlate",
                aliases=["zz"],
                help="A late command",
            )
            parser.set_defaults(func="zzlate")
            parser_manager.add_subparser(
                parser, "zzlate-command", help="zzlate commands"
            )

    run_config = RunConfig.get(git, project)
    for alias in ("zzlate", "zz", "worktree-config", "build"):
        run_config.add_item("alias", alias)

    # Run comes first, so its modify_arguments runs before config's
    # modify_arguments adds worktree-config.
    plugin_manager.plugins = [
        RunPlugin(),
        LatePlugin(),
        WorktreePlugin(),
        ConfigPlugin(),
    ]
    for plugin in plugin_manager.iterplugins():
        plugin.add_arguments(
            git, gitproject, project, parser_manager, plugin_manager
        )
    for plugin in plugin_manager.iterplugins():
        plugin.modify_arguments(
            git, gitproject, project, parser_manager, plugin_manager
        )

    err = capsys.readouterr().err
    for alias in ("zzlate", "zz", "worktree-config"):
        assert f'run alias "{alias}" is not available' in err

    assert parser_manager.parse_args(["zzlate"]).func == "zzlate"
    assert parser_manager.parse_args(["zz"]).func == "zzlate"

    # A skipped alias has no class, so config gives the other command no
    # config subcommand for it.
    assert parser_manager.find_parser("zzlate-config") is None

    clargs = parser_manager.parse_args(["worktree", "config", "w", "name"])
    assert clargs.func is config_module.command_config

    assert parser_manager.find_parser("build") is not None
    assert parser_manager.find_parser("add-build") is not None


def test_run_alias_gets_no_config_subcommand_when_config_runs_first(
    git, gitproject, project, parser_manager, plugin_manager
):
    run_config = RunConfig.get(git, project)
    run_config.add_item("alias", "build")

    # The installed entry-point order. Config adds a config subcommand only
    # under a <command>-command subparser, and no alias has one, so an alias
    # never had one to lose.
    plugin_manager.plugins = [ConfigPlugin(), RunPlugin(), WorktreePlugin()]
    for plugin in plugin_manager.iterplugins():
        plugin.add_arguments(
            git, gitproject, project, parser_manager, plugin_manager
        )
    for plugin in plugin_manager.iterplugins():
        plugin.modify_arguments(
            git, gitproject, project, parser_manager, plugin_manager
        )

    assert parser_manager.find_parser("build") is not None
    assert parser_manager.find_parser("build-config") is None

    clargs = parser_manager.parse_args(["worktree", "config", "w", "name"])
    assert clargs.func is config_module.command_config
