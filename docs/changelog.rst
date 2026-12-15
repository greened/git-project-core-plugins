..
    SPDX-FileCopyrightText: 2023-present David A. Greene <dag@obbligato.org>

..
    SPDX-License-Identifier: AGPL-3.0-or-later

..
    Copyright 2023 David A. Greene

..
    This file is part of git-project

..
    git-project is free software: you can redistribute it and/or modify it under
    the terms of the GNU Affero General Public License as published by the Free
    Software Foundation, either version 3 of the License, or (at your option)
    any later version.

..
    This program is distributed in the hope that it will be useful, but WITHOUT
    ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
    FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License
    for more details.

..
    You should have received a copy of the GNU Affero General Public License
    along with git-project. If not, see <https://www.gnu.org/licenses/>.

ChangeLog
=========
`Unreleased`_
-------------

`0.2.1`_ - 2026-12-15
---------------------
Fixed
.....
- ``worktree migrate --apply`` no longer fails at its verify step on a clone with ``extensions.worktreeConfig`` set to true. Migrate wrote ``core.bare`` to the store's ``config``, and under that extension every worktree reads ``core.bare`` from there, so each worktree looked bare and git could not read its status. Migrate now sets ``core.bare`` in the store's ``config.worktree`` when the extension is true, and ``init --worktree`` does the same.

`0.2.0`_ - 2026-12-14
---------------------
Added
.....
- restack and worktree migrate emit events that plugins can subscribe to: ``restack.postmove``, ``restack.finish`` and ``worktree.postmigrate``. Each also runs the config command in ``<project>.hook.<event>.command``, with an optional ``<project>.hook.<event>.timeout``. The older keys still work when the new one is unset. ``worktree migrate`` gains ``--no-hook``.

Changed
.......
- The post-migration command now runs through ``sh -c`` with ``GIT_PROJECT_MIGRATE_*`` variables, instead of being split into words. An empty value runs no command instead of being refused. A failure records ``failed`` and each failed subscriber in ``post`` in the manifest. core-plugins needs git-project 0.1.7 or later.

`0.1.8`_ - 2026-12-11
---------------------
Changed
.......
- core-plugins needs git-project 0.1.6 or later.

Fixed
.....
- ``restack --continue`` no longer reruns an interactive rebase that was finished by hand and left its mover where it was. Under ``--interactive``, restack rebases a mover that already sits on its new parent, and git keeps every unchanged commit. When that rebase stopped at an edit and was finished with ``git rebase --continue``, ``restack --continue`` started it again and reopened the todo list, so an edit in it stopped the session each time. ``--continue`` now records such a mover where it is. An aborted or emptied interactive rebase of that mover is recorded the same way, and you can run ``restack -i`` again to edit it. With ``--exec`` or ``--autosquash``, ``--continue`` still runs the rebase again.
- ``restack --continue`` no longer starts a mover's rebase while one of its passengers is moved by hand. Before, the rebase could carry a passenger moved onto a commit in the mover's range and record its new tip as restack's, so a later ``--abort`` discarded the move. This could happen to a mover whose turn came after a stop, to a rebase aborted by hand and to an interactive rebase whose todo list was emptied. ``--continue`` now refuses such a passenger and prints the same recovery commands that ``--abort`` prints for one. ``--continue`` still accepts a passenger that an interactive rebase finished by hand moved, when git's reflog shows that rebase moved it.
- ``restack --continue`` and ``restack --skip`` no longer resume a stopped rebase after one of the mover's passengers has been moved by hand. git refused to write such a passenger as the rebase ended and left the rebase in progress with nothing left to run, so neither ``--continue`` nor ``--abort`` could finish. They now refuse the passenger before git runs and print the commands that put it back so the rebase can resume or abort.

`0.1.7`_ - 2026-12-10
---------------------
Added
.....
- restack reads its ``--autosquash`` default from the boolean
  ``<project>.restack.autosquash``, and ``--no-autosquash`` overrides it.
- ``restack --interactive`` (``-i``) runs each mover's rebase with ``--interactive``, so git opens its todo list for editing, and ``--continue`` rebases the rest interactively too. Under ``--interactive``, a changed patch does not change the exit status. When stdin is not a terminal, restack refuses unless ``GIT_SEQUENCE_EDITOR`` or ``sequence.editor`` names the editor, and ``multirepo`` refuses ``--interactive``.

