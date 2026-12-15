# vim: set ts=4 sw=4 et: coding=UTF-8
import re
from collections.abc import Callable
from typing import IO, Any

from .rpmhelpers import iter_brace_depths, trailing_comment_start
from .rpmregexp import Regexp
from .rpmshellscan import SedGrepCarry, _lex_quoted, shield_sed_grep_patterns

# Short utilities and what they expand to; the bare names map to
# themselves, the operation only strips the macro wrapper.
_UTIL_REPLACEMENTS: dict[str, str] = {
    **{
        name: name
        for name in (
            'aclocal',
            'ar',
            'as',
            'autoconf',
            'autoheader',
            'automake',
            'bzip2',
            'cat',
            'chgrp',
            'chmod',
            'chown',
            'cp',
            'cpio',
            'file',
            'gpg',
            'grep',
            'gzip',
            'id',
            'install',
            'ld',
            'libtoolize',
            'make',
            'mkdir',
            'mv',
            'nm',
            'objcopy',
            'objdump',
            'patch',
            'perl',
            'python',
            'python2',
            'python3',
            'pypy3',
            'ranlib',
            'restorecon',
            'rm',
            'rsh',
            'sed',
            'semodule',
            'ssh',
            'strip',
            'tar',
            'unzip',
            'xz',
        )
    },
    'id_u': 'id -u',
    'ln_s': 'ln -s',
    'lzma': 'xz --format=lzma',
    'mkdir_p': 'mkdir -p',
    'awk': 'gawk',
    'cc': 'gcc',
    'cpp': 'gcc -E',
    'cxx': 'g++',
    'remsh': 'rsh',
}
# one scan instead of one re.sub per utility per line; longest first so
# the timing favors the match mix, correctness does not depend on order
# (the closing brace and word boundary already disambiguate prefixes)
_UTIL_ALT = '|'.join(sorted(_UTIL_REPLACEMENTS, key=len, reverse=True))
# after '#!' the macro is a shebang, which needs the absolute path it expands to
_RE_UTILS_BRACED = re.compile(r'(?<!#!)(?<!#! )(?<!%)%\{__(?P<name>' + _UTIL_ALT + r')\}')
_RE_UTILS_BOTH = re.compile(
    r'(?<!#!)(?<!#! )(?<!%)%(?:\{(?P<b1>__(?:'
    + _UTIL_ALT
    + r'))\}|(?P<b2>__(?:'
    + _UTIL_ALT
    + r'))\b)'
)


# the openers of a lua macro body; the body is lua program text.
# rpm dispatches the braced %{lua: ... } form (whitespace may precede
# the colon) and the space form %lua <args>, whose arguments run to
# the end of the line. An opener directly behind a %% pair is literal
# text, the pair being an escaped percent.
_RE_LUA_OPENER = re.compile(r'(?<!%)%\{lua\s*:|(?<!%)%lua(?=\s)')

# placeholders swapped in for shielded braced macro uses by
# Section.embrace_macros; the index refers to that call's shield list
_RE_SHIELDED = re.compile(r'\x00(\d+)\x00')
# placeholders swapped in for shielded sed/grep match patterns by
# Section._complete_cleanup; the index refers to that call's shield list
_RE_SHIELDED_LINE = re.compile(r'\x01(\d+)\x01')

# a bare %cargo_build / %cargo_test followed by arguments on the line.
# Both macros are defined with an empty parameter list and a body ending
# in %* (openSUSE cargo-packaging macros.cargo), so rpm parses the tokens
# behind the bare use as the macro's options and dies on the first dash
# ('Unknown option - in cargo_build()'); the braced use takes no
# arguments, so its tokens stay on the command line instead. The
# separator form is the fix: rpm stops the option parsing at the -- and
# the rest becomes the positional arguments the body appends (gh#540).
# A use already carrying the standalone -- separator is left alone, and
# so is a use with no arguments behind it. Only these two macros are
# covered: siblings like %cargo_install take real options (-p), so their
# bare arguments must not gain a separator.
_RE_BARE_CARGO_ARGS = re.compile(r'(?<!%)%(cargo_build|cargo_test)(?=\s+(?!--(?:\s|$))\S)')

# the quoted-string alternative every format regex below shares: a
# double-quoted string with backslash escapes, or a single-quoted string
# (a backslash there is literal text). The unquoted tails stay per regex;
# they differ deliberately (the date outside form allows a leading %).
_QUOTED_STRING = r'"(?:[^"\\]|\\.)*"|\'[^\']*\''
# the same, with the + inside the quotes (the date '+FORMAT' form)
_QUOTED_PLUS_STRING = r'"\+(?:[^"\\]|\\.)*"|\'\+[^\']*\''


