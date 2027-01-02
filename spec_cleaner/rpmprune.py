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

# one shell word: its value with quotes removed, whether any part was
# quoted or escaped, whether a $ was literal (single-quoted or
# escaped), and its raw spelling
_Word = tuple[str, bool, bool, str]


def _split_shell(line: str) -> list[list[_Word]] | None:
    """
    Split a shell line into commands of words, quote-aware.

    Whitespace, comment markers and command separators count only
    outside quotes: "%{buildroot} #" is one operand naming a path
    with a space and a hash, not the buildroot plus a comment, and
    splitting it blind would drop real cleanup work. A comment
    starts only at the start of a word. Returns None on an
    unbalanced quote, which the caller treats as work it cannot
    judge rather than guessing.
    """
    commands: list[list[_Word]] = []
    words: list[_Word] = []
    value: list[str] = []
    raw: list[str] = []
    started = False
    quoted = False
    literal_dollar = False
    quote = ''
    index = 0

    def end_word() -> None:
        nonlocal started, quoted, literal_dollar
        if started:
            words.append((''.join(value), quoted, literal_dollar, ''.join(raw)))
            value.clear()
        raw.clear()
        started = quoted = literal_dollar = False

    def end_command() -> None:
        end_word()
        if words:
            commands.append(list(words))
            words.clear()

    while index < len(line):
        char = line[index]
        index += 1
        if quote or char not in ' \t;&|':
            raw.append(char)
        if quote == "'":
            if char == "'":
                quote = ''
            else:
                value.append(char)
                literal_dollar = literal_dollar or char == '$'
            continue
        if quote == '"':
            if char == '"':
                quote = ''
            elif char == '\\' and index < len(line) and line[index] in '$`"\\':
                literal_dollar = literal_dollar or line[index] == '$'
                raw.append(line[index])
                value.append(line[index])
                index += 1
            else:
                value.append(char)
            continue
        if char in '\'"':
            quote = char
            started = quoted = True
        elif char == '\\' and index < len(line):
            # an escaped character is literal word content, so an
            # escaped space or hash neither splits nor comments
            literal_dollar = literal_dollar or line[index] == '$'
            raw.append(line[index])
            value.append(line[index])
            index += 1
            started = quoted = True
        elif char in ' \t':
            end_word()
        elif char == '#' and not started:
            break
        elif char == ';' or line[index - 1 : index + 1] in ('&&', '||'):
            if char != ';':
                index += 1
            end_command()
        else:
            value.append(char)
            started = True
    if quote:
        return None
    end_command()
    return commands


def _has_unquoted_comment(line: str) -> bool:
    """Whether a comment starts on the line, outside any quotes."""
    quote = ''
    started = False
    index = 0
    while index < len(line):
        char = line[index]
        index += 1
        if quote:
            if char == quote:
                quote = ''
            elif quote == '"' and char == '\\':
                index += 1
        elif char in '\'"':
            quote = char
            started = True
        elif char == '\\':
            index += 1
            started = True
        elif char in ' \t':
            started = False
        elif char == '#' and not started:
            return True
        elif char == ';' or line[index - 1 : index + 1] in ('&&', '||'):
            if char != ';':
                index += 1
            started = False
        else:
            started = True
    return False


def _command_is_buildroot_removal(command: str) -> bool:
    """Whether one %clean command only removes the buildroot."""
    command = command.strip()
    # %{?buildroot:<command>} runs the command only when the
    # buildroot macro is set; judge the command inside
    if command.startswith('%{?buildroot:') and command.endswith('}'):
        command = command[len('%{?buildroot:') : -1].strip()
    if command in ('', ':', 'true'):
        return True
    split = _split_shell(command)
    if split is None or len(split) != 1:
        return False
    return _words_are_buildroot_removal(split[0])


def _words_are_buildroot_removal(tokens: list[_Word]) -> bool:
    """Whether one tokenised %clean command only removes the buildroot."""
    if len(tokens) == 1 and tokens[0][0] in (':', 'true'):
        return True
    if not tokens or tokens[0][0] not in _RM_COMMANDS:
        return False
    # a macro command spelling must be contiguous too, like an operand
    if tokens[0][0].startswith('%') and tokens[0][3] not in (
        tokens[0][0],
        f'"{tokens[0][0]}"',
        f"'{tokens[0][0]}'",
    ):
        return False
    operands_only = False
    index = 1
    while index < len(tokens):
        token, quoted, literal_dollar, raw = tokens[index]
        index += 1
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
            if index < len(tokens) and tokens[index][0] == '/dev/null':
                index += 1
                continue
            return False
        # single quotes or an escape stop the shell expanding $RPM_BUILD_ROOT, so
        # that operand is a literal file; a quoted %{buildroot} still
        # expands, RPM macros expand before the shell sees the line
        # the spelling must be contiguous: an escape or quote boundary
        # inside $RPM_BUILD_ROOT or %{buildroot} reconstructs the
        # operand from pieces the shell and RPM do not expand that
        # way, so $\RPM_BUILD_ROOT and %{build'root'} are literal
        # files. Whole-word quoting is the one exception.
        if (
            token not in _BUILDROOT_OPERANDS
            or literal_dollar
            or raw not in (token, f'"{token}"', f"'{token}'")
        ):
            return False
    return True


def _continuation_is_literal(text: str) -> bool:
    """
    Whether a trailing backslash is literal, not a continuation.

    Inside single quotes the shell keeps backslash-newline as word
    content, and inside a %macro spelling RPM does not expand across
    it; joining either reconstructs an operand nothing expands that
    way. A $VAR spelling split by a continuation is fine: the shell
    removes the continuation before expanding it.
    """
    quote = ''
    index = 0
    while index < len(text):
        char = text[index]
        index += 1
        if quote:
            if char == quote:
                quote = ''
            elif quote == '"' and char == '\\':
                index += 1
        elif char in '\'"':
            quote = char
        elif char == '\\':
            index += 1
    if quote == "'":
        return True
    macro = text.rfind('%{')
    if macro != -1 and '}' not in text[macro:]:
        return True
    return text.endswith('%') or bool(re.search(r'%[A-Za-z_][A-Za-z0-9_]*$', text))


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
            if (
                line.endswith('\\')
                and not _continuation_is_literal(current + line[:-1])
                and not (
                    _has_unquoted_comment(trimmed)
                    or self.reg.re_if.match(trimmed)
                    or self.reg.re_else_elif.match(trimmed)
                    or self.reg.re_endif.match(trimmed)
                )
            ):
                current += line[:-1]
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
            # separators inside quotes are operand content, not
            # command boundaries; an unbalanced quote is work
            if line.startswith('%{?buildroot:') and line.endswith('}'):
                if not _command_is_buildroot_removal(line):
                    return False
                continue
            split = _split_shell(line)
            if split is None or not all(_words_are_buildroot_removal(command) for command in split):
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