Fixed
.....
- After a rebase that ``restack`` started is finished by hand, ``restack --continue``, ``restack --skip`` and ``restack --abort`` accept a passenger's new tip only when restack recorded it or the passenger's newest reflog entry shows that the rebase moved it. A passenger moved since, or one with no reflog, is no longer recorded or reset to its old tip. ``--continue``, ``--skip`` and ``--abort`` refuse it instead. For a moved passenger, the refusal prints the commands that keep its tip under the session's ``aborted/`` ref and put it back at its snapshot so that ``--abort`` can finish. When ``--abort`` also finds the passenger's mover deleted, it prints no command for the passenger and asks for the mover to be recreated first. For a deleted passenger or mover, it prints the command that recreates the branch at its snapshot, or, when a worktree whose directory still exists has it checked out, at the commit that worktree's HEAD reflog last recorded, when it records one. A branch that an operation in progress names gets no command. The manual way out lists each branch that was moved by hand or deleted, and gives no command that moves it.

`0.1.6`_ - 2026-12-04
---------------------
Fixed
.....
- A run alias whose name clashes with another command no longer makes every command fail with ``Parser key conflict`` or ``conflicting subparser``. The other command may be a core plugin's command such as ``restack``, a command's alias such as ``mr``, a subcommand's internal key such as ``worktree-add`` or a ``config`` subcommand's key such as ``worktree-config``. A command that a plugin adds after the run aliases are added can still clash. The other command keeps the name, and each command prints a warning. When git reports the file that sets the alias, the warning gives the ``git config --file`` command that removes it. Otherwise it gives the command for the repository's config and says which flag to add. ``run --make-alias`` rejects such a name, and reports a name that is already a run alias.

`0.1.5`_ - 2026-12-01
---------------------
Added
.....
- ``init --worktree`` of a repository with no refs, whose remote has none either, now adds the main worktree on an unborn branch, the one the repository's HEAD names. Before, it failed because the repository had no branches. If either has a ref, it still fails, with a message that says so. Needs git-project 0.1.5.
- ``multirepo`` runs ``restack`` too. It checks every member first, skips a member without the branch, and stops at the first member that conflicts or fails.
- New ``restack`` command that rebases a stack of branches, each in the worktree that has it checked out, onto a moved base. A branch no worktree has checked out moves with the branch above it. ``--continue``, ``--skip`` and ``--abort`` resume or undo a run that stopped at a conflict, and ``--abort`` puts every branch that moved back at its old tip. At the end it compares each branch's own commits before and after the move, and its exit status tells a script whether every patch is unchanged.

Changed
.......
- In the umbrella layout, ``worktree add release/1`` now puts the worktree in ``release-1`` and names its record ``release-1``, as ``worktree migrate`` does. ``clone --worktree`` and ``init --worktree`` do the same for a main branch with a ``/``. Before, the worktree went in ``release/1`` with the record ``1``. Worktrees made that way keep their directories and records, and commands still find them. An absolute path, or one that starts with ``..``, is used as given. A relative path with ``..`` in the middle, such as ``x/../../y``, now goes in the umbrella under its flat name rather than outside it. A name that would share a directory or record with another, such as ``a/b`` beside ``a-b``, is refused.

Fixed
.....
- ``clone --worktree`` of a remote that has refs but no branch, such as one with only tags, now fails with a message that says so and leaves nothing behind. Before, it added a main worktree on an unborn branch that shared no history with those refs.
- ``worktree rm`` of a nested worktree in the umbrella layout removes each parent directory it leaves empty, up to the umbrella.
- ``worktree rm`` now finds git's worktree by its directory and prunes that one. ``worktree migrate`` names a record after its branch while git keeps the name the worktree was added under, so the two names can differ. Before, ``rm`` looked up git's worktree by the record's name, and then refused, or left git's worktree behind.

