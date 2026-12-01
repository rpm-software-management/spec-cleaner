# vim: set ts=4 sw=4 et: coding=UTF-8
import re
from dataclasses import dataclass
from typing import Literal

# the match-pattern argument of sed(1) and grep(1) (and its spellings
# egrep, fgrep): its content matches upstream text or source-tree
# paths, so the path-rewrite pass must leave it alone (gh#541). The
# command may be spelled as the %{__sed} macro, or as an absolute path
# to the tool (/usr/bin/sed). Only the pattern is shielded, so paths
# elsewhere on the line are still rewritten. The pattern is the script
# argument of sed, or the pattern argument of grep: the first non-option
# argument when no option provided the program, or the value of
# -e/--regexp/--expression (each occurrence). -f/--file values are
# files, not patterns, and stay rewritable, as do the values of the
# counting and context options (-m, -A/-B/-C, ...); -f/--file itself
# provides the program, so the first non-option argument after it is a
# file too. (The attached short form, -fFILE, is left alone by the
# path rules, so its value does not rewrite.) The argument walk is a
# small scanner rather than a regex:
# a value-taking option (-e) and a no-value option (-n) partition the
# same token list differently, so one regex cannot tell the pattern
# from the next option's value, and a second -e after a shielded first
# one has no command left to anchor on. The walk keeps going past the
# first non-option argument, so a pattern-taking option after it (GNU
# getopt permutes options after positionals) is still seen; it stops
# at a shell operator, so a second invocation on the same line is
# scanned on its own. Long options match exactly. A command name is
# only recognised as a whole shell word in command position: a path
# component such as /usr/share/sed is a file, not a command, and an
# absolute path to the tool must run through bin (/usr/bin/sed,
# /bin/grep), a %{_bindir}/%{_sbindir} macro, or the directory
# (./sed); one layer of surrounding quotes is not part of
# the name.
_COMMAND_NAMES = ('sed', 'grep', 'egrep', 'fgrep')


# a bin directory as the last component of a command path: bin itself,
# the current directory (./sed), or the %{_bindir}/%{_sbindir} macro
# spellings (braced or bare)
_BIN_DIR_WORDS = frozenset(
    {'bin', 'sbin', '.', '%{_bindir}', '%{_sbindir}', '%_bindir', '%_sbindir'}
)


def _command_kind(word: str) -> Literal['sed', 'grep'] | None:
    """
    Return 'sed' or 'grep' if word invokes one of the tools.

    The word is the tool name itself, its %{__name} or %__name macro
    spelling, or a path to it through a bin directory (/usr/bin/sed,
    %{_bindir}/sed, %{_sbindir}/grep, ./sed); a path component that
    merely ends in the name (/usr/share/sed) is a file, not a command.
    One layer of surrounding matching quotes is not part of the name
    ("grep").
    """
    if len(word) >= 2 and word[0] in '\'"' and word[-1] == word[0]:
        word = word[1:-1]
    name: str | None = None
    if word in _COMMAND_NAMES:
        name = word
    else:
        for candidate in _COMMAND_NAMES:
            if word == '%{__' + candidate + '}' or word == '%__' + candidate:
                name = candidate
                break
        if name is None:
            head, sep, base = word.rpartition('/')
            # the last non-empty component of the head: a double slash (or a
            # trailing one, as in /usr/bin//sed) leaves an empty component
            parent = next((part for part in reversed(head.split('/')) if part), '')
            if sep and base in _COMMAND_NAMES and parent in _BIN_DIR_WORDS:
                name = base
    if name is None:
        return None
    return 'sed' if name == 'sed' else 'grep'


# long options of sed/grep that take a separate value (besides the
# -e family, whose value is a pattern), per tool: the two tools do
# not share the same option set, and --color differs between them --
# grep's takes an optional value, which getopt only accepts attached,
# so it is not listed for grep. --in-place is optional-valued the same
# way for sed, so it is not listed either.
_SED_GREP_VALUE_OPTIONS = {
    'sed': frozenset({'file', 'line-length'}),
    'grep': frozenset(
        {
            'file',
            'max-count',
            'after-context',
            'before-context',
            'context',
            'devices',
            'directories',
            'include',
            'exclude',
            'exclude-dir',
            'label',
            'binary-files',
            'exclude-from',
            'group-separator',
        }
    ),
}

