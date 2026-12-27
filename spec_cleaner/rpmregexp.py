# vim: set ts=4 sw=4 et: coding=UTF-8

import re
from functools import cached_property, lru_cache

SECTION_NAMES = frozenset(
    (
        'build',
        'changelog',
        'check',
        'clean',
        'conf',
        'description',
        'files',
        'generate_buildrequires',
        'install',
        'package',
        'patchlist',
        'post',
        'posttrans',
        'postun',
        'postuntrans',
        'pre',
        'prep',
        'pretrans',
        'preun',
        'preuntrans',
        'sourcelist',
        'verifyscript',
        'triggerin',
        'triggerpostun',
        'triggerprein',
        'triggerun',
        'filetriggerin',
        'filetriggerun',
        'filetriggerpostun',
        'transfiletriggerin',
        'transfiletriggerun',
        'transfiletriggerpostun',
    )
)


# One bare-macro-token grammar, shared by the dependency parser, the
# curlifier (Regexp.re_macro) and the token formatter, so all three agree
# on what a macro spelling is. A name is a single digit (a positional
# argument; %20 is a URL escape, not a macro) or a letter/underscore
# followed by word characters, of any length: one- and two-character
# macros are macros too.
MACRO_POSITIONAL = r'[1-9](?!\w)'
MACRO_WORD_NAME = r'[a-zA-Z_]\w*'
re_macro_token = re.compile(r'%[?]?(?:' + MACRO_POSITIONAL + '|' + MACRO_WORD_NAME + r')')


def braced_argument_macro_patterns(
    names: list[str],
) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    """
    Build the two braced-argument-macro patterns for one names list.

    The first keeps the braces on a braced use of an argument-taking
    macro where the following tokens would be captured as its arguments;
    the second unbraces such a use before dependency parsing where it
    closes the value or is glued to a delimiter. They are built here
    together, so the two rules cannot drift apart; they overlap only
    on a braced use glued to a quote, which both patterns accept.

    Args:
        names: The names of the macros that take arguments.

    Returns:
        The keep-braces pattern and the unbrace-before-parse pattern,
        or (None, None) when there are no names.
    """
    return get_argument_macros(tuple(names)).patterns


@lru_cache(maxsize=8)
def get_argument_macros(names: tuple[str, ...]) -> 'ArgumentMacros':
    """Reuse the vendored patterns without retaining every spec's local definitions."""
    return ArgumentMacros(names)


class ArgumentMacros:
    """Avoid compiling the large alternations for specs without braced argument macros."""

    _KEEP_SUFFIX = r'(?=\w|\s+\S|["\'])'
    _KEEP_CANDIDATE = re.compile(r'(?<!%)%{([^{}]*)}' + _KEEP_SUFFIX)

    def __init__(self, names: tuple[str, ...]) -> None:
        """Snapshot the names before deferring compilation."""
        self._names = names
        self._lookup = frozenset(names)
        self._simple = all('{' not in name and '}' not in name for name in names)

    def present_in(self, line: str, *, keep_braces: bool = False) -> bool:
        """Ignore delimiter-glued uses when checking whether a shield is needed."""
        if '%{' not in line:
            return False
        if not self._simple:
            return True
        if keep_braces:
            return not self._lookup.isdisjoint(self._KEEP_CANDIDATE.findall(line))
        return not self._lookup.isdisjoint(re.findall(r'%{([^{}]*)}', line))

    @cached_property
    def patterns(self) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
        """Compile both contexts together on first use."""
        if not self._names:
            return None, None
        joined = '|'.join(re.escape(name) for name in self._names)
        keep = re.compile(r'(?<!%)%{(' + joined + r')}' + self._KEEP_SUFFIX)
        unbrace = re.compile(r'%{(' + joined + r')}(?!\w)(?!\s+\S)')
        return keep, unbrace