`0.1.4`_ - 2026-11-21
---------------------
Fixed
.....
- ``clone --worktree`` of an empty repository now adds the main worktree on an unborn branch, the one the remote's HEAD names. Before, it repeated a prompt for a main branch that no answer could match. A ``clone --worktree`` that fails partway now removes what it made. A ``clone --worktree`` into a directory that already has a ``.git`` now fails, where before it overwrote the ``.git``. With no input to read, the prompt for a main branch now fails with a one-line error rather than a traceback.
- ``clone --worktree`` and ``init --worktree`` now check out a main branch with a ``/`` in its name, such as ``release/1``, in the main worktree. Before, they created a new branch named after the last part of the name, ``1``, and checked that out.
- ``worktree rm <name>`` now finishes for a worktree that ``git worktree remove`` has already removed. Before, it removed the records, then stopped with a ``NotFoundError`` and left the branch. When the branch is gone too, it no longer needs ``-f``, and it says that any copies of the branch on remotes are kept.
- ``worktree rm <name>`` now removes a worktree whose record has a path but no branch, such as one edited by hand, and keeps every branch. While the worktree's directory exists, it needs ``-f`` or ``--keep-branch``. Before, it stopped with an ``AttributeError``. ``worktree rm`` now refuses a worktree moved with ``git worktree move``, before it changes anything. Before, it removed the records and then failed, leaving the moved directory.

`0.1.3`_ - 2026-11-17
---------------------
Fixed
.....
- ``Worktree.rm`` now leaves a branch alone on every remote when the local branch is gone, since a remote may hold the only copy of its commits. Before, it raised ``NotFoundError`` or deleted the remote copies, depending on the project's other branches.
- ``worktree rm -f <name>`` now removes a worktree whose branch is gone, and leaves the branch alone on every remote, saying so. Without ``-f`` or ``--keep-branch`` it fails with a one-line error that names the branch. Before, both stopped with a traceback.
- ``worktree rm <name>`` now removes the worktree record of ``<name>`` when that record has no path, as after an ``rm`` that stopped part way through the record's keys, along with each path record that names ``<name>``. It changes no other config and removes no files or branches. Before, it failed with a ``TypeError`` and left both records in place. With ``--multirepo`` it does so only when the record still names the set, and otherwise stops with an error.

`0.1.2`_ - 2026-10-22
---------------------
Changed
.......
- The help for ``clone`` and ``set clone`` no longer says an ssh url fails to authenticate. Both now need git-project 0.1.2, which clones an ssh url through git, with your ssh agent and ``~/.ssh/config``.

Fixed
.....
- Installing git-project-core-plugins no longer installs ``pytest-console-scripts``. Only the tests use it, and the ``test`` extra already lists it.
- ``worktree rm <name>`` now removes each path record that names ``<name>`` when the worktree record of ``<name>`` is gone, as after an ``rm`` that stopped part way. It changes no other config and removes no files. Before, it said git-project had no record of the worktree and left the path record in place.

`0.1.1`_ - 2026-10-19
---------------------
Added
.....
- ``--menu=json`` hints worktree, branch and clone arguments with ``complete``, and offers the recorded worktree names as ``candidates`` for ``worktree rm``. Needs git-project 0.1.1.

`0.1.0`_ - 2026-10-15
---------------------
Changed
.......
- Requires git-project 0.1.0, whose ``--menu=json`` names an option by its long flag.
- core-plugins declares its own dependency on pygit2 1.18.2 or later, which it imports directly.
- Versions follow semantic versioning from 0.1.0. Before 1.0.0 a breaking change bumps the minor version, and a feature or a fix bumps the patch. From 1.0.0 on, a breaking change bumps the major version, a feature the minor and a fix the patch.

Fixed
.....
- ``worktree add`` uses or creates the branch when a tag has the same name, rather than failing with reference is not a branch. ``multirepo --commit`` failed the same way. ``worktree rm`` checks whether the branch is merged, rather than the tag.
- A failed ``worktree add`` no longer removes git's record of a worktree of the same name that another add made meanwhile.
- With ``-j``, a Ctrl-C reaches each running member as SIGINT, so an interrupted ``worktree add`` undoes its work as it does without ``-j``.
- Running a command inside a worktree no longer rewrites that worktree's config. A directory whose path record has no worktree record is treated as outside any worktree, rather than gaining a new worktree record.