# short options taking a value; the -e value is a pattern, the rest
# are not. sed -i takes an optional value, which getopt only accepts
# attached, so it is not listed here either.
_SED_GREP_SHORT_VALUE_OPTIONS = {
    'sed': frozenset('efl'),
    'grep': frozenset('efmABCDd'),
}

# shell operators that separate commands on one line; && and || are
# single operators, the rest single characters
_SHELL_OPERATORS = frozenset(';|&()`')


def _read_token(line: str, pos: int) -> tuple[int, int]:
    """
    Return the (start, end) span of the shell word starting at pos.

    A word is a run of quoted and unquoted segments up to whitespace
    or a shell operator: a single-quoted segment runs to its closing
    quote, a double-quoted one honours backslash escapes, and an
    unquoted segment runs to the next quote, whitespace or operator.
    An operator inside quotes is part of the word, not a separator.
    """
    end = pos
    while end < len(line) and not line[end].isspace() and line[end] not in _SHELL_OPERATORS:
        if line[end] == "'":
            close = line.find("'", end + 1)
            end = len(line) if close == -1 else close + 1
        elif line[end] == '"':
            end += 1
            while end < len(line) and line[end] != '"':
                end += 2 if line[end] == '\\' else 1
            end = min(end + 1, len(line))
        else:
            end += 1
    return pos, end


def _tokenize_shell(line: str) -> list[tuple[int, int, bool]]:
    """
    Split a line into shell words and operators, with spans.

    Each token is (start, end, is_operator): an operator is ; & | ( )
    or a backquote, with && and || as single tokens; a word is a run
    of quoted and unquoted segments as read by _read_token, so an
    operator inside quotes stays part of the word.
    """
    tokens: list[tuple[int, int, bool]] = []
    idx = 0
    while idx < len(line):
        char = line[idx]
        if char.isspace():
            idx += 1
        elif char in _SHELL_OPERATORS:
            if char in '&|' and idx + 1 < len(line) and line[idx + 1] == char:
                tokens.append((idx, idx + 2, True))
                idx += 2
            else:
                tokens.append((idx, idx + 1, True))
                idx += 1
        else:
            start, end = _read_token(line, idx)
            tokens.append((start, end, False))
            idx = end
    return tokens


# words that keep the scan in command position: a negation, a shell
# keyword opening a command list, or an environment assignment before
# the command
_COMMAND_KEYWORDS = frozenset({'!', 'if', 'while', 'until', 'elif', 'else', 'then', 'do'})
_RE_ENV_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*\+?=')


def _is_command_prefix(word: str) -> bool:
    """
    Whether word keeps the scan expecting a command.

    A prefix is not the command itself: the word after it is.
    """
    if word in _COMMAND_KEYWORDS:
        return True
    return _RE_ENV_ASSIGN.match(word) is not None


# words that run the next word as a command: a tool word right after
# one is still a command, so its pattern is shielded (gh#541). No
# option parsing: an option or other word between the wrapper and
# the tool leaves the tool an argument.
_COMMAND_WRAPPERS = frozenset({'xargs', 'exec', 'env', 'command', 'time', 'nice', 'nohup', 'sudo'})


def _scan_delimited(script: str, pos: int, delim: str, brackets: bool = False) -> int | None:
    """
    Return the index just past the next unescaped delimiter at or after pos, or None.

    A backslash escapes the next character, so an escaped delimiter
    does not end the span. With brackets, a [...] bracket expression
    is skipped whole: a delimiter inside one is a literal member,
    not the end of the span. A ']' first (or after '[^') is a
    literal member too, and an unterminated bracket expression
    leaves the script unparseable.
    """
    index = pos
    while index < len(script):
        char = script[index]
        if char == '\\':
            index += 2
            continue
        if brackets and char == '[' and delim != '[':
            index += 1
            if index < len(script) and script[index] == '^':
                index += 1
            if index < len(script) and script[index] == ']':
                index += 1
            while index < len(script) and script[index] != ']':
                if script[index] == '\\':
                    index += 2
                    continue
                index += 1
            if index >= len(script):
                return None
            index += 1
            continue
        if char == delim:
            return index + 1
        index += 1
    return None