# the program argument of awk(1) (gawk, mawk); its %-forms (regex
# literals matching spec text like %lang(...), printf formats,
# strftime formats) belong to awk, not to rpm (gh#524). The 'option'
# group is the awk command plus its options (and -v assignments);
# only the 'program' group is shielded, so macros elsewhere on the
# line are still braced. The option repetition is possessive: the
# token alternatives overlap (a '-v' assignment also matches the
# short-option form), so a backtracking repetition re-partitions the
# options exponentially on a long option list; once the options are
# consumed the program either follows or there is no match. An option
# value may be quoted, like the -v branch's, or a bare word; the awk
# command itself may be spelled as the %{__awk} macro.
_RE_AWK_PROGRAM = re.compile(
    r'(?P<option>(?:(?<![\w-])(?:g?awk|mawk)\b|%\{__(?:g?awk|mawk)\}|%__(?:g?awk|mawk)\b)'
    r'(?:\s+(?:-v\s*\w+=(?:' + _QUOTED_STRING + r'|[^\s\"\']+)'
    r'|--[\w-]+(?:=(?:'
    + _QUOTED_STRING
    + r'|[^\s\"\']+)|\s+(?:'
    + _QUOTED_STRING
    + r'|[^\s\"\']+))?'
    r'|-[a-zA-Z](?:(?:'
    + _QUOTED_STRING
    + r'|[^\s\"\']+)|\s+(?:'
    + _QUOTED_STRING
    + r'|[^\s\"\']+))?'
    r'))*+\s*)'
    r'(?P<program>' + _QUOTED_STRING + r')'
)

# the format string of a find/stat -printf/-fprintf/--printf option; its
# %-directives (%f, %p, ...) belong to the tool, not to rpm, so the
# brace-the-macros pass in Section.embrace_macros must leave them alone
# (gh#522). The 'option' group is the option plus its separator (and
# -fprintf's file argument); only the 'format' group is shielded, so
# macros elsewhere on the line are still braced. The format may also be
# unquoted (-printf %p, --printf=%a): the unquoted alternative runs to
# the next shell separator, like _RE_SHELL_PRINTF_FORMAT's.
_RE_PRINTF_FORMAT = re.compile(
    r'(?<![\w-])(?P<option>-fprintf\s+\S+\s+|(?:-printf|--printf)(?:\s+|=)\s*)'
    r'(?P<format>' + _QUOTED_STRING + r'|[^\s"\';&|]+)'
)

# the format string of a printf/sprintf call (shell builtin, /usr/bin/printf,
# perl/ruby printf/sprintf, and awk printf/sprintf inside the program); its
# %-directives (%s, %d, ...) belong to the tool, not to rpm (gh#522). The
# 'option' group is the command plus its separator (and printf's -- or -v
# option, perl's filehandle, and perl/ruby's opening paren); only the
# 'format' group is shielded, so macros elsewhere on the line are still
# braced.
_RE_SHELL_PRINTF_FORMAT = re.compile(
    r'(?P<option>(?<![\w-])(?:s?printf)\s*\(?\s*'
    r'(?:--\s+|-v\s+\S+\s+|(?:[A-Z][A-Z0-9_]*|\$\w+|\{[^{}\s]+\})\s+)?)'
    r'(?P<format>' + _QUOTED_STRING + r'|[^\s"\';&|]+)'
)

# the format argument of date(1). Its %-directives (%Y, %m, %d, %s, ...)
# are strftime directives, not rpm macros (gh#522). The argument takes two
# shapes: '+FORMAT' (the + outside the quotes, or the format unquoted)
# and '"+FORMAT"' / ''+FORMAT'' (the + inside the quotes). The inside
# form is matched first, so the whole quoted string is shielded as one
# unit; the outside form then only sees a + followed by a quoted or
# unquoted format.
_RE_DATE_FORMAT_INSIDE = re.compile(r'(?P<option>)(?<!\\)(?P<format>' + _QUOTED_PLUS_STRING + r')')
_RE_DATE_FORMAT_OUTSIDE = re.compile(
    r'(?P<option>\+\s*)(?P<format>' + _QUOTED_STRING + r'|%[^\s"\';&|]+)'
)

# the format argument of stat(1) -c/--format (its --printf is covered by
# _RE_PRINTF_FORMAT above); its %-directives (%n, %s, %a, %Y, ...) belong
# to stat, not to rpm (gh#522). The 'option' group is the stat command
# plus any short options and the -c/--format option itself. The format
# may be attached to the short -c with no separator (-c%a), as getopt
# allows; --format still needs = or a space.
_RE_STAT_FORMAT = re.compile(
    r'(?P<option>(?<![\w-])stat\b(?:\s+-[a-zA-Z])*?\s*(?:-c\s*|--format(?:=|\s+)))'
    r'(?P<format>' + _QUOTED_STRING + r'|[^\s"\';&|]+)'
)

# the format argument of git log/show/for-each-ref --format/--pretty (and
# --date=format:); its %-placeholders (%H, %h, %s, %an, %cd, ...) belong
# to git, not to rpm (gh#522). The 'option' group is the option plus its
# separator (and the optional 'format:' prefix).
_RE_GIT_FORMAT = re.compile(
    r'(?P<option>--(?:format|pretty|date)(?:=|\s+)(?:format:)?)'
    r'(?P<format>' + _QUOTED_STRING + r'|[^\s"\';&|]+)'
)

# the date and git words a format shield must follow to count as that command's
# format; --date, update, github and SOURCE_DATE_EPOCH are not the words
_RE_DATE_COMMAND = re.compile(r'(?<![\w-])date\b')
_RE_GIT_COMMAND = re.compile(r'(?<![\w-])git\b')

# the opener of a heredoc whose delimiter is quoted ('EOF', "EOF" or
# \EOF); the shell does not expand anything in such a heredoc body,
# unlike an unquoted heredoc
_RE_QUOTED_HEREDOC = re.compile(r"<<-?\s*(?:'([^'\s]+)'|\"([^\"\s]+)\"|\\([^\s;&|]+))")

