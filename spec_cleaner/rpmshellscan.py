# vim: set ts=4 sw=4 et: coding=UTF-8
import re
from dataclasses import dataclass, replace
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
# A shell invocation (bash, sh, and the rest of the family) is
# parsed for its -c option, and env for -S/--split-string: the
# command string after the option is scanned like a command line,
# so a sed/grep hidden inside one still has its pattern shielded
# (gh#557). Short options cluster (-lc, -ec), a value-taking
# option consumes its value attached or separate (-o pipefail,
# -opipefail), and a long option resolves by unique-prefix
# abbreviation for env (GNU getopt_long, --split for
# --split-string); a shell's long options match exactly, so
# --log is not --login there. An env prefix before the
# shell is covered by the same scan. Only the hidden tool's
# pattern is shielded: paths elsewhere on the line still rewrite.
# One lexer reads every line and command string: a word, an
# operator, or a line continuation, each with its exact span. The
# dialect (a shell line or an env -S string) only changes the
# operator table and the single-quote escapes, in one place, so a
# continuation backslash means the same thing to the sed/grep
# walk, the env splitter and the getopt parse instead of each
# stripping it in its own way. A full shell parser is the wrong
# tool here: it wants complete valid shell, and spec snippets are
# fragments full of %{...} macros.
_COMMAND_NAMES = ('sed', 'grep', 'egrep', 'fgrep')


# a bin directory as the last component of a command path: bin itself,
# the current directory (./sed), or the %{_bindir}/%{_sbindir} macro
# spellings (braced or bare)
_BIN_DIR_WORDS = frozenset(
    {'bin', 'sbin', '.', '%{_bindir}', '%{_sbindir}', '%_bindir', '%_sbindir'}
)


def _strip_quotes(word: str) -> str:
    """Strip one layer of surrounding matching quotes, if present."""
    if len(word) >= 2 and word[0] in '\'"' and word[-1] == word[0]:
        return word[1:-1]
    return word


def _word_kind(word: str, names: tuple[str, ...]) -> str | None:
    """
    Return the name word invokes, or None.

    The word is the name itself, its %{__name} or %__name macro
    spelling, or a path to it through a bin directory (/usr/bin/sed,
    %{_bindir}/sh, ./env); a path component that merely ends in the
    name (/usr/share/sed) is a file, not a command. One layer of
    surrounding matching quotes is not part of the name ("grep").
    """
    word = _strip_quotes(word)
    if word in names:
        return word
    for candidate in names:
        if word == '%{__' + candidate + '}' or word == '%__' + candidate:
            return candidate
    head, sep, base = word.rpartition('/')
    # the last non-empty component of the head: a double slash (or a
    # trailing one, as in /usr/bin//sed) leaves an empty component
    parent = next((part for part in reversed(head.split('/')) if part), '')
    if sep and base in names and parent in _BIN_DIR_WORDS:
        return base
    return None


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
    name = _word_kind(word, _COMMAND_NAMES)
    if name is None:
        return None
    return 'sed' if name == 'sed' else 'grep'


# the shells whose -c option holds a command string: the sh family
_SHELL_NAMES = ('bash', 'sh', 'dash', 'ksh', 'mksh', 'zsh', 'ash')


def _shell_kind(word: str) -> str | None:
    """
    Return the shell name if word invokes one of the shells, else None.

    The word is the shell name itself, its %{__name} or %__name macro
    spelling, or a path to it through a bin directory (/usr/bin/bash,
    %{_bindir}/sh, ./sh); a path component that merely ends in the
    name (/usr/share/sh) is a file, not a command. One layer of
    surrounding matching quotes is not part of the name ("bash").
    """
    return _word_kind(word, _SHELL_NAMES)


def _is_env_word(word: str) -> bool:
    """
    Whether word invokes env.

    The bare name, its %{__env} or %__env macro spelling, or a path
    to it through a bin directory (/usr/bin/env, %{_bindir}/env,
    ./env); a path component that merely ends in the name
    (/usr/share/env) is a file, not a command. One layer of
    surrounding matching quotes is not part of the name ("env").
    """
    return _word_kind(word, ('env',)) is not None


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

# long options of a shell invocation taking a separate value
# (--init-file, --rcfile, zsh --emulate); the rest are flags
# (gh#557). The set covers the shell family: --rc is ksh's,
# the rest are bash's.
_SHELL_LONG_VALUE_OPTIONS = frozenset({'init-file', 'rcfile', 'emulate'})
_SHELL_LONG_FLAG_OPTIONS = frozenset(
    {
        'debug',
        'debugger',
        'dump-po-strings',
        'dump-strings',
        'help',
        'login',
        'noediting',
        'noprofile',
        'norc',
        'posix',
        'pretty-print',
        'protected',
        'rc',
        'restricted',
        'verbose',
        'version',
        'wordexp',
    }
)

# long options of env taking a separate value; the rest are flags
# (gh#557). --block-signal, --ignore-signal and --default-signal
# take an optional value, which getopt only accepts attached, so
# they are flags here: a bare one never consumes the next token.
_ENV_LONG_VALUE_OPTIONS = frozenset(
    {
        'split-string',
        'unset',
        'chdir',
        'argv0',
        'env0-from',
    }
)
_ENV_LONG_FLAG_OPTIONS = frozenset(
    {
        'ignore-environment',
        'null',
        'debug',
        'help',
        'version',
        'verbose',
        'list-signal-handling',
        'block-signal',
        'ignore-signal',
        'default-signal',
    }
)


def _resolve_long_option(
    name: str,
    value_options: frozenset[str],
    flag_options: frozenset[str],
    abbreviate: bool = True,
) -> str | None:
    """
    Resolve a long option name, allowing getopt_long abbreviation.

    An exact match wins; otherwise, when abbreviation is allowed, a
    name that is a prefix of exactly one known option resolves to
    it. Abbreviation is GNU getopt_long behaviour, so it applies to
    env only: the shells match long options exactly (bash, zsh and
    ksh take no abbreviated long option), so their caller passes
    abbreviate=False and a non-exact name resolves to None. An
    unknown or ambiguous name resolves to None: the caller treats
    it as a flag, which is the safe direction -- a flag never
    consumes the following token, so a -c after it is still found.
    """
    if name in value_options or name in flag_options:
        return name
    if not abbreviate:
        return None
    matches = [opt for opt in value_options | flag_options if opt.startswith(name)]
    if len(matches) == 1:
        return matches[0]
    return None


