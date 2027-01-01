# vim: set ts=4 sw=4 et: coding=UTF-8

"""Cleanup classes that drop most of the content."""

import re
from itertools import chain
from typing import IO

from .rpmsection import Section

# the buildroot alone, in the spellings a %clean body uses for it
_BUILDROOT_OPERANDS = frozenset(
    {
        '%{buildroot}',
        '%buildroot',
        '%{?buildroot}',
        '$RPM_BUILD_ROOT',
        '${RPM_BUILD_ROOT}',
        '%{buildroot}/',
        '$RPM_BUILD_ROOT/',
        '%{buildroot}/*',
        '$RPM_BUILD_ROOT/*',
    }
)
_RM_COMMANDS = frozenset({'rm', '%__rm', '%{__rm}', '/bin/rm'})
_COMMAND_SEPARATORS = re.compile(r';|&&|\|\|')


def _command_is_buildroot_removal(command: str) -> bool:
    """Whether one %clean command only removes the buildroot."""
    command = command.strip()
    if command in ('', ':', 'true'):
        return True
    # %{?buildroot:<command>} runs the command only when the
    # buildroot macro is set; judge the command inside
    if command.startswith('%{?buildroot:') and command.endswith('}'):
        command = command[len('%{?buildroot:') : -1].strip()
    tokens = command.split()
    if not tokens or tokens[0] not in _RM_COMMANDS:
        return False
    operands_only = False
    index = 1
    while index < len(tokens):
        raw = tokens[index]
        index += 1
        # a comment marker counts only unquoted: "#foo" is an operand
        # file named #foo, and stripping its quotes first would turn
        # real cleanup work into a comment and drop the section
        if raw.startswith('#'):
            break
        token = raw.strip('"\'')
        quoted = token != raw
        if not operands_only and token == '--':
            operands_only = True
            continue
        if not operands_only and token.startswith('-') and token != '-':
            # a plain flag only: anything carrying a substitution or
            # macro expansion is work this scan cannot judge
            if not re.fullmatch(r'--?[A-Za-z0-9][\w-]*(=[\w.,:/+-]*)?', token):
                return False
            continue
        # a redirection to nowhere is not work; a real target is.
        # Quoted, ">/dev/null" is an operand file, not a redirection,
        # while a quoted target still names where the output goes
        if not quoted and re.fullmatch(r'\d*>>?(/dev/null|&\d+)', token):
            continue
        if not quoted and token in ('>', '>>', '1>', '2>'):
            if index < len(tokens) and tokens[index].strip('"\'') == '/dev/null':
                index += 1
                continue
            return False
        # single quotes stop the shell expanding $RPM_BUILD_ROOT, so
        # that operand is a literal file; a quoted %{buildroot} still
        # expands, RPM macros expand before the shell sees the line
        if token not in _BUILDROOT_OPERANDS or (raw.startswith("'") and token.startswith('$')):
            return False
    return True


class RpmClean(Section):
    """Remove a clean section that only removes the buildroot."""

    shell_section: bool = True
    codeblocks: int = 0

    def _check_conditions(self, line: str) -> None:
        """Track real conditionals, and count comment markers opened in the body."""
        if self.reg.re_if.match(line):
            self._condition_counter += 1
        elif self.reg.re_endif.match(line):
            self._condition_counter -= 1
        elif self.reg.re_codeblock.match(line):
            self.codeblocks += 1
        elif self.codeblocks and self.reg.re_endcodeblock.match(line):
            self.codeblocks -= 1
        self.condition = self._condition_counter > 0

    def _body_is_superfluous(self) -> bool:
        """
        Whether the body does nothing RPM's own clean logic does not.

        Empty lines, comments and conditional directives aside, every
        command must be an rm whose operands are only the buildroot.
        A body removing anything else -- systemd removes its generated
        .lang and debug list files beside the buildroot -- does real
        work, and anything this scan cannot read as plain buildroot
        removal counts as work too, so the section is kept as written
        rather than silently deleted.
        """
        # join backslash continuations into logical lines, removing
        # only the backslash and the newline: a word continued onto
        # the next line stays one word, so %{buildroot}\ followed by
        # #foo is the operand %{buildroot}#foo, not a comment
        logical: list[str] = []
        current = ''
        for line in self.lines:
            if self.reg.re_spec_clean.match(line):
                continue
            trimmed = line.strip()
            # a trailing backslash on a comment or conditional directive
            # does not continue it onto the next line; a comment starts
            # after any whitespace, a tab included
            if trimmed.endswith('\\') and not (
                trimmed.startswith('#')
                or re.search(r'\s#', trimmed)
                or self.reg.re_if.match(trimmed)
                or self.reg.re_else_elif.match(trimmed)
                or self.reg.re_endif.match(trimmed)
            ):
                current += line.rstrip()[:-1]
            else:
                logical.append((current + line).strip())
                current = ''
        if current:
            logical.append(current.strip())
        for line in logical:
            if not line or line.startswith('#'):
                continue
            # conditional directives structure the body; the commands
            # under them are judged on their own lines
            if (
                self.reg.re_if.match(line)
                or self.reg.re_else_elif.match(line)
                or self.reg.re_endif.match(line)
            ):
                continue
            if not all(
                _command_is_buildroot_removal(command)
                for command in _COMMAND_SEPARATORS.split(line)
            ):
                return False
        return True

    def output(self, fout: IO[str], newline: bool = True, new_class_name: str = '') -> None:
        """Output the section, or only what belongs to the next one when it is dropped."""
        if not self._body_is_superfluous():
            # the body does work RPM's clean logic does not; keep the
            # section as written, trailing blank lines aside
            while self.lines and self.lines[-1] == '':
                self.lines.pop()
            Section.output(self, fout, newline, new_class_name)
            return
        opened: list[list[str]] = []
        # a trailing comment is a (line, detached) pair: detached when its
        # cluster starts after a blank line, so it reads as a note about
        # the next section rather than about the dropped body line above it
        comments: list[tuple[str, bool]] = []
        detached = False
        for line in self.lines:
            if self.reg.re_if.match(line):
                opened.append([line])
            elif opened and self.reg.re_else_elif.match(line):
                opened[-1].append(line)
            elif opened and self.reg.re_endif.match(line):
                opened.pop()
            # an indented comment is a comment too; it is kept only when
            # it trails the dropped body, like a column-0 comment
            if line.lstrip().startswith('#') and not (
                self.reg.re_codeblock.match(line) or self.reg.re_endcodeblock.match(line)
            ):
                comments.append((line, detached))
            elif line == '':
                # a blank line after an attached comment separates that
                # comment from the next section; a detached comment stays
                comments = [
                    (comment, is_detached) for comment, is_detached in comments if is_detached
                ]
                detached = True
            else:
                comments = []
                detached = False
        # the end of the file separates the comments from what follows;
        # a conditional breakout after %clean keeps only the detached
        # comments, an attached comment there is part of the dropped body
        if new_class_name == '':
            comments = []
        elif new_class_name == 'Section':
            comments = [(comment, is_detached) for comment, is_detached in comments if is_detached]
        for line in chain(*opened, (comment for comment, _ in comments)):
            fout.write(line + '\n')


class RpmChangelog(Section):
    """Remove changelog entries."""

    def add(self, line: str) -> None:
        """
        Only add the first line of changelog.

        This translates to adding just %changelog.
        """
        # track conditions so their %else/%endif are dropped along with the %if
        self._check_conditions(line)
        if len(self.lines) == 0:
            Section.add(self, '%changelog')