def sed_regex_spans(script: str) -> list[tuple[int, int]] | None:
    r"""
    Return the spans of the regex parts of a sed script, or None if it cannot be parsed.

    Only the regex part of an s command (s<delim>regex<delim>), the whole
    of a y command, and address regexes (/re/, \%c...c) are shielded:
    the replacement of an s command is a real path that the rewrite
    must still macroise, as is a file named by r/w. Any other command's
    arguments are left exposed. An unparseable script returns None and
    the caller shields the whole script instead, as before. A path
    spelled with \/ escapes stays literal: the known-dir
    patterns cannot match through the escapes.
    """
    spans: list[tuple[int, int]] = []
    index = 0
    size = len(script)
    while index < size:
        # skip blanks and command separators
        while index < size and script[index] in ' \t;':
            index += 1
        if index >= size:
            break
        # up to two addresses, separated by ','
        for _ in range(2):
            while index < size and script[index] in ' \t':
                index += 1
            if index < size and script[index] == '/':
                end = _scan_delimited(script, index + 1, '/', brackets=True)
                if end is None:
                    return None
                spans.append((index, end))
                index = end
            elif index + 1 < size and script[index] == '\\' and script[index + 1] == '%':
                if index + 2 >= size:
                    return None
                delim = script[index + 2]
                end = _scan_delimited(script, index + 3, delim, brackets=True)
                if end is None:
                    return None
                spans.append((index, end))
                index = end
            elif index < size and (script[index].isdigit() or script[index] == '$'):
                while index < size and (script[index].isdigit() or script[index] == '$'):
                    index += 1
                if index < size and script[index] in '+~':
                    index += 1
                    while index < size and script[index].isdigit():
                        index += 1
            elif (
                index < size
                and script[index] in '+~'
                and index + 1 < size
                and script[index + 1].isdigit()
            ):
                index += 1
                while index < size and script[index].isdigit():
                    index += 1
            else:
                break
            while index < size and script[index] in ' \t':
                index += 1
            if index < size and script[index] == ',':
                index += 1
                continue
            break
        if index >= size:
            break
        # a '!' (or several) negates the command that follows
        while index < size and script[index] == '!':
            index += 1
            while index < size and script[index] in ' \t':
                index += 1
        if index >= size:
            break
        command = script[index]
        if command in '{}':
            index += 1
            continue
        if command == '#':
            # a comment runs to the end of the script; keep it shielded as before
            spans.append((index, size))
            break
        if command == ':':
            index += 1
            while index < size and script[index] != ';':
                index += 1
            continue
        if command == 's':
            if index + 1 >= size:
                return None
            delim = script[index + 1]
            if delim == '\\':
                return None
            regex_end = _scan_delimited(script, index + 2, delim, brackets=True)
            if regex_end is None:
                return None
            spans.append((index, regex_end))
            replacement_end = _scan_delimited(script, regex_end, delim)
            if replacement_end is None:
                # unterminated replacement: stop here, the rest stays exposed
                break
            index = replacement_end
            # flags; a 'w' flag takes a file name, which runs to the next
            # separator and stays exposed like any other file argument
            while index < size and script[index].isalnum():
                if script[index] == 'w':
                    index += 1
                    while index < size and script[index] != ';':
                        index += 1
                    break
                index += 1
            continue
        if command == 'y':
            if index + 1 >= size:
                return None
            delim = script[index + 1]
            if delim == '\\':
                return None
            first_end = _scan_delimited(script, index + 2, delim)
            if first_end is None:
                return None
            second_end = _scan_delimited(script, first_end, delim)
            if second_end is None:
                return None
            spans.append((index, second_end))
            index = second_end
            continue
        if command.isalpha() or command == '=':
            # any other command: its arguments are exposed (a file to read
            # or write, text to print, a command to run), so skip to the
            # next separator
            index += 1
            while index < size and script[index] != ';':
                index += 1
            continue
        return None
    return spans


@dataclass
class _SedGrepWalkState:
    """
    The argument-walk state of a sed/grep invocation.

    kind: 'sed' or 'grep'. saw_script_option: an option already provided
    the program, so a later positional is a file. seen_positional: a
    positional was already seen. no_more_options: a '--' ended the
    options. pending_pattern: the next token is the value of a
    -e/--regexp/--expression option and is a pattern. pending_value:
    the next token is the value of a value-taking option that is not a
    pattern. A state is carried to the next line only while the line
    ends in a continuation backslash.
    """

    kind: Literal['sed', 'grep']
    saw_script_option: bool = False
    seen_positional: bool = False
    no_more_options: bool = False
    pending_pattern: bool = False
    pending_value: bool = False


@dataclass
class SedGrepCarry:
    """
    How the next line starts after a continuation backslash.

    walk: a sed/grep argument walk left open by the line, or None.
    start: 'command' when the next line starts expecting a command,
    'arguments' when it continues in a command's arguments. At most
    one of walk / start != 'command' applies at a time.
    """

    walk: _SedGrepWalkState | None = None
    start: Literal['command', 'arguments'] = 'command'


