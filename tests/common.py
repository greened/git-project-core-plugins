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

import subprocess
from io import StringIO


class AttrDict(dict):
    """Turn a dictionary into an object with attributes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.__dict__ = self


def check_args(actual_parser, expected):
    with StringIO() as buf:

        actual_parser.parser.print_usage(buf)

        for name in expected:
            assert name in buf.getvalue()


def make_nested_worktree(
    store, umbrella, branch, name, multirepo=None, branchcreated=False
):
    """Add a worktree for the existing branch at umbrella/branch, with
    the record name name, as git-project did before it flattened worktree
    names. Git names its admin entry after the last component of branch.

    """
    path = str(umbrella / branch)

    def git(*args):
        subprocess.run(
            ["git", "--git-dir", str(store), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
        )

    git("worktree", "add", "--quiet", path, branch)
    section = f"project.worktree.{name}"
    git("config", f"{section}.path", path)
    git("config", f"{section}.committish", branch)
    if branchcreated:
        git("config", f"{section}.branchcreated", "true")
    if multirepo is not None:
        git("config", f"{section}.multirepo", multirepo)
    git("config", f"project.worktreepath.{path}.worktree", name)
    return path
