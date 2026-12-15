# vim: set ts=4 sw=4 et: coding=UTF-8

import re
from collections.abc import Callable, Iterable, Iterator
from typing import TypeAlias, TypeGuard, TypeVar, cast

from .fileutils import open_datafile, open_stringio_spec, stat_datafile
from .rpmexception import RpmExceptionError
from .rpmrequirestoken import RpmRequiresToken
from .rpmshellscan import _lex_quoted

# Per-process memo of data-file reads. Every RpmSpecCleaner parsed the
# same tables again, so one process cleaning many specs paid it all many
# times over. Entries are keyed by file identity and never evicted; the
# key space is a handful of shipped files times the versions seen, and a
# regenerated table simply misses under its new mtime. Only successes
# are stored: a missing file still raises fresh on every call, exactly
# as before. Callers get a top-level copy, so sharing the cache cannot
# alias a list or dict one cleaner later rues.
_read_cache: dict[tuple[str, tuple[str, int, int]], list[str] | dict[str, str]] = {}

# the value a data-file loader produces: a list of lines or a mapping
_LoadedData = TypeVar('_LoadedData', list[str], dict[str, str])


def clear_read_caches() -> None:
    """
    Drop all memoized reads.

    Tests that mock open_datafile must call this first, or they observe
    the process-wide result instead of their mock.
    """
    _read_cache.clear()


LICENSES_CHANGES = 'licenses_changes.txt'
TEX_CONVERSIONS = 'tex_conversions.txt'
PKGCONFIG_CONVERSIONS = 'pkgconfig_conversions.txt'
PERL_CONVERSIONS = 'perl_conversions.txt'
CMAKE_CONVERSIONS = 'cmake_conversions.txt'
GROUPS_LIST = 'allowed_groups.txt'
BRACKETING_EXCLUDES = 'excludes-bracketing.txt'
MACRO_FUNCTIONS = 'macro_functions.txt'


# A macro body consumes the argument vector when it references %1 .. %9,
# %*, %** or %#, in plain, braced or conditional spelling. A %{-n} style
# reference is not one: it reads the option of the macro whose expansion
# is in progress, which makes it a helper's idiom, not an argument list.
# The macro snapshot generator (generate-macro-functions.py) reads
# bodies with the same pattern.
re_macro_arg_ref = re.compile(r'%(?:[1-9#*]|\*\*|\{[1-9#*]\}|\{\*\*?\}|\{\?[*#1-9]|\{#)')