def _value_token_index(line: str, tokens: list[tuple[int, int, bool]], index: int) -> int | None:
    """
    Return the index of the token after index usable as an option value, or None.

    The value is missing at the end of the line, when the next token is
    an operator, and when it is the lone trailing backslash that
    continues the line: that backslash is the continuation marker, not
    the value, whose first token is on the next line.
    """
    if index + 1 >= len(tokens):
        return None
    start, end, is_operator = tokens[index + 1]
    if is_operator:
        return None
    if line[start:end] == '\\' and index + 2 == len(tokens):
        return None
    return index + 1


def _add_script_spans(
    line: str, start: int, end: int, kind: Literal['sed', 'grep'], spans: list[tuple[int, int]]
) -> None:
    """
    Append the spans of the pattern inside the token line[start:end].

    For grep the whole token is the pattern. For sed only the regex
    parts of the script are shielded, so the replacement of an s
    command (and files named by r/w) stay rewritable; a script that
    cannot be parsed is shielded whole, as before.
    """
    if kind != 'sed':
        spans.append((start, end))
        return
    value = line[start:end]
    if len(value) >= 2 and value[0] in '\'"' and value[-1] == value[0]:
        content = value[1:-1]
        base = start + 1
    else:
        content = value
        base = start
    regex_spans = sed_regex_spans(content)
    if regex_spans is None:
        spans.append((start, end))
        return
    for span_start, span_end in regex_spans:
        spans.append((base + span_start, base + span_end))


def _walk_sed_grep_args(
    line: str,
    tokens: list[tuple[int, int, bool]],
    index: int,
    state: _SedGrepWalkState,
    spans: list[tuple[int, int]],
) -> tuple[int, _SedGrepWalkState | None]:
    """
    Walk the arguments of one sed/grep invocation starting at tokens[index].

    Shielded spans are appended to spans. Returns the index to resume
    scanning at and the walk state, or None when the walk ended at a
    shell operator. A lone trailing backslash token is the
    line-continuation marker, not an argument, so it never counts as a
    positional and never becomes a pattern value.
    """
    kind = state.kind
    value_options = _SED_GREP_SHORT_VALUE_OPTIONS[kind]
    long_value_options = _SED_GREP_VALUE_OPTIONS[kind]
    i = index
    while i < len(tokens):
        start, end, is_operator = tokens[i]
        if is_operator:
            return i, None
        token = line[start:end]
        # a lone backslash as the last token continues the line; it is not
        # an argument of the invocation
        if token == '\\' and i + 1 == len(tokens):
            i += 1
            continue
        if state.pending_pattern:
            _add_script_spans(line, start, end, kind, spans)
            state.pending_pattern = False
            state.seen_positional = True
            i += 1
            continue
        if state.pending_value:
            state.pending_value = False
            i += 1
            continue
        if not state.no_more_options and token == '--':
            state.no_more_options = True
            i += 1
            continue
        if not state.no_more_options and token.startswith('--'):
            opt, eq, _ = token[2:].partition('=')
            if opt in ('regexp', 'expression'):
                if eq:
                    _add_script_spans(line, start + 2 + len(opt) + 1, end, kind, spans)
                else:
                    value_index = _value_token_index(line, tokens, i)
                    if value_index is not None:
                        _add_script_spans(
                            line, tokens[value_index][0], tokens[value_index][1], kind, spans
                        )
                        i = value_index
                    else:
                        state.pending_pattern = True
                state.saw_script_option = True
                i += 1
                continue
            if opt in long_value_options:
                if opt == 'file':
                    state.saw_script_option = True
                if not eq:
                    value_index = _value_token_index(line, tokens, i)
                    if value_index is not None:
                        i = value_index
                    elif opt != 'file':
                        state.pending_value = True
                i += 1
                continue
            # any other long option is a flag: it takes no separate
            # value, so the next token is processed on its own
            i += 1
            continue
        if not state.no_more_options and token.startswith('-') and len(token) > 1:
            j = 1
            consumed_next = False
            while j < len(token):
                char = token[j]
                if char in value_options:
                    if char == 'e':
                        if j + 1 < len(token):
                            _add_script_spans(line, start + j + 1, end, kind, spans)
                        else:
                            value_index = _value_token_index(line, tokens, i)
                            if value_index is not None:
                                _add_script_spans(
                                    line,
                                    tokens[value_index][0],
                                    tokens[value_index][1],
                                    kind,
                                    spans,
                                )
                                consumed_next = True
                            else:
                                state.pending_pattern = True
                        state.saw_script_option = True
                    else:
                        if char == 'f':
                            state.saw_script_option = True
                        if j + 1 >= len(token):
                            value_index = _value_token_index(line, tokens, i)
                            if value_index is not None:
                                consumed_next = True
                            elif char != 'f':
                                state.pending_value = True
                    break
                if kind == 'sed' and char == 'i':
                    break
                j += 1
            if consumed_next:
                i += 1
            i += 1
            continue
        if not state.seen_positional and not state.saw_script_option:
            _add_script_spans(line, start, end, kind, spans)
        state.seen_positional = True
        i += 1
    return i, state