# a lone '=' that assigns, not one inside '==', '!=', '>=' or '<='
_RE_ASSIGNMENT_EQ = re.compile(r'(?<![=!<>])=(?!=)')


def _quoted_spans(line: str) -> list[tuple[int, int]]:
    """
    The (start, end) spans of the quoted strings on a line.

    One quoted-string grammar for the section module: a double-quoted
    string with backslash escapes, or a single-quoted string with none,
    jumped over whole with the lexer's quoted-span rule; an unterminated
    string runs to the end of the line.
    """
    spans: list[tuple[int, int]] = []
    index = 0
    size = len(line)
    while index < size:
        char = line[index]
        if char in ('"', "'"):
            end = _lex_quoted(line, index, char, char == '"')
            spans.append((index, end))
            index = end
        else:
            index += 1
    return spans


def _split_quoted_parts(line: str) -> list[str]:
    """
    Split a line into alternating unquoted and quoted spans.

    The same split re.split with a quoted-span group produces: the quoted
    spans sit at the odd positions, the unquoted spans at the even ones,
    so callers can rewrite one kind and leave the other alone.
    """
    parts: list[str] = []
    pos = 0
    for start, end in _quoted_spans(line):
        parts.append(line[pos:start])
        parts.append(line[start:end])
        pos = end
    parts.append(line[pos:])
    return parts


def _lua_body_prefix(text: str, depth: int) -> tuple[str, str, int]:
    """
    Split off the part of a text that belongs to an open lua body.

    Depth is the %{ brace depth the body stands at before the text;
    counting is lua-aware, so a brace inside a quoted lua string is
    string content, not a brace (the same walk open_macro_bodies
    reads, with quotes on). Returns the lua part, the remaining spec
    text and the depth after the text.
    """
    braces = depth
    opened = depth > 0
    for index, new_braces, _parens in iter_brace_depths(text, braces, 0, lua=True):
        if new_braces > braces:
            opened = True
        braces = new_braces
        if braces == 0 and opened:
            return text[: index + 1], text[index + 1 :], 0
    return text, '', braces


def _replace_utils_braced(match: re.Match[str], defined_macros: set[str]) -> str:
    """Expand one %{__name} match unless the spec defines the macro itself."""
    short = match.group('name')
    if '__' + short in defined_macros:
        return match.group(0)
    return _UTIL_REPLACEMENTS[short]


def _replace_utils_both(match: re.Match[str], defined_macros: set[str]) -> str:
    """Expand one %{__name} or %__name match unless the spec defines it."""
    token = match.group('b1') if match.group('b1') is not None else match.group('b2')
    short = token[2:]
    if '__' + short in defined_macros:
        return match.group(0)
    return _UTIL_REPLACEMENTS[short]