`0.0.33`_ - 2026-10-13
----------------------
Added
.....
- New ``multirepo`` command, with aliases ``mr`` and ``multi``, that runs
  ``worktree add``, ``worktree rm``, ``worktree config``, ``branch
  status``, ``branch prune``, ``config`` or ``run`` in every repository of
  a named set. A worktree set is created, checked and removed together.
  New ``set`` command to list, edit and clone sets, which live in a file
  named by ``<project>.set.file`` outside every member repository.

Changed
.......
- core-plugins needs git-project 0.0.44 or later.
- ``worktree add`` checks the path, branch and record before it changes
  anything, and refuses with a clear message where it used to fail part
  way or overwrite a stale record. An add that fails partway removes the
  branch, worktree and record it made. ``worktree rm`` checks every
  artifact path before it removes any. Both commands take a new
  ``--check`` option that runs the checks alone, and a new ``--multirepo``
  option that ties the worktree to a multirepo set.

Fixed
.....
- ``rm run <name>`` failed when ``<name>`` was part of another run's name, as
  ``build`` is of ``build-debug``. It now removes only the run with that exact
  name.
- ``help`` no longer writes the project's default ``branch`` and
  ``remote`` to the config.

`0.0.32`_ - 2026-10-07
----------------------
Changed
.......
- The docs, help text and error messages call the worktree layout the
  umbrella layout, and its top-level directory the umbrella.
- ``init --worktree`` on a repository already bare at ``<top>/.git``
  renames it to the hidden name and writes the ``.git`` file, as it does
  for a regular clone. It refuses a bare repository with any other name,
  or one with linked worktrees, which ``worktree migrate`` converts.

Fixed
.....
- In the umbrella layout, ``worktree add`` with a relative path that does
  not start with ``..``, run inside a worktree, put the new worktree inside
  that one. It now goes in the umbrella.
- Run from the umbrella with no committish, ``worktree add`` could branch
  from the store's detached HEAD, which can fall behind. It now starts at
  the project branch.
- ``worktree rm`` of a worktree that git-project did not create, such as
  one made by plain ``git worktree add``, crashed and left a stray
  ``worktreepath`` key in the config. It now fails with a message that
  names the worktree and changes nothing.

`0.0.31`_ - 2026-10-07
----------------------
Changed
.......
- core-plugins now needs git-project 0.0.43 or later. With it,
  ``worktree rm`` and ``branch prune`` delete the remote branch on a
  remote whose URL names a host alias from ``~/.ssh/config``. The delete
  runs the ``pre-push`` hook.

`0.0.30`_ - 2026-10-07
----------------------
Added
.....
- ``worktree migrate`` converts a store already bare at ``<top>/.git``
  with its worktrees inside ``<top>``. It renames the store to the hidden
  name, writes the ``.git`` file and repairs each worktree. An absolute
  ``commondir`` becomes ``../..``, so each worktree finds the renamed
  store. Worktrees may be nested, such as ``<top>/x/b1``. A file or
  directory on the way to a worktree that holds no worktree is refused,
  unless its name starts with ``.``. Sparse checkouts and skip-worktree
  files are allowed in this form.
- ``worktree migrate`` lists each local branch with commits that its
  upstream lacks. A branch with no upstream, or one that is gone, is
  compared with the main branch.
- ``worktree migrate --apply`` runs the command in
  ``<project>.postmigrate`` in the top-level directory after a successful
  migration. ``<project>.postmigratetimeout`` sets its time limit in
  seconds, 600 by default and 86400 at most. The manifest records the result.

Changed
.......
- A ``worktree migrate --apply`` failure prints the reason as well as the
  step. When ``verify`` finds a worktree that is not clean, it names up to
  10 of the changed or untracked paths. Like the precheck, it ignores
  ``status.showUntrackedFiles`` and ``submodule.<name>.ignore``.
- core-plugins now needs git-project 0.0.42 or later. That release lets a
  command turn off its writes of the project defaults.

Fixed
.....
- A ``worktree migrate`` dry run wrote ``<project>.branch`` and
  ``<project>.remote`` when they were unset. Now it writes nothing to the
  config. It needs git-project 0.0.42 or later.

