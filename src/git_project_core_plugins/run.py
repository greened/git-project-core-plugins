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

"""A plugin to add a 'run' command to git-project. The run command invokes an
arbitrary command. It can be used to perform any action, such as building the
project.

Summary:

git-project run <name> [<option>...]

"""

import argparse
import os
import re
import secrets
import shlex
import sys

from git_project import (
    ConfigObject,
    GitProjectError,
    Plugin,
    RunnableConfigObject,
    capture_command,
    get_or_add_top_level_command,
    run_command_with_shell,
)

from git_project_core_plugins.common import add_plugin_version_argument


class RunConfig(ConfigObject):
    """A ConfigObject to manage run aliases."""

    @staticmethod
    def subsection():
        """ConfigObject protocol subsection."""
        return "run"

    def __init__(self, git, project_section, subsection, ident=None, **kwargs):
        """RunConfig construction.

        cls: The derived class being constructed.

        git: An object to query the repository and make config changes.

        project_section: git config section of the active project.

        subsection: An arbitrarily-long subsection appended to project_section

        **kwargs: Keyword arguments of property values to set upon construction.

        """
        super().__init__(git, project_section, subsection, ident, **kwargs)

    @classmethod
    def get(cls, git, project, **kwargs):
        """Factory to construct RunConfigs.

        cls: The derived class being constructed.

        git: An object to query the repository and make config changes.

        project: The currently active Project.

        kwargs: Attributes to set.

        """
        return super().get(
            git, project.get_section(), cls.subsection(), None, **kwargs
        )