def strip_lua_bodies(text: str) -> str:
    """
    Remove %{lua: ...} spans from a macro body.

    Their content is lua code: a %1 inside it is a lua pattern capture,
    not a reference to the macro's argument vector (the __python3 body,
    a gsub pattern, is the canonical example). The macro snapshot
    generator reads bodies the same way. An opener behind a %% pair is
    literal text, not a body (the same escape rule open_macro_bodies
    uses), and a brace inside a quoted lua string is string content,
    not a brace, so the span ends where lua says it ends — except that
    a quote inside a `--` comment is comment text, not a string opener,
    so a `}` after the comment text still closes the span.

    Args:
        text: The macro body to strip.

    Returns:
        The body with every %{lua: ...} span removed.
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        # the next unescaped %{ opener: the walk yields one event per
        # opener, so a %% pair never reports one
        opener = -1
        previous = 0
        for event, braces, _parens in iter_brace_depths(text[index:]):
            if braces > previous and text[index + event :].startswith('%{lua:'):
                opener = index + event
                break
            previous = braces
        if opener < 0:
            out.append(text[index:])
            return ''.join(out)
        out.append(text[index:opener])
        # the body ends where the braces its %{lua: opened return to
        # zero; inside it the text is lua, so quoted braces do not count
        end = len(text)
        for event, braces, _parens in iter_brace_depths(text[opener:], lua=True):
            if braces == 0:
                end = opener + event + 1
                break
        index = end
    return ''.join(out)


def _cached_datafile(name: str, loader: Callable[[], _LoadedData]) -> _LoadedData:
    """
    Run a data-file loader once per file identity, then replay the result.

    Args:
        name: The data file name, as passed to open_datafile.
        loader: A no-argument callable doing the actual read and parse.

    Returns:
        A top-level copy of the memoized result.
    """
    identity = stat_datafile(name)
    if identity is None:
        # no candidate exists, or the file layer is mocked away in a test:
        # never cache, so the error (or the mock) is produced fresh
        return loader()
    key = (name, identity)
    if key not in _read_cache:
        _read_cache[key] = loader()
    cached = _read_cache[key]
    # the cache replays the loader's own type; only the copy is untyped
    return cast(_LoadedData, dict(cached) if isinstance(cached, dict) else list(cached))


def load_keywords_whitelist() -> list[str]:
    """
    Create a list of keywords contained in BRACKETING_EXCLUDES file (keywords that shouldn't be in brackets).

    Lines starting with '#' and empty lines are skipped: the comments
    record why the listed semantic exceptions stay unbraced.

    Returns:
        A list of such keywords.
    """

    def load() -> list[str]:
        with open_datafile(BRACKETING_EXCLUDES) as f:
            return [line.rstrip('\n') for line in f if line.strip() and not line.startswith('#')]

    return _cached_datafile(BRACKETING_EXCLUDES, load)


def load_macro_functions() -> list[str]:
    """
    Create a list of the vendored argument-taking macros in MACRO_FUNCTIONS.

    The file is a distribution snapshot generated by
    generate-macro-functions.py; it carries the macro functions of every
    package installing rpm macro files, so the list does not depend on
    the macro packages of the host the cleaner runs on.

    Returns:
        A list of macro names that take arguments.
    """

    def load() -> list[str]:
        with open_datafile(MACRO_FUNCTIONS) as f:
            return [line.strip() for line in f if line.strip() and not line.startswith('#')]

    return _cached_datafile(MACRO_FUNCTIONS, load)


_RE_MACROFUNC = re.compile(r'^\s*%(?:define|global)\s+(\w+)\(')


def find_macros_with_arg(spec: str) -> list[str]:
    """
    Create a list of all macro functions in the spec file.

    Args:
        spec: A string with the path to the specfile.

    Returns:
        A list of such macro functions.
    """
    with open_stringio_spec(spec) as f:
        return declared_macrofuncs(f)


def declared_macrofuncs(lines: Iterable[str]) -> list[str]:
    """Collect explicit argument lists even on physical continuation lines."""
    return [match.group(1) for line in lines if (match := _RE_MACROFUNC.match(line))]


def find_bracketing_macrofuncs(spec: str) -> list[str]:
    """
    Create a list of all macro functions in the spec file for bracketing.

    A macro function is a %define/%global declared with an argument
    list, or one whose body consumes the argument vector (%1 .. %9,
    %*, %** or %#), which is how a definition without an argument
    list still takes arguments. The list feeds the bracketing
    exclusions only: a name here is protected from bracing, but the
    dependency parser keeps its own, narrower collection, since
    treating an invocation as argument-taking changes how its line
    is tokenised.

    Args:
        spec: A string with the path to the specfile.

    Returns:
        A list of such macro functions.
    """
    with open_stringio_spec(spec) as f:
        return bracketing_macrofuncs(f)


def bracketing_macrofuncs(lines: Iterable[str]) -> list[str]:
    """Collect declared and argument-consuming macros, joining continued bodies."""
    macrofuncs: list[str] = []
    re_spec_define = re.compile(r'^\s*%(?:define|global)\s+(\w+)\s*(.*)$')
    remaining = iter(lines)
    for line in remaining:
        declared = _RE_MACROFUNC.match(line)
        if declared:
            macrofuncs += [declared.group(1)]
            continue
        define = re_spec_define.match(line)
        if define:
            body = define.group(2)
            # a definition body continues while its lines end in a backslash
            while body.endswith('\\') and (following := next(remaining, None)) is not None:
                body += '\n' + following.rstrip('\n')
            if re_macro_arg_ref.search(strip_lua_bodies(body)):
                macrofuncs += [define.group(1)]
    return macrofuncs


def read_conversion_changes(conversion_file: str) -> dict[str, str]:
    """
    Read up the conversion file for the replacements.

    Args:
        conversion_file: File to load up the data

    Returns:
        A dictionary with old -> new values for conversion
    """

    def load() -> dict[str, str]:
        conversions: dict[str, list[str]] = {}
        with open_datafile(conversion_file) as f:
            # the values are split by  ': '
            for number, line in enumerate(f, 1):
                fields = line.rstrip('\n').split(': ', 1)
                if len(fields) != 2:
                    raise RpmExceptionError(
                        f"Line {number} of {conversion_file} has no ': ' separator: {line.rstrip()!r}"
                    )
                key, value = fields
                names = value.split()
                # a package has one row per arch, keep only the names every row provides
                if key in conversions:
                    provided = set(names)
                    names = [i for i in conversions[key] if i in provided]
                conversions[key] = names
        return {key: ' '.join(names) for key, names in conversions.items() if names}

    return _cached_datafile(conversion_file, load)


def read_tex_changes() -> dict[str, str]:
    """Read up the tex conversion types."""
    return read_conversion_changes(TEX_CONVERSIONS)


def read_pkgconfig_changes() -> dict[str, str]:
    """Read up the pkgconfig conversion types."""
    return read_conversion_changes(PKGCONFIG_CONVERSIONS)


def read_perl_changes() -> dict[str, str]:
    """Read up the perl conversion types."""
    return read_conversion_changes(PERL_CONVERSIONS)


def read_cmake_changes() -> dict[str, str]:
    """Read up the cmake conversion types."""
    return read_conversion_changes(CMAKE_CONVERSIONS)


def read_licenses_changes() -> dict[str, str]:
    """
    Create mapping of old licences to new licences.

    It uses LICENCES_CHANGES file that has the following format:

    correct license string<tab>known bad license string

    Tab is used as a separator. Lines starting with '#' are comments.

    Returns:
        A dict with the mapping.

    """

    def load() -> dict[str, str]:
        conversions: dict[str, str] = {}
        with open_datafile(LICENSES_CHANGES) as f:
            # the fields are split by a tab
            for number, line in enumerate(f, 1):
                if line.startswith('#'):
                    continue
                fields = line.rstrip('\n').split('\t')
                if len(fields) != 2:
                    raise RpmExceptionError(
                        f'Line {number} of {LICENSES_CHANGES} is not a two-field tab-separated row: {line.rstrip()!r}'
                    )
                correct, old = fields
                conversions[old] = correct
        return conversions

    return _cached_datafile(LICENSES_CHANGES, load)


def read_group_changes() -> list[str]:
    """
    Read data for allowed groups.

    Returns:
        A list with allowed groups
    """

    def load() -> list[str]:
        with open_datafile(GROUPS_LIST) as f:
            next(f)  # header starts with link where we find the groups
            return [line.rstrip('\n') for line in f]

    return _cached_datafile(GROUPS_LIST, load)


def fix_license(value: str, conversions: dict[str, str]) -> str:
    """
    Fix license string to match up current SPDX format.

    Args:
        value: the current license string
        conversions: list of known license format replacements

    Returns:
        string with the new license
    """
    # license ; should be replaced by ands so find it
    re_license_semicolon = re.compile(r'\s*;\s*')
    # normalise the whitespace first, a separator may be followed or preceded by
    # it; one without an operand on either side is dropped, not turned into a
    # dangling AND/OR that no SPDX expression allows
    value = ' '.join(value.split()).strip('; ')
    # some known strings contain the separators split on below
    whole = value
    if whole in conversions:
        return conversions[whole]
    value = re_license_semicolon.sub(' and ', value)
    # split using 'or', 'and' and parenthesis, ignore empty strings; the
    # separators match in any case, so 'And'/'Or' split like 'and'/'or'
    licenses = []
    for a in re.split(r'(\(|\)| and | or (?!later)|;)', value, flags=re.IGNORECASE):
        if a != '':
            licenses.append(a)
    if not licenses:
        licenses.append(value)

    for index, my_license in enumerate(licenses):
        my_license = ' '.join(my_license.split())
        # a separator token in any case is the same separator
        if my_license.lower() in ('and', 'or'):
            my_license = my_license.lower()
        my_license = my_license.replace('ORlater', 'or later')
        my_license = my_license.replace('ORsim', 'or similar')
        if my_license in conversions:
            my_license = conversions[my_license]
        licenses[index] = my_license

    # create back new string with replaced licenses; the 'and'/'or'
    # normalisation is case-insensitive, so an unsplit 'or later' phrase
    # in any case ends up spelled like the lowercase one
    s = ' '.join(licenses).replace('( ', '(').replace(' )', ')')
    s = re.sub(r' and ', ' AND ', s, flags=re.IGNORECASE)
    s = re.sub(r' or ', ' OR ', s, flags=re.IGNORECASE)
    s = s.replace(' with ', ' WITH ')
    return s


# a preamble line as the group helpers see it: a plain string (MacroLine
# included) or a dependency token; a group is a line or a list of groups
# (a define unit is a list of groups, so the nesting is recursive)
GroupLine: TypeAlias = str | RpmRequiresToken
GroupItem: TypeAlias = GroupLine | list['GroupItem']


def sort_uniq(seq: list[GroupItem]) -> list[GroupItem]:
    """
    Sort sequence.

    Args:
        seq: the sequence of the data

    Returns:
        sequence with sorted order and no duplicates
    """

    def _check_list(x: GroupItem) -> TypeGuard[list[GroupItem]]:
        if isinstance(x, list):
            return True
        else:
            return False

    seen: dict[GroupLine, int] = {}
    result: list[GroupItem] = []
    for item in seq:
        # We can have list there with comment
        # So if list found just grab latest in the sublist; the sorted
        # categories group comment lines with their value line, so the
        # last member of a group is the value line itself
        if isinstance(item, list):
            marker: GroupLine = cast(GroupLine, item[-1])
        else:
            marker = item
        if marker in seen:
            # Not a list, no comment to preserve
            if not _check_list(item):
                continue
            # Here we need to preserve comment content
            # match the current and then based on wether the previous
            # value is a list we append or convert to list entirely
            idx = seen[marker]
            prev = result[idx]
            if _check_list(prev):
                # Remove last line of the appending
                # list which is the actual dupe value
                item.pop()
                # Remove it from orginal
                prev.pop()
                # join together, keeping each comment line once: both
                # copies of a duplicated line carry the same comments
                # (e.g. the FIXME above a macro Source:), and joining
                # them verbatim would print the comment twice
                for comment in item:
                    if comment not in prev:
                        prev.append(comment)
                # append the value back
                prev.append(marker)
                result[idx] = prev
            else:
                # Easy as there was no list
                # just replace it with our value
                result[idx] = item
            continue
        seen[marker] = len(result)
        result.append(item)
    return result


def add_group(group: GroupItem) -> list[GroupLine]:
    """Flatten the lines of the group from sublits to one simple list."""
    if isinstance(group, str):
        return [group]
    elif isinstance(group, RpmRequiresToken):
        items: list[GroupLine] = []
        if group.comments:
            items += group.comments
        items.append(group)
        return items
    elif isinstance(group, list):
        items = []
        for subgroup in group:
            items += add_group(subgroup)
        return items
    else:
        raise RpmExceptionError(f'Unknown type of group in preamble: {type(group)}')


def iter_brace_depths(
    text: str, braces: int = 0, parens: int = 0, *, lua: bool = False
) -> Iterator[tuple[int, int, int]]:
    """
    Yield (index, braces, parens) at each position where the macro-body depth changes.

    The one walk every brace counter in the package reads: a backslash
    escapes the next character, a %% pair is an escaped percent, %{ and
    %( open a body, and a bare {/} or (/} counts only while a body of
    that kind is open. With lua=True the text is lua program text, so a
    brace inside a quoted string is string content, not a brace (long-
    bracket strings are not tracked). A `--` line comment suppresses
    string tracking to the end of the line: a quote inside one is
    comment text, not a string opener, while braces inside the comment
    still count, as they did before the lua-aware walk. Long comments
    spanning lines are not tracked either. Without lua=True a brace
    counts wherever rpm would count it, quotes included, as rpm expands
    macros inside quotes too.

    Args:
        text: The text to walk.
        braces: The %{ bodies open before the text.
        parens: The %( bodies open before the text.
        lua: Whether the text is lua program text.

    Yields:
        The index of the character that changed the depth, and the
        %{ and %( depths after it.
    """
    index = 0
    size = len(text)
    quote: str | None = None
    comment = False
    while index < size:
        char = text[index]
        if char == '\n':
            comment = False
        if quote is not None:
            if char == '\\':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == '\\':
            if index + 1 < size and text[index + 1] == '\n':
                comment = False
            index += 2
            continue
        if char == '%' and index + 1 < size and text[index + 1] in ('%', '{', '('):
            following = text[index + 1]
            index += 2
            if following == '{':
                braces += 1
                yield index - 2, braces, parens
            elif following == '(':
                parens += 1
                yield index - 2, braces, parens
            continue
        if lua and not comment and char == '-' and index + 1 < size and text[index + 1] == '-':
            comment = True
            index += 2
            continue
        if lua and not comment and char in '\'"':
            quote = char
            index += 1
            continue
        if char == '{' and braces:
            braces += 1
            yield index, braces, parens
        elif char == '}' and braces:
            braces -= 1
            yield index, braces, parens
        elif char == '(' and parens:
            parens += 1
            yield index, braces, parens
        elif char == ')' and parens:
            parens -= 1
            yield index, braces, parens
        index += 1


def open_macro_bodies(line: str, depth: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """
    Count the %{ and %( bodies left open after the line, as rpm does when joining spec lines.

    Args:
        line: A string representing a line to process.
        depth: The %{ and %( bodies open before the line.

    Returns:
        The %{ and %( bodies open after the line.
    """
    braces, parens = depth
    for _index, new_braces, new_parens in iter_brace_depths(line, braces, parens):
        braces, parens = new_braces, new_parens
    return braces, parens


def trailing_comment_start(value: str, *, skip_pragma: bool = False) -> int:
    """
    Find where a trailing comment starts, outside every %{...} and %(...) body.

    A `#` starts a comment at the start or after a blank, a `%dnl` anywhere; inside
    a macro body either is body text, and inside single or double quotes a `#` is
    string text. The comment starts at the earlier marker.

    Args:
        value: A string representing the text to scan.
        skip_pragma: Whether a leading #!BuildRequires:, #!BuildConflicts: or
            #!BuildIgnore: is a dep pragma marker, not a comment.

    Returns:
        The index where the comment starts, or -1 when there is none.
    """
    dnl_idx = -1
    index = value.find('%dnl')
    while index >= 0:
        if open_macro_bodies(value[:index]) == (0, 0):
            dnl_idx = index
            break
        index = value.find('%dnl', index + 1)
    # a %dnl inside a # comment is comment text, and a # after %dnl is inside it
    end = dnl_idx if dnl_idx >= 0 else len(value)
    # a '#' inside single or double quotes is string text, not a comment
    # start, so a macro use after it on the same line is not lost (#549).
    # A quote only opens outside a macro body; inside one it is body text.
    # A quoted span is jumped over whole with the lexer's quoted-span
    # rule, instead of walking its characters here; a backslash escapes
    # the next character inside double quotes only, as in shell, while
    # inside single quotes it is literal text.
    i = 0
    while i < end:
        char = value[i]
        if char == '\\':
            # an escaped character never opens or closes a quote
            i += 2
            continue
        if char in '\'"' and open_macro_bodies(value[:i]) == (0, 0):
            i = _lex_quoted(value, i, char, char == '"')
            continue
        if char == '#':
            if (
                (i == 0 or value[i - 1] in ' \t')
                and open_macro_bodies(value[:i]) == (0, 0)
                and not (
                    skip_pragma
                    and i == 0
                    and value.lower().startswith(
                        ('#!buildrequires:', '#!buildconflicts:', '#!buildignore:')
                    )
                )
            ):
                return i
        i += 1
    return dnl_idx


def find_pkgconfig_statement(elements: Iterable[GroupLine]) -> bool:
    """
    Find pkgconfig() statement.

    Args:
        elements: A list of items we want to scan.

    Returns:
        True if pkgconfig() statement was found (and pkgconfig declaration wasn't), False otherwise.
    """
    pkgconfig_found = find_pkgconfig_declaration(elements)
    for i in elements:
        if isinstance(i, RpmRequiresToken):
            if 'pkgconfig(' in i.name and not pkgconfig_found:
                return True
    return False


def _strip_leading_macros(name: str) -> str:
    """
    Strip leading macro prefixes from a dependency name.

    A prefix is a %{...} body (braces counted, so arbitrarily nested
    conditionals such as %{?a:%{?b:%{c}}} are a single prefix), a bare
    %name macro, or a %(shell) macro. Stops at the first character that
    starts no prefix, or on an unbalanced %{ body.
    """
    while name.startswith('%'):
        if name.startswith('%{'):
            depth = 0
            for _index, char in enumerate(name):
                if char == '{':
                    depth += 1
                elif char == '}':
                    depth -= 1
                    if depth == 0:
                        break
            else:
                return name
            name = name[_index + 1 :]
        elif match := re.match(r'%[A-Za-z0-9_?]+', name):
            name = name[match.end() :]
        elif match := re.match(r'%\([^)]*\)', name):
            name = name[match.end() :]
        else:
            return name
    return name


def find_pkgconfig_declaration(elements: Iterable[GroupLine]) -> bool:
    """
    Find if there is direct pkgconfig dependency in the paragraph.

    Args:
        elements: A list of items we want to scan.

    Returns:
        True if a pkgconfig dependency was found, False otherwise.
    """
    for i in elements:
        if isinstance(i, RpmRequiresToken):
            # the bare package name, optionally preceded by a conditional
            # macro (e.g. %{?with_x}pkgconfig) or followed by a conditional
            # version (e.g. pkgconfig %{?v:>= 1}); a name that merely ends
            # in pkgconfig (python3-pkgconfig) is a different package
            rest = _strip_leading_macros(i.name.strip()).lstrip()
            if re.fullmatch(r'pkgconfig(?:\s.*)?', rest):
                return True
    return False