`0.0.29`_ - 2026-10-06
----------------------
Added
.....
- ``worktree migrate`` converts a flat clone and its linked worktrees to the
  worktree layout. It keeps every branch, ref, stash and config, and changes
  nothing without ``--apply``.

Changed
.......
- core-plugins now needs git-project 0.0.41 or later. That release no
  longer evaluates a config value as Python, so an expression such as
  ``{branch.replace(...)}`` in a config value stays as written. Only a
  plain ``{name}`` is replaced.
- The ``artifact`` manual says that the <path> given to ``artifact rm`` is
  a regular expression. Escape characters such as ``{`` and ``.`` to match
  them literally.

Fixed
.....
- ``worktree rm`` stopped removing directories at the first one it could
  not remove. A worktree with no builddir kept its prefix and installdir.
  Each directory is now removed on its own.

`0.0.28`_ - 2026-10-05
----------------------
Changed
.......
- core-plugins now needs git-project 0.0.40 or later. That release passes
  the value given to ``artifact rm`` or ``config --unset`` to git as one
  argument. So a path or value that holds a space can be removed. The value
  is a regular expression, and one escaped twice to get past the old split
  must now be escaped once.
- The command manuals that ``git <project> help <command>`` shows are
  corrected against the code. Several synopses named options that do not
  exist or left out required arguments, and ``artifact`` showed the
  ``config`` plugin's description. The package description now links to
  git-project's Substitution and Scopes sections rather than repeating them.
- Removing a config object now refuses to remove an artifact path that is,
  or contains, the root, the home directory, the working copy or the git
  common dir. A glob that matches one of them removes nothing at all.

Fixed
.....
- The words given to ``run`` and its aliases after the name went into the
  command unquoted, and the command runs through a shell. So a ``;``,
  ``|`` or ``$( )`` in one ran as shell, and text in braces ran as Python.
  ``{options}``, ``{options_N}``, ``{option_names}`` and ``{option_key}`` now
  shell-quote each word, and only a plain ``{name}`` in a word is
  substituted.
- ``init --worktree`` in a repository with no ``origin`` remote ended in a
  Python traceback. In a repository that was not bare, it had by then set
  ``core.bare`` and deleted the files in the workarea. It now checks for the
  remote first and reports a missing one without changing anything.
- ``worktree add`` with no path ended in a Python traceback, and its help
  said a missing path would be inferred. The path is now a required
  argument, so a missing one gives a usage error.
- ``rm run <name>``, and ``rm`` for any run alias, failed with a
  ``NameError`` and never removed anything. It also took no name when no
  runs were defined. It now removes the named run, and an unknown name is an
  error.
- ``branch status <pattern> <target>`` failed with an ``AttributeError``. It
  called a ``Git`` method that does not exist. It now reports whether each
  branch is merged to <target>.
- Removing a config object removed its artifacts with ``rm -rf`` through a
  shell, so a path that held a space deleted the wrong directories. A path
  with ``a b`` in it removed ``a`` and ``b`` instead. Artifacts are now
  removed without a shell. A leading ``~`` and ``$VAR`` references are
  still expanded. A path that exists is taken literally, and otherwise it is
  expanded as a glob, as before. A variable that is not set is now left as
  written, where the shell made it empty.
- The package description now shows the ``.git`` file that ``clone
  --worktree`` and ``init --worktree`` write, and says why it is a file.
- The last example in the package description stopped partway through a
  command. It now shows a whole ``configure`` command and how to run it.

`0.0.27`_ - 2026-09-30
----------------------
Fixed
.....
- ``clone --worktree`` and ``init --worktree`` now write a ``.git`` file
  beside the hidden bare clone, holding ``gitdir: .<urlname>.git``. The
  container was not a repository before, so any tool that stood there and
  asked git a question got nothing, and callers worked around it by reaching
  for ``common_dir`` themselves.

  It has to be a file. The hidden name exists because a go build run from the
  container fails when a ``.git`` that resolves to a directory sits above the
  module, since go then runs ``git status`` against the bare clone. A symlink
  resolves to a directory and fails the same way. Go walks past a ``.git``
  file, while git and pygit2 follow it, so a file serves both.

  A repository that was already bare when ``init --worktree`` ran keeps its
  ``.git`` as the clone itself and gets no pointer.

`0.0.26`_ - 2026-09-27
----------------------
Added
.....
- ``worktree rm`` takes ``--keep-branch`` and ``--keep-remote-branch``. It
  previously pruned the worktree's branch, locally and from every project
  remote, unless the project configured that branch, so retiring a worktree
  destroyed its branch. ``--keep-branch`` skips the prune entirely and
  supersedes ``--keep-remote-branch``.
- ``branch prune`` takes ``--keep-remote-branch``, the same option
  ``worktree rm`` takes. It matters more here, because ``branch prune`` acts on
  every branch matching the pattern.

Changed
.......
- git-project 0.0.38 or later is now required. ``worktree rm`` and
  ``branch prune`` both pass ``keep_remote_branch``, which older versions do
  not accept, so pruning a branch raises ``TypeError``.
- Python 3.10 or later is now required, matching git-project.
- The docstrings are now the single source for this package's documentation.
  The command reference is generated from the plugin classes, and both the
  Sphinx docs and the PyPI description are built from the module docstring
  and that reference. This release is the first to publish them, which meant
  making them render: command blocks were quoted prose rather than literal
  text, and one wrapped synopsis was an outright error.

Fixed
.....
- ``branch prune`` without ``--no-ask``, which is the interactive path and the
  default, raised ``NameError``. The module never imported ``sys``, which
  ``query_yes_no`` uses, so that path had never worked.
- ``git <project> help <command>`` showed wrong text. The ``worktree config``
  synopsis omitted the identifier the command takes first, so the documented
  form could not work. A ``run`` example repeated a word and could not be
  pasted. A third of the ``artifact`` description was about the worktree
  plugin.
- The worktree plugin's description said nothing about ``worktree rm``
  deleting the branch. It now states that default and its exception.
- The Issues and Documentation links on the PyPI project page both returned
  404. Issues named ``unknown/greened``, a leftover from hatch's project
  template, and Documentation misspelled the package name.

.. _Unreleased: https://github.com/greened/git-project-core-plugins/compare/v0.2.1...HEAD
.. _0.2.1: https://github.com/greened/git-project-core-plugins/compare/v0.2.0...v0.2.1
.. _0.2.0: https://github.com/greened/git-project-core-plugins/compare/v0.1.8...v0.2.0
.. _0.1.8: https://github.com/greened/git-project-core-plugins/compare/v0.1.7...v0.1.8
.. _0.1.7: https://github.com/greened/git-project-core-plugins/compare/v0.1.6...v0.1.7
.. _0.1.6: https://github.com/greened/git-project-core-plugins/compare/v0.1.5...v0.1.6
.. _0.1.5: https://github.com/greened/git-project-core-plugins/compare/v0.1.4...v0.1.5
.. _0.1.4: https://github.com/greened/git-project-core-plugins/compare/v0.1.3...v0.1.4
.. _0.1.3: https://github.com/greened/git-project-core-plugins/compare/v0.1.2...v0.1.3
.. _0.1.2: https://github.com/greened/git-project-core-plugins/compare/v0.1.1...v0.1.2
.. _0.1.1: https://github.com/greened/git-project-core-plugins/compare/v0.1.0...v0.1.1
.. _0.1.0: https://github.com/greened/git-project-core-plugins/compare/v0.0.33...v0.1.0
.. _0.0.33: https://github.com/greened/git-project-core-plugins/compare/v0.0.32...v0.0.33
.. _0.0.32: https://github.com/greened/git-project-core-plugins/compare/v0.0.31...v0.0.32
.. _0.0.31: https://github.com/greened/git-project-core-plugins/compare/v0.0.30...v0.0.31
.. _0.0.30: https://github.com/greened/git-project-core-plugins/compare/v0.0.29...v0.0.30
.. _0.0.29: https://github.com/greened/git-project-core-plugins/compare/v0.0.28...v0.0.29
.. _0.0.28: https://github.com/greened/git-project-core-plugins/compare/v0.0.27...v0.0.28
.. _0.0.27: https://github.com/greened/git-project-core-plugins/compare/v0.0.26...v0.0.27
.. _0.0.26: https://github.com/greened/git-project-core-plugins/compare/v0.0.25...v0.0.26