class RunPlugin(Plugin):
    """
    The run command executes commands via a shell.

    Summary::

      git <project> add run <name> <command>
      git <project> rm run <name>
      git <project> run --make-alias <name>
      git <project> run <name> [<option>...]

    Full shell substitution is supported, as well as config {key} substitution,
    where the text ``{key}`` is replaced by key's value. The command is printed
    after substitution. The words given after <name> on the command line are
    shell-quoted, so the shell sees each as one argument and never runs it. In
    those words only a plain {name} is substituted, and other text in braces
    is passed on as it is.

    The add run command associates a command string with a name, and rm run
    removes it. The run command itself invokes the command string via a shell.
    With --make-alias, run registers a new command, such as ``build``, that
    works like run. The name of an existing command, such as ``add``, cannot be
    an alias. For example::

      git <project> run --make-alias build
      git <project> add build all "make -C {git_workdir} all"
      git <project> build all

    Each such command keeps its own list of names. So in the example above
    this fails, because ``all`` was added as a build, not a run::

      git <project> run all

    In this way we may use the same <name> for different commands, which can
    be convenient::

      git <project> build all
      git <project> check all

    The Substitution section of the git-project documentation lists the names
    a command may use, such as {git_workdir} and {branch}:
    https://pypi.org/project/git-project/

    The run command adds its own. {run}, or the alias name such as {build},
    gives the name of the command being run. An example will make this more
    clear::

      git <project> config cmd \
          "make -C {git_workdir} BLDDIR=/path/to/{build} {build}"
      git <project> add build all "{cmd}"
      git <project> add build some "{cmd}"

    We have configured two different build flavors, each which place build
    results in separate directories and invoke different targets. Substitution
    proceeds as follows::

      git <project> build all -> make -C /cur/workarea BLDDIR=/path/to/all all
      git <project> build some -> make -C /cur/workarea BLDDIR=/path/to/some some

    Extra options passed to the run command may be referenced in the command
    string::

      git <project> add build extra "echo {options}"
      git <project> build extra hello world! -> echo hello world!

    Individual options may also be referenced::

      git <project> add build extra "echo {options_1} {options_0}"
      git <project> build extra hello world! -> echo world! hello

    A special dash-separated "key" string composed of option values may be
    generated::

      git <project> add build any "make {option_key}"
      git <project> build any target debug -> make target-debug

    A special {option_keysep} substitution will result in a - if there are
    options and the empty string otherwise::

      git <project> add build any "make my{option_keysep}{option_key}"
      git <project> build any target debug -> make my-target-debug
      git <project> build any -> make my

    Other substitutions may be used in options::

      git <project> add build branch "make {options}"
      git <project> build branch {branch} -> make dev  # On the dev branch

    A special substitution {option_names} gives the options separated by
    spaces, with their braces removed, so they are not substituted::

      git <project> add build branch "make {option_names} {options}"
      git <project> build branch {branch} -> make branch dev  # On the dev branch

    Inside a worktree, a value set for that worktree overrides the project's
    value of the same name. See the Scopes section of the git-project
    documentation.

    See also::

      config
      worktree

    """

    def __init__(self):
        super().__init__("run")
        self.classes = {}
        self.classes["run"] = self._make_alias_class("run")

    def _make_alias_class(self, alias):
        # Create a class for the alias.
        @staticmethod
        def subsection():
            """ConfigObject protocol subsection."""
            return alias

        @classmethod
        def get_managing_command(cls):
            """ConfigObject protocol get_managing_command."""
            return alias

        alias_class = type(
            alias + "Class",
            (RunnableConfigObject,),
            {
                "subsection": subsection,
                "get_managing_command": get_managing_command,
            },
        )

        def cons(self, git, project_section, subsection, ident, **kwargs):
            # Construct one alias object.
            super(alias_class, self).__init__(
                git, project_section, subsection, ident, **kwargs
            )

        @classmethod
        def get(cls, git, project, name, **kwargs):
            # Look up or make one alias object.
            return super(alias_class, cls).get(
                git, project.get_section(), cls.subsection(), name, **kwargs
            )

        alias_class.__init__ = cons
        alias_class.get = get

        self.classes[alias] = alias_class
        return alias_class

    def _gen_runs_epilog(self, git, project, alias, runs):
        result = f"Available {alias}s:\n"
        run_width = 20
        for run in runs:
            help_section = f"{project.get_section()}.help.{alias}.{run}"
            help_key = "short"
            if git.config.has_item(help_section, help_key):
                shorthelp = git.config.get_item(help_section, help_key)
                result += f"    {run:<{run_width}} - {shorthelp}\n"
            else:
                result += f"    {run}\n"

        return result

    def _add_alias_arguments(
        self, git, gitproject, project, parser_manager, alias_class
    ):
        alias = alias_class.get_managing_command()

        # add run
        add_parser = get_or_add_top_level_command(
            parser_manager,
            "add",
            "add",
            help=f"Add config sections to {project.get_section()}",
        )

        add_subparser = parser_manager.get_or_add_subparser(
            add_parser, "add-command", help="add sections"
        )

        add_run_parser = parser_manager.add_parser(
            add_subparser,
            alias,
            "add-" + alias,
            help=f"Add a {alias} to {project.get_section()}",
        )

        def command_add_run(git, gitproject, project, clargs):
            # Implement git-project add {alias}
            run = alias_class.get(
                git, project, clargs.name, command=clargs.command
            )
            project.add_item(alias, clargs.name)
            return run

        add_run_parser.set_defaults(func=command_add_run)

        add_run_parser.add_argument("name", help="Name for the run")

        add_run_parser.add_argument("command", help="Command to run")

        runs = []
        if hasattr(project, alias):
            runs = list(project.iter_multival(alias))

        # rm run
        rm_parser = get_or_add_top_level_command(
            parser_manager,
            "rm",
            "rm",
            help=f"Remove config sections from {project.get_section()}",
        )

        rm_subparser = parser_manager.get_or_add_subparser(
            rm_parser, "rm-command", help="rm sections"
        )

        rm_run_parser = parser_manager.add_parser(
            rm_subparser,
            alias,
            "rm-" + alias,
            help=f"Remove a {alias} from {project.get_section()}",
        )

        def command_rm_run(git, gitproject, project, clargs):
            # Implement git-project rm {alias}
            if clargs.name not in project.iter_multival(alias):
                raise GitProjectError(f"No {alias} named {clargs.name}")
            run = alias_class.get(git, project, clargs.name)
            run.rm()
            print(f"Removing project {alias} {clargs.name}")
            # rm_item takes a regex, and an unanchored name would also
            # match a longer name such as build-debug.
            project.rm_item(alias, "^" + re.escape(clargs.name) + "$")

        rm_run_parser.set_defaults(func=command_rm_run)

        # Offer the names as choices when there are some. The argument is
        # needed either way, or the command has no name to remove.
        rm_run_parser.add_argument(
            "name", choices=runs if runs else None, help="Command name"
        )

        # run
        command_subparser = parser_manager.find_subparser("command")

        run_parser = parser_manager.add_parser(
            command_subparser,
            alias,
            alias,
            help=f"Invoke {alias}",
            epilog=self._gen_runs_epilog(git, project, alias, runs),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

        def command_run(git, gitproject, project, clargs):
            """Implement git-project run"""
            if clargs.make_alias:
                if clargs.name != "run" and clargs.name in self.classes:
                    print(f'"{clargs.name}" is already a run alias')
                    return None
                if self._name_is_taken(clargs.name, parser_manager):
                    raise GitProjectError(
                        f'Cannot make alias "{clargs.name}" because a command '
                        "of that name exists. Choose another name."
                    )
                run_config = RunConfig.get(git, project)
                run_config.add_item("alias", clargs.name)
            else:
                if clargs.name not in runs:
                    raise GitProjectError(
                        f'Unknown {alias} "{clargs.name}," choose one of: {{ {runs} }}'
                    )
                run = alias_class.get(git, project, clargs.name)

                translation_table = dict.fromkeys(map(ord, "{}"), None)

                # An option may name a value, such as {branch}. Only a plain
                # {name} is looked up, so anything else in braces stays text.
                def substitute_names(option):
                    return re.sub(
                        r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
                        lambda match: run.substitute_value(
                            git, project, "{" + match.group(1) + "}", {}
                        ),
                        option,
                    )

                words = [substitute_names(option) for option in clargs.options]
                names = [
                    option.translate(translation_table)
                    for option in clargs.options
                ]
                option_key = "-".join(names)

                # The command runs through a shell, so each word from the
                # command line is shell-quoted, or a ';' in one would run as
                # shell. The quoted words stay out of the substitution, which
                # would expand braces in them again. So a plain placeholder
                # stands in for each word during substitution, and the quoted
                # word replaces it afterward.
                token = secrets.token_hex(8)

                def placeholder(name):
                    return f"GITPROJECT{token}{name}END"

                quoted = {
                    placeholder("options"): " ".join(
                        shlex.quote(word) for word in words
                    ),
                    placeholder("optionnames"): " ".join(
                        shlex.quote(name) for name in names
                    ),
                    placeholder("optionkey"): (
                        shlex.quote(option_key) if option_key else ""
                    ),
                }

                formats = {
                    "options": placeholder("options"),
                    "option_names": placeholder("optionnames"),
                    "option_key": placeholder("optionkey"),
                    "option_keysep": "-" if len(clargs.options) > 0 else "",
                }

                for i, word in enumerate(words):
                    formats[f"options_{i}"] = placeholder(f"option{i}")
                    quoted[placeholder(f"option{i}")] = shlex.quote(word)

                command = run.substitute_command(git, project, formats)
                for name, value in quoted.items():
                    command = command.replace(name, value)

                print(command)

                return run_command_with_shell(command)

        run_parser.set_defaults(func=command_run)

        add_plugin_version_argument(run_parser)

        run_parser.add_argument(
            "--make-alias",
            action="store_true",
            help=f'Alias "{alias}" to another command',
        )

        run_parser.add_argument("name", help="Command name or alias")

        run_parser.add_argument(
            "options", nargs="*", help="Additions options to pass to command"
        )

    def add_arguments(
        self, git, gitproject, project, parser_manager, plugin_manager
    ):
        """Add arguments for 'git-project run.'"""
        if git.has_repo():
            self._add_alias_arguments(
                git,
                gitproject,
                project,
                parser_manager,
                self.classes["run"],
            )

    def modify_arguments(
        self, git, gitproject, project, parser_manager, plugin_manager
    ):
        """Add a command for each run alias."""
        if not git.has_repo():
            return
        # Here every plugin's add_arguments has run, so an alias cannot take
        # a name a plugin registers there, whatever the plugin order.
        run_config = RunConfig.get(git, project)
        for alias in run_config.iter_multival("alias"):
            if alias in self.classes:
                continue
            if self._name_is_taken(alias, parser_manager):
                # A skipped alias gets no class, so config adds nothing
                # for it.
                print(
                    f'warning: run alias "{alias}" is not available because '
                    "a command of that name exists. "
                    + self._unset_hint(
                        run_config.get_section() + ".alias", alias
                    ),
                    file=sys.stderr,
                )
                continue
            self._add_alias_arguments(
                git,
                gitproject,
                project,
                parser_manager,
                self._make_alias_class(alias),
            )

    @staticmethod
    def _unset_hint(key, alias):
        # The alias may come from any config file git reads, so name the
        # file that sets it.
        pattern = "^" + re.escape(alias) + "$"
        try:
            output = capture_command(
                [
                    "git",
                    "config",
                    "--show-scope",
                    "--show-origin",
                    "-z",
                    "--get-all",
                    key,
                    pattern,
                ],
                show_error=False,
            ).decode()
        except Exception:
            output = ""
        # Each value prints as scope, origin and value, each ending in NUL.
        fields = output.split("\0")[:-1]
        origins = list(dict.fromkeys(fields[1::3]))
        if origins and all(origin.startswith("file:") for origin in origins):
            paths = [origin[len("file:") :] for origin in origins]
            if not all(os.path.isabs(path) for path in paths):
                base = RunPlugin._origin_base()
                paths = [os.path.join(base, path) for path in paths]
            commands = [
                shlex.join(
                    [
                        "git",
                        "config",
                        "--file",
                        path,
                        "--unset-all",
                        key,
                        pattern,
                    ]
                )
                for path in paths
            ]
            return "Remove it with: " + " && ".join(commands)
        command = shlex.join(["git", "config", "--unset-all", key, pattern])
        return (
            f"Remove it with: {command}, adding --global, --system or "
            "--file <path> when the repository's config does not set it, or "
            "dropping the -c that gives it."
        )

    @staticmethod
    def _origin_base():
        # git runs from the top level, or from the git dir when there is no
        # work tree, and prints a relative origin against that directory.
        for option in ("--show-toplevel", "--absolute-git-dir"):
            try:
                output = capture_command(
                    ["git", "rev-parse", option], show_error=False
                )
            except Exception:
                continue
            base = output.decode().strip()
            if base:
                return base
        return os.getcwd()

    @staticmethod
    def _name_is_taken(name, parser_manager):
        # Whether an alias parser named name would clash with one already
        # registered, or with one config's modify_arguments adds.
        keys = (name, "add-" + name, "rm-" + name)
        if any(parser_manager.find_parser(key) is not None for key in keys):
            return True
        # Config's modify_arguments adds a <command>-config parser under
        # <command>-command for a class that command manages. This assumes
        # any such subparser may get one.
        suffix = "-config"
        subparsers = [name + "-command"] + [
            key[: -len(suffix)] + "-command"
            for key in keys
            if key.endswith(suffix)
        ]
        if any(
            parser_manager.find_subparser(key) is not None
            for key in subparsers
        ):
            return True
        # argparse rejects a second command with the same name or alias, and
        # before 3.11 lets it shadow the first.
        for key in ("__main__", "add", "rm"):
            parser = parser_manager.find_parser(key)
            if parser is not None and any(
                name == command.name or name in command.aliases
                for command in parser.command_arguments
            ):
                return True
        return False

    def get_class_for(self, alias):
        return self.classes[alias]

    def iterclasses(self):
        """Iterate over public classes for git-project run."""
        yield from self.classes.values()