@dataclass(frozen=True)
class _Token:
    r"""
    One shell word, operator, or line continuation, with its span.

    kind 'word': a shell word; continues is True when the word ends
    in an attached line-continuation backslash, which the span
    excludes (sed -e\\ is the word -e with continues set, so the
    value of the option is the next line's first token, not the
    backslash). kind 'operator': a shell operator (shell dialect
    only). kind 'continuation': a lone trailing backslash (or
    backslash-newline) standing alone: the value or option it
    follows is on the next line. A token with continues set, and a
    continuation token, is always the last token of the line it ends:
    the backslash is the line's last non-whitespace character before
    the newline.
    """

    start: int
    end: int
    kind: Literal['word', 'operator', 'continuation']
    continues: bool = False


@dataclass(frozen=True)
class _LexerDialect:
    """
    What one shell-like tokenisation treats specially.

    operators: the characters that separate words (shell only: env
    -S splitting treats |, ; and & as ordinary characters, not
    operators). single_quote_escapes: a backslash escapes the next
    character inside a single-quoted segment (env -S only: in a
    shell a backslash inside single quotes is literal). The
    line-continuation rule is the same in both dialects: a
    backslash as the last character of the line continues it, so
    the walkers treat it uniformly instead of each stripping it
    in its own way.
    """

    operators: frozenset[str]
    single_quote_escapes: bool


# the two dialects the scanner reads: a shell command line (and a
# -c command string, which scans like one), and an env -S string
_SHELL_DIALECT = _LexerDialect(operators=frozenset(';|&()`'), single_quote_escapes=False)
_ENV_DIALECT = _LexerDialect(operators=frozenset(), single_quote_escapes=True)


def _lex_quoted(text: str, pos: int, quote: str, escapes: bool) -> int:
    """
    Return the index just past the quoted segment starting at pos.

    The segment runs to its closing quote; a backslash escapes the
    next character when escapes holds, so an escaped quote does not
    end it. An unterminated segment runs to the end of the text.
    """
    end = pos + 1
    size = len(text)
    while end < size and text[end] != quote:
        if escapes and text[end] == '\\':
            end += 2
        else:
            end += 1
    return min(end + 1, size)