def _is_find_command(word: str) -> bool:
    """Whether word invokes find: the bare name, or a path to it."""
    if len(word) >= 2 and word[0] in '\'"' and word[-1] == word[0]:
        word = word[1:-1]
    return word == 'find' or word.rsplit('/', 1)[-1] == 'find'


def shield_sed_grep_patterns(
    line: str,
    shielded: list[str],
    carry: SedGrepCarry | None = None,
) -> tuple[str, SedGrepCarry | None]:
    """
    Replace the match-pattern arguments of sed/grep with placeholders.

    The placeholders are restored by the caller with _RE_SHIELDED;
    only the pattern arguments are shielded, so paths elsewhere on
    the line are still rewritten. A command name inside a shielded
    pattern is never scanned: the pattern token is consumed by the
    argument walk, so the scan never re-enters it. Only a word in
    command position starts a scan: a tool name as an argument (cp
    sed, ln -s /usr/bin/sed) is a file, not a command. A tool word
    right after a bare wrapper word (sudo grep, xargs sed) is a
    command too, so its pattern is shielded; an option or other
    word between the wrapper and the tool leaves it an argument.
    When carry holds the argument walk of an invocation
    continued from the previous line, the walk resumes with it.
    When carry holds how the previous line ended outside an
    invocation, the line starts there: expecting a command, or in
    arguments. The return is the carry for the next line: a walk
    still open, or how the line ended.
    """
    spans: list[tuple[int, int]] = []
    tokens = _tokenize_shell(line)
    if not tokens:
        # a blank line ends the command: the carried state is dropped
        return line, None
    walk: _SedGrepWalkState | None = None
    index = 0
    if carry is not None and carry.walk is not None:
        index, walk = _walk_sed_grep_args(line, tokens, 0, carry.walk, spans)
    expect_command = True
    seen_find = False
    if carry is not None and carry.walk is None and carry.start == 'arguments':
        expect_command = False
    while index < len(tokens):
        start, end, is_operator = tokens[index]
        if is_operator:
            expect_command = True
            seen_find = False
            index += 1
            continue
        token = line[start:end]
        if token == '\\' and index + 1 == len(tokens):
            # a lone trailing backslash is the continuation marker,
            # not a word: it leaves the scan where it was
            index += 1
            continue
        if token in ('-exec', '-execdir', '-ok', '-okdir'):
            # find -exec runs the next word as a command, but only
            # when a find command was seen in this segment
            if seen_find:
                expect_command = True
            index += 1
            continue
        if not expect_command:
            index += 1
            continue
        if token in ('{', '}'):
            # a brace group opens or closes a command list: the
            # next word is a command
            index += 1
            continue
        if _is_command_prefix(token):
            index += 1
            continue
        if token in _COMMAND_WRAPPERS:
            # a bare wrapper word runs the next word as a command:
            # the scan stays expecting one
            index += 1
            continue
        kind = _command_kind(token)
        if kind is None:
            seen_find = _is_find_command(token)
            expect_command = False
            index += 1
            continue
        index, walk = _walk_sed_grep_args(
            line, tokens, index + 1, _SedGrepWalkState(kind=kind), spans
        )
        seen_find = False
        expect_command = True
    if walk is not None:
        carry_out = SedGrepCarry(walk=walk)
    elif expect_command:
        carry_out = SedGrepCarry(start='command')
    else:
        carry_out = SedGrepCarry(start='arguments')
    for start, end in reversed(spans):
        shielded.append(line[start:end])
        line = line[:start] + f'\x00{len(shielded) - 1}\x00' + line[end:]
    return line, carry_out