class Section:
    """
    Basic object for parsing each section of spec file.

    It stores the lines in a list and remembers content of
    previous line at hand.
    The unbrace_keywords content is passed from creating
    object to reduce calculation price.
    Various functions do replacement of common typos to
    unify all the content.

    Attributes:
        lines: A list of all lines of the section.
        previous_line: A string that represents the previous line.
        spec: A string with the path to the processed specfile.
        minimal: A flag indicating whether we run in minimal mode (no intrusive operations).
        no_curlification: A flag indicating whether we want to convert variables to curly brackets.
        reg: A Regexp object that holds all regexps that will be used in spec-cleaner.
        defined_macros: A set of the macro names the specfile defines with %define or %global.
        condition: A flag representing if we are in the conditional or not.
        _condition_counter: An int for counting in how many (nested) condition we currently are.
        _lua_depth: An int holding the %{ brace depth of a lua macro body left open by previous lines.
        _sed_grep_carry: A SedGrepCarry holding the sed/grep scan state
                         left open by a continuation line, or None: an
                         argument walk still open, or how the line ended
                         outside an invocation — expecting a command, or
                         in arguments.
        shell_section: A flag indicating whether the section body is a shell script.
        headless: A flag set when the body resumes after a conditional end, without its header.
    """

    shell_section: bool = False
    headless: bool = False

    def __init__(self, options: dict[str, Any]) -> None:
        """Initialize variables."""
        self.lines: list[str] = []
        self.previous_line: str | None = None
        self.spec: str = options['specfile']
        self.minimal: bool = options['minimal']
        self.no_curlification: bool = options['no_curlification']
        self.reg: Regexp = options['reg']
        self.defined_macros: set[str] = options['defined_macros']
        # Are we inside of conditional or not
        self.condition: bool = False
        self._condition_counter: int = 0
        # %{ brace depth of a lua macro body left open by previous lines
        self._lua_depth: int = 0
        # sed/grep scan state left open by a line ending in a
        # continuation backslash, or None when nothing continues
        self._sed_grep_carry: SedGrepCarry | None = None
        # delimiter of a quoted heredoc body left open by previous lines,
        # or None when not inside one
        self._quoted_heredoc: str | None = None
        # whether this section has assigned to RPM_OPT_FLAGS, making the
        # variable spec-managed (see replace_optflags)
        self._rpm_opt_flags_assigned: bool = False

    @staticmethod
    def _strip_trailing_comment(value: str) -> str:
        """
        The value without its trailing comment.

        A `#` (or `%dnl`) only starts a comment outside every `%{...}`
        and `%(...)` body; inside a macro body it is body text. A `#`
        inside single or double quotes is string text, not a comment.
        """
        start = trailing_comment_start(value)
        return value if start < 0 else value[:start].rstrip()

    @staticmethod
    def _has_path_token(value: str) -> bool:
        """
        Whether the dependency value names an absolute file path.

        A token starting with '/' is a file path, alone or among package
        names, also right after '(' in a rich dependency such as
        (/usr/bin/foo or bar), or after the colon of a conditional macro
        such as %{?with_foo:/usr/bin/foo}.
        """
        return bool(re.search(r'(?:^|[\s,(:])/', value))

    def _path_buildrequires_value(self, line: str) -> str | None:
        """
        The dependency value of a BuildRequires tag on the line, or None.

        The tag may sit inside a one-line conditional
        (%{?with_foo:BuildRequires: /usr/bin/foo}), an abbreviated %if
        block whose value is still a BuildRequires. A dep pragma
        (#!BuildRequires:) carries the same file dependency, inside a
        one-line conditional too (%{?with_foo:#!BuildRequires: /usr/bin/foo}).
        """
        match = self.reg.re_buildrequires.match(line)
        if match:
            return match.group(2)
        cond = self.reg.re_onelinecond_dep.match(line)
        if cond:
            # the matched prefix ends at the tag colon
            if self.reg.re_buildrequires_tag_end.search(cond.group(0)):
                return line[cond.end() :]
        pragma_cond = self.reg.re_onelinecond_buildrequires_pragma.match(line)
        if pragma_cond:
            return pragma_cond.group(1)
        return None

    def _is_path_buildrequires(self, line: str) -> bool:
        """
        Whether the line is a BuildRequires tag naming an absolute file path.

        The OBS scheduler records BuildRequires unexpanded, so a macroised
        file dependency (%{_bindir}/zcat) matches nothing and the build goes
        unresolvable; the literal path resolves because the provider ships
        the file. Only BuildRequires goes through that lookup, so a macroised
        path in Requires is harmless (rpm expands it at build/install time).
        A `/` in a trailing comment does not count: the comment is not
        part of the dependency.
        """
        value = self._path_buildrequires_value(self._strip_trailing_comment(line.lstrip()))
        return value is not None and self._has_path_token(value)

    def _complete_cleanup(self, line: str) -> str:
        """
        Call all the cleanups in proper order.

        Therefore it can be called beforehand if we override add phase and want to do
        our replaces after cleanup.

        Args:
            line: A string representing a line to process.

        Returns:
            The cleaned line.
        """
        line = line.rstrip()
        # remove nbsp for normal spaces
        line = line.replace('\xa0', ' ')

        if not line.startswith('#'):
            # the sed/grep shield is a line annotation: the pattern spans
            # are computed once, before any pass rewrites the line, and
            # restored after the last pass, so no pass rewrites pattern
            # text (a macro-spelled tool name inside a pattern used to
            # be expanded by replace_utils)
            shielded: list[str] = []
            line = self._shield_line(line, shielded, marker='\x01')
            is_python_module = self.reg.re_python_module.match(line)
            if (
                not self.minimal
                and not self.no_curlification
                # Do not embrace macros inside python_module
                # gh#rpm-software-management/spec-cleaner#321
                and not is_python_module
            ):
                line = self.embrace_macros_outside_lua(line)
            line = self.replace_buildroot(line)
            line = self.replace_optflags(line)
            if not self.minimal:
                if self._is_path_buildrequires(line):
                    # The value names a file path that must stay literal,
                    # but a trailing comment is not part of the dependency:
                    # macroise the paths in it as usual. The separator
                    # between code and comment is kept verbatim.
                    code = self._strip_trailing_comment(line)
                    rest = line[len(code) :]
                    if rest.strip():
                        stripped = rest.lstrip()
                        sep = rest[: len(rest) - len(stripped)]
                        line = f'{code}{sep}{self.replace_known_dirs(stripped)}'
                else:
                    line = self._rewrite_known_dirs(line)
            line = self.replace_utils(line)
            line = self.replace_buildservice(line)
            if not self.minimal:
                line = self.replace_preamble_macros(line)
            line = self.replace_python_expand(line)
            if shielded:
                line = _RE_SHIELDED_LINE.sub(lambda match: shielded[int(match.group(1))], line)

        return line

    def _check_conditions(self, line: str) -> None:
        """
        Set 'condition' member to True if we are in condition that is contained (False otherwise).

        Also adjusts '_condition_counter' member according to the fact whether we enter or leave the condition.

        Args:
            line: A string representing a line to process.
        """
        if self.reg.re_if.match(line) or self.reg.re_codeblock.match(line):
            self._condition_counter += 1
        if self.reg.re_endif.match(line) or self.reg.re_endcodeblock.match(line):
            self._condition_counter -= 1

        if self._condition_counter > 0:
            self.condition = True
        else:
            self.condition = False

    def add(self, line: str) -> None:
        """
        Run the cleanup of the line and add the line to the list of lines.

        Args:
            line: A string representing a line to process.
        """
        self.add_cleaned(self._complete_cleanup(line))

    def add_cleaned(self, line: str) -> None:
        """
        Add the line to the list of lines without cleaning it again.

        For subclasses whose own transforms cannot re-dirty the line,
        so the second _complete_cleanup would be a no-op.

        Args:
            line: A string that already went through _complete_cleanup.
        """
        # conditions detect
        self._check_conditions(line)

        # append to the file
        self.lines.append(line)
        self.previous_line = line

    def output(self, fout: IO[str], newline: bool = True, new_class_name: str = '') -> None:
        """
        Manage printing of the section.

        Always append one empty line at the end if it is not present and a changelog is a trailing part of our spec
        so do not put nothing bellow. Also if we are jumping away just after writing one macroed line.

        Args:
            fout: A file object representing the output file.
            newline: A flag indicating whether we want to add a newline.
            new_class_name: A string with the Section name.
        """
        # we don't want to create new line
        if newline and len(self.lines) >= 1:
            if (
                self.lines[-1] != ''
                and self.lines[-1] != '%changelog'
                and not self.lines[-1].startswith('%if')
                and not self.lines[-1].startswith('%pre')
                and not self.lines[-1].startswith('%post')
                and not self.lines[-1].endswith('\\')
            ):
                self.lines.append('')
            if new_class_name != 'RpmScriptlets' and (
                self.lines[-1].startswith('%pre') or self.lines[-1].startswith('%post')
            ):
                self.lines.append('')
            # remove the newlines around ifs if they are not wanted
            if len(self.lines) >= 2:
                if self.lines[-1] == '' and (
                    self.lines[-2].startswith('%if') or self.lines[-2].startswith('%else')
                ):
                    self.lines.pop()

        for line in self.lines:
            fout.write(line + '\n')

    @staticmethod
    def strip_useless_spaces(line: str) -> str:
        """
        Remove useless multiple spaces in some areas.

        It can't be called everywhere so we have to call it in
        children classes where fit.

        Args:
            line: A string representing a line to process.

        Returns:
            The line without useless spaces.
        """
        return ' '.join(line.split())

    def embrace_macros_outside_lua(self, line: str) -> str:
        """
        Add {} around macros on a line, leaving lua macro bodies untouched.

        A lua body is lua program text, not spec syntax: its %-forms
        are lua string content (printf placeholders, literal text), so
        bracing them changes what the script does. The braced form's
        body may continue on the following lines until its brace
        closes; the space form's arguments run to the end of the line.
        A body left open continues on the following lines; that state
        is kept on the section, the same way rpm joins the lines of a
        body. An opener inside a comment opens nothing: the search
        covers only the text before the comment boundary, as found by
        the shared trailing_comment_start, the same part embrace_macros
        works on.

        Args:
            line: A string representing a line to process.

        Returns:
            The line with curlified macros outside of lua bodies.
        """
        comment = trailing_comment_start(line)
        head = line if comment < 0 else line[:comment]
        if self._lua_depth == 0 and not _RE_LUA_OPENER.search(head):
            return self.embrace_macros(line)

        parts: list[str] = []
        rest = line
        while rest:
            if self._lua_depth:
                lua, rest, self._lua_depth = _lua_body_prefix(rest, self._lua_depth)
                parts.append(lua)
            else:
                comment = trailing_comment_start(rest)
                opener = _RE_LUA_OPENER.search(rest if comment < 0 else rest[:comment])
                if opener is None:
                    parts.append(self.embrace_macros(rest))
                    rest = ''
                elif opener.group(0).startswith('%{'):
                    parts.append(self.embrace_macros(rest[: opener.start()]))
                    lua, rest, self._lua_depth = _lua_body_prefix(rest[opener.start() :], 0)
                    parts.append(lua)
                else:
                    # the space form: the arguments are lua text to the
                    # end of the line; feed them through the body
                    # accounting in slices, as a %{...} the arguments
                    # close does not end them, and one they leave open
                    # keeps the following lines shielded as well
                    parts.append(self.embrace_macros(rest[: opener.start()]))
                    args = rest[opener.start() :]
                    rest = ''
                    while args:
                        lua, args, self._lua_depth = _lua_body_prefix(args, self._lua_depth)
                        parts.append(lua)
        return ''.join(parts)

    def embrace_macros(self, line: str) -> str:
        """
        Add {} around known macros that have no arguments and are not on whitelist.

        Whitelist is passed from caller object.

        Args:
            line: A string representing a line to process.

        Returns:
            The line with curlified macros.
        """
        # I don't think that this can be done within one regexp replacement
        # if you have idea, send me a patch :)

        # without a macro opener both substitutions below are no-ops and
        # the split/join round-trips, so skip the whole dance
        if '%' not in line:
            return line

        # shielded text is swapped for placeholders and restored at the end
        shielded: list[str] = []

        def shield(match: re.Match[str]) -> str:
            shielded.append(match.group(0))
            return f'\x00{len(shielded) - 1}\x00'

        def shield_awk_program(match: re.Match[str]) -> str:
            shielded.append(match.group('program'))
            return match.group('option') + f'\x00{len(shielded) - 1}\x00'

        def shield_printf_format(match: re.Match[str]) -> str:
            shielded.append(match.group('format'))
            return match.group('option') + f'\x00{len(shielded) - 1}\x00'

        def shield_printf_format_after(
            command: re.Match[str],
        ) -> Callable[[re.Match[str]], str]:
            def callback(match: re.Match[str]) -> str:
                if match.start() < command.end():
                    return match.group(0)
                return shield_printf_format(match)

            return callback

        # The %-forms in these tool arguments belong to the tool, not to rpm.
        # They are shielded on the whole line, before the comment split, as
        # a '#' inside a format is not a comment, and before the
        # braced-argument-macro shield below, so the shields do not nest.
        # Only the program or format is shielded, macros elsewhere on the
        # line are still braced.
        # awk (gh#524) goes first so a printf inside its program is shielded with it
        if 'awk' in line:
            line = _RE_AWK_PROGRAM.sub(shield_awk_program, line)
        # find/stat -printf (gh#522)
        if '-printf' in line or '-fprintf' in line:
            line = _RE_PRINTF_FORMAT.sub(shield_printf_format, line)
        # date '+FORMAT' inside quotes goes first so a quoted string is shielded as one
        # unit; printf goes before the unquoted '+FORMAT' so a '+' in its format is not split
        if 'date' in line and (date := _RE_DATE_COMMAND.search(line)):
            line = _RE_DATE_FORMAT_INSIDE.sub(shield_printf_format_after(date), line)
        if 'printf' in line:
            line = _RE_SHELL_PRINTF_FORMAT.sub(shield_printf_format, line)
        if 'date' in line and (date := _RE_DATE_COMMAND.search(line)):
            line = _RE_DATE_FORMAT_OUTSIDE.sub(shield_printf_format_after(date), line)
        if 'stat' in line:
            line = _RE_STAT_FORMAT.sub(shield_printf_format, line)
        if 'git' in line and (git := _RE_GIT_COMMAND.search(line)):
            line = _RE_GIT_FORMAT.sub(shield_printf_format_after(git), line)

        # work only with non-commented part: the comment starts where
        # the shared finder says, so a # inside quotes or a macro body
        # does not cut the bracing off
        comment = trailing_comment_start(line)
        head = line if comment < 0 else line[:comment]
        tail = '' if comment < 0 else line[comment:]

        # Shield braced uses of argument-taking macros whose following
        # tokens are not their arguments: unbraced, rpm would take the
        # rest of the line as the invocation's argument string, so the
        # braces are what keeps the tokens in the surrounding grammar
        # (a dependency's version relation, a %files option, plain
        # prose, options for the command the macro runs as in
        # '%{cargo_build} --locked'). Uses that were unbraced in the
        # input are not shielded, so the space form of an invocation
        # keeps its form.
        if (
            self.reg.argument_macros.present_in(head, keep_braces=True)
            and self.reg.re_braced_argument_macro is not None
        ):
            head = self.reg.re_braced_argument_macro.sub(shield, head)

        # so, for now, put braces around everything, what looks like macro,
        previous = head

        while True:
            head = self.reg.re_macro.sub(r'\1%{\3}\4', head)
            if head == previous:
                break
            else:
                previous = head

        # and replace back known keywords to braceless state again
        head = self.reg.re_unbrace_keywords.sub(r'%\1', head)
        # a bare cargo build/test use with arguments behind it is broken
        # rpm: the tokens are parsed as the macro's options, so give them
        # the -- separator the braced use does not need (gh#540)
        if '%cargo_' in head:
            head = _RE_BARE_CARGO_ARGS.sub(r'%\1 --', head)
        # re-create the line back
        result = head + tail
        # a shield may wrap text holding an earlier placeholder; each pass unwraps one level
        for _ in range(len(shielded)):
            restored = _RE_SHIELDED.sub(lambda match: shielded[int(match.group(1))], result)
            if restored == result:
                break
            result = restored
        return result

    def replace_buildroot(self, line: str) -> str:
        """
        Replace RPM_BUILD_ROOT for buildroot.

        Args:
            line: A string representing a line to process.

        Returns:
            The processed line.
        """
        line = self.reg.re_rpmbuildroot.sub(r'%{buildroot}\2', line)
        line = self.reg.re_rpmbuildroot_quotes.sub(r'%{buildroot}', line)
        return line

    def replace_optflags(self, line: str) -> str:
        """
        Replace RPM_OPT_FLAGS for %{optflags}.

        Except where the section assigns to RPM_OPT_FLAGS itself: then
        the variable is spec-managed and its references are left alone,
        so a filtering chain keeps reading the filtered value.

        Args:
            line: A string representing a line to process.

        Returns:
            The processed line.
        """
        # a quoted heredoc delimiter suppresses expansion in its body,
        # so $RPM_OPT_FLAGS there is literal text; track the body even
        # on lines without the variable, as the delimiter line has none
        if self._quoted_heredoc is not None:
            if line.strip() == self._quoted_heredoc:
                self._quoted_heredoc = None
            return line
        # a quoted heredoc opener counts only when the '<<' sits outside
        # quotes: '<<' inside a quoted usage string starts no heredoc body
        quoted = _quoted_spans(line)
        for opener in _RE_QUOTED_HEREDOC.finditer(line):
            if any(start <= opener.start() < end for start, end in quoted):
                continue
            self._quoted_heredoc = opener.group(1) or opener.group(2) or opener.group(3)
            break
        # once the section assigns to RPM_OPT_FLAGS, the variable is
        # spec-managed: references read the progressively filtered value
        # (e.g. a sed chain stripping flags gcc 7 rejects), not the raw
        # %{optflags}, so nothing more is rewritten in this section.
        # The assignment line itself is left alone too: its right-hand
        # side reads the value built up so far. This runs before the
        # '$' check below, as an assignment need not reference the
        # variable at all ('RPM_OPT_FLAGS+=" -x"')
        if self._rpm_opt_flags_assigned:
            return line
        if self.reg.re_optflags_assign.search(line):
            self._rpm_opt_flags_assigned = True
            return line
        # both substitutions below need $RPM_OPT_FLAGS; without it the
        # split/join round-trips, so skip the whole dance
        if '$' not in line or 'RPM_OPT_FLAGS' not in line:
            return line
        # quote bare assignments outside quotes so the flags stay one shell word
        parts = _split_quoted_parts(line)
        parts[::2] = [self.reg.re_optflags_quotes.sub('="%{optflags}"', p) for p in parts[::2]]
        parts[::2] = [self.reg.re_optflags.sub('%{optflags}', p) for p in parts[::2]]
        # inside double quotes the variable is expanded by the shell, so
        # it is rewritten; inside single quotes it is literal text,
        # rewritten only as an assignment value, the template form the
        # quoting fixtures pin (echo 'CFLAGS=$RPM_OPT_FLAGS ...' >> config.mk)
        parts[1::2] = [self._replace_optflags_in_quotes(p) for p in parts[1::2]]
        return ''.join(parts)

    def _replace_optflags_in_quotes(self, part: str) -> str:
        """Replace $RPM_OPT_FLAGS inside one quoted segment of a line."""
        if part.startswith('"'):
            return self.reg.re_optflags.sub('%{optflags}', part)

        # single quotes: only an assignment value, 'NAME=<value>'; the
        # variable need not sit directly after the '=', flags may precede
        # it ('NAME=-fPIC $RPM_OPT_FLAGS'). A bare use stays literal text,
        # and the '=' inside '==', '!=', '>=' or '<=' is a comparison,
        # never an assignment, so a variable after one is left alone too
        def _rewrite(match: re.Match[str]) -> str:
            before = part[: match.start()]
            # the assignment the variable belongs to is the lone '='
            # after the last comparison or command separator; search
            # from the cut with pos, not on a slice, so the lookbehind
            # still sees the character before it ('===' is no assignment)
            cut = max(
                (m.end() for m in re.finditer(r'==|!=|>=|<=|[;&|]', before)),
                default=0,
            )
            if _RE_ASSIGNMENT_EQ.search(before, cut):
                return '%{optflags}'
            return match.group(0)

        return self.reg.re_optflags.sub(_rewrite, part)

    def replace_python_expand(self, line: str) -> str:
        """
        Replace classic python macros with those starting with '$' if it's used with %python_expand macro.

        E.g. with %python_expand one must use "%python_expand %{$python_sitelib}" instead of
        "%python_expand %{python_sitelib}". Known variables: python_sitearch, python_sitelib, python_version,
        python_bin_suffix and python.

        Args:
            line: A string representing a line to process.

        Returns:
            The line with python macros replaced.
        """
        if line.startswith('%python_expand') or line.startswith('%{python_expand'):
            line = self.reg.re_python_expand.sub(r'%{$\2}', line)
            line = self.reg.re_python_interp_expand.sub(r'\1$python', line)
        return line

    def replace_known_dirs(self, line: str) -> str:
        """
        Replace hardcoded stuff like /usr/share -> %{_datadir}.

        The sed/grep match patterns on the line are shielded first, so
        upstream text stays literal; the shield is restored after the
        rewrites. Direct callers (and the comment half of a path
        BuildRequires line) keep this behaviour.

        Args:
            line: A string representing a line to process.

        Returns:
            The processed line.
        """
        shielded: list[str] = []
        line = self._shield_line(line, shielded)
        line = self._rewrite_known_dirs(line)
        if shielded:
            line = _RE_SHIELDED.sub(lambda match: shielded[int(match.group(1))], line)

        return line

    def _rewrite_known_dirs(self, line: str) -> str:
        """
        The hardcoded-dir rewrites on their own, without the shield.

        _complete_cleanup runs this on a line whose sed/grep patterns
        are already shielded as a line annotation, so shielding them
        again here would re-scan the placeholders and disturb the
        carried scan state.

        Args:
            line: A string representing a line to process.

        Returns:
            The processed line.
        """
        # Only the two legacy macro aliases can match without a path separator.
        if '/' not in line and '_exec_prefix' not in line and '_initrddir' not in line:
            return line
        # each rewrite only holds while the macros it reads and writes keep their default values
        rules = (
            (self.reg.re_oldprefix, r'%{_prefix}\1', ('_exec_prefix', '_prefix')),
            (self.reg.re_prefix, r'%{_prefix}\1', ('_prefix',)),
            (self.reg.re_bindir, r'%{_bindir}\1', ('_prefix', '_exec_prefix', '_bindir')),
            (self.reg.re_sbindir, r'%{_sbindir}\1', ('_prefix', '_exec_prefix', '_sbindir')),
            (
                self.reg.re_libexecdir,
                r'%{_libexecdir}\1',
                ('_prefix', '_exec_prefix', '_libexecdir'),
            ),
            (self.reg.re_includedir, r'%{_includedir}\1', ('_prefix', '_includedir')),
            (self.reg.re_datadir, r'%{_datadir}\1', ('_prefix', '_datarootdir', '_datadir')),
            (self.reg.re_mandir, r'%{_mandir}\1', ('_datadir', '_mandir')),
            (self.reg.re_infodir, r'%{_infodir}\1', ('_datadir', '_infodir')),
            (self.reg.re_docdir, r'%{_docdir}\1', ('_datadir', '_docdir')),
            (self.reg.re_initdir, r'%{_initddir}\1', ('_sysconfdir', '_initddir')),
            (self.reg.re_sysconfdir, r'%{_sysconfdir}\1', ('_sysconfdir',)),
            (self.reg.re_localstatedir, r'%{_localstatedir}\1', ('_localstatedir',)),
            (
                self.reg.re_ocamlstdlib,
                r'%{ocaml_standard_library}\1',
                ('_prefix', 'ocaml_standard_library'),
            ),
            (self.reg.re_libdir, r'%{_libdir}\2', ('_prefix', '_exec_prefix', '_lib', '_libdir')),
            (self.reg.re_unitdir, r'%{_unitdir}\1', ('_prefix', '_unitdir')),
            (self.reg.re_tmpfilesdir, r'%{_tmpfilesdir}\1', ('_prefix', '_tmpfilesdir')),
            (self.reg.re_sysusersdir, r'%{_sysusersdir}\1', ('_prefix', '_sysusersdir')),
            (self.reg.re_udevrulesdir, r'%{_udevrulesdir}\1', ('_prefix', '_udevrulesdir')),
            (self.reg.re_sysctldir, r'%{_sysctldir}\1', ('_prefix', '_sysctldir')),
            (
                self.reg.re_perlvendorlib,
                r'%{perl_vendorlib}\1',
                ('_prefix', 'perl_version', 'perl_vendorlib'),
            ),
            (
                self.reg.re_emacssitelispdir,
                r'%{_emacs_sitelispdir}\1',
                ('_datadir', '_emacs_sitelispdir'),
            ),
            (
                self.reg.re_apparmorprofilesdir,
                r'%{apparmor_profilesdir}\1',
                ('_sysconfdir', 'apparmor_profilesdir'),
            ),
            (self.reg.re_nodejssitelib, r'%{nodejs_sitelib}\1', ('_prefix', 'nodejs_sitelib')),
            (self.reg.re_initddir, r'%{_initddir}\1', ('_initrddir', '_initddir')),
        )
        for regexp, replacement, macros in rules:
            if self.defined_macros.isdisjoint(macros):
                line = regexp.sub(replacement, line)
        return line

    def _shield_line(self, line: str, shielded: list[str], marker: str = '\x00') -> str:
        """
        Replace the sed/grep match-pattern arguments on a line with placeholders.

        The scan state is carried on the section: a walk still open from
        a continuation line resumes here, and a line that ends without
        one clears it. The placeholders are restored by the caller.

        Args:
            line: A string representing a line to process.
            shielded: The list the shielded pattern texts are appended to.
            marker: The placeholder marker; the line annotation uses a
                marker of its own so it never collides with the
                embrace_macros shields.

        Returns:
            The line with its match patterns replaced by placeholders.
        """
        # skip the tokenizer unless the line can name a tool or continues one
        trailing = len(line) - len(line.rstrip('\\'))
        continues = trailing % 2 == 1
        if self._sed_grep_carry is not None or 'sed' in line or 'grep' in line or continues:
            line, self._sed_grep_carry = shield_sed_grep_patterns(
                line, shielded, self._sed_grep_carry, marker=marker
            )
        if line.strip() and not continues:
            self._sed_grep_carry = None
        return line

    def replace_utils(self, line: str) -> str:
        """
        Remove the macro calls for utilities and rather use direct commands (OBS ensures there is only one anyway).

        Args:
            line: A string representing a line to process.

        Returns:
            The line without macros for utilities.
        """
        # after '#!' the macro is a shebang, which needs the absolute path it expands to
        if self.minimal:
            line = _RE_UTILS_BOTH.sub(
                lambda match: _replace_utils_both(match, self.defined_macros), line
            )
        else:
            line = _RE_UTILS_BRACED.sub(
                lambda match: _replace_utils_braced(match, self.defined_macros), line
            )

        if self.shell_section:
            line = self.reg.re_deprecated_egrep_regex.sub(r'\1grep -E', line)
            line = self.reg.re_deprecated_fgrep_regex.sub(r'\1grep -F', line)

        return line

    @staticmethod
    def replace_buildservice(line: str) -> str:
        """
        Pretty format the conditions for distribution/version detection.

        Replace %{suse_version} for 0%{?suse_version} and the like.

        Args:
            line: A string representing a line to process.

        Returns:
            The line with formatted version conditions.
        """
        for i in [
            'centos',
            'debian',
            'fedora',
            'mandriva',
            'meego',
            'rhel',
            'sles',
            'suse',
            'ubuntu',
        ]:
            line = line.replace('%{' + i + '_version}', '0%{?' + i + '_version}').replace(
                '00%{?' + i + '_version}', '0%{?' + i + '_version}'
            )
        return line

    def replace_preamble_macros(self, line: str) -> str:
        """
        Replace %{S:0} and %{P:0} for %{SOURCE0} and %{PATCH0}.

        Args:
            line: A string representing a line to process.

        Returns: The processed line.
        """
        line = self.reg.re_ptch.sub(r'%{PATCH\1}', line)
        line = self.reg.re_src.sub(r'%{SOURCE\1}', line)
        return line