class Regexp:
    """
    Singleton containing all regular expressions compiled in one run.

    So we can use them later everywhere without compiling them again.
    """

    # section macros
    re_spec_package = re.compile(r'^%package(\s+|$)', re.IGNORECASE)
    re_spec_description = re.compile(r'^%description(\s+|$)', re.IGNORECASE)
    # '%prep' takes only the build-scriptlet append/prepend options
    # '-a' and '-p' (rpm >= 4.20): each takes one optional argument
    # that never starts with '-', and the same option may repeat
    # ('-a 1 -a 2'); append and prepend cannot mix. The '-n'/'-c'/
    # '-T'/'-D'/'-b' options belong to '%setup', not '%prep': rpm
    # rejects them here ('Bad %prep option'). An attached argument
    # ('-a1') is likewise rejected by rpm, so only the separate
    # spelling matches. Each option splits only one way (its argument
    # cannot start with '-'), so the repeated group has no ambiguous
    # split and cannot backtrack exponentially.
    re_spec_prep = re.compile(
        r'^%prep(?:(?:\s+-a(?:\s+[^- \t]\S*)?)*|(?:\s+-p(?:\s+[^- \t]\S*)?)*)\s*$',
        re.IGNORECASE,
    )
    re_spec_build = re.compile(r'^%build(\s+-[ap])?\s*$', re.IGNORECASE)
    re_spec_install = re.compile(r'^%install(\s+-[ap])?\s*$', re.IGNORECASE)
    re_spec_clean = re.compile(r'^%clean(\s+-[ap])?\s*$', re.IGNORECASE)
    re_spec_check = re.compile(r'^%check(\s+-[ap])?\s*$', re.IGNORECASE)
    re_spec_conf = re.compile(r'^%conf(\s+-[ap])?\s*$', re.IGNORECASE)
    re_spec_generate_buildrequires = re.compile(
        r'^%generate_buildrequires(\s+-[ap])?\s*$', re.IGNORECASE
    )
    re_spec_sourcelist = re.compile(r'^%sourcelist\s*$', re.IGNORECASE)
    re_spec_patchlist = re.compile(r'^%patchlist\s*$', re.IGNORECASE)
    re_spec_scriptlets = re.compile(
        r'(?:^%pretrans(\s+|$))|(?:^%pre(\s+|$))|(?:^%post(\s+|$))|(?:^%verifyscript(\s+|$))|(?:^%preun(\s+|$))|(?:^%postun(\s+|$))|(?:^%posttrans(\s+|$))|(?:^%preuntrans(\s+|$))|(?:^%postuntrans(\s+|$))',
        re.IGNORECASE,
    )
    re_spec_triggers = re.compile(
        r'(?:^%trigger(?:in|un|postun|prein)(\s+|$))|(?:^%filetriggerin(\s+|$))|(?:^%filetriggerun(\s+|$))|(?:^%filetriggerpostun(\s+|$))|(?:^%transfiletriggerin(\s+|$))|(?:^%transfiletriggerun(\s+|$))|(?:^%transfiletriggerpostun(\s+|$))',
        re.IGNORECASE,
    )
    re_spec_files = re.compile(r'^%files(\s+|$)', re.IGNORECASE)
    re_spec_changelog = re.compile(r'^%changelog\s*$', re.IGNORECASE)

    # rpmpreamble
    # WARNING: keep in sync with rpmcleaner Section change detection
    # only the real conditional directives: %if, %ifarch, %ifnarch,
    # %ifos, %ifnos, each followed by whitespace or the end of the line,
    # so a bogus %if<word> typo (e.g. %iffy, %ifdef) is not a condition;
    # the %ifpython<N> / %ifpypy<N> flavor shortcuts of python-rpm-macros
    # are conditionals too (they expand to %if), so they stay matched
    re_if = re.compile(r'^\s*%{?if(?:arch|narch|os|nos|python\d*|pypy\d*)?(?:\s|$)', re.IGNORECASE)
    re_codeblock = re.compile(
        r'^\s*((### COMMON-([a-zA-Z0-9]+)-BEGIN ###|# MANUAL BEGIN|# SECTION)(\s.*|)|# MANUAL)$'
    )
    re_else_elif = re.compile(r'^\s*%(else|elif(arch|os)?)(\s.*|)$', re.IGNORECASE)
    re_endif = re.compile(r'^\s*%endif(\s.*|)$', re.IGNORECASE)
    re_endcodeblock = re.compile(
        r'^\s*(### COMMON-([a-zA-Z0-9]+)-END ###|# MANUAL END|# /MANUAL|# (END|/)SECTION)(\s.*|)$'
    )
    re_name = re.compile(r'^\s*Name:\s*(\S*)', re.IGNORECASE)
    # '-n' argument of a %package header: the subpackage name
    re_package_n = re.compile(r'^\s*%package\b.*-n\s*(\S+)', re.IGNORECASE)
    # a %perl_* packaging macro, braced or unbraced; the lookbehind
    # keeps out the '%%' escape and a path segment such as a URL,
    # which are not macro uses
    re_perl_macro = re.compile(r'(?<![%/\w])%[{]?perl_[A-Za-z0-9_]+[}]?')
    re_version = re.compile(r'^Version:\s*(.*)', re.IGNORECASE)
    re_release = re.compile(r'^Release:\s*(\S*)', re.IGNORECASE)
    re_license = re.compile(r'^License:\s*(.*)', re.IGNORECASE)
    re_summary = re.compile(r'^Summary:\s*(.*)', re.IGNORECASE)
    re_summary_localized = re.compile(r'^Summary(\(\S+\)):\s*(.*)', re.IGNORECASE)
    re_url = re.compile(r'^Url:\s*(\S*)', re.IGNORECASE)
    re_group = re.compile(r'^Group:\s*(.*)', re.IGNORECASE)
    re_vendor = re.compile(r'^Vendor:\s*(.*)', re.IGNORECASE)
    re_source = re.compile(r'^Source(\d*):\s*(.*)', re.IGNORECASE)
    re_nosource = re.compile(r'^NoSource:\s*(.*)', re.IGNORECASE)
    re_patch = re.compile(r'^((?:#[#\s]*)?)Patch(\d*):\s*(\S*)', re.IGNORECASE)
    re_buildsystem = re.compile(r'^\s*BuildSystem:\s*(\S*)', re.IGNORECASE)
    re_buildoption = re.compile(r'^BuildOption:\s*(.*)', re.IGNORECASE)
    re_buildoption_phase = re.compile(r'^BuildOption(\([^)]+\)):\s*(.*)', re.IGNORECASE)
    re_buildrequires = re.compile(r'^(BuildRequires|BuildPreReq):\s*(.*)', re.IGNORECASE)
    re_buildconflicts = re.compile(r'^BuildConflicts:\s*(.*)', re.IGNORECASE)
    re_buildconflicts_pragma = re.compile(r'^#!BuildConflicts:\s*(.*)', re.IGNORECASE)
    re_buildrequires_pragma = re.compile(r'^#!BuildRequires:\s*(.*)', re.IGNORECASE)
    # one dep pragma entry: name, optional version relation, optional '[arch]'/'[project]' qualifier
    re_dep_pragma_entry = re.compile(
        r'([^\s,<=>\[\]]+)(\s*(?:>=|<=|=>|=<|==|=|<|>)\s*[^\s,<=>\[\]]+)?(\s*\[[^\]]+\])?'
    )
    re_buildignores = re.compile(r'^#!BuildIgnore:\s*(.*)', re.IGNORECASE)
    re_prereq = re.compile(r'^PreReq:\s*(.*)', re.IGNORECASE)
    re_requires = re.compile(r'^Requires:\s*(.*)', re.IGNORECASE)
    re_requires_phase = re.compile(r'^Requires(\([^)]+\)):\s*(.*)', re.IGNORECASE)
    re_recommends = re.compile(r'^Recommends:\s*(.*)', re.IGNORECASE)
    re_suggests = re.compile(r'^Suggests:\s*(.*)', re.IGNORECASE)
    re_enhances = re.compile(r'^Enhances:\s*(.*)', re.IGNORECASE)
    re_supplements = re.compile(r'^Supplements:\s*(.*)', re.IGNORECASE)
    re_conflicts = re.compile(r'^Conflicts:\s*(.*)', re.IGNORECASE)
    re_provides = re.compile(r'^Provides:\s*(.*)', re.IGNORECASE)
    re_obsoletes = re.compile(r'^Obsoletes:\s*(.*)', re.IGNORECASE)
    re_removepath = re.compile(r'^\s*RemovePathPostfixes:\s*(.*)', re.IGNORECASE)
    re_buildroot = re.compile(r'^\s*BuildRoot:', re.IGNORECASE)
    re_buildarch = re.compile(r'^\s*BuildArch(itectures)?:\s*(.*)', re.IGNORECASE)
    re_exclusivearch = re.compile(r'^\s*ExclusiveArch(itectures)?:\s*(.*)', re.IGNORECASE)
    re_excludearch = re.compile(r'^\s*ExcludeArch(itectures)?:\s*(.*)', re.IGNORECASE)
    re_epoch = re.compile(r'^\s*Epoch:\s*(.*)', re.IGNORECASE)
    re_icon = re.compile(r'^\s*Icon:\s*(.*)', re.IGNORECASE)
    re_copyright = re.compile(r'^\s*Copyright:\s*(.*)', re.IGNORECASE)
    re_serial = re.compile(r'^\s*Serial:\s*(.*)', re.IGNORECASE)
    re_packager = re.compile(r'^\s*Packager:\s*(.*)', re.IGNORECASE)
    # any `Tag:` preamble line (Name, Version, URL, Source, ...): a line
    # starting a new tag is a statement of its own, never a dependency
    # fragment continuing a backslash-continued dependency line
    re_preamble_tag = re.compile(r'^\s*[A-Za-z][\w.-]*(\(\S+\))?:', re.IGNORECASE)
    re_define = re.compile(r'^\s*%define\s*(.*)', re.IGNORECASE)
    re_global = re.compile(r'^\s*%global\s*(.*)', re.IGNORECASE)
    # %lang_package macro invocation; generates Supplements for the -lang
    # subpackage, making a manual Recommends on it redundant (#273)
    re_lang_package = re.compile(r'^\s*%(?:lang_package(\s|$)|\{\??lang_package\})', re.IGNORECASE)
    # the -n argument of %lang_package, which names the lang subpackage <arg>-lang
    re_lang_package_name = re.compile(r'\s-n\s*(\S+)')
    # a macro spelled %x, %{x} or %{?x}, to be compared as %{x}
    re_macro_spelling = re.compile(r'%\{?\??(\w+)\}?')
    re_bcond_with = re.compile(r'^\s*%bcond(_with(out)?)?\b\s*(.*)', re.IGNORECASE)
    # only the default value is redundant, AutoReqProv: no changes the dependencies
    re_autoreqprov = re.compile(r'^\s*AutoReqProv:\s*(on|yes|true|1)\s*$', re.IGNORECASE)
    re_debugpkg = re.compile(r'^%{?(debug_package|___debug_install_post)}?\s*$', re.IGNORECASE)
    re_py_requires = re.compile(r'^%{?\??py_requires}?\s*$', re.IGNORECASE)
    re_mingw = re.compile(r'^\s*%{?_mingw.*$', re.IGNORECASE)
    re_patterndefine = re.compile(r'^\s*%{?pattern_\S+}?\s*$', re.IGNORECASE)
    re_patternmacro = re.compile(r'pattern(-\S+)?\(\)', re.IGNORECASE)
    re_patternobsolete = re.compile(r'patterns-openSUSE-\S+', re.IGNORECASE)
    re_tail_macros = re.compile(r'^%{?\??python_subpackages}?(?![\w}])')
    re_head_macros = re.compile(r'^%{?\??(sle15_python_module_pythons|sle15allpythons)}?')
    re_preamble_prefix = re.compile(r'^Prefix:\s*(.*)', re.IGNORECASE)
    # grab all macros with rpm call that query for version, this still might
    # be bit too greedy but it is good enough now
    re_rpm_command = re.compile(r'%\(\s*(rpm|echo\s+`rpm).*--queryformat\s+\'%{?VERSION}?\'.*\)')
    re_requires_eq = re.compile(r'^\s*(%{\?requires_eq:\s*)?%requires_eq\s*(.*)')
    re_requires_ge = re.compile(r'^\s*(%{\?requires_ge:\s*)?%requires_ge\s*(.*)')
    re_onelinecond = re.compile(r'^\s*%{!?[^?]*\?[^:]+:[^}]+}')
    # one-line conditional wrapping a dependency tag, eg.
    # %{?with_foo:BuildRequires: bar}; an abbreviated %if with_foo block
    re_onelinecond_dep = re.compile(
        r'^\s*%{!?[^?]*\?[^:]+:\s*'
        r'(?:BuildRequires|BuildConflicts|Requires|PreReq|Recommends|Suggests|Enhances|Supplements|Conflicts|Provides|Obsoletes)'
        r'(?:\([^)]*\))?\s*:',
        re.IGNORECASE,
    )
    # one-line conditional wrapping a dep pragma, eg.
    # %{?with_foo:#!BuildRequires: bar}; an abbreviated %if with_foo block.
    # Covers all three pragma forms: only the BuildRequires one carries a
    # file dependency, but a continued line of any of them joins the same way.
    re_onelinecond_dep_pragma = re.compile(
        r'^\s*%{!?[^?]*\?[^:]+:\s*#!Build(?:Requires|Conflicts|Ignore):',
        re.IGNORECASE,
    )
    # tag at the end of the prefix re_onelinecond_dep matched; only a BuildRequires
    # (or BuildPreReq) there carries a file dependency the scheduler records
    re_buildrequires_tag_end = re.compile(
        r'(BuildRequires|BuildPreReq)(?:\([^)]*\))?\s*:$', re.IGNORECASE
    )
    # one-line conditional wrapping a BuildRequires dep pragma; the pragma marker
    # sits between the conditional colon and the tag, so the pattern above does not match it
    re_onelinecond_buildrequires_pragma = re.compile(
        r'^\s*%{!?[^?]*\?[^:]+:\s*#!BuildRequires:\s*(.*)', re.IGNORECASE
    )
    # one-line conditional wrapping a %define/%global, eg. %{?foo:%define bar}
    re_onelinecond_define = re.compile(
        r'^\s*%{!?[^?]*\?[^:]+:\s*%(define|global)\b',
        re.IGNORECASE,
    )
    # opener of a multi-line conditional block, eg. %{?with_foo:
    # (no closing } on the line); an abbreviated %if with_foo block
    # a trailing # comment holds no closing brace: a } in it closes the
    # wrapper, so the line is a closed one-liner, not a block opener
    re_multilinecond = re.compile(r'^\s*%{!?[^?]*\?[^:]+:\s*(?:#[^}]*)?$')
    # closing brace of a multi-line conditional block
    re_endmultilinecond = re.compile(r'^\s*}\s*$')

    # %global expands its value immediately, so a global referencing macros
    # that rpm only defines while parsing the preamble tags (Name, Version,
    # Release, Epoch) must not be hoisted above those tags (#239)
    re_global_order_sensitive = re.compile(
        r'%(?:\{(?:[!?]*)(name|version|release|epoch)(?=[}:])|(name|version|release|epoch)(?![\w]))',
        re.IGNORECASE,
    )
    # names of the macros a line references and of the ones it defines
    re_macro_reference = re.compile(r'%\{?[!?]*(\w+)')
    re_macro_definition = re.compile(r'%(?:global|define)\s+(\w+)', re.IGNORECASE)
    # a kernel_module macro: kernel_module itself, or a name carrying it
    # as a whole underscore-separated component, eg. kernel_module_ver
    # or suse_kernel_module_package
    re_kernel_module_macro = re.compile(r'(?:^|_)kernel_module(?:_|$)')
    # %{with foo} and %{without foo} read the with_foo switch of a bcond
    re_bcond_reference = re.compile(r'%\{with(?:out)?\s+(\w+)\}')
    # Special bracketed deps dection
    re_brackety_requires = re.compile(
        r'\b(python[\d.]*dist|font|metainfo|pkgconfig|cmake|perl|tex|rubygem)\('
    )
    re_version_separator = re.compile(r'(\S+)((\s*[<>=\s]+)(\S+))*')
    # packageand(pkg1:pkg2) only; a ':' inside an operand makes longer forms ambiguous to split
    re_packageand = re.compile(r'^packageand\(\s*([^:\s]+)\s*:\s*([^:\s]+)\s*\)\s*$')
    # otherproviders(foo)
    re_otherproviders = re.compile(r'^otherproviders\(\s*(\S+)\s*\)\s*$')
    # '%' is a plain name character and a brace must close, so a name splits only one way
    re_pypi_modname = re.compile(r'^(?P<pkgname>(?:[\w.\-+%]|\{\w+\})+)\-(%{?\w+}?|[\d\.]+)')
    # a plain %define/%global of one macro to a single-token value; a
    # parametric definition captures its parameter list so the caller can
    # refuse it, and a multi-token value does not match at all
    re_macro_define = re.compile(
        r'^\s*%(define|global)\s+(\w+)(\([^)]*\))?(?:\s+(\S+))?\s*$', re.IGNORECASE
    )
    re_undefine = re.compile(r'^\s*%undefine\b\s*(\w+)?', re.IGNORECASE)
    # the macro an %undefine anywhere in a line names, eg behind a
    # one-line condition
    re_macro_undefine = re.compile(r'%undefine\s+(\w+)', re.IGNORECASE)
    # a simple macro use, %{name} or %name; anything else after a '%' (a
    # conditional, a shell or lua body, the %% escape) is not this shape
    re_simple_macro_use = re.compile(r'%\{(\w+)\}|%(\w+)')
    # a resolved PyPI package name: one path segment of name characters
    re_pypi_name = re.compile(r'^[\w.+\-]+$')

    # rpmdescription
    re_authors = re.compile(r'^\s*Author(s)?:\s*')

    # rpmbuild
    re_jobs = re.compile(r'%{?(_smp_mflags|\?_smp_flags|\?jobs:\s*-j\s*%(jobs|{jobs}))}?')
    # 'make' call led by shell variable assignments, e.g.
    # 'CFLAGS="%{optflags}" make V=1 target'; the assignments have to be
    # plain NAME=value words (no spaces around '=') so that random text
    # containing the word make is never matched
    _make_env_value = r'(?:[^\s"\'\\;&|]+|"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')'
    _make_env_prefix = r'(?:[A-Za-z_][A-Za-z0-9_]*=' + _make_env_value + r'\s+)+'
    # One unit of shell text that cannot contain a real (unquoted,
    # unescaped) command separator: a single- or double-quoted string,
    # an escaped character, or any other single character except a
    # separator, a quote or a backslash.
    _make_text_unit = r"(?:'[^']*'|\"(?:[^\"\\]|\\.)*\"|\\.|[^;&|'\"\\])"
    # A shell command separator: '&&' and '||' match as one, since
    # '&' and '|' cannot be consumed as text. A lone '&' or '|' only
    # matches when not followed by the same character, so a run of
    # '&' splits exactly one way instead of backtracking superlinearly
    # over every '&&' vs '&' partition.
    _make_separator = r'(?:&&|\|\||;|&(?![&])|\|(?![|]))'
    # 'make' led by another shell command (after ;, & or |) or invoked
    # by an absolute or %{_bindir} path, e.g. 'cd tests && make check'
    # or '/usr/bin/make check' (which _complete_cleanup rewrites to
    # '%{_bindir}/make check' first); prose mentioning make
    # ('echo make all') still does not match. Groups: 1 is the prefix
    # to keep, 2 the path to drop, 3 the arguments. The plain start
    # alternative comes first so the first make call in the line wins
    # ('make ... || make' converts the first one, as before). The
    # separator-led prefix is one or more (text, separator) segments,
    # matched lazily so the first make call after a separator wins,
    # so only a separator outside quotes and escapes counts: 'make'
    # inside quotes or after an escaped separator ("echo 'run; make
    # ...'", 'echo foo\; make ...') never matches, while several real
    # commands before it do ('cd tests; cd src && make check'). The
    # segments never span an earlier '%make_build', so a line already
    # converted ('%make_build || make') is left alone and the transform
    # stays idempotent. A separator-led make may itself be led by
    # assignments ('cd tests && CFLAGS="-O2" make check'); those stay
    # in group 1 and are kept verbatim. Assignments at the start of the
    # line still match only re_make_env, so 'FOO=bar make all' does not
    # match here. The path also accepts the conditional '%{?_bindir}'
    # spelling.
    # The whitespace after the last separator is consumed once, after
    # the repetition: a trailing '\s*' inside the segments would let
    # the spaces after a separator be split between segments many ways
    # and backtrack exponentially on long lines.
    _make_sep_prefix = (
        r'(?:(?:(?!%make_build)' + _make_text_unit + r')*?' + _make_separator + r')+?\s*'
    )
    _make_build_sep_prefix = r'(?:' + _make_text_unit + r'*?' + _make_separator + r')+?\s*'
    re_make = re.compile(
        r'((?:\s*|' + _make_sep_prefix + r'(?:' + _make_env_prefix + r')?))'
        r'((?:(?:/usr)?/bin/|%{?\??_?bindir}?/)?)make(\s.*|)$'
    )
    re_make_build = re.compile(
        r'((?:\s*|' + _make_build_sep_prefix + r'(?:' + _make_env_prefix + r')?))'
        r'((?:(?:/usr)?/bin/|%{?\??_?bindir}?/)?)%make_build(\s.*|)$'
    )
    re_make_env = re.compile(r'^(\s*' + _make_env_prefix + r')make(\s.*|)$')
    re_make_build_env = re.compile(r'^(\s*' + _make_env_prefix + r')%make_build(\s.*|)$')
    # whitespace-inclusive variants for stripping flags already covered by %make_build
    re_smp_mflags_ws = re.compile(r'\s+%\{\?_smp_mflags\}')
    re_verbose_ws = re.compile(r'\s+V=1(?!\w)')
    re_verbose_long_ws = re.compile(r'\s+VERBOSE=1(?!\w)')
    # mid-line only as a shell assignment; 'VAR = $RPM_OPT_FLAGS ...' is Makefile or heredoc text
    re_optflags_quotes = re.compile(
        r'=\s*\$(?:RPM_OPT_FLAGS\b|\{RPM_OPT_FLAGS\})$'
        r'|(?<=[\w+])=\$(?:RPM_OPT_FLAGS\b|\{RPM_OPT_FLAGS\})(?=[\s;&|)])'
    )
    re_optflags = re.compile(r'\$(?:RPM_OPT_FLAGS\b|\{RPM_OPT_FLAGS\})')
    # a statement-level assignment to RPM_OPT_FLAGS makes the variable
    # spec-managed for the rest of the section: later references read
    # the progressively filtered value, not the raw %{optflags}. Only
    # a bare 'export' marks it for export without assigning, and a
    # 'VAR = ...' spelling is no shell assignment at all. The assignment
    # need not start the line: it may follow a command separator
    # ('FOO=1; RPM_OPT_FLAGS="..."'), sit in an environment prefix
    # ('CFLAGS="-O2" RPM_OPT_FLAGS="..." make', optionally led by
    # 'export'), or follow the 'env' command ('env RPM_OPT_FLAGS="..."
    # make'). A statement starts at the line start or after a separator
    # (';', '&&', '||', '&', '|'); the lookbehind also matches after
    # the last character of a doubled separator. Over-detecting is
    # safe here: a spurious match only leaves later references in
    # their shell form, which reads the same value. A statement may also
    # open with a shell keyword ('then', 'do', 'else', 'elif', '{') or a '(' and
    # be declared by export, declare, typeset, local or readonly.
    _optflags_stmt_start = r'(?:^|(?<=[;&|(]))\s*(?:(?:then|do|else|elif|\{)\s+)*'
    _optflags_declare = r'(?:(?:export|declare|typeset|local|readonly)(?:\s+-[a-zA-Z]+)*\s+)?'
    re_optflags_assign = re.compile(
        _optflags_stmt_start + _optflags_declare + r'RPM_OPT_FLAGS\+?='
        r'|' + _optflags_stmt_start + _optflags_declare + _make_env_prefix + r'RPM_OPT_FLAGS\+?='
        r'|' + _optflags_stmt_start + r'env\s+RPM_OPT_FLAGS\+?='
    )
    re_suseupdateconfig = re.compile(r'%{?\??suse_update_config')
    re_configure = re.compile(r'(^|(.*\s)?)./configure(\s.*|)$')
    re_cmake = re.compile(r'(^|(.*\s)?)cmake(\s.*|)$')
    re_qmake5 = re.compile(r'(^|(.*\s)?)qmake-qt5(\s.*|)$')
    re_meson = re.compile(r'(^|(.*\s)?)meson(\s.*|)$')
    re_pytest = re.compile(
        r'%python_(expand|exec)\s+(PYTHONPATH=%{buildroot}%{\$?python_sitelib}\s+)?(\$?python\s+)?(%{_bindir}/?|-m\s+)?py\.?test(?!\w)(-(%{\$?python_version}|%{\$?python_bin_suffix})?)?(\s+(?:-v|-o addopts=-v)(?=\s|$))?'
    )
    re_pytest_arch = re.compile(
        r'%python_(expand|exec)\s+(PYTHONPATH=%{buildroot}%{\$?python_sitearch}\s+)?(\$?python\s+)?(%{_bindir}/?|-m\s+)?py\.?test(?!\w)(-(%{\$?python_version}|%{\$?python_bin_suffix})?)?(\s+(?:-v|-o addopts=-v)(?=\s|$))?'
    )
    # 'discover' is dropped only when plain 'python -m unittest' would discover the same way
    re_pyunittest = re.compile(
        r'%python_(expand|exec)\s+(PYTHONPATH=%{buildroot}%{\$?python_sitelib}\s+)?(\$?python\s+)?-m\s+unittest(?!\w)(\s+discover(?=(?:\s+-v)?\s*$))?'
    )
    re_pyunittest_arch = re.compile(
        r'%python_(expand|exec)\s+(PYTHONPATH=%{buildroot}%{\$?python_sitearch}\s+)?(\$?python\s+)?-m\s+unittest(?!\w)(\s+discover(?=(?:\s+-v)?\s*$))?'
    )
    re_python_expand = re.compile(
        r'%(\{)?(python_sitelib|python_sitearch|python_bin_suffix|python_version)(?(1)\}|(?!\w))'
    )
    # the interpreter, not a 'python' argument such as a directory name
    re_python_interp_expand = re.compile(
        r'(^%\{?python_expand\s+(?:\w+=\S*\s+)*|[;&|(]\s*)python(?=\s)'
        r'|(?<=\s)python(?=\s+(?:-|\S*\.py\b))'
    )
    re_python_module = re.compile(r'(?:.*\s)?%{?\??(prefixed_)?python_module\s.*')

    # rpmcopyright
    re_copyright_string = re.compile(r'^#\s*Copyright\ \(c\)\s*(.*)', re.IGNORECASE)
    # Any other comment line starting with a copyright notice. The notice
    # does not have to lead with a year: any non-empty remainder is kept
    # and normalized to the canonical '# Copyright (c) ...' form, because
    # a copyright notice must never be silently dropped (boo#1194504).
    # The word boundary keeps '# Copyrights ...' style lines from matching
    # and the optional second '#' covers commented-out notices like
    # '# # Copyright (c) 2023 Foo'. The remainder is group 1.
    re_copyright_notice = re.compile(
        r'^#\s*#?\s*copyright\b\s*:?\s*(?:\(c\)\s*|©\s*)?(\S.*)', re.IGNORECASE
    )
    # Year-led continuation of a copyright line, e.g.
    #   # Copyright (c) 2022 SUSE LLC
    #   # 2022 William Brown
    # Only meaningful right after a copyright notice; the remainder is
    # group 1 for normalization. The year part may be a list
    # ('2018, 2020') or a range, spaced or not ('2022 - 2024'), and
    # group 2 is the holder text after the years: the caller decides
    # whether its first word looks like a holder name.
    re_copyright_continuation = re.compile(
        r'^#\s*(\d{4}(?:\s*-\s*\d{4})?(?:\s*,\s*\d{4}(?:\s*-\s*\d{4})?)*,?\s+(\S.*))'
    )
    # A year-led comment line. RpmCopyright.add uses it to tell whether a
    # line that failed the holder test above still belongs to the
    # copyright block, instead of ending it.
    re_copyright_year_led = re.compile(r'^#\s*\d{4}\b')
    # The words a SUSE copyright holder line consists of: the copyright
    # boilerplate plus the holder wordings, current ('SUSE LLC and
    # contributors') and legacy ('SUSE LINUX Products GmbH', 'SUSE Linux
    # AG', the Nuernberg/Nuremberg spellings). RpmCopyright strips these
    # from a copyright line and treats the line as a SUSE holder line
    # when nothing remains, the rule the Perl format_spec_file uses.
    # The alternatives match whole words only: a holder word that merely
    # contains one of them, or digits inside a holder name, are never
    # stripped, so a line naming another holder alongside SUSE keeps
    # that holder in its remainder.
    re_suse_copyright_boilerplate = re.compile(
        r'\s*(?:\b\d+\b|\(c\)|\b(?:copyrights?|suse|llc|and|ag|contributors|'
        r'linux|products|gmbh|nuremberg|germany)\b|\bn..?rnberg\b|\W+)\s*',
        re.IGNORECASE,
    )
    re_rootforbuild = re.compile(r'^#\s*needsrootforbuild\s*$', re.IGNORECASE)
    re_binariesforbuild = re.compile(r'^#\s*needsbinariesforbuild\s*$', re.IGNORECASE)
    re_nodebuginfo = re.compile(r'^#\s*nodebuginfo\s*$', re.IGNORECASE)
    re_sslcerts = re.compile(r'^#\s*needssslcertforbuild\s*$', re.IGNORECASE)
    re_icecream = re.compile(r'^#\s*icecream\s*$', re.IGNORECASE)
    re_vimmodeline = re.compile(r'^#\s*vim:', re.IGNORECASE)
    re_skipcleaner = re.compile(r'^#\s*nospeccleaner(?:\s.*|:\s*.*|-\s.*|[:\-])?$', re.IGNORECASE)
    # warning in the header comment block declaring the spec file auto generated
    re_autogenerated = re.compile(r'do not edit this auto generated spec file', re.IGNORECASE)

    # rpminstall
    re_clean = re.compile(r'(^|[\s;&|(])rm\s+[-\w ]*"?(%{buildroot}|\$b)"?$')
    re_install = re.compile(
        r'{0}*(%{{makeinstall}}|make{0}+install){0}*$'.format(
            r'(DESTDIR="?%{buildroot}"?|%{\?_smp_mflags}|\s|V=1|VERBOSE=1|-j\s*\d+)'
        )
    )
    re_rm = re.compile(r'rm\s+[-\w ]*"?(%{buildroot}|\$b)"?/?"?%{_lib(dir)?}.*\*\.la;?$')
    re_find = re.compile(
        r'find\s+"?(%{buildroot}|\$b)\S*\s*.*\s+-i?name\s+["\'\\]?\*\.la(?![\w.*])($|.*[^\\]$)'
    )
    re_find_double = re.compile(r'-i?name')
    re_find_delete = re.compile(r'-delete\b|-exec\s+rm\b|\|\s*xargs\b.*\brm\b')
    re_find_branch = re.compile(r'\s-(o|or|a|and)(?=\s|$)')
    re_rm_double = re.compile(r'(\.|{)a')

    # rpmprep
    re_patch_prep = re.compile(r'^%patch(\d+)\s*(.*)$')
    re_setup = re.compile(r'\s*-n\s+"?%{name}-%{version}"?($|\s)')
    re_dephell_setup = re.compile(r'\s*dephell[s]?.*convert')

    # rpmfiles
    re_man_compression = re.compile(r'(\.\d)(\.?\*|\.gz|%{?ext_man}?)$')
    # Group 1 is the matched suffix: '.*', '.gz', an ext_info macro, or
    # a bare '*' glob. The caller keeps the wildcard for the bare form:
    # '.info*' also matches split volumes such as foo.info-1.gz, which
    # '.info%{?ext_info}' would not.
    re_info_compression = re.compile(r'\.info(\.?\*|\.gz|%{?ext_info}?)$')
    re_defattr = re.compile(r'^\s*%defattr\s*\(\s*-\s*,\s*root\s*,\s*root\s*(,\s*-\s*)?\)\s*')
    re_doclicense = re.compile(r'(\S+)?(LICEN(S|C)E|COPYING)(\*|\.(\*|\S+))?($|\s)', re.IGNORECASE)
    re_file_qualifier = re.compile(
        r'%(attr|caps|config|dir|ghost|lang|missingok|verify)(\s*\(|\s|$)'
    )
    # python sitelib
    re_python_sitelib_glob = re.compile(r'^(?P<macro>%{(python\d*)_(sitelib|sitearch)})/\*$')
    re_python_package_name = re.compile(r'^python\d*-(.*)')

    # rpmscriptlets
    re_ldconfig = re.compile(r'(^|(.*\s)?)%{?\??run_ldconfig}?(\s.*|)$', re.IGNORECASE)
    # patches/sources
    re_ptch = re.compile(r'%{P:(\d+)}')
    re_src = re.compile(r'%{S:(\d+)}')

    # comment detection
    re_comment = re.compile(r'^$|^\s*#')

    # macro detection
    re_macro = re.compile(
        # find start of macro:
        #   either beggining of string or something which is not '%' or :
        #   where : is used after macro declaration we should not curlify
        r'(^|([^%:]))'
        +
        # macro itself: '%' followed by either a name from the shared
        # macro-token grammar (a single digit, or a letter/underscore
        # followed by word characters)
        r'%('
        + MACRO_POSITIONAL
        + '|'
        +
        # or a file directive with its possibly space separated argument
        r'(?:attr|caps|config|defattr|lang|verify)\s*\([^)]*\)|'
        +
        # or by chars where first is a-z or A-Z or underscore; a name
        # directly followed by '(' is an invocation carrying an argument
        # list (or a plain name with a literal parenthesised suffix),
        # never a bare reference, so it is not matched for curlification;
        # the possessive quantifier keeps the lookahead aimed at the
        # whole name instead of letting the match shorten it
        MACRO_WORD_NAME
        + r'+(?!\()'
        +
        # beyond the end of the macro
        r')(|(\W))'
    )

    # cleaning path regexps
    endmacro = r'([/\s%"]|$)'
    re_oldprefix = re.compile(r'%{?_exec_prefix}?' + endmacro)
    re_prefix = re.compile(r'(?<!\w)/usr' + endmacro)
    re_bindir = re.compile(r'%{?_prefix}?/bin' + endmacro)
    re_sbindir = re.compile(r'%{?_prefix}?/sbin' + endmacro)
    re_libexecdir = re.compile(r'%{?_prefix}?/libexec' + endmacro)
    re_includedir = re.compile(r'%{?_prefix}?/include' + endmacro)
    re_datadir = re.compile(r'%{?_prefix}?/share' + endmacro)
    re_mandir = re.compile(r'%{?_datadir}?/man' + endmacro)
    re_infodir = re.compile(r'%{?_datadir}?/info' + endmacro)
    re_docdir = re.compile(r'%{?_datadir}?/doc/packages' + endmacro)
    # not inside other paths or URLs such as %{name}/etc or https://host/var
    pathstart = r'(?:^|(?<=[\s"\'=:,({])|(?<=%\{buildroot\})|(?<=%buildroot))'
    re_initdir = re.compile(pathstart + r'/etc/init.d' + endmacro)
    re_sysconfdir = re.compile(pathstart + r'/etc' + endmacro)
    re_localstatedir = re.compile(pathstart + r'/var' + endmacro)
    re_libdir = re.compile(r'%{?_prefix}?/(%{?_lib}?|lib64)' + endmacro)
    re_unitdir = re.compile(r'%{?_prefix}?/lib/systemd/system' + endmacro)
    re_tmpfilesdir = re.compile(r'%{?_prefix}?/lib/tmpfiles.d' + endmacro)
    re_sysusersdir = re.compile(r'%{?_prefix}?/lib/sysusers.d' + endmacro)
    re_udevrulesdir = re.compile(r'%{?_prefix}?/lib/udev/rules.d' + endmacro)
    re_sysctldir = re.compile(r'%{?_prefix}?/lib/sysctl.d' + endmacro)
    re_perlvendorlib = re.compile(
        r'%{?_prefix}?/lib/perl5/vendor_perl/%{?perl_version}?' + endmacro
    )
    re_emacssitelispdir = re.compile(r'%{?_datadir}?/emacs/site-lisp' + endmacro)
    re_ocamlstdlib = re.compile(r'%{?_prefix}?/lib64/ocaml' + endmacro)
    re_apparmorprofilesdir = re.compile(r'%{?_sysconfdir}?/apparmor.d' + endmacro)
    re_nodejssitelib = re.compile(r'%{?_prefix}?/lib/node_modules' + endmacro)
    re_initddir = re.compile(r'%{?_initrddir}?' + endmacro)
    re_rpmbuildroot = re.compile(
        r'(\$(?:RPM_BUILD_ROOT\b|\{RPM_BUILD_ROOT\})|"%{?buildroot}?")([/\s%]|$)'
    )
    re_rpmbuildroot_quotes = re.compile(r'"\$(?:RPM_BUILD_ROOT\b|\{RPM_BUILD_ROOT\})"')
    # deprecated greps, only where invoked as a command
    cmdstart = (
        r'((?:^|[|;&(`!{]|\b(?:if|then|else|elif|do|while|until)\s'
        r'|\b(?:sudo|env|xargs)(?:\s+-\S+)*\s|\s-exec(?:dir)?\s)'
        r'\s*(?:\w+=\S*\s+)*(?:(?:/usr)?/bin/|%\{_bindir\}/)?)'
    )
    re_deprecated_egrep_regex = re.compile(cmdstart + r'egrep(?=\s|$)')
    re_deprecated_fgrep_regex = re.compile(cmdstart + r'fgrep(?=\s|$)')

    def __init__(self, keywords: list[str], argument_macros: list[str] | None = None) -> None:
        """Compile all the keywords that are to be unbraced."""
        # the negative lookbehind keeps us from touching '%%{macro}'
        # where '%%' is the rpm escape for a literal percent sign
        # and thus not a macro invocation at all (gh#315)
        # rpm matches section names in any case, macro names only exactly:
        # %{PATCH1} is the patch path, not the %patch1 directive
        alternatives = [k for k in keywords if k not in SECTION_NAMES]
        if sections := [k for k in keywords if k in SECTION_NAMES]:
            alternatives.append('(?i:' + '|'.join(sections) + ')')
        # a use glued to a word character keeps its braces: the
        # unbraced form would merge the suffix into the macro name,
        # so rpm would read a different macro; a use glued to a
        # delimiter or closing the value unbraces as before
        self.re_unbrace_keywords = re.compile(r'(?<!%)%{(' + '|'.join(alternatives) + r')}(?!\w)')
        # braced uses of an argument-taking macro that keep their braces:
        # what follows is separated content (whitespace and further
        # tokens) or the closing quote of the value the use sits in, and
        # unbraced rpm would hand that content to the macro as its
        # arguments; a word character behind the use would merge into
        # the macro name instead, so those uses keep their braces too;
        # a use glued to a delimiter or closing a line takes no
        # arguments in either spelling and is not matched here
        self.argument_macros = get_argument_macros(tuple(argument_macros or ()))

    @cached_property
    def re_braced_argument_macro(self) -> re.Pattern[str] | None:
        """Compile only when a braced use needs checking."""
        return self.argument_macros.patterns[0]