def _lex(text: str, dialect: _LexerDialect) -> list[_Token]:
    """
    Split a line into shell words, operators and continuations.

    The one lexer every consumer reads: a word is a run of quoted
    and unquoted segments up to whitespace or an operator, so an
    operator inside quotes stays part of the word, and a backslash
    escapes the next character, so an escaped quote, operator or
    space is part of the word. A backslash as the last character
    of the line is the continuation marker, not part of the word:
    a word ending in one carries continues, with the span
    excluding it, and a lone one is a continuation token of its
    own. An even run of trailing backslashes is an escaped
    backslash, not a continuation, so the word carries none.
    """
    tokens: list[_Token] = []
    idx = 0
    size = len(text)
    while idx < size:
        char = text[idx]
        if char.isspace():
            idx += 1
            continue
        if char in dialect.operators:
            if char in '&|' and idx + 1 < size and text[idx + 1] == char:
                tokens.append(_Token(idx, idx + 2, 'operator'))
                idx += 2
            else:
                tokens.append(_Token(idx, idx + 1, 'operator'))
                idx += 1
            continue
        start = idx
        word_end = idx
        continues = False
        pos = idx
        while pos < size:
            char = text[pos]
            if char.isspace() or char in dialect.operators:
                break
            if char == "'":
                pos = _lex_quoted(text, pos, "'", dialect.single_quote_escapes)
                word_end = pos
                continue
            if char == '"':
                pos = _lex_quoted(text, pos, '"', True)
                word_end = pos
                continue
            if char == '\\':
                if pos + 1 >= size or text[pos + 1] == '\n':
                    continues = True
                    pos += 1
                    if pos < size and text[pos] == '\n':
                        pos += 1
                    break
                pos += 2
                word_end = pos
                continue
            pos += 1
            word_end = pos
        if word_end == start and continues:
            tokens.append(_Token(start, start + 1, 'continuation'))
        else:
            tokens.append(_Token(start, word_end, 'word', continues))
        idx = pos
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
# the tool leaves the tool an argument. env is not one of them: it
# parses its own options, and -S/--split-string holds a command
# line of its own (gh#557).
_COMMAND_WRAPPERS = frozenset({'xargs', 'exec', 'command', 'time', 'nice', 'nohup', 'sudo'})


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
    pattern. pending_quote: the quote that opened the pending value,
    or None when it is unquoted — a quoted value runs to its closing
    quote on the resumed line, so a leading operator there is part of
    the value, not a command separator. pending_fragment: the pending
    value began on a previous line, so its remainder is a mid-value
    fragment, not a whole value. A state is carried to the next
    line only while the line ends in a continuation backslash.
    """

    kind: Literal['sed', 'grep']
    saw_script_option: bool = False
    seen_positional: bool = False
    no_more_options: bool = False
    pending_pattern: bool = False
    pending_value: bool = False
    pending_quote: str | None = None
    pending_fragment: bool = False


@dataclass(frozen=True)
class _GetoptSpec:
    """
    The option tables of one shell/env invocation kind.

    One frozen spec per kind (env, shell, ksh) is built once and
    stored in _GetoptPending, so the resume path reuses it instead
    of rebuilding the tables: adding an option means editing one
    spec, not three assignment sites. is_env: the invocation is
    env, so its string option is -S; string_letter/string_long:
    the short/long option holding the command string;
    string_is_flag: the string option is a flag (-c), not a value
    (-S); short_values: short options taking a value; long_values/
    long_flags: long options taking a value / none; plus_values:
    + options taking a value, or None (env has none); shell_kind:
    the shell name, or None for env.
    """

    is_env: bool
    string_letter: str
    string_long: str | None
    string_is_flag: bool
    short_values: frozenset[str]
    long_values: frozenset[str]
    long_flags: frozenset[str]
    plus_values: frozenset[str] | None
    shell_kind: str | None


# the frozen option specs, one per kind: env, and the shells (ksh
# takes -R for a filename, the rest do not)
_ENV_SPEC = _GetoptSpec(
    is_env=True,
    string_letter='S',
    string_long='split-string',
    string_is_flag=False,
    short_values=frozenset('auC'),
    long_values=_ENV_LONG_VALUE_OPTIONS,
    long_flags=_ENV_LONG_FLAG_OPTIONS,
    plus_values=None,
    shell_kind=None,
)
_SHELL_SPEC = _GetoptSpec(
    is_env=False,
    string_letter='c',
    string_long=None,
    string_is_flag=True,
    short_values=frozenset('oO'),
    long_values=_SHELL_LONG_VALUE_OPTIONS,
    long_flags=_SHELL_LONG_FLAG_OPTIONS,
    plus_values=frozenset('oO'),
    shell_kind=None,
)
# ksh -R takes a filename (the cross-reference database), so it
# consumes its value like -o/-O; the other shells take no -R
_KSH_SPEC = _GetoptSpec(
    is_env=False,
    string_letter='c',
    string_long=None,
    string_is_flag=True,
    short_values=frozenset('oOR'),
    long_values=_SHELL_LONG_VALUE_OPTIONS,
    long_flags=_SHELL_LONG_FLAG_OPTIONS,
    plus_values=frozenset('oO'),
    shell_kind='ksh',
)


def _shell_spec(shell_kind: str | None) -> _GetoptSpec:
    """
    Return the frozen option spec for a shell of the given kind.

    ksh has its own spec for -R; the other shells share one, with
    the kind recorded for the zsh -b check.
    """
    if shell_kind == 'ksh':
        return _KSH_SPEC
    return replace(_SHELL_SPEC, shell_kind=shell_kind)


@dataclass
class _GetoptPending:
    """
    A getopt option value split across a line continuation.

    spec: the frozen option spec of the invocation.
    saw_string: a shell -c was already seen (shells only).
    is_string: the pending value is the -S command string, so the
    next line's first token is scanned as a command string rather
    than consumed as a plain value.
    resume_options: the continuation fell between options, so the
    next line resumes the option parse instead of providing a
    value: its first token is an option, not a value.
    """

    spec: _GetoptSpec
    saw_string: bool
    is_string: bool
    resume_options: bool = False


@dataclass
class SedGrepCarry:
    """
    How the next line starts after a continuation backslash.

    walk: a sed/grep argument walk left open by the line, or None.
    start: 'command' when the next line starts expecting a command,
    'arguments' when it continues in a command's arguments.
    getopt_pending: a shell/env option value split across the
    continuation, so the next line's first token is that value
    (or the -S command string), not a command; or a continuation
    between options, so the next line resumes the option parse.
    At most one of walk / start != 'command' / getopt_pending
    applies at a time.
    """

    walk: _SedGrepWalkState | None = None
    start: Literal['command', 'arguments'] = 'command'
    getopt_pending: _GetoptPending | None = None


def _value_token_index(tokens: list[_Token], index: int) -> int | None:
    """
    Return the index of the token after index usable as an option value, or None.

    The value is missing at the end of the line, when the next token is
    an operator, and when it is the lone trailing backslash that
    continues the line: that backslash is the continuation marker, not
    the value, whose first token is on the next line. A word ending
    in an attached continuation backslash is a value: the value is on
    this line, and the continuation only joins the next one.
    """
    if index + 1 >= len(tokens):
        return None
    if tokens[index + 1].kind != 'word':
        return None
    return index + 1


def _value_on_next_line(tokens: list[_Token], index: int) -> bool:
    """
    Whether the option value after tokens[index] is on the next line.

    The value is on the next line only when the next token is the
    lone trailing backslash that continues the line. A value missing
    because the line simply ends, or because the next token is an
    operator, is missing outright: the command ends there.
    """
    if index + 1 >= len(tokens):
        return False
    return tokens[index + 1].kind == 'continuation'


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


def _token_continues(line: str, token: _Token) -> bool:
    """
    Whether the token carries the line's continuation to the next line.

    A token with continues set does; so does a token whose span runs
    to the end of a line ending in an odd run of backslashes: an
    unterminated quote swallows the backslash into the token, so
    continues is not set even though the line continues. An even
    run is an escaped backslash, not a continuation.
    """
    if token.continues:
        return True
    if token.end != len(line):
        return False
    trailing = len(line) - len(line.rstrip('\\'))
    return trailing % 2 == 1


def _quote_is_escaped(value: str, pos: int) -> bool:
    """
    Whether the quote at value[pos] is escaped by a backslash run.

    Counts the backslashes immediately before pos: an odd run escapes
    the quote, an even run is escaped backslashes followed by a real
    closer. Only double quotes escape this way — a backslash inside
    single quotes is literal — so callers only ask for double quotes.
    """
    count = 0
    index = pos - 1
    while index >= 0 and value[index] == '\\':
        count += 1
        index -= 1
    return count % 2 == 1


def _pending_quote(value: str) -> str | None:
    """
    The quote char of the unterminated quoted segment in value, or None.

    Walks the value like _attached_value_is_complete: a quoted segment
    that closes is skipped, an unquoted character means the value is
    unquoted (its continuation is just the next line's first token),
    and a segment that never closes leaves its quote char pending, so
    the resumed line's value runs to that quote instead of ending at
    the first token.
    """
    index = 0
    size = len(value)
    while index < size:
        char = value[index]
        if char not in ("'", '"'):
            return None
        end = _lex_quoted(value, index, char, char == '"')
        if end < size:
            index = end
        elif (
            end - 1 > index
            and value[end - 1] == char
            and not (char == '"' and _quote_is_escaped(value, end - 1))
        ):
            index = end
        else:
            return char
    return None


def _closing_quote_end(line: str, start: int, quote: str) -> int | None:
    """
    The index just past the closing quote at or after start, or None.

    Scans for the pending quote char; a backslash escapes the next
    character inside double quotes, so an escaped quote does not end
    the value. In single quotes a backslash is literal, so the first
    quote found ends it.
    """
    index = start
    size = len(line)
    while index < size:
        char = line[index]
        if char == '\\' and quote == '"':
            index += 2
            continue
        if char == quote:
            return index + 1
        index += 1
    return None


def _attached_value_is_complete(value: str) -> bool:
    """
    Whether an option value is fully quoted and terminated.

    A value is complete when every character sits inside a quoted
    segment that closes inside the value. An unquoted character, or
    a quote that never closes, leaves the value incomplete, so a
    trailing continuation carries the rest of the value onto the
    next line instead of starting a fresh argument there. A
    complete value ends the option value: the next line starts a
    fresh argument (the pinned control: -e's|...|x|' followed by a
    file tail rewrites the file).
    """
    index = 0
    size = len(value)
    while index < size:
        char = value[index]
        if char not in ("'", '"'):
            return False
        end = _lex_quoted(value, index, char, char == '"')
        if end < size:
            index = end
        elif (
            end - 1 > index
            and value[end - 1] == char
            and not (char == '"' and _quote_is_escaped(value, end - 1))
        ):
            index = end
        else:
            return False
    return True


def _walk_sed_grep_args(
    line: str,
    tokens: list[_Token],
    index: int,
    state: _SedGrepWalkState,
    spans: list[tuple[int, int]],
) -> tuple[int, _SedGrepWalkState | None]:
    """
    Walk the arguments of one sed/grep invocation starting at tokens[index].

    Shielded spans are appended to spans. Returns the index to resume
    scanning at and the walk state, or None when the walk ended at a
    shell operator. A pending value is consumed before any operator
    check only when the operator is inside the value's still-open
    quote: the first token of the resumed line is the rest of the
    value even when it lexes as an operator, and a quoted one runs
    to its closing quote. An unquoted value ends at the operator —
    the operator is a real shell separator there — as does a value
    that was empty or missing, so the operator still ends the walk
    there. A lone trailing backslash token is the
    line-continuation marker, not an argument, so it never counts as a
    positional and never becomes a pattern value; a word ending in an
    attached continuation backslash carries continues instead, so a
    value-taking option with no attached value leaves its value to
    the next line instead of consuming the backslash.
    """
    kind = state.kind
    value_options = _SED_GREP_SHORT_VALUE_OPTIONS[kind]
    long_value_options = _SED_GREP_VALUE_OPTIONS[kind]
    i = index
    while i < len(tokens):
        token = tokens[i]
        start, end = token.start, token.end
        if token.kind == 'continuation':
            i += 1
            continue
        if (state.pending_pattern or state.pending_value) and (
            token.kind != 'operator' or state.pending_quote is not None
        ):
            # The value continues onto this line: the first token is
            # the rest of the value even when it lexes as an operator
            # — but only when the operator sits inside the value's
            # still-open quote. An unquoted value ends at the
            # operator, which is a real shell separator there: the
            # walk ends and the second invocation scans fresh,
            # instead of its words being read as this invocation's
            # arguments. A quoted value runs to its closing quote,
            # which may span several tokens, and stays pending when
            # the quote never closes on this line. An unquoted value
            # is just its first token.
            if state.pending_quote is None:
                remainder_end: int | None = end
            else:
                remainder_end = _closing_quote_end(line, start, state.pending_quote)
            keep_pending = False
            if remainder_end is None:
                # the quote never closes on this line: the whole rest
                # of the line is the value, and it stays pending
                remainder_end = len(line)
                keep_pending = True
            if state.pending_pattern:
                if state.pending_fragment:
                    # A mid-value fragment is not a script of its
                    # own: parsing it could read a command letter as
                    # a command (bar|... is a branch, not a regex),
                    # so shield it whole instead of splitting it.
                    spans.append((start, remainder_end))
                else:
                    _add_script_spans(line, start, remainder_end, kind, spans)
                state.seen_positional = True
            if keep_pending:
                i = len(tokens)
                continue
            # A token starting at the closing quote itself is not
            # part of the value — the quote only ends it — so for a
            # quoted value the bound is the quote, not past it: the
            # pattern's own opening quote starts its token there.
            if state.pending_quote is None:
                consume_before = remainder_end
            else:
                consume_before = remainder_end - 1
            state.pending_pattern = False
            state.pending_value = False
            state.pending_quote = None
            state.pending_fragment = False
            while i < len(tokens) and tokens[i].start < consume_before:
                i += 1
            continue
        if token.kind == 'operator':
            return i, None
        text = line[start:end]
        if not state.no_more_options and text == '--':
            state.no_more_options = True
            i += 1
            continue
        if not state.no_more_options and text.startswith('--'):
            opt, eq, _ = text[2:].partition('=')
            if opt in ('regexp', 'expression'):
                if eq:
                    value_start = start + 2 + len(opt) + 1
                    if value_start < end:
                        _add_script_spans(line, value_start, end, kind, spans)
                        if _token_continues(line, token) and not _attached_value_is_complete(
                            line[value_start:end]
                        ):
                            # the attached value is incomplete and
                            # continues: the rest of the pattern is
                            # the next line's first token
                            state.pending_pattern = True
                            state.pending_quote = _pending_quote(line[value_start:end])
                            state.pending_fragment = True
                    elif token.continues:
                        # the attached value is empty and continues:
                        # the value is the next line's first token
                        state.pending_pattern = True
                        state.pending_quote = None
                        state.pending_fragment = False
                    # else: an empty attached value (--regexp= with
                    # nothing after it) shields nothing
                else:
                    value_index = _value_token_index(tokens, i)
                    if value_index is not None:
                        value = tokens[value_index]
                        _add_script_spans(line, value.start, value.end, kind, spans)
                        if _token_continues(line, value) and not _attached_value_is_complete(
                            line[value.start : value.end]
                        ):
                            # the separate value is incomplete and
                            # continues: the rest of the pattern is
                            # the next line's first token
                            state.pending_pattern = True
                            state.pending_quote = _pending_quote(line[value.start : value.end])
                            state.pending_fragment = True
                        i = value_index
                    else:
                        state.pending_pattern = True
                        state.pending_quote = None
                        state.pending_fragment = False
                state.saw_script_option = True
                i += 1
                continue
            if opt in long_value_options:
                if opt == 'file':
                    state.saw_script_option = True
                if eq:
                    value_start = start + 2 + len(opt) + 1
                    if (
                        _token_continues(line, token)
                        and opt != 'file'
                        and (
                            value_start == end
                            or not _attached_value_is_complete(line[value_start:end])
                        )
                    ):
                        # the attached value is empty or incomplete
                        # and continues: the value is the next line's
                        # first token (a --file value needs no
                        # pending state: the program is already
                        # provided, so the next token is a file)
                        state.pending_value = True
                        state.pending_quote = _pending_quote(line[value_start:end])
                        state.pending_fragment = value_start < end
                else:
                    value_index = _value_token_index(tokens, i)
                    if value_index is not None:
                        value = tokens[value_index]
                        if (
                            opt != 'file'
                            and _token_continues(line, value)
                            and not _attached_value_is_complete(line[value.start : value.end])
                        ):
                            # the separate value is incomplete and
                            # continues: the rest of the value is the
                            # next line's first token
                            state.pending_value = True
                            state.pending_quote = _pending_quote(line[value.start : value.end])
                            state.pending_fragment = True
                        i = value_index
                    elif opt != 'file':
                        state.pending_value = True
                        state.pending_quote = None
                        state.pending_fragment = False
                i += 1
                continue
            # any other long option is a flag: it takes no separate
            # value, so the next token is processed on its own
            i += 1
            continue
        if not state.no_more_options and text.startswith('-') and len(text) > 1:
            j = 1
            consumed_next = False
            while j < len(text):
                char = text[j]
                if char in value_options:
                    if char == 'e':
                        if j + 1 < len(text):
                            _add_script_spans(line, start + j + 1, end, kind, spans)
                            if _token_continues(line, token) and not _attached_value_is_complete(
                                line[start + j + 1 : end]
                            ):
                                # the attached pattern is incomplete
                                # and continues: the rest is the next
                                # line's first token
                                state.pending_pattern = True
                                state.pending_quote = _pending_quote(line[start + j + 1 : end])
                                state.pending_fragment = True
                        else:
                            value_index = _value_token_index(tokens, i)
                            if value_index is not None:
                                value = tokens[value_index]
                                _add_script_spans(line, value.start, value.end, kind, spans)
                                if _token_continues(
                                    line, value
                                ) and not _attached_value_is_complete(
                                    line[value.start : value.end]
                                ):
                                    # the separate pattern value is
                                    # incomplete and continues: the
                                    # rest is the next line's first
                                    # token
                                    state.pending_pattern = True
                                    state.pending_quote = _pending_quote(
                                        line[value.start : value.end]
                                    )
                                    state.pending_fragment = True
                                consumed_next = True
                            else:
                                state.pending_pattern = True
                                state.pending_quote = None
                                state.pending_fragment = False
                        state.saw_script_option = True
                    else:
                        if char == 'f':
                            state.saw_script_option = True
                        if j + 1 >= len(text):
                            value_index = _value_token_index(tokens, i)
                            if value_index is not None:
                                value = tokens[value_index]
                                if (
                                    char != 'f'
                                    and _token_continues(line, value)
                                    and not _attached_value_is_complete(
                                        line[value.start : value.end]
                                    )
                                ):
                                    # the separate value is incomplete
                                    # and continues: the rest of the
                                    # value is the next line's first
                                    # token
                                    state.pending_value = True
                                    state.pending_quote = _pending_quote(
                                        line[value.start : value.end]
                                    )
                                    state.pending_fragment = True
                                consumed_next = True
                            elif char != 'f':
                                state.pending_value = True
                                state.pending_quote = None
                                state.pending_fragment = False
                        elif (
                            char != 'f'
                            and _token_continues(line, token)
                            and not _attached_value_is_complete(line[start + j + 1 : end])
                        ):
                            # the attached value is incomplete and
                            # continues: the rest of the value is the
                            # next line's first token
                            state.pending_value = True
                            state.pending_quote = _pending_quote(line[start + j + 1 : end])
                            state.pending_fragment = True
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


def _unquote_token(text: str, start: int, end: int) -> tuple[str, list[int]]:
    """
    Return the value of the shell word text[start:end] with its offset map.

    The value is the concatenation of the word's segments with the
    quote characters removed: a single-quoted segment contributes its
    content literally, a double-quoted one honours backslash escapes
    by yielding the escaped character for a double quote, a backslash,
    a backtick or a dollar and keeping the backslash literal before
    any other character, and an unquoted segment contributes its
    characters as they stand. The offset map holds, for each character
    of the value, its offset in text, so a span inside the value maps
    back to a span on the line. An unterminated quoted segment runs
    to the end of the word.
    """
    chars: list[str] = []
    offsets: list[int] = []
    i = start
    while i < end:
        char = text[i]
        if char == "'":
            i += 1
            while i < end and text[i] != "'":
                chars.append(text[i])
                offsets.append(i)
                i += 1
            i = min(i + 1, end)
        elif char == '"':
            i += 1
            while i < end and text[i] != '"':
                if text[i] == '\\' and i + 1 < end:
                    if text[i + 1] in '"\\`$':
                        # a backslash before ", \\, ` or $ escapes it:
                        # only the escaped character reaches the value
                        chars.append(text[i + 1])
                        offsets.append(i + 1)
                    else:
                        chars.append(text[i])
                        offsets.append(i)
                        chars.append(text[i + 1])
                        offsets.append(i + 1)
                    i += 2
                else:
                    chars.append(text[i])
                    offsets.append(i)
                    i += 1
            i = min(i + 1, end)
        else:
            chars.append(char)
            offsets.append(i)
            i += 1
    return ''.join(chars), offsets


def _scan_command_string(
    text: str, start: int, end: int, spans: list[tuple[int, int]], env_split: bool = False
) -> None:
    """
    Scan a -c / -S command string for sed/grep invocations.

    The string is the value of one shell word, so it is unquoted
    first and then scanned like a command line: a tool word in
    command position inside it has its pattern shielded, mapped
    back to line coordinates through the offset map. Only the
    hidden tool's pattern is shielded, so paths elsewhere on the
    line still rewrite (gh#557). An -S string splits the env way
    (env_split): whitespace, quotes and backslash escapes, so |, ;
    and & are literal characters inside a word, not operators.
    """
    script, offsets = _unquote_token(text, start, end)
    if not script:
        return
    tokens = _lex(script, _ENV_DIALECT if env_split else _SHELL_DIALECT)
    inner_spans: list[tuple[int, int]] = []
    _scan_segments(script, tokens, 0, True, inner_spans)
    for span_start, span_end in inner_spans:
        spans.append((offsets[span_start], offsets[span_end - 1] + 1))


def _is_empty_command_string(text: str, start: int, end: int) -> bool:
    """
    Whether the command string in text[start:end] holds no command.

    An -S string that unquotes to nothing (or only whitespace)
    produces no words, so env's command is the next token, not an
    argument of the string. A -c string that is empty still takes
    positional parameters after it, so this applies to -S only.
    """
    script, _ = _unquote_token(text, start, end)
    return not script.strip()


def _scan_getopt_args(
    text: str,
    tokens: list[_Token],
    index: int,
    is_env: bool,
    spans: list[tuple[int, int]],
    resume: _GetoptPending | None = None,
) -> tuple[int, bool, _GetoptPending | None]:
    """
    Scan the options of a shell or env invocation starting at tokens[index].

    The invocation's own word is tokens[index - 1]; its option
    tables come from the frozen spec for its kind (gh#557). A
    shell's -c is a flag, not a value-taking option: options may
    follow it, and the command string is the first operand left
    after the options are parsed, or the one after -- (bash -c -x
    "sed ...", bash -c -o pipefail "sed ...", sh -c -- "sed ...");
    -c with a value attached (bash -c"sed ...") is not valid and is
    not scanned. Env's -S takes a value instead, and a bare '-'
    implies -i. The string value is a command string: it is scanned
    for a hidden tool, and the tokens after it are positional
    parameters of the script (shell) or arguments of that command
    (env), not commands. A first non-option token is the script
    file (shell), or the command itself after any assignments
    (env); -- ends the options. Env assignments do not stop the
    option parse here: real GNU env stops at the first assignment,
    but the scanner keeps parsing so a -S after one is still
    inspected — the over-shielding only affects lines real env
    rejects. Returns the index to resume scanning at, whether the
    scan expects a command there, and a pending option value, if
    any. A value split across a continuation backslash is carried
    to the next line: the next line's first token is that value (or
    the -S command string), not a command; a continuation that falls
    between options, before any -c was seen, carries a
    resume-options state instead, so the next line resumes the
    option parse and the -c/-S string there is still scanned. A
    string or value that is missing outright, and options running to
    the end of the line without a continuation, resume expecting a
    command: a -c string split across a continuation backslash is
    not followed to the next line as the string — the string itself
    is not inspected there, though the next line is still scanned as
    its own line. A multi-line quoted string and ANSI-C quoting
    (bash -c $'sed ...') are not understood either, so a tool hidden
    in one is not inspected.
    """
    if resume is not None:
        spec = resume.spec
        saw_string = resume.saw_string
        token = tokens[index]
        if token.kind == 'continuation':
            # the line is itself just a continuation: the value is
            # still on the next line, so the pending state carries
            return index + 1, True, resume
        if resume.resume_options:
            # a continuation fell between options: resume the
            # option parse on this line, consuming nothing first
            i = index
        elif resume.is_string:
            _scan_command_string(text, token.start, token.end, spans, env_split=spec.is_env)
            if _is_empty_command_string(text, token.start, token.end):
                # an empty -S string holds no command: the next
                # token is env's command, not an argument
                return index + 1, True, None
            return index + 1, False, None
        else:
            # a plain value: consume it, then parse the remaining options
            if token.continues:
                # the value is on this line and a continuation
                # follows: the option parse resumes on the next line
                if saw_string:
                    return index + 1, True, None
                return (
                    index + 1,
                    True,
                    _GetoptPending(spec, saw_string, False, True),
                )
            i = index + 1
    elif is_env:
        spec = _ENV_SPEC
        saw_string = False
        i = index
    else:
        shell_word = tokens[index - 1]
        spec = _shell_spec(_shell_kind(text[shell_word.start : shell_word.end]))
        saw_string = False
        i = index
    while i < len(tokens):
        token = tokens[i]
        start, end = token.start, token.end
        if token.kind == 'operator':
            return i, True, None
        word = text[start:end]
        if token.kind == 'continuation':
            if saw_string:
                # the -c string is on the next line: it is not
                # followed there, so the invocation ends here
                return i + 1, True, None
            # a continuation between options: the invocation
            # continues on the next line, so the option parse
            # resumes there instead of ending here
            return (
                i + 1,
                True,
                _GetoptPending(spec, saw_string, False, True),
            )
        if word == '--':
            if saw_string:
                value_index = _value_token_index(tokens, i)
                if value_index is None:
                    return i + 1, True, None
                value = tokens[value_index]
                _scan_command_string(text, value.start, value.end, spans, env_split=spec.is_env)
                return value_index + 1, False, None
            return i + 1, spec.is_env, None
        if spec.is_env and word == '-':
            # a bare - implies -i: it is an option, not the command
            i += 1
            continue
        if word.startswith('--') and len(word) > 2:
            # an attached continuation is not part of the option
            # name: the lexer already excluded the backslash from
            # the word, so the name needs no stripping
            attached = token.continues
            body = word[2:]
            name, eq, _ = body.partition('=')
            # only env abbreviates long options (GNU getopt_long);
            # the shells match them exactly
            resolved = _resolve_long_option(
                name, spec.long_values, spec.long_flags, abbreviate=spec.is_env
            )
            if spec.string_long is not None and resolved == spec.string_long:
                if eq:
                    value_start = start + 2 + len(name) + 1
                    if value_start == end and token.continues:
                        # the string is the next line's first token
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, True),
                        )
                    _scan_command_string(text, value_start, end, spans, env_split=spec.is_env)
                    if _is_empty_command_string(text, value_start, end):
                        return i + 1, True, None
                    return i + 1, False, None
                value_index = _value_token_index(tokens, i)
                if value_index is None:
                    if attached:
                        # an attached continuation: the string is
                        # the next line's first token
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, True),
                        )
                    if _value_on_next_line(tokens, i):
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, True),
                        )
                    return i + 1, True, None
                value = tokens[value_index]
                _scan_command_string(text, value.start, value.end, spans, env_split=spec.is_env)
                if _is_empty_command_string(text, value.start, value.end):
                    return value_index + 1, True, None
                return value_index + 1, False, None
            if resolved in spec.long_values:
                if eq:
                    if token.continues and start + 2 + len(name) + 1 == end:
                        # the value is the next line's first token
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, False),
                        )
                    if token.continues:
                        # the value is on this line and a
                        # continuation follows: the option parse
                        # resumes on the next line
                        if saw_string:
                            return i + 1, True, None
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, False, True),
                        )
                    i += 1
                    continue
                value_index = _value_token_index(tokens, i)
                if value_index is None:
                    if attached:
                        # an attached continuation: the value is
                        # the next line's first token
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, False),
                        )
                    if _value_on_next_line(tokens, i):
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, False),
                        )
                    return i + 1, True, None
                value = tokens[value_index]
                if value.continues:
                    # the value is on this line and a continuation
                    # follows: the option parse resumes on the next line
                    if saw_string:
                        return i + 1, True, None
                    return (
                        i + 1,
                        True,
                        _GetoptPending(spec, saw_string, False, True),
                    )
                i = value_index + 1
                continue
            if attached:
                # a flag with an attached continuation: the option
                # parse resumes on the next line
                if saw_string:
                    return i + 1, True, None
                return (
                    i + 1,
                    True,
                    _GetoptPending(spec, saw_string, False, True),
                )
            i += 1
            continue
        # an option cluster: '-' (either) or '+' (a shell)
        if word.startswith('-') and len(word) > 1:
            values, sletter, sflag = spec.short_values, spec.string_letter, spec.string_is_flag
        elif spec.plus_values is not None and word.startswith('+') and len(word) > 1:
            values, sletter, sflag = spec.plus_values, None, False
        else:
            values = None
        if values is not None:
            j = 1
            while j < len(word):
                char = word[j]
                if char == 'b' and spec.shell_kind == 'zsh' and word[0] == '-':
                    # zsh -b ends option processing, like --: the
                    # next token is a positional parameter (the
                    # script file, or the command string if -c
                    # was seen)
                    if saw_string:
                        value_index = _value_token_index(tokens, i)
                        if value_index is None:
                            return i + 1, True, None
                        value = tokens[value_index]
                        _scan_command_string(
                            text, value.start, value.end, spans, env_split=spec.is_env
                        )
                        return value_index + 1, False, None
                    return i + 1, False, None
                if sletter is not None and char == sletter:
                    if sflag:
                        saw_string = True
                        j += 1
                        continue
                    if j + 1 < len(word):
                        _scan_command_string(text, start + j + 1, end, spans, env_split=spec.is_env)
                        if _is_empty_command_string(text, start + j + 1, end):
                            return i + 1, True, None
                        return i + 1, False, None
                    value_index = _value_token_index(tokens, i)
                    if value_index is None:
                        if token.continues:
                            # an attached continuation: the string is
                            # the next line's first token
                            return (
                                i + 1,
                                True,
                                _GetoptPending(spec, saw_string, True),
                            )
                        if _value_on_next_line(tokens, i):
                            return (
                                i + 1,
                                True,
                                _GetoptPending(spec, saw_string, True),
                            )
                        return i + 1, True, None
                    value = tokens[value_index]
                    _scan_command_string(text, value.start, value.end, spans, env_split=spec.is_env)
                    if _is_empty_command_string(text, value.start, value.end):
                        return value_index + 1, True, None
                    return value_index + 1, False, None
                if char in values:
                    # its value is the rest of the token, or the next one
                    if j + 1 < len(word):
                        if token.continues:
                            # the value is on this line and a
                            # continuation follows: the option parse
                            # resumes on the next line
                            if saw_string:
                                return i + 1, True, None
                            return (
                                i + 1,
                                True,
                                _GetoptPending(spec, saw_string, False, True),
                            )
                        break
                    value_index = _value_token_index(tokens, i)
                    if value_index is None:
                        if token.continues:
                            # an attached continuation: the value is
                            # the next line's first token
                            return (
                                i + 1,
                                True,
                                _GetoptPending(spec, saw_string, False),
                            )
                        if _value_on_next_line(tokens, i):
                            return (
                                i + 1,
                                True,
                                _GetoptPending(spec, saw_string, False),
                            )
                        return i + 1, True, None
                    value = tokens[value_index]
                    if value.continues:
                        # the value is on this line and a continuation
                        # follows: the option parse resumes on the next line
                        if saw_string:
                            return i + 1, True, None
                        return (
                            i + 1,
                            True,
                            _GetoptPending(spec, saw_string, False, True),
                        )
                    i = value_index
                    break
                j += 1
            else:
                if token.continues:
                    # an attached continuation after a flag-only
                    # cluster: the option parse resumes on the next
                    # line (gh#557)
                    if saw_string:
                        return i + 1, True, None
                    return (
                        i + 1,
                        True,
                        _GetoptPending(spec, saw_string, False, True),
                    )
                i += 1
                continue
            i += 1
            continue
        # a first non-option token
        if saw_string:
            _scan_command_string(text, start, end, spans, env_split=spec.is_env)
            return i + 1, False, None
        if spec.is_env:
            if _RE_ENV_ASSIGN.match(word) is not None:
                i += 1
                continue
            return i, True, None
        return i, False, None
    return i, True, None


def _is_find_command(word: str) -> bool:
    """Whether word invokes find: the bare name, or a path to it."""
    word = _strip_quotes(word)
    return word == 'find' or word.rsplit('/', 1)[-1] == 'find'


def _scan_segments(
    text: str,
    tokens: list[_Token],
    start: int,
    expect_command: bool,
    spans: list[tuple[int, int]],
    getopt_pending: _GetoptPending | None = None,
) -> tuple[_SedGrepWalkState | None, bool, _GetoptPending | None]:
    """
    Scan one command line's tokens for sed/grep invocations.

    A word in command position starts a scan: a tool name as an
    argument (cp sed, ln -s /usr/bin/sed) is a file, not a command.
    A tool word right after a bare wrapper word (sudo grep, xargs
    sed) is a command too; an option or other word between the
    wrapper and the tool leaves it an argument. A shell invocation
    is parsed for -c, and env for -S/--split-string: the command
    string after the option is scanned like a command line, so a
    tool hidden inside one has its pattern shielded (gh#557).
    find -exec runs the next word as a command, but only when a
    find command was seen in this segment. When getopt_pending
    holds an option value split across a continuation, the first
    token of this line is that value, not a command. Returns the
    walk still open at the end of the tokens (or None), whether
    the scan ended expecting a command, and a pending option
    value, if any. Spans are appended in text coordinates; a
    caller scanning a command string maps them through its offset
    table.
    """
    walk: _SedGrepWalkState | None = None
    seen_find = False
    index = start
    pending: _GetoptPending | None = None
    if getopt_pending is not None:
        # an option value split across a continuation: the first
        # token of this line is that value, not a command; an
        # operator there means the value never arrived
        if index < len(tokens) and tokens[index].kind != 'operator':
            index, expect_command, pending = _scan_getopt_args(
                text,
                tokens,
                index,
                getopt_pending.spec.is_env,
                spans,
                resume=getopt_pending,
            )
            if pending is not None:
                return None, expect_command, pending
    while index < len(tokens):
        token = tokens[index]
        start, end = token.start, token.end
        if token.kind == 'operator':
            expect_command = True
            seen_find = False
            index += 1
            continue
        word = text[start:end]
        if token.kind == 'continuation':
            # a lone trailing backslash is the continuation marker,
            # not a word: it leaves the scan where it was
            index += 1
            continue
        if word in ('-exec', '-execdir', '-ok', '-okdir'):
            # find -exec runs the next word as a command, but only
            # when a find command was seen in this segment
            if seen_find:
                expect_command = True
            index += 1
            continue
        if not expect_command:
            index += 1
            continue
        if word in ('{', '}'):
            # a brace group opens or closes a command list: the
            # next word is a command
            index += 1
            continue
        if _is_command_prefix(word):
            index += 1
            continue
        if word in _COMMAND_WRAPPERS:
            # a bare wrapper word runs the next word as a command:
            # the scan stays expecting one
            index += 1
            continue
        if _is_env_word(word):
            # env parses its own options: assignments and options
            # before the command, -S/--split-string holding a
            # command line of its own (gh#557)
            index, expect_command, pending = _scan_getopt_args(text, tokens, index + 1, True, spans)
            if pending is not None:
                return None, expect_command, pending
            seen_find = False
            continue
        if _shell_kind(word) is not None:
            # a shell parses its options for -c: the command string
            # after it is scanned like a command line (gh#557)
            index, expect_command, pending = _scan_getopt_args(
                text, tokens, index + 1, False, spans
            )
            if pending is not None:
                return None, expect_command, pending
            seen_find = False
            continue
        kind = _command_kind(word)
        if kind is None:
            seen_find = _is_find_command(word)
            expect_command = False
            index += 1
            continue
        index, walk = _walk_sed_grep_args(
            text, tokens, index + 1, _SedGrepWalkState(kind=kind), spans
        )
        seen_find = False
        expect_command = True
    return walk, expect_command, pending


def shield_sed_grep_patterns(
    line: str,
    shielded: list[str],
    carry: SedGrepCarry | None = None,
    *,
    marker: str = '\x00',
) -> tuple[str, SedGrepCarry | None]:
    """
    Replace the match-pattern arguments of sed/grep with placeholders.

    The placeholders are restored by the caller with _RE_SHIELDED
    (or the caller's own marker pattern when marker is given); only
    the pattern arguments are shielded, so paths elsewhere on the line
    are still rewritten. A command name inside a shielded
    pattern is never scanned: the pattern token is consumed by the
    argument walk, so the scan never re-enters it. Only a word in
    command position starts a scan: a tool name as an argument (cp
    sed, ln -s /usr/bin/sed) is a file, not a command. A tool word
    right after a bare wrapper word (sudo grep, xargs sed) is a
    command too, so its pattern is shielded; an option or other
    word between the wrapper and the tool leaves it an argument.
    A shell invocation is parsed for -c, and env for
    -S/--split-string: the command string after the option is
    scanned like a command line, so a tool hidden inside one has
    its pattern shielded while paths elsewhere on the line still
    rewrite (gh#557).
    When carry holds the argument walk of an invocation
    continued from the previous line, the walk resumes with it.
    When carry holds how the previous line ended outside an
    invocation, the line starts there: expecting a command, or in
    arguments. When carry holds an option value split across the
    continuation, the line's first token is that value, not a
    command. The return is the carry for the next line: a walk
    still open, a pending option value, or how the line ended.
    """
    spans: list[tuple[int, int]] = []
    tokens = _lex(line, _SHELL_DIALECT)
    if not tokens:
        # a blank line ends the command: the carried state is dropped
        return line, None
    walk: _SedGrepWalkState | None = None
    index = 0
    if carry is not None and carry.walk is not None:
        index, walk = _walk_sed_grep_args(line, tokens, 0, carry.walk, spans)
    expect_command = True
    if carry is not None and carry.walk is None and carry.start == 'arguments':
        expect_command = False
    pending: _GetoptPending | None = None
    if walk is None:
        # a resumed walk that ran to the end of the line leaves
        # nothing to scan; the walk stays open for the next line
        getopt_pending = carry.getopt_pending if carry is not None else None
        walk, expect_command, pending = _scan_segments(
            line, tokens, index, expect_command, spans, getopt_pending
        )
    if walk is not None:
        carry_out = SedGrepCarry(walk=walk)
    elif pending is not None:
        carry_out = SedGrepCarry(getopt_pending=pending)
    elif expect_command:
        carry_out = SedGrepCarry(start='command')
    else:
        carry_out = SedGrepCarry(start='arguments')
    for start, end in reversed(spans):
        shielded.append(line[start:end])
        line = line[:start] + f'{marker}{len(shielded) - 1}{marker}' + line[end:]
    return line, carry_out
