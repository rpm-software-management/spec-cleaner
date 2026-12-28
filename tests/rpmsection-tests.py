import time
from collections.abc import Callable
from typing import Any

import pytest

from spec_cleaner.rpmcheck import RpmCheck
from spec_cleaner.rpmcleaner import RpmSpecCleaner
from spec_cleaner.rpmregexp import Regexp
from spec_cleaner.rpmsection import Section
from spec_cleaner.rpmshellscan import (
    _ENV_DIALECT,
    _SHELL_DIALECT,
    _attached_value_is_complete,
    _closing_quote_end,
    _lex,
    _lex_quoted,
    _LexerDialect,
    _pending_quote,
    sed_regex_spans,
    shield_sed_grep_patterns,
)


def _section(default_options: Callable[..., dict[str, Any]], defined_macros: set[str]) -> Section:
    options = RpmSpecCleaner(default_options()).options
    options['defined_macros'] = defined_macros
    return Section(options)


# The trigger line is spelled in the form only this rule can match, otherwise an earlier
# rule rewrites it and the guard of this rule becomes unobservable.
KNOWN_DIR_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    ('echo %_exec_prefix', 'echo %{_prefix}', ('_exec_prefix', '_prefix')),
    ('echo /usr', 'echo %{_prefix}', ('_prefix',)),
    ('echo %{_prefix}/bin', 'echo %{_bindir}', ('_prefix', '_exec_prefix', '_bindir')),
    ('echo %{_prefix}/sbin', 'echo %{_sbindir}', ('_prefix', '_exec_prefix', '_sbindir')),
    (
        'echo %{_prefix}/libexec',
        'echo %{_libexecdir}',
        ('_prefix', '_exec_prefix', '_libexecdir'),
    ),
    ('echo %{_prefix}/include', 'echo %{_includedir}', ('_prefix', '_includedir')),
    ('echo %{_prefix}/share', 'echo %{_datadir}', ('_prefix', '_datarootdir', '_datadir')),
    ('echo %{_datadir}/man', 'echo %{_mandir}', ('_datadir', '_mandir')),
    ('echo %{_datadir}/info', 'echo %{_infodir}', ('_datadir', '_infodir')),
    ('echo %{_datadir}/doc/packages', 'echo %{_docdir}', ('_datadir', '_docdir')),
    ('echo /etc/init.d', 'echo %{_initddir}', ('_sysconfdir', '_initddir')),
    ('echo /etc', 'echo %{_sysconfdir}', ('_sysconfdir',)),
    ('echo /var', 'echo %{_localstatedir}', ('_localstatedir',)),
    (
        'echo %{_prefix}/lib64/ocaml',
        'echo %{ocaml_standard_library}',
        ('_prefix', 'ocaml_standard_library'),
    ),
    ('echo %{_prefix}/lib64', 'echo %{_libdir}', ('_prefix', '_exec_prefix', '_lib', '_libdir')),
    (
        'echo %{_prefix}/lib/systemd/system',
        'echo %{_unitdir}',
        ('_prefix', '_unitdir'),
    ),
    ('echo %{_prefix}/lib/tmpfiles.d', 'echo %{_tmpfilesdir}', ('_prefix', '_tmpfilesdir')),
    ('echo %{_prefix}/lib/sysusers.d', 'echo %{_sysusersdir}', ('_prefix', '_sysusersdir')),
    (
        'echo %{_prefix}/lib/udev/rules.d',
        'echo %{_udevrulesdir}',
        ('_prefix', '_udevrulesdir'),
    ),
    ('echo %{_prefix}/lib/sysctl.d', 'echo %{_sysctldir}', ('_prefix', '_sysctldir')),
    (
        'echo %{_prefix}/lib/perl5/vendor_perl/%{perl_version}',
        'echo %{perl_vendorlib}',
        ('_prefix', 'perl_version', 'perl_vendorlib'),
    ),
    (
        'echo %{_datadir}/emacs/site-lisp',
        'echo %{_emacs_sitelispdir}',
        ('_datadir', '_emacs_sitelispdir'),
    ),
    (
        'echo %{_sysconfdir}/apparmor.d',
        'echo %{apparmor_profilesdir}',
        ('_sysconfdir', 'apparmor_profilesdir'),
    ),
    (
        'echo %{_prefix}/lib/node_modules',
        'echo %{nodejs_sitelib}',
        ('_prefix', 'nodejs_sitelib'),
    ),
    ('echo %_initrddir', 'echo %{_initddir}', ('_initrddir', '_initddir')),
]

KNOWN_DIR_MACROS = sorted({macro for _, _, macros in KNOWN_DIR_RULES for macro in macros})


@pytest.mark.parametrize(('line', 'expected', 'macros'), KNOWN_DIR_RULES)
def test_rewrite_with_default_macros(
    default_options: Callable[..., dict[str, Any]],
    line: str,
    expected: str,
    macros: tuple[str, ...],
) -> None:
    """Each rule rewrites its own line while none of the macros it reads is redefined."""
    assert _section(default_options, set()).replace_known_dirs(line) == expected


@pytest.mark.parametrize(('line', 'expected', 'macros'), KNOWN_DIR_RULES)
def test_rewrite_disabled_by_redefined_macro(
    default_options: Callable[..., dict[str, Any]],
    line: str,
    expected: str,
    macros: tuple[str, ...],
) -> None:
    """Redefining any of the macros a rule reads switches that rule off."""
    # A neighbouring rule may still rewrite the line, so assert on the target replacement
    # being absent rather than on the line staying untouched.
    for macro in macros:
        assert expected not in _section(default_options, {macro}).replace_known_dirs(line)


def test_every_guard_macro_is_covered() -> None:
    """Every macro name in the rules table is exercised as a redefinition."""
    assert len(KNOWN_DIR_MACROS) == 28


def test_fontsdir_is_not_a_rewrite_target(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """%{_fontsdir} needs fontpackages-devel, so a fonts path macroises only to %{_datadir} (gh#528)."""
    section = _section(default_options, set())
    assert section.replace_known_dirs('echo /usr/share/fonts') == 'echo %{_datadir}/fonts'
    assert section.replace_known_dirs('echo %{_datadir}/fonts') == 'echo %{_datadir}/fonts'
    assert '%{_fontsdir}' not in section.replace_known_dirs(
        'install -D foo %{buildroot}/usr/share/fonts/foo.ttf'
    )


# gh#541: the match-pattern argument of sed/grep (and its spellings
# egrep, fgrep) carries literals matching upstream text or
# source-tree paths; the path rewrite must leave them alone, while
# paths elsewhere on the line are still rewritten.
SED_GREP_PATTERNS = [
    (
        "sed -i 's|/usr/share/doc|/usr/share/man|' file",
        "sed -i 's|/usr/share/doc|%{_datadir}/man|' file",
    ),
    (
        "grep -r '/usr/share/doc' .",
        "grep -r '/usr/share/doc' .",
    ),
    (
        "grep '/usr/lib64/foo' file",
        "grep '/usr/lib64/foo' file",
    ),
    (
        "sed 's:/usr/bin/foo:/usr/bin/bar:' /usr/share/doc/file",
        "sed 's:/usr/bin/foo:%{_bindir}/bar:' %{_datadir}/doc/file",
    ),
    (
        "egrep '/usr/share/doc' file",
        "egrep '/usr/share/doc' file",
    ),
    (
        "grep -e '/usr/share/doc' file",
        "grep -e '/usr/share/doc' file",
    ),
    (
        "sed -e 's|/usr/share/doc|x|' file",
        "sed -e 's|/usr/share/doc|x|' file",
    ),
    (
        'grep "/usr/share/doc" file',
        'grep "/usr/share/doc" file',
    ),
    (
        'grep /usr/share/doc file',
        'grep /usr/share/doc file',
    ),
    (
        'grep foo /usr/share/doc/file',
        'grep foo %{_datadir}/doc/file',
    ),
    # the replacement of an s command is a real path: it still rewrites,
    # while the regex stays literal (gh#541)
    (
        'sed -i "s|@libdir@|/usr/lib64|g" Makefile',
        'sed -i "s|@libdir@|%{_prefix}/lib64|g" Makefile',
    ),
    (
        "sed -i 's|@docdir@|/usr/share/doc|' file",
        "sed -i 's|@docdir@|%{_datadir}/doc|' file",
    ),
    (
        "sed 's|/usr/share/a|/usr/share/b|; s|/usr/lib64/c|/usr/lib64/d|' file",
        "sed 's|/usr/share/a|%{_datadir}/b|; s|/usr/lib64/c|%{_libdir}/d|' file",
    ),
    # a '/' inside a [...] bracket expression is a literal member,
    # not the end of the regex: the pattern stays literal and a file
    # argument still rewrites (gh#541)
    (
        "sed 's/[/]/x/' /usr/share/doc/file",
        "sed 's/[/]/x/' %{_datadir}/doc/file",
    ),
    # an address regex stays literal; a y command is shielded whole;
    # a file named by the w flag still rewrites
    (
        "sed '/usr/share/doc/d' file",
        "sed '/usr/share/doc/d' file",
    ),
    (
        "sed 'y|/usr/share|abc|' file",
        "sed 'y|/usr/share|abc|' file",
    ),
    (
        "sed 's|a|b|w /usr/share/doc/out' file",
        "sed 's|a|b|w %{_datadir}/doc/out' file",
    ),
    # a second -e is a pattern too
    (
        "sed -e 's|/usr/share/a|x|' -e 's|/usr/lib64/b|y|' file",
        "sed -e 's|/usr/share/a|x|' -e 's|/usr/lib64/b|y|' file",
    ),
    # -m consumes its value; the pattern after it is still shielded
    (
        "grep -m 1 '/usr/share/doc' file",
        "grep -m 1 '/usr/share/doc' file",
    ),
    # --regexp takes its value attached or separate
    (
        "grep --regexp='/usr/share/doc' file",
        "grep --regexp='/usr/share/doc' file",
    ),
    (
        "grep --regexp '/usr/share/doc' file",
        "grep --regexp '/usr/share/doc' file",
    ),
    # -f provides the program: its value and the file after it rewrite
    (
        'grep -f /usr/share/patterns /usr/share/doc/file',
        'grep -f %{_datadir}/patterns %{_datadir}/doc/file',
    ),
    # with -e given, the first non-option argument is a file, not a script
    (
        "sed -e 's|/usr/share/a|x|' /usr/share/doc/file",
        "sed -e 's|/usr/share/a|x|' %{_datadir}/doc/file",
    ),
    # a file argument after the pattern still rewrites
    (
        "grep -v '/usr/share/doc' /usr/share/doc/file",
        "grep -v '/usr/share/doc' %{_datadir}/doc/file",
    ),
    # a second invocation on the same line is shielded too
    (
        "sed 's|/usr/share|x|' file; grep '/usr/lib64/y' file2",
        "sed 's|/usr/share|x|' file; grep '/usr/lib64/y' file2",
    ),
    # a command name inside a pattern is not scanned
    (
        "grep 'sed' /usr/share/doc/file",
        "grep 'sed' %{_datadir}/doc/file",
    ),
    # rg is not used in spec files: its pattern rewrites like any other word
    (
        "rg '/usr/share/doc' .",
        "rg '%{_datadir}/doc' .",
    ),
    # -- ends the options: the argument after it is the pattern
    (
        "grep -- '/usr/share/doc' file",
        "grep -- '/usr/share/doc' file",
    ),
    # -- after -e: the argument after it is a file, not a pattern
    (
        "grep -e '/usr/share/a' -- /usr/share/doc/file",
        "grep -e '/usr/share/a' -- %{_datadir}/doc/file",
    ),
    # --file takes its value attached or separate; the file after it rewrites
    (
        'grep --file=/usr/share/patterns /usr/share/doc/file',
        'grep --file=%{_datadir}/patterns %{_datadir}/doc/file',
    ),
    (
        'grep --file /usr/share/patterns /usr/share/doc/file',
        'grep --file %{_datadir}/patterns %{_datadir}/doc/file',
    ),
    # --binary-files, --exclude-from and --group-separator take a value
    (
        "grep --binary-files text '/usr/share/doc' file",
        "grep --binary-files text '/usr/share/doc' file",
    ),
    (
        "grep --exclude-from /usr/share/patterns '/usr/share/doc' file",
        "grep --exclude-from %{_datadir}/patterns '/usr/share/doc' file",
    ),
    (
        "grep --group-separator SEP '/usr/share/doc' file",
        "grep --group-separator SEP '/usr/share/doc' file",
    ),
    # --color takes no value for grep: the word after it is the pattern
    (
        "grep --color always '/usr/share/doc'",
        "grep --color always '%{_datadir}/doc'",
    ),
    # a pattern-taking option after the first positional is still seen
    (
        "grep '/usr/share/doc' -e '/usr/share/a' file",
        "grep '/usr/share/doc' -e '/usr/share/a' file",
    ),
    (
        "sed 's|/usr/share/a|x|' -e 's|/usr/share/b|y|' file",
        "sed 's|/usr/share/a|x|' -e 's|/usr/share/b|y|' file",
    ),
    (
        "grep -e '/usr/share/a' --binary-files text -e '/usr/share/doc' file",
        "grep -e '/usr/share/a' --binary-files text -e '/usr/share/doc' file",
    ),
    (
        "grep -v '/usr/share/doc' -e '/usr/share/a' file",
        "grep -v '/usr/share/doc' -e '/usr/share/a' file",
    ),
    (
        "grep '/usr/share/doc' --regexp '/usr/share/a' file",
        "grep '/usr/share/doc' --regexp '/usr/share/a' file",
    ),
    (
        "grep -e '/usr/share/a' file -e '/usr/share/doc'",
        "grep -e '/usr/share/a' file -e '/usr/share/doc'",
    ),
    # an absolute path to the tool takes the same shield
    (
        "/usr/bin/sed 's|/usr/share/doc|x|' file",
        "%{_bindir}/sed 's|/usr/share/doc|x|' file",
    ),
    # a command name as a path component is a file, not a command:
    # the file after it still rewrites
    (
        'echo /usr/share/sed /usr/share/doc/file',
        'echo %{_datadir}/sed %{_datadir}/doc/file',
    ),
    (
        "sed 's|/usr/share/a|x|' /usr/share/sed /usr/share/doc/file",
        "sed 's|/usr/share/a|x|' %{_datadir}/sed %{_datadir}/doc/file",
    ),
    (
        "grep '/usr/share/a' /usr/bin/grep /usr/share/doc/file",
        "grep '/usr/share/a' %{_bindir}/grep %{_datadir}/doc/file",
    ),
    # a tool name as an argument is not a command: the path after it rewrites
    (
        'ln -s /usr/bin/sed /usr/share/doc/link',
        'ln -s %{_bindir}/sed %{_datadir}/doc/link',
    ),
    (
        'cp sed /usr/share/doc/x',
        'cp sed %{_datadir}/doc/x',
    ),
    (
        'echo grep /usr/share/doc',
        'echo grep %{_datadir}/doc',
    ),
    # an assignment, shell keyword or bare wrapper word before the
    # command still finds it, so its pattern stays literal
    (
        "xargs sed 's|/usr/share/a|x|' file",
        "xargs sed 's|/usr/share/a|x|' file",
    ),
    (
        "LC_ALL=C grep '/usr/share/doc' file",
        "LC_ALL=C grep '/usr/share/doc' file",
    ),
    (
        "! grep '/usr/share/doc' file",
        "! grep '/usr/share/doc' file",
    ),
    (
        "exec grep '/usr/share/doc' file",
        "exec grep '/usr/share/doc' file",
    ),
    (
        "if true; then grep '/usr/share/doc' file",
        "if true; then grep '/usr/share/doc' file",
    ),
    # macro-spelled and relative/quoted command paths take the same shield
    # (%{_bindir}/sed is also the idempotency pin: it is what cleaning
    # /usr/bin/sed produces, and cleaning it again must change nothing)
    (
        "%{_bindir}/sed 's|/usr/share/doc|x|' file",
        "%{_bindir}/sed 's|/usr/share/doc|x|' file",
    ),
    (
        "%{_bindir}/grep '/usr/share/doc' file",
        "%{_bindir}/grep '/usr/share/doc' file",
    ),
    (
        "%{_sbindir}/grep '/usr/share/doc' file",
        "%{_sbindir}/grep '/usr/share/doc' file",
    ),
    (
        "./sed 's|/usr/share/doc|x|' file",
        "./sed 's|/usr/share/doc|x|' file",
    ),
    (
        '"grep" \'/usr/share/doc\' file',
        '"grep" \'/usr/share/doc\' file',
    ),
    (
        "'sed' 's|/usr/share/doc|x|' file",
        "'sed' 's|/usr/share/doc|x|' file",
    ),
    (
        "%_bindir/sed 's|/usr/share/doc|x|' file",
        "%{_bindir}/sed 's|/usr/share/doc|x|' file",
    ),
    # a command name that is not a tool, or a path component, is not a command
    (
        "my-grep '/usr/share/doc' file",
        "my-grep '%{_datadir}/doc' file",
    ),
    (
        "agrep '/usr/share/doc' file",
        "agrep '%{_datadir}/doc' file",
    ),
    (
        "/usr/share/sed 's|/usr/share/doc|x|' file",
        "%{_datadir}/sed 's|%{_datadir}/doc|x|' file",
    ),
    # a literal sbin path shields like its %{_sbindir} macro spelling
    (
        "/usr/sbin/grep '/usr/share/doc' file",
        "%{_sbindir}/grep '/usr/share/doc' file",
    ),
    # an unknown long option is a flag: the word after it is the pattern
    (
        "grep --rec '/usr/share/doc' file",
        "grep --rec '/usr/share/doc' file",
    ),
    (
        "grep --re '/usr/share/doc' file",
        "grep --re '/usr/share/doc' file",
    ),
    # a double slash in a command path still names the tool
    (
        "/usr/bin//sed 's|/usr/share/doc|x|' file",
        "%{_bindir}//sed 's|/usr/share/doc|x|' file",
    ),
    (
        "%{_bindir}//sed 's|/usr/share/doc|x|' file",
        "%{_bindir}//sed 's|/usr/share/doc|x|' file",
    ),
    # branches of the sed-script parser: addresses, labels, comments,
    # negation, unterminated and unparseable scripts
    (
        "sed 's|/usr\\/share|/usr/share/b|' file",
        "sed 's|/usr\\/share|%{_datadir}/b|' file",
    ),
    (
        "sed '' file",
        "sed '' file",
    ),
    (
        "sed ';' file",
        "sed ';' file",
    ),
    (
        "sed '  /usr/share/doc/d' file",
        "sed '  /usr/share/doc/d' file",
    ),
    (
        "sed '/foo/, /bar/d' file",
        "sed '/foo/, /bar/d' file",
    ),
    (
        "sed '/foo' file",
        "sed '/foo' file",
    ),
    (
        "sed '\\%/usr/share/doc/%{d}' file",
        "sed '\\%/usr/share/doc/%{d}' file",
    ),
    (
        "sed '\\%' file",
        "sed '\\%' file",
    ),
    (
        "sed '\\%{x}' file",
        "sed '\\%{x}' file",
    ),
    (
        "sed '1,/usr/share/doc/d' file",
        "sed '1,/usr/share/doc/d' file",
    ),
    (
        "sed '10,+5d' file",
        "sed '10,+5d' file",
    ),
    (
        "sed '1~2d' file",
        "sed '1~2d' file",
    ),
    (
        "sed '~2d' file",
        "sed '~2d' file",
    ),
    (
        "sed '/foo/ d' file",
        "sed '/foo/ d' file",
    ),
    (
        "sed '/foo/' file",
        "sed '/foo/' file",
    ),
    (
        "sed '/foo/!d' file",
        "sed '/foo/!d' file",
    ),
    (
        "sed '/foo/! d' file",
        "sed '/foo/! d' file",
    ),
    (
        "sed '/foo/!' file",
        "sed '/foo/!' file",
    ),
    (
        "sed '{s|/usr/share/a|/usr/share/b|}' file",
        "sed '{s|/usr/share/a|%{_datadir}/b|}' file",
    ),
    (
        "sed '# /usr/share/doc' file",
        "sed '# /usr/share/doc' file",
    ),
    (
        "sed ':a; s|/usr/share/a|/usr/share/b|' file",
        "sed ':a; s|/usr/share/a|%{_datadir}/b|' file",
    ),
    (
        "sed 's' file",
        "sed 's' file",
    ),
    (
        "sed 's\\/usr/share/a|b|' file",
        "sed 's\\/usr/share/a|b|' file",
    ),
    (
        "sed 's|/usr/share/a|/usr/share/b' file",
        "sed 's|/usr/share/a|%{_datadir}/b' file",
    ),
    (
        "sed 'y' file",
        "sed 'y' file",
    ),
    (
        "sed 'y\\/usr/share|abc|' file",
        "sed 'y\\/usr/share|abc|' file",
    ),
    (
        "sed 'y|/usr/share|abc' file",
        "sed 'y|/usr/share|abc' file",
    ),
    (
        "sed 'y|/usr/share|' file",
        "sed 'y|/usr/share|' file",
    ),
    (
        "sed 'r /usr/share/doc/file' input",
        "sed 'r %{_datadir}/doc/file' input",
    ),
    (
        "sed '@' file",
        "sed '@' file",
    ),
    (
        "sed '/foo/ ,/bar/d' file",
        "sed '/foo/ ,/bar/d' file",
    ),
    (
        "sed 'y|abc' file",
        "sed 'y|abc' file",
    ),
    # a value-taking option with no value: at the end of the line, or
    # before an operator, the value is missing and nothing is consumed
    (
        'sed -e',
        'sed -e',
    ),
    (
        'grep -m',
        'grep -m',
    ),
    (
        "sed -e | grep '/usr/share/doc' file",
        "sed -e | grep '/usr/share/doc' file",
    ),
    (
        'grep --regexp',
        'grep --regexp',
    ),
    (
        'grep --max-count',
        'grep --max-count',
    ),
    # a command after a shell keyword is still a command
    (
        "if grep '/usr/share/doc' file; then",
        "if grep '/usr/share/doc' file; then",
    ),
    (
        "if ! grep '/usr/share/doc' file; then",
        "if ! grep '/usr/share/doc' file; then",
    ),
    (
        "while grep '/usr/share/doc' file; do",
        "while grep '/usr/share/doc' file; do",
    ),
    (
        "until grep '/usr/share/doc' file; do",
        "until grep '/usr/share/doc' file; do",
    ),
    (
        "elif grep '/usr/share/doc' file; then",
        "elif grep '/usr/share/doc' file; then",
    ),
    (
        "else grep '/usr/share/doc' file",
        "else grep '/usr/share/doc' file",
    ),
    # a bare wrapper word still leaves the tool a command, so its
    # pattern stays literal; an option or other word between the
    # wrapper and the tool leaves it an argument, so its pattern
    # rewrites — and so does a file argument after it
    (
        "sudo grep '/usr/share/doc' file",
        "sudo grep '/usr/share/doc' file",
    ),
    (
        'sudo -u root grep -q foo /etc/bar',
        'sudo -u root grep -q foo %{_sysconfdir}/bar',
    ),
    (
        'xargs -0 grep -l foo /usr/share/doc/a',
        'xargs -0 grep -l foo %{_datadir}/doc/a',
    ),
    (
        "find . -type f | xargs -n1 sed -i 's|a|b|' /usr/share/doc/c",
        "find . -type f | xargs -n1 sed -i 's|a|b|' %{_datadir}/doc/c",
    ),
    # the common prefix forms still find the tool (gh#541)
    (
        "find . -name '*.py' | xargs sed -i 's|/usr/lib|x|'",
        "find . -name '*.py' | xargs sed -i 's|/usr/lib|x|'",
    ),
    (
        "exec sed -i 's|/usr/lib|x|' f",
        "exec sed -i 's|/usr/lib|x|' f",
    ),
    (
        "env LC_ALL=C sed -i 's|/usr/lib|x|' f",
        "env LC_ALL=C sed -i 's|/usr/lib|x|' f",
    ),
    (
        "env sed -i 's|/usr/lib|x|' f",
        "env sed -i 's|/usr/lib|x|' f",
    ),
    (
        "command sed -i 's|/usr/lib|x|' f",
        "command sed -i 's|/usr/lib|x|' f",
    ),
    (
        "time sed -i 's|/usr/lib|x|' f",
        "time sed -i 's|/usr/lib|x|' f",
    ),
    (
        "sudo sed -i 's|/usr/lib|x|' f",
        "sudo sed -i 's|/usr/lib|x|' f",
    ),
    (
        "nice sed -i 's|/usr/lib|x|' f",
        "nice sed -i 's|/usr/lib|x|' f",
    ),
    (
        "nohup sed -i 's|/usr/lib|x|' f",
        "nohup sed -i 's|/usr/lib|x|' f",
    ),
    # a brace group opens a command list; find -exec runs a command
    (
        "{ grep '/usr/share/doc' file; }",
        "{ grep '/usr/share/doc' file; }",
    ),
    (
        "find . -exec grep '/usr/share/doc' {} \\;",
        "find . -exec grep '/usr/share/doc' {} \\;",
    ),
    (
        "find . -execdir grep '/usr/share/doc' {} \\;",
        "find . -execdir grep '/usr/share/doc' {} \\;",
    ),
    # += is an environment assignment too
    (
        "FOO+=bar grep '/usr/share/doc' file",
        "FOO+=bar grep '/usr/share/doc' file",
    ),
    # -exec only re-arms command position after find
    (
        "echo -exec grep '/usr/share/doc' file",
        "echo -exec grep '%{_datadir}/doc' file",
    ),
    (
        "cp -exec grep '/usr/share/doc' file",
        "cp -exec grep '%{_datadir}/doc' file",
    ),
    # wrapper options running to the end of the line, after a real
    # invocation: the line is unchanged
    (
        "grep '/usr/share/doc' file; sudo -u",
        "grep '/usr/share/doc' file; sudo -u",
    ),
    (
        "grep '/usr/share/doc' file; command -v",
        "grep '/usr/share/doc' file; command -v",
    ),
    (
        "grep '/usr/share/doc' file; xargs -0",
        "grep '/usr/share/doc' file; xargs -0",
    ),
    # a wrapper name as an argument never starts a segment: the tool
    # word after it is an argument too, so its pattern rewrites
    (
        "echo xargs sed '/usr/share/doc'",
        "echo xargs sed '%{_datadir}/doc'",
    ),
    (
        "echo sudo grep '/usr/share/doc'",
        "echo sudo grep '%{_datadir}/doc'",
    ),
    # a tool word inside a double-quoted substitution or command
    # string is not a command: the paths around it still rewrite
    # (gh#541)
    (
        'cp "$(pwd)/grep.txt" /usr/share/doc/x',
        'cp "$(pwd)/grep.txt" %{_datadir}/doc/x',
    ),
    (
        'install -m 0644 "$(pwd)/sed-patch.diff" /usr/share/doc/x',
        'install -m 0644 "$(pwd)/sed-patch.diff" %{_datadir}/doc/x',
    ),
    (
        'echo "$(date): grep results" > /usr/share/doc/log',
        'echo "$(date): grep results" > %{_datadir}/doc/log',
    ),
    (
        'export CFLAGS="$(echo | sed \'s|/usr/lib64|/x|\')"',
        'export CFLAGS="$(echo | sed \'s|%{_prefix}/lib64|/x|\')"',
    ),
    (
        'export CFLAGS="`echo | sed \'s|/usr/lib64|/x|\'`"',
        'export CFLAGS="`echo | sed \'s|%{_prefix}/lib64|/x|\'`"',
    ),
    # two substitutions and no tool word: nothing hides, so the path
    # after the quoted string still rewrites while the grep pattern
    # after the operator shields
    (
        'export FOO="$(echo a) $(echo b)" /usr/share/doc ; grep \'/usr/share/doc\' file',
        'export FOO="$(echo a) $(echo b)" %{_datadir}/doc ; grep \'/usr/share/doc\' file',
    ),
    # a macro-spelled tool word is no different: the full run still
    # spells the tool bare (replace_utils), and the paths inside
    # the string rewrite like any other path
    (
        'export CFLAGS="$(echo | %{__sed} \'s|/usr/lib64|/x|\')"',
        'export CFLAGS="$(echo | sed \'s|%{_prefix}/lib64|/x|\')"',
    ),
    (
        'export CFLAGS="`echo | %{__sed} \'s|/usr/lib64|/x|\'`"',
        'export CFLAGS="`echo | sed \'s|%{_prefix}/lib64|/x|\'`"',
    ),
    (
        'x="$(%{__sed} -e \'s|/usr/lib64/foo|x|\' file)"',
        'x="$(sed -e \'s|%{_libdir}/foo|x|\' file)"',
    ),
    (
        'eval "%{__sed} -e \'s|/usr/lib64/foo|x|\' file"',
        'eval "sed -e \'s|%{_libdir}/foo|x|\' file"',
    ),
    (
        'eval \'%__grep "/usr/share/doc" file\'',
        'eval \'grep "%{_datadir}/doc" file\'',
    ),
    (
        'eval "grep \'/usr/share/doc\' file"',
        'eval "grep \'%{_datadir}/doc\' file"',
    ),
    # a single-quoted eval argument is no different: the paths
    # inside it rewrite
    (
        'eval \'sed "s|/usr/lib64|/x|" file\'',
        'eval \'sed "s|%{_prefix}/lib64|/x|" file\'',
    ),
    # an unquoted eval argument is a separate token: the tool word
    # there is an argument, so its pattern rewrites
    (
        "eval sed -e 's|/usr/lib64/foo|x|' file",
        "eval sed -e 's|%{_libdir}/foo|x|' file",
    ),
    # an escaped quote inside the eval argument, or an unterminated
    # one, changes nothing: the paths inside still rewrite
    (
        'eval "sed \\"s|/usr/lib64|/x|\\" file"',
        'eval "sed \\"s|%{_prefix}/lib64|/x|\\" file"',
    ),
    (
        "eval \"sed 's|/usr/lib64|/x|' file",
        "eval \"sed 's|%{_prefix}/lib64|/x|' file",
    ),
    # an escaped delimiter inside a bracket expression does not end
    # it, so a path-like member stays literal
    (
        "sed 's|[\\/usr]/x|' file",
        "sed 's|[\\/usr]/x|' file",
    ),
    # a -c / -S command string is scanned like a command line: a
    # tool hidden inside one has its pattern shielded (gh#557).
    # Short options cluster, so -lc and -ec reach the -c.
    (
        'bash -lc "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -lc "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'sh -ec "sed \'s|/usr/lib64/foo|x|\' file"',
        'sh -ec "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'sh -c "grep \'/usr/share/doc\' file"',
        'sh -c "grep \'/usr/share/doc\' file"',
    ),
    (
        'bash -c "grep -e \'/usr/share/doc\' file"',
        'bash -c "grep -e \'/usr/share/doc\' file"',
    ),
    (
        'sh -x -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'sh -x -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # a long option resolves by getopt_long abbreviation for env
    # only; a shell's long options match exactly, and a
    # value-taking option consumes its value attached or separate
    (
        'bash --login -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --login -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash --debug -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --debug -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -o pipefail -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -o pipefail -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # bash -O takes a shopt value, so -c is still found
    (
        'bash -O extglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -O extglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # -c is a flag, not a value-taking option: options may follow
    # it, and the command string is the first operand left after
    # the options are parsed, or the one after -- (gh#557)
    (
        'bash -c -x "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -c -x "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'sh -c -e "sed \'s|/usr/lib64/foo|x|\' file"',
        'sh -c -e "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'sh -c -- "sed \'s|/usr/lib64/foo|x|\' file"',
        'sh -c -- "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # zsh -b ends option processing, like --: the -c after it is a
    # script file, not a command string, so the pattern inside still
    # rewrites
    (
        'zsh -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh -b -c "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    # but dash and ksh take -b as the notify flag, so the -c after
    # it is still an option and its command string is scanned
    (
        'dash -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'dash -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'ksh -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ksh -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'mksh -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'mksh -b -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # but a -b after -c still leaves the command string to be scanned
    (
        'zsh -c -b "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh -c -b "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # a -b after -c with no value ends the options there, so a tool
    # after the next command boundary is still scanned
    (
        "zsh -c -b; grep '/usr/share/doc' file",
        "zsh -c -b; grep '/usr/share/doc' file",
    ),
    (
        'bash -c -o pipefail "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -c -o pipefail "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -co pipefail "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -co pipefail "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -cl "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -cl "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # a shell's +o/+O are options too, so -c is still found
    (
        'bash +O extglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash +O extglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash +o posix -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash +o posix -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash +Oextglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash +Oextglob -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -opipefail -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -opipefail -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash --rcfile /etc/bashrc -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --rcfile %{_sysconfdir}/bashrc -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash --rcfile=/etc/bashrc -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --rcfile=%{_sysconfdir}/bashrc -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # a shell's long options match exactly: --rcf is not --rcfile,
    # so /etc/bashrc is the script file and the -c string is missed
    (
        'bash --rcf /etc/bashrc -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --rcf %{_sysconfdir}/bashrc -c "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    # zsh --emulate takes a value, so the -c after it is still found;
    # ksh --rc is a flag, not an abbreviation of --rcfile, so the -c
    # after it is still found too
    (
        'zsh --emulate sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh --emulate sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'zsh --emulate=sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh --emulate=sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # zsh --emu is not --emulate either, so sh is the script file
    # and the -c string is missed
    (
        'zsh --emu sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh --emu sh -c "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    (
        'ksh --rc -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ksh --rc -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # an unknown or ambiguous long option is a flag, so a -c after
    # it is still found; a unique abbreviation of a value-taking
    # long option consumes the next token as its value instead
    (
        'bash --bogus -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --bogus -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash --in -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'bash --in -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --u -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --u -S "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    # the -c value may be single-quoted; a value attached to -c is
    # not valid (bash -c"..." fails with `invalid option`), so the
    # pattern inside it rewrites
    (
        'bash -c"sed \'s|/usr/lib64/foo|x|\' file"',
        'bash -c"sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    (
        'sh -c \'sed "s|/usr/lib64|/x|" file\'',
        'sh -c \'sed "s|/usr/lib64|/x|" file\'',
    ),
    (
        'bash -lc \'grep "/usr/share/doc" file\'',
        'bash -lc \'grep "/usr/share/doc" file\'',
    ),
    # the sh family, a path to the shell, and a macro spelling
    (
        'dash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'dash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'ksh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ksh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # ksh -R takes a filename (the cross-reference database), so
    # it consumes its value like -o/-O; -R with -c is not a form
    # ksh runs, but the value handling is the safe direction
    (
        'ksh -R xref.db -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ksh -R xref.db -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'ksh -Rxref.db -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ksh -Rxref.db -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'zsh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'zsh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'ash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'ash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'mksh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'mksh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '/bin/sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '/bin/sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '/usr/bin/bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{_bindir}/bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%{_bindir}/sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{_bindir}/sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        './sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        './sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%{__sh} -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{__sh} -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%{__bash} -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{__bash} -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%__sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{__sh} -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '"bash" -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '"bash" -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # a path component that merely ends in the shell name is a
    # file, not a command: the pattern inside still rewrites
    (
        '/usr/share/sh -c "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{_datadir}/sh -c "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    # only the hidden tool's pattern is shielded: a real path
    # elsewhere on the line still rewrites
    (
        'bash -c "sed \'s|/usr/lib64/foo|x|\' /usr/share/doc/file"',
        'bash -c "sed \'s|/usr/lib64/foo|x|\' %{_datadir}/doc/file"',
    ),
    # a double-quoted -c string with escaped quotes: the pattern stays
    # literal and the file path inside the string still rewrites
    (
        'bash -c "sed \\"s|/usr/share/doc|x|\\" /usr/share/doc/file"',
        'bash -c "sed \\"s|/usr/share/doc|x|\\" %{_datadir}/doc/file"',
    ),
    # a backslash before any other character in a double-quoted -c
    # string stays literal, and the pattern still shields
    (
        'bash -c "sed \'s|\\n/usr/lib64/foo|x|\' file"',
        'bash -c "sed \'s|\\n/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -c "sed \'s|/usr/lib64/foo|x|\' file" /usr/share/doc',
        'bash -c "sed \'s|/usr/lib64/foo|x|\' file" %{_datadir}/doc',
    ),
    (
        'echo /usr/share/doc; bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'echo %{_datadir}/doc; bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'bash -c sed /usr/share/doc',
        'bash -c sed %{_datadir}/doc',
    ),
    # a -c string is inspected, but a tool word inside it that is
    # an argument is not a command: its pattern still rewrites
    (
        'bash -c "echo "\'sed -e s|/usr/lib64/foo|x| file\'',
        'bash -c "echo "\'sed -e s|%{_libdir}/foo|x| file\'',
    ),
    # the command string holds a command list: a second invocation
    # after an operator shields its pattern too, and so does a
    # nested shell -c
    (
        "bash -c \"sed 's|/usr/lib64/foo|x|' file; grep '/usr/share/doc' file2\"",
        "bash -c \"sed 's|/usr/lib64/foo|x|' file; grep '/usr/share/doc' file2\"",
    ),
    (
        'bash -c "bash -c \'sed \\"s|/usr/lib64|/x|\\" file\'"',
        'bash -c "bash -c \'sed \\"s|/usr/lib64|/x|\\" file\'"',
    ),
    # a shell after a wrapper or a prefix, and after find -exec
    (
        'sudo bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'sudo bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'FOO=bar bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'FOO=bar bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'find . -exec bash -c \'sed "s|/usr/lib64|/x|" file\' {} \\;',
        'find . -exec bash -c \'sed "s|/usr/lib64|/x|" file\' {} \\;',
    ),
    # a -c with no value, and -- ending the options: there is no
    # command string, so the scan continues after it
    (
        "bash -c; grep '/usr/share/doc' file",
        "bash -c; grep '/usr/share/doc' file",
    ),
    (
        "bash -c --; grep '/usr/share/doc' file",
        "bash -c --; grep '/usr/share/doc' file",
    ),
    (
        "bash -o; grep '/usr/share/doc' file",
        "bash -o; grep '/usr/share/doc' file",
    ),
    (
        "bash --rcfile; grep '/usr/share/doc' file",
        "bash --rcfile; grep '/usr/share/doc' file",
    ),
    (
        "bash ; grep '/usr/share/doc' file",
        "bash ; grep '/usr/share/doc' file",
    ),
    (
        'bash -- -c \'sed "s|/usr/lib64|/x|" file\'',
        'bash -- -c \'sed "s|%{_prefix}/lib64|/x|" file\'',
    ),
    (
        'bash -lx /usr/share/doc',
        'bash -lx %{_datadir}/doc',
    ),
    (
        "grep '/usr/share/doc' file; bash -l",
        "grep '/usr/share/doc' file; bash -l",
    ),
    (
        "grep '/usr/share/doc' file; bash -lc \\",
        "grep '/usr/share/doc' file; bash -lc \\",
    ),
    (
        "grep '/usr/share/doc' file; bash \\",
        "grep '/usr/share/doc' file; bash \\",
    ),
    # an env -S / --split-string value is a command line of its
    # own; assignments and options before it are env's, not the
    # command's
    (
        'env -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # an unquoted script inside -S splits on whitespace only: | ; &
    # are literal characters, not operators, so the pattern stays
    # whole and a path after it still rewrites (gh#557)
    (
        "env -S 'sed s|/usr/lib64/x|y|g file'",
        "env -S 'sed s|/usr/lib64/x|y|g file'",
    ),
    (
        "env -S 'grep a;b /usr/share/doc'",
        "env -S 'grep a;b %{_datadir}/doc'",
    ),
    (
        "env -S 'grep a&b /usr/share/doc'",
        "env -S 'grep a&b %{_datadir}/doc'",
    ),
    (
        'env -S \'sed "s|/usr/lib64/x|y|g" file\'',
        'env -S \'sed "s|/usr/lib64/x|y|g" file\'',
    ),
    # an escaped quote inside a single-quoted -S segment does not
    # end it, so the pattern stays whole (gh#557)
    (
        "env -S \"sed 's|it\\'s /usr/lib64/x|y|' file\"",
        "env -S \"sed 's|it\\'s /usr/lib64/x|y|' file\"",
    ),
    (
        "env -S \"grep 'it\\'s /usr/share/doc' file\"",
        "env -S \"grep 'it\\'s /usr/share/doc' file\"",
    ),
    # a backslash-escaped quote outside quotes does not open a
    # quoted segment, so the '\'' idiom stays one word and a path
    # after it still rewrites (gh#557)
    (
        "env -S \"sed 's|it'\\''s /usr/lib64/x|y|' file\"",
        "env -S \"sed 's|it'\\''s /usr/lib64/x|y|' file\"",
    ),
    (
        'env -S "grep it\\\'s /usr/share/doc file"',
        'env -S "grep it\\\'s %{_datadir}/doc file"',
    ),
    (
        "bash -c \"sed 's|it'\\''s /usr/lib64/x|y|' file\"",
        "bash -c \"sed 's|it'\\''s /usr/lib64/x|y|' file\"",
    ),
    (
        'env --split-string "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --split-string "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --split "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --split "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --split-string="sed \'s|/usr/lib64/foo|x|\' file"',
        'env --split-string="sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -S"sed \'s|/usr/lib64/foo|x|\' file"',
        'env -S"sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -iS "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -iS "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env FOO=bar -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env FOO=bar -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -i -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -i -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -u FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -u FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --unset FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --unset FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --unset=FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --unset=FOO -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -C /tmp -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -C /tmp -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # env -a / --argv0 takes a value, so the -S string is still found
    (
        'env -a foo -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env -a foo -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --argv0 foo -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --argv0 foo -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # env --env0-from takes a value, so the -S string is still found
    (
        'env --env0-from /tmp/e -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --env0-from /tmp/e -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --env0-from=/tmp/e -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --env0-from=/tmp/e -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env --xyz -S "sed \'s|/usr/lib64/foo|x|\' file"',
        'env --xyz -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env FOO=bar bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
        'env FOO=bar bash -c "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        'env -S "bash -c \'sed \\"s|/usr/lib64|/x|\\" file\'"',
        'env -S "bash -c \'sed \\"s|/usr/lib64|/x|\\" file\'"',
    ),
    (
        'env -S "sed \'s|/usr/lib64/foo|x|\' file" /usr/share/doc',
        'env -S "sed \'s|/usr/lib64/foo|x|\' file" %{_datadir}/doc',
    ),
    # env parses its options before the command, like any wrapper
    (
        "env grep '/usr/share/doc' file",
        "env grep '/usr/share/doc' file",
    ),
    (
        "env FOO=bar grep '/usr/share/doc' file",
        "env FOO=bar grep '/usr/share/doc' file",
    ),
    (
        "env -i grep '/usr/share/doc' file",
        "env -i grep '/usr/share/doc' file",
    ),
    (
        "env -iv grep '/usr/share/doc' file",
        "env -iv grep '/usr/share/doc' file",
    ),
    (
        "env -uFOO grep '/usr/share/doc' file",
        "env -uFOO grep '/usr/share/doc' file",
    ),
    (
        "env --ignore-environment grep '/usr/share/doc' file",
        "env --ignore-environment grep '/usr/share/doc' file",
    ),
    # env -a / --argv0 takes a value, so grep stays the command
    (
        "env -a foo grep '/usr/share/doc' file",
        "env -a foo grep '/usr/share/doc' file",
    ),
    (
        "env --argv0 foo grep '/usr/share/doc' file",
        "env --argv0 foo grep '/usr/share/doc' file",
    ),
    # --block-signal, --ignore-signal and --default-signal take only
    # an attached [=SIG], so a bare one never consumes the command
    (
        "env --block-signal grep '/usr/share/doc' file",
        "env --block-signal grep '/usr/share/doc' file",
    ),
    (
        "env --ignore-signal grep '/usr/share/doc' file",
        "env --ignore-signal grep '/usr/share/doc' file",
    ),
    (
        "env --default-signal grep '/usr/share/doc' file",
        "env --default-signal grep '/usr/share/doc' file",
    ),
    (
        "env --block-signal=TERM grep '/usr/share/doc' file",
        "env --block-signal=TERM grep '/usr/share/doc' file",
    ),
    (
        "env -S; grep '/usr/share/doc' file",
        "env -S; grep '/usr/share/doc' file",
    ),
    # an empty -S string holds no command: the next token is
    # env's command, so a tool there is scanned and its pattern
    # stays literal
    (
        'env -S"" sed \'s|/usr/share/doc|x|\' file',
        'env -S"" sed \'s|/usr/share/doc|x|\' file',
    ),
    (
        'env -S "" sed \'s|/usr/share/doc|x|\' file',
        'env -S "" sed \'s|/usr/share/doc|x|\' file',
    ),
    (
        "env --split-string= sed 's|/usr/share/doc|x|' file",
        "env --split-string= sed 's|/usr/share/doc|x|' file",
    ),
    (
        'env --split-string "" sed \'s|/usr/share/doc|x|\' file',
        'env --split-string "" sed \'s|/usr/share/doc|x|\' file',
    ),
    (
        "env --split-string; grep '/usr/share/doc' file",
        "env --split-string; grep '/usr/share/doc' file",
    ),
    (
        "env -u; grep '/usr/share/doc' file",
        "env -u; grep '/usr/share/doc' file",
    ),
    (
        "env --unset; grep '/usr/share/doc' file",
        "env --unset; grep '/usr/share/doc' file",
    ),
    (
        "env ; grep '/usr/share/doc' file",
        "env ; grep '/usr/share/doc' file",
    ),
    (
        "env - grep '/usr/share/doc' file",
        "env - grep '/usr/share/doc' file",
    ),
    (
        "env -- grep '/usr/share/doc' file",
        "env -- grep '/usr/share/doc' file",
    ),
    (
        "grep '/usr/share/doc' file; env",
        "grep '/usr/share/doc' file; env",
    ),
    # a value-taking option with no value at the end of the line
    # ends the command there: the value is missing outright, not
    # carried to the next line
    (
        "grep '/usr/share/doc' file; env -u",
        "grep '/usr/share/doc' file; env -u",
    ),
    (
        "grep '/usr/share/doc' file; env \\",
        "grep '/usr/share/doc' file; env \\",
    ),
    # an env spelling that is a file, not the command, leaves the
    # string uninspected; a bin path or macro spelling counts
    (
        '/usr/share/env -S "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{_datadir}/env -S "sed \'s|%{_libdir}/foo|x|\' file"',
    ),
    (
        '/usr/bin/env -S "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{_bindir}/env -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '"env" -S "sed \'s|/usr/lib64/foo|x|\' file"',
        '"env" -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%{__env} -S "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{__env} -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    (
        '%__env -S "sed \'s|/usr/lib64/foo|x|\' file"',
        '%{__env} -S "sed \'s|/usr/lib64/foo|x|\' file"',
    ),
    # an empty -c string holds no tool, and an unterminated one
    # still runs to the end of the word
    (
        'bash -c "" ; grep \'/usr/share/doc\' file',
        'bash -c "" ; grep \'/usr/share/doc\' file',
    ),
    (
        "bash -c \"sed 's|/usr/lib64/foo|x|' file",
        "bash -c \"sed 's|/usr/lib64/foo|x|' file",
    ),
    (
        'bash -c \'sed "s|/usr/lib64|/x|" file',
        'bash -c \'sed "s|/usr/lib64|/x|" file',
    ),
    (
        "bash -c \"sed 's|/usr/lib64/foo|x|' file\\",
        "bash -c \"sed 's|/usr/lib64/foo|x|' file\\",
    ),
    # no -c / -S after the options: the paths still rewrite
    (
        'bash -o pipefail /usr/share/doc',
        'bash -o pipefail %{_datadir}/doc',
    ),
    (
        'bash --login /usr/share/doc',
        'bash --login %{_datadir}/doc',
    ),
    (
        'env FOO=bar echo /usr/share/doc',
        'env FOO=bar echo %{_datadir}/doc',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), SED_GREP_PATTERNS)
def test_sed_grep_pattern_keeps_paths_literal(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Paths inside a sed/grep match pattern stay literal in full mode."""
    assert _cleaned_line(default_options, False, line) == expected


def test_sed_grep_pattern_trailing_whitespace(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """Trailing whitespace after the pattern does not break the shield."""
    section = _section(default_options, set())
    assert section.replace_known_dirs("grep '/usr/share/doc' ") == "grep '/usr/share/doc' "


def test_sed_grep_pattern_macro_command_spelling(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The %{__sed} macro spelling takes the same shield."""
    section = _section(default_options, set())
    assert (
        section.replace_known_dirs("%{__sed} -i 's|/usr/share/doc|x|' file")
        == "%{__sed} -i 's|/usr/share/doc|x|' file"
    )


# A continued invocation shields the pattern on the next line; a
# continued line that is not an invocation scans its words as
# arguments, so a tool word there is an argument and its pattern
# rewrites (gh#541).
CONTINUATION_CASES = [
    # the pattern continues on the next line
    (
        ["sed -i -e 's|/usr/lib|y|' \\", "  -e 's|/usr/share|z|' file"],
        ["sed -i -e 's|/usr/lib|y|' \\", "  -e 's|/usr/share|z|' file"],
    ),
    # an option value continues on the next line
    (
        ['sed -i \\', "  's|/usr/lib64|x|' file"],
        ['sed -i \\', "  's|/usr/lib64|x|' file"],
    ),
    (
        ['sed -e \\', "  's|/usr/share/doc|x|' file"],
        ['sed -e \\', "  's|/usr/share/doc|x|' file"],
    ),
    (
        ['grep -m \\', "  1 '/usr/share/doc' file"],
        ['grep -m \\', "  1 '/usr/share/doc' file"],
    ),
    # an env/shell option value continues on the next line: the
    # next line's first token is that value, not a command, so the
    # tool after it is still a command and its pattern stays literal
    (
        ['env -u FOO -S \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
        ['env -u FOO -S \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['bash -o \\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash -o \\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    # a long option value continues on the next line too, and a
    # resumed scan may split another value there in turn
    (
        ['env --split-string \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
        ['env --split-string \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['env --unset \\', "  FOO grep '/usr/share/doc' f"],
        ['env --unset \\', "  FOO grep '/usr/share/doc' f"],
    ),
    # a short option value split to the next line: the resumed
    # line's first token is that value, and the command after it on
    # that line is still scanned, so its pattern stays literal
    (
        ['env -u \\', "  FOO grep '/usr/share/doc' f"],
        ['env -u \\', "  FOO grep '/usr/share/doc' f"],
    ),
    (
        ['env -C \\', "  FOO sed 's|/usr/share/doc|x|' f"],
        ['env -C \\', "  FOO sed 's|/usr/share/doc|x|' f"],
    ),
    (
        ['env -u \\', '  FOO -S \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
        ['env -u \\', '  FOO -S \\', '  "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    # a value split again on the next line is still pending there
    (
        ['env -u \\', '  \\', "  FOO grep '/usr/share/doc' f"],
        ['env -u \\', '  \\', "  FOO grep '/usr/share/doc' f"],
    ),
    # a value missing outright (no continuation backslash) ends the
    # command: the next line is a fresh command and its pattern
    # stays literal
    (
        ['env -u', "  grep '/usr/share/doc' f"],
        ['env -u', "  grep '/usr/share/doc' f"],
    ),
    # a continuation between options resumes the option parse on
    # the next line, so the -c/-S string there is still scanned
    (
        ['bash -l \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash -l \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['bash -o pipefail \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash -o pipefail \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['bash \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['env -i \\', '  -S "sed \'s|/usr/share/doc|x|\' file"'],
        ['env -i \\', '  -S "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['env -u FOO \\', '  -S "sed \'s|/usr/share/doc|x|\' file"'],
        ['env -u FOO \\', '  -S "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['bash --rcfile /etc/bashrc \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash --rcfile %{_sysconfdir}/bashrc \\', '  -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    # a resumed option parse may split another option there in turn
    (
        ['bash -l \\', '  -o \\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash -l \\', '  -o \\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    # a continuation backslash attached to the option splits its
    # value to the next line too
    (
        ['bash -o\\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
        ['bash -o\\', '  pipefail -c "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    (
        ['env -S\\', '  "sed \'s|/usr/share/doc|x|\' file"'],
        ['env -S\\', '  "sed \'s|/usr/share/doc|x|\' file"'],
    ),
    # the same attached continuations, but with the backslash glued
    # to the option instead of standing alone: the option parse
    # resumes on the next line all the same (gh#557)
    (
        ['bash -l\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -l\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['bash -o\\', 'pipefail -c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -o\\', 'pipefail -c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['bash -opipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -opipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env -S\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env -S\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env --split-string\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env --split-string\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env --unset\\', "FOO grep '/usr/share/doc' file"],
        ['env --unset\\', "FOO grep '/usr/share/doc' file"],
    ),
    # the same attached continuation with the value glued on with
    # '=': the value is the next line's first token
    (
        ['env --split-string=\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env --split-string=\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env --unset=\\', "FOO grep '/usr/share/doc' file"],
        ['env --unset=\\', "FOO grep '/usr/share/doc' file"],
    ),
    # a long flag with an attached continuation resumes the option
    # parse on the next line just like a value option does
    (
        ['env --ignore-environment\\', "grep '/usr/share/doc' file"],
        ['env --ignore-environment\\', "grep '/usr/share/doc' file"],
    ),
    # a -c seen first ends the scan: the string is not followed, so
    # the pattern on the next line rewrites (same bound as -c with a
    # lone backslash)
    (
        ['bash -c -l\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c -l\\', '"sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    (
        ['bash -c -opipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c -opipefail\\', '-c "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    # the same bound for a long flag after -c
    (
        ['bash -c --login\\', '"sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c --login\\', '"sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    # a continuation glued to the option's VALUE, not the option:
    # the value is on this line and the parse resumes on the next
    # line all the same (gh#557)
    (
        ['bash -o pipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -o pipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env -u FOO\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env -u FOO\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['bash --rcfile /etc/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash --rcfile %{_sysconfdir}/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env --unset=x\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env --unset=x\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    # the same bound after -c: the value is consumed, the string is
    # not followed, so the pattern on the next line rewrites
    (
        ['bash -c -o pipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c -o pipefail\\', '-c "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    (
        ['bash -c --rcfile /etc/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c --rcfile %{_sysconfdir}/bashrc\\', '-c "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    (
        ['bash -c --rcfile=/etc/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c --rcfile=%{_sysconfdir}/bashrc\\', '-c "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    # the value itself resumed from the previous line, with a
    # continuation glued to it: the parse resumes on the next line
    # all the same (gh#557)
    (
        ['bash --rcfile\\', '/etc/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash --rcfile\\', '%{_sysconfdir}/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['bash -o\\', 'pipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -o\\', 'pipefail\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['env --unset=\\', 'x\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['env --unset=\\', 'x\\', '-S "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    (
        ['ksh -R\\', '/tmp/xref\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['ksh -R\\', '/tmp/xref\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
    ),
    # the same bound after -c: the resumed value is consumed, the
    # string is not followed, so the pattern rewrites
    (
        ['bash -c --rcfile\\', '/etc/bashrc\\', '-c "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c --rcfile\\', '%{_sysconfdir}/bashrc\\', '-c "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    # an -S string split to the next line that is empty there
    # holds no command either: the token after it is env's command
    (
        ['env -S \\', '  "" sed \'s|/usr/share/doc|x|\' file'],
        ['env -S \\', '  "" sed \'s|/usr/share/doc|x|\' file'],
    ),
    # a blank line ends the command: the pending value is lost, so
    # the pattern on the line after it is a bare word and rewrites
    (
        ['sed -e \\', '', "  's|/usr/share/doc|x|' file"],
        ['sed -e \\', '', "  's|%{_datadir}/doc|x|' file"],
    ),
    # a blank line ends the command, so a tool word after it starts
    # a fresh invocation and its pattern stays literal
    (
        ['./configure \\', '', "sed -i 's|/usr/lib|x|' /usr/share/doc/f"],
        ['./configure \\', '', "sed -i 's|/usr/lib|x|' %{_datadir}/doc/f"],
    ),
    # a continuation with no pending invocation: the next line is
    # arguments, so a plain path rewrites and a tool word there is
    # an argument, not a command
    (
        ['make install \\', '  DESTDIR=/usr/share/doc'],
        ['make install \\', '  DESTDIR=%{_datadir}/doc'],
    ),
    (
        ['make install \\', "  grep '/usr/share/doc' file"],
        ['make install \\', "  grep '%{_datadir}/doc' file"],
    ),
    (
        ['echo foo \\', "  grep '/usr/share/doc' file"],
        ['echo foo \\', "  grep '%{_datadir}/doc' file"],
    ),
    # an even run of trailing backslashes is an escaped backslash,
    # not a continuation: the next line is a new command, and its
    # pattern stays literal
    (
        ['echo foo \\\\', "  grep '/usr/share/doc' file"],
        ['echo foo \\\\', "  grep '/usr/share/doc' file"],
    ),
    # a continuation split after a prefix still leaves the next line
    # expecting a command
    (
        ['if \\', "  grep '/usr/share/doc' file; then"],
        ['if \\', "  grep '/usr/share/doc' file; then"],
    ),
    (
        ['FOO=bar \\', "  grep '/usr/share/doc' file"],
        ['FOO=bar \\', "  grep '/usr/share/doc' file"],
    ),
    (
        ['! \\', "  grep '/usr/share/doc' file"],
        ['! \\', "  grep '/usr/share/doc' file"],
    ),
    # a continuation split after a bare wrapper leaves the next line
    # expecting a command, so the tool word there is a command and
    # its pattern stays literal; an option or other word between
    # the wrapper and the tool leaves it an argument
    (
        ['sudo \\', "  grep '/usr/share/doc' file"],
        ['sudo \\', "  grep '/usr/share/doc' file"],
    ),
    (
        ['sudo -u \\', "  root grep '/usr/share/doc' file"],
        ['sudo -u \\', "  root grep '%{_datadir}/doc' file"],
    ),
    (
        ['xargs --max-args \\', "  2 sed 's|/usr/share/a|x|' file"],
        ['xargs --max-args \\', "  2 sed 's|%{_datadir}/a|x|' file"],
    ),
    # an operator first on the continued line ends the arguments:
    # the tool word after it is a command again
    (
        ['sudo \\', "  ; grep '/usr/share/doc' file"],
        ['sudo \\', "  ; grep '/usr/share/doc' file"],
    ),
    # a line holding only the continuation backslash keeps the
    # arguments state for the next line too
    (
        ['sudo \\', '\\', "  grep '/usr/share/doc' /usr/share/doc/file"],
        ['sudo \\', '\\', "  grep '/usr/share/doc' %{_datadir}/doc/file"],
    ),
    # a file before the tool word on the continued line rewrites too
    (
        ['xargs -a \\', "  /usr/share/doc/file sed 's|/usr/share/a|x|' file"],
        ['xargs -a \\', "  %{_datadir}/doc/file sed 's|%{_datadir}/a|x|' file"],
    ),
    # an operator at the end of a line leaves the next line expecting
    # a command as well
    (
        ['foo; \\', "  grep '/usr/share/doc' file"],
        ['foo; \\', "  grep '/usr/share/doc' file"],
    ),
    # a -c string split across a continuation backslash is not
    # followed to the next line: the pattern there rewrites
    (
        ['bash -c \\', '  "sed \'s|/usr/lib64/foo|x|\' file"'],
        ['bash -c \\', '  "sed \'s|%{_libdir}/foo|x|\' file"'],
    ),
    # an env option value split across a continuation backslash
    # is followed to the next line: the value word is consumed
    # there, so the tool word after it is a command and its
    # pattern stays literal
    (
        ['env -u \\', "  FOO grep '/usr/share/doc' f"],
        ['env -u \\', "  FOO grep '/usr/share/doc' f"],
    ),
    # a fresh invocation after a finished continuation shields again
    (
        ["grep '/usr/share/doc' file"],
        ["grep '/usr/share/doc' file"],
    ),
    # a double-quoted substitution continued on the next line is not
    # a command: the paths on both lines rewrite, except the tool
    # word after an operator on the continued line, which is a
    # command again, so its pattern stays literal
    (
        [
            'export CFLAGS="$(echo | sed \'s|/usr/lib64|/x|\')" \\',
            '  /usr/share/doc',
        ],
        [
            'export CFLAGS="$(echo | sed \'s|%{_prefix}/lib64|/x|\')" \\',
            '  %{_datadir}/doc',
        ],
    ),
    (
        [
            'export CFLAGS="$(echo | sed \'s|/usr/lib64|/x|\')" \\',
            "  /usr/share/doc ; grep '/usr/share/doc' file",
        ],
        [
            'export CFLAGS="$(echo | sed \'s|%{_prefix}/lib64|/x|\')" \\',
            "  %{_datadir}/doc ; grep '/usr/share/doc' file",
        ],
    ),
    # an attached continuation after a value-taking sed/grep option:
    # the backslash is the continuation marker, not the value, so
    # the value on the next line is consumed there and the pattern
    # after it stays literal
    (
        ['sed -e\\', "  's|/usr/share/doc|x|' file"],
        ['sed -e\\', "  's|/usr/share/doc|x|' file"],
    ),
    (
        ['grep -e\\', "  '/usr/share/doc' file"],
        ['grep -e\\', "  '/usr/share/doc' file"],
    ),
    (
        ['grep --regexp=\\', "  '/usr/share/doc' file"],
        ['grep --regexp=\\', "  '/usr/share/doc' file"],
    ),
    (
        ['sed --expression=\\', "  's|/usr/share/doc|x|' file"],
        ['sed --expression=\\', "  's|/usr/share/doc|x|' file"],
    ),
    (
        ['grep -m\\', "  1 '/usr/share/doc' file"],
        ['grep -m\\', "  1 '/usr/share/doc' file"],
    ),
    (
        ['grep -A\\', "  2 '/usr/share/doc' file"],
        ['grep -A\\', "  2 '/usr/share/doc' file"],
    ),
    (
        ['grep --max-count=\\', "  1 '/usr/share/doc' file"],
        ['grep --max-count=\\', "  1 '/usr/share/doc' file"],
    ),
    (
        ['grep --include=\\', "  '*.txt' '/usr/share/doc' file"],
        ['grep --include=\\', "  '*.txt' '/usr/share/doc' file"],
    ),
    # the same attached continuation after --file: the file on the
    # next line is a file, not a pattern, so it still rewrites
    (
        ['grep --file\\', '  /usr/share/doc/patterns'],
        ['grep --file\\', '  %{_datadir}/doc/patterns'],
    ),
    (
        ['sed --file\\', '  /usr/share/doc/patterns'],
        ['sed --file\\', '  %{_datadir}/doc/patterns'],
    ),
    # an attached continuation after a sed -l count: the count on
    # the next line is the value, so the script after it is the
    # pattern and stays literal
    (
        ['sed -l\\', "  72 's|/usr/share/doc|x|' file"],
        ['sed -l\\', "  72 's|/usr/share/doc|x|' file"],
    ),
    # an attached non-empty value that is incomplete and continues:
    # the rest of the value is the next line's first token, so the
    # pattern after it stays literal there too
    (
        ['grep --regexp=pre\\', '  /usr/share/doc file'],
        ['grep --regexp=pre\\', '  /usr/share/doc file'],
    ),
    (
        ['grep --expression=pre\\', '  /usr/share/doc file'],
        ['grep --expression=pre\\', '  /usr/share/doc file'],
    ),
    # a value that is only partly quoted is incomplete too: the
    # quoted segment closes mid-value and the rest is unquoted
    (
        ["grep --regexp='a'b\\", '  /usr/share/doc file'],
        ["grep --regexp='a'b\\", '  /usr/share/doc file'],
    ),
    (
        ["sed -e's|pre\\", "  /usr/share/doc|x|' file"],
        ["sed -e's|pre\\", "  /usr/share/doc|x|' file"],
    ),
    (
        ["grep -e'pre\\", "  /usr/share/doc' file"],
        ["grep -e'pre\\", "  /usr/share/doc' file"],
    ),
    # the same with the value separate from its option
    (
        ["sed -e 's|pre\\", "  /usr/share/doc|x|' file"],
        ["sed -e 's|pre\\", "  /usr/share/doc|x|' file"],
    ),
    (
        ["grep --regexp 'pre\\", "  /usr/share/doc' file"],
        ["grep --regexp 'pre\\", "  /usr/share/doc' file"],
    ),
    # a count option with a non-empty attached value that is
    # incomplete and continues: the count tail is the value, so
    # the pattern after it stays literal
    (
        ['grep --max-count=1\\', "  2 '/usr/share/doc' file"],
        ['grep --max-count=1\\', "  2 '/usr/share/doc' file"],
    ),
    (
        ['grep -m1\\', "  2 '/usr/share/doc' file"],
        ['grep -m1\\', "  2 '/usr/share/doc' file"],
    ),
    (
        ['sed -l72\\', "  5 's|/usr/share/doc|x|' file"],
        ['sed -l72\\', "  5 's|/usr/share/doc|x|' file"],
    ),
    # the same with a separate count value that continues
    (
        ["grep --max-count '1\\", "  2 '/usr/share/doc' file"],
        ["grep --max-count '1\\", "  2 '/usr/share/doc' file"],
    ),
    (
        ['grep -m 1\\', "  2 '/usr/share/doc' file"],
        ['grep -m 1\\', "  2 '/usr/share/doc' file"],
    ),
    # an attached script with a trailing continuation: only the
    # regex part is shielded, so the replacement still rewrites
    (
        ["sed -e's|/usr/share/doc|/usr/lib|'\\", '  file'],
        ["sed -e's|/usr/share/doc|%{_prefix}/lib|'\\", '  file'],
    ),
    # a complete attached value ends the option value there: the
    # file on the next line still rewrites
    (
        ["sed -e's|/usr/share/doc|x|'\\", '  /usr/share/doc'],
        ["sed -e's|/usr/share/doc|x|'\\", '  %{_datadir}/doc'],
    ),
    # an empty attached value shields nothing: the line is unchanged
    (
        ['grep --regexp= file'],
        ['grep --regexp= file'],
    ),
    # a pattern split across a continuation whose next line starts
    # with an operator: the operator is part of the value, not a
    # command separator, so the path there stays literal
    (
        ["grep -e'pre\\", "  |/usr/share/doc' file"],
        ["grep -e'pre\\", "  |/usr/share/doc' file"],
    ),
    (
        ["grep -e'pre\\", "  ;/usr/share/doc' file"],
        ["grep -e'pre\\", "  ;/usr/share/doc' file"],
    ),
    (
        ["grep -e'pre\\", "  &/usr/share/doc' file"],
        ["grep -e'pre\\", "  &/usr/share/doc' file"],
    ),
    (
        ["grep -e'pre\\", "  ||/usr/share/doc' file"],
        ["grep -e'pre\\", "  ||/usr/share/doc' file"],
    ),
    (
        ["grep --regexp 'pre\\", "  |/usr/share/doc' file"],
        ["grep --regexp 'pre\\", "  |/usr/share/doc' file"],
    ),
    (
        ["grep --regexp='pre\\", "  |/usr/share/doc' file"],
        ["grep --regexp='pre\\", "  |/usr/share/doc' file"],
    ),
    (
        ['grep -e"pre\\', '  |/usr/share/doc" file'],
        ['grep -e"pre\\', '  |/usr/share/doc" file'],
    ),
    (
        # a double-quoted remainder may hold an escaped quote: only
        # the real closer ends the value
        ['grep -e"pre\\', '  |/usr/share\\"doc" file'],
        ['grep -e"pre\\', '  |/usr/share\\"doc" file'],
    ),
    (
        # a quoted value may span a third line: the middle line is
        # the value whole, and it stays pending there
        ["grep -e'pre\\", '  |/usr/share\\', "  /doc' file"],
        ["grep -e'pre\\", '  |/usr/share\\', "  /doc' file"],
    ),
    (
        ["sed -e 's/.*\\", "  |/usr/share/doc/x/' file"],
        ["sed -e 's/.*\\", "  |/usr/share/doc/x/' file"],
    ),
    (
        ["sed --expression='s|pre\\", "  |/usr/share/doc|x|' file"],
        ["sed --expression='s|pre\\", "  |/usr/share/doc|x|' file"],
    ),
    (
        # the remainder may span an operator mid-line too: a word
        # starting the line does not end the value at the next |
        ["grep -e'pre\\", "  bar|/usr/share/doc' file"],
        ["grep -e'pre\\", "  bar|/usr/share/doc' file"],
    ),
    (
        ["sed -e 's/.*\\", "  bar|/usr/share/doc/x/' file"],
        ["sed -e 's/.*\\", "  bar|/usr/share/doc/x/' file"],
    ),
    (
        # an unquoted count value ends at the operator: the bare word
        # after it is a command, not the pattern, so it rewrites
        ['grep --max-count=1\\', "  |'/usr/share/doc' file"],
        ['grep --max-count=1\\', "  |'%{_datadir}/doc' file"],
    ),
    (
        ['grep -m1\\', "  ;'/usr/share/doc' file"],
        ['grep -m1\\', "  ;'%{_datadir}/doc' file"],
    ),
    (
        # but a second invocation after the operator still scans
        # fresh, so its pattern stays literal
        ['grep --max-count=1\\', "  | grep '/usr/share/doc' file"],
        ['grep --max-count=1\\', "  | grep '/usr/share/doc' file"],
    ),
    (
        ['grep --max-count=1\\', "  ; grep '/usr/share/doc' file"],
        ['grep --max-count=1\\', "  ; grep '/usr/share/doc' file"],
    ),
    (
        ['grep --regexp=pre\\', "  | grep '/usr/share/doc' file"],
        ['grep --regexp=pre\\', "  | grep '/usr/share/doc' file"],
    ),
    (
        ['grep -m1\\', "  | grep '/usr/share/doc' file"],
        ['grep -m1\\', "  | grep '/usr/share/doc' file"],
    ),
    (
        ['grep --max-count=1\\', "  | sed 's|/usr/share/doc|x|' file"],
        ['grep --max-count=1\\', "  | sed 's|/usr/share/doc|x|' file"],
    ),
    (
        # a quoted count value split across the continuation: the tail
        # is the next line's first tokens, and the pattern's own
        # opening quote is not the value's closer
        ["grep --max-count '1\\", "  |2 '/usr/share/doc' file"],
        ["grep --max-count '1\\", "  |2 '/usr/share/doc' file"],
    ),
    (
        # an unquoted value ends at the operator: the path after it
        # is a fresh argument and still rewrites
        ['grep --regexp=pre\\', '  |/usr/share/doc file'],
        ['grep --regexp=pre\\', '  |%{_datadir}/doc file'],
    ),
    (
        # a value missing outright ends the command at the operator
        # even across a continuation: the next line scans fresh
        ['sed -e \\', "  | grep '/usr/share/doc' file"],
        ['sed -e \\', "  | grep '/usr/share/doc' file"],
    ),
    (
        # the same for an empty attached value: the operator is a
        # real pipe there, so the path after it rewrites
        ['grep --regexp=\\', "  |/usr/share/doc' file"],
        ['grep --regexp=\\', "  |%{_datadir}/doc' file"],
    ),
]


@pytest.mark.parametrize(('lines', 'expected'), CONTINUATION_CASES)
def test_sed_grep_pattern_continuation_lines(
    default_options: Callable[..., dict[str, Any]],
    lines: list[str],
    expected: list[str],
) -> None:
    """A sed/grep invocation continued with a backslash shields the pattern."""
    section = _section(default_options, set())
    assert [section.replace_known_dirs(line) for line in lines] == expected


def test_attached_value_is_complete_escaped_quote() -> None:
    """An unterminated double-quoted value ending in an escaped quote is incomplete."""
    assert _attached_value_is_complete('"foo\\"') is False
    assert _attached_value_is_complete('"foo"') is True
    assert _attached_value_is_complete('"foo\\\\"') is True
    assert _attached_value_is_complete("'foo'") is True
    assert _attached_value_is_complete('"foo') is False


def test_pending_quote() -> None:
    """The pending quote is the unterminated segment's quote, or None when unquoted."""
    assert _pending_quote("'pre\\") == "'"
    assert _pending_quote('"pre\\') == '"'
    assert _pending_quote('pre') is None
    assert _pending_quote("'a'b") is None
    assert _pending_quote("'a'\"b\\") == '"'
    assert _pending_quote('"foo\\"') == '"'
    assert _pending_quote("'a'") is None


def test_closing_quote_end() -> None:
    """The closing quote ends the continued value; an escaped one does not."""
    assert _closing_quote_end("|/usr/share/doc' file", 0, "'") == 16
    assert _closing_quote_end('|/usr/share\\"doc" file', 0, '"') == 17
    assert _closing_quote_end('|/usr/share', 0, "'") is None


# Lines the lexer must tokenise without losing or duplicating a
# character: plain words, operators, quotes, escapes, attached and
# lone continuations, even runs of backslashes, macros, and the
# env -S strings where |, ; and & are literals, not operators.
LEXER_ROUND_TRIP_LINES = [
    "sed -e 's|/usr/lib64/x|y|g' file",
    'grep -m 1 pattern file',
    'foo; bar | baz && qux || quux',
    'a & b',
    '(subshell)',
    '`cmd`',
    '$(cmd)',
    '"double quoted | ; &"',
    "'single quoted | ; &'",
    'escaped\\ space',
    'a\\|b',
    'a\\;b',
    'trailing\\',
    'trailing\\\\',
    '\\',
    'foo \\',
    "env -S 'sed s|/usr/lib64/x|y|g file'",
    "%{__sed} -e 's|%{_libdir}|x|' file",
    '%__sed',
    '',
    '   ',
    '"unterminated',
    "'unterminated",
    'a"b"c"d',
    "a'b'c",
    '--regexp=foo',
    '-efoo',
    '-lc',
    'foo\\\nbar',
    'sed -e\\\n  pattern',
]


@pytest.mark.parametrize('line', LEXER_ROUND_TRIP_LINES)
@pytest.mark.parametrize('dialect', [_SHELL_DIALECT, _ENV_DIALECT])
def test_lexer_round_trip(line: str, dialect: _LexerDialect) -> None:
    """
    The lexer's tokens rejoin to the exact original string.

    Every non-whitespace character is covered exactly once by a
    token span, plus the backslash at the end of a word carrying a
    continuation; the whitespace between tokens is the gap between
    spans, so tokens plus gaps reconstruct the line.
    """
    tokens = _lex(line, dialect)
    covered = [False] * len(line)
    rejoined: list[str] = []
    last_end = 0
    for token in tokens:
        for pos in range(token.start, token.end):
            assert not covered[pos]
            covered[pos] = True
        if token.continues:
            assert line[token.end] == '\\'
            assert not covered[token.end]
            covered[token.end] = True
        rejoined.append(line[last_end : token.start])
        rejoined.append(line[token.start : token.end])
        if token.continues:
            rejoined.append('\\')
        last_end = token.end + (1 if token.continues else 0)
    rejoined.append(line[last_end:])
    assert ''.join(rejoined) == line
    for pos, char in enumerate(line):
        if not char.isspace():
            assert covered[pos]


def test_shield_sed_grep_patterns_empty_regexp_value() -> None:
    """An empty --regexp= value shields nothing (gh#557)."""
    shielded: list[str] = []
    line, _ = shield_sed_grep_patterns('grep --regexp= file', shielded)
    assert line == 'grep --regexp= file'
    assert shielded == []


def test_sed_regex_spans_bracket_expression() -> None:
    """
    A '/' inside a [...] bracket expression does not end the regex.

    The regex of s/[/]/... is [/], so its span ends after the
    delimiter following it; a ']' first (or after '[^') is a
    literal member, and an unterminated bracket expression leaves
    the script unparseable (gh#541).
    """
    assert sed_regex_spans('s/[/]/x/') == [(0, 6)]
    assert sed_regex_spans('s/[/]a/b/') == [(0, 7)]
    assert sed_regex_spans('s/[^/]x/y/') == [(0, 8)]
    assert sed_regex_spans('s/[]/]a/b/') == [(0, 8)]
    # an escaped delimiter inside the bracket expression is a
    # literal member, not the end of the regex
    assert sed_regex_spans('s/[\\/]/x/') == [(0, 7)]
    assert sed_regex_spans('s/[\\/usr]/x/') == [(0, 10)]
    assert sed_regex_spans('/[/]/d') == [(0, 5)]
    assert sed_regex_spans('s/[/a/b/') is None
    # the delegate's probe string is unparseable as a whole (the
    # flags 'lib' are invalid and the trailing '/' starts an
    # unterminated command), so the caller shields the whole
    # script; the regex span proper is (0, 7)
    assert sed_regex_spans('s/[/]a/usr/lib/foo/y/') is None


def _check(default_options: Callable[..., dict[str, Any]]) -> RpmCheck:
    options = RpmSpecCleaner(default_options()).options
    options['defined_macros'] = set()
    return RpmCheck(options)


def test_shell_splitters_agree_with_lexer() -> None:
    """The shell splitters and the lexer share one quoted-string grammar."""
    lines = [
        'make check; V=1 ./verify',
        'make check && V=1 ./verify',
        'echo "a;b" | grep x',
        "echo 'a;b' ; echo done",
        'TEST_OPTS="--jobs 4" make check',
        'echo "a\\"b" ; echo c',
        "echo 'a\b' ; echo c",
        'cmd "unterminated ; echo x',
        'echo foo;echo bar&&echo baz||echo qux',
        'sed -e "s/a;b/c/" file; grep x',
    ]
    for line in lines:
        tokens = _lex(line, _SHELL_DIALECT)
        separators = [
            token
            for token in tokens
            if token.kind == 'operator'
            and line[token.start : token.end] in (';', '&', '|', '&&', '||')
        ]
        first = RpmCheck._first_shell_separator(line)
        if separators:
            assert first == separators[0].start
        else:
            assert first is None
        # every quoted span is exactly one quoted run by the lexer rule,
        # and the spans cover the line exactly
        pos = 0
        for text, quoted in RpmCheck._split_quoted(line):
            if quoted:
                assert _lex_quoted(line, pos, text[0], text[0] == '"') == pos + len(text)
            pos += len(text)
        assert pos == len(line)


def test_split_quoted_keeps_escaped_quote_unquoted() -> None:
    """A backslash-escaped quote in unquoted text starts no quoted span."""
    assert RpmCheck._split_quoted('echo a\\"b ; echo c') == [('echo a\\"b ; echo c', False)]


def test_replace_make_stops_flag_cleanup_at_command_boundary(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """Test that flag cleanup stops at the next shell command boundary."""
    replace_make = _check(default_options)._replace_make
    # an assignment belonging to a later command survives verbatim
    assert (
        replace_make('cd tests && make check; V=1 ./verify')
        == 'cd tests && %make_build check; V=1 ./verify'
    )
    assert (
        replace_make('make check %{?_smp_mflags}; V=1 ./verify')
        == '%make_build check; V=1 ./verify'
    )
    assert (
        replace_make('cd tests && make check && V=1 ./verify')
        == 'cd tests && %make_build check && V=1 ./verify'
    )
    assert replace_make('make check; VERBOSE=1 ./verify') == '%make_build check; VERBOSE=1 ./verify'
    # flags of the make call itself are still stripped
    assert replace_make('make check V=1') == '%make_build check'
    assert replace_make('make check %{?_smp_mflags}') == '%make_build check'
    # a separator inside quotes is not a boundary
    assert replace_make('make check FOO="a;b" V=1') == '%make_build check FOO="a;b"'
    # a make inside quotes is never rewritten, even when the line has
    # a real separator later on
    assert replace_make('echo "a; make all"') == 'echo "a; make all"'
    assert replace_make('echo "a; make all"; make check') == 'echo "a; make all"; %make_build check'


def _cleaned_line(default_options: Callable[..., dict[str, Any]], minimal: bool, line: str) -> str:
    options = RpmSpecCleaner(default_options(minimal=minimal)).options
    options['defined_macros'] = set()
    section = Section(options)
    section.add(line)
    return section.lines[0]


MACRO_FORM_REWRITES = [
    ('cp %{S:1} .', 'cp %{SOURCE1} .'),
    ('cp %{S:0} %{P:0} .', 'cp %{SOURCE0} %{PATCH0} .'),
    ('cp %{S:1} %{S:2} %{P:12} .', 'cp %{SOURCE1} %{SOURCE2} %{PATCH12} .'),
    ('tar xf prefix-%{S:1}.tar.xz', 'tar xf prefix-%{SOURCE1}.tar.xz'),
    ('echo %{?with_extra:%{S:2}}', 'echo %{?with_extra:%{SOURCE2}}'),
]

# Spellings outside the rewritten family: the already-long form, a
# non-numeric suffix and comment lines pass the cleanup unchanged.
MACRO_FORM_UNTOUCHED = [
    'cp %{SOURCE1} .',
    'echo %{S:foo}',
    '# comment mentioning %{S:1}',
]


@pytest.mark.parametrize(('line', 'expected'), MACRO_FORM_REWRITES)
def test_macro_form_rewritten_in_full_mode(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """The full run spells short source/patch forms out to the long form."""
    assert _cleaned_line(default_options, False, line) == expected


@pytest.mark.parametrize(('line', 'expected'), MACRO_FORM_REWRITES)
def test_macro_form_kept_in_minimal_mode(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """The minimal run keeps the source/patch spelling as written."""
    assert _cleaned_line(default_options, True, line) == line


@pytest.mark.parametrize('line', MACRO_FORM_UNTOUCHED)
def test_macro_form_neighbours_untouched(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """Forms outside the family stay untouched in both modes."""
    for minimal in (False, True):
        assert _cleaned_line(default_options, minimal, line) == line


def test_unbraced_source_form_kept_in_minimal_mode(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The unbraced long form is not part of the family and stays as written."""
    assert _cleaned_line(default_options, True, 'cp %SOURCE2 .') == 'cp %SOURCE2 .'


def test_version_guard_rewrite_runs_in_both_modes(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The %{suse_version} guard insertion changes expansion, so it is no respelling and keeps firing."""
    for minimal in (False, True):
        assert (
            _cleaned_line(default_options, minimal, 'echo %{suse_version}')
            == 'echo 0%{?suse_version}'
        )


def test_known_dirs_replaced_in_full_run(default_options: Callable[..., dict[str, Any]]) -> None:
    """The full run rewrites a literal path to its directory macro."""
    line = 'install -D -m 0755 foo /usr/bin/foo'
    assert _cleaned_line(default_options, False, line) == 'install -D -m 0755 foo %{_bindir}/foo'


def test_known_dirs_kept_in_minimal_run(default_options: Callable[..., dict[str, Any]]) -> None:
    """The minimal run keeps literal paths as written."""
    line = 'install -D -m 0755 foo /usr/bin/foo'
    assert _cleaned_line(default_options, True, line) == line


# gh#519: a path-valued BuildRequires must stay literal in the full run.
# The OBS scheduler records BuildRequires unexpanded, so a macroised file
# dependency matches nothing and the build goes unresolvable.
PATH_BUILDREQUIRES_KEPT = [
    'BuildRequires:  /usr/bin/zcat',
    'BuildRequires:  /usr/bin/gpg',
    'BuildRequires:  /usr/bin/make',
    'BuildRequires:  /usr/sbin/foo',
    'BuildRequires:  foo /usr/bin/make',
    # a path right after '(' in a rich dependency
    'BuildRequires:  (/usr/bin/foo or bar)',
    'BuildRequires:  (foo or /usr/bin/bar)',
    # a path inside a conditional macro value
    'BuildRequires:  %{?with_x:/usr/bin/foo}',
    'BuildRequires:  %{!?with_x:/usr/bin/foo}',
    # the tag inside a one-line conditional is still a BuildRequires
    '%{?with_foo:BuildRequires: /usr/bin/foo}',
    # the tag inside a one-line conditional may be a dep pragma
    '%{?with_foo:#!BuildRequires: /usr/bin/foo}',
    '%{!?with_foo:#!BuildRequires: /usr/bin/foo}',
]


@pytest.mark.parametrize('line', PATH_BUILDREQUIRES_KEPT)
def test_path_buildrequires_kept_in_full_run(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """A file BuildRequires stays literal in the full run (gh#519)."""
    assert _cleaned_line(default_options, False, line) == line


def test_requires_path_still_macroised_in_full_run(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The carve-out is BuildRequires-only; a path in Requires still macroises."""
    assert (
        _cleaned_line(default_options, False, 'Requires:  /usr/bin/foo')
        == 'Requires:  %{_bindir}/foo'
    )
    assert (
        _cleaned_line(default_options, False, 'Requires:  %{?with_x:/usr/bin/foo}')
        == 'Requires:  %{?with_x:%{_bindir}/foo}'
    )


def test_conditional_requires_path_still_macroised_in_full_run(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A path in a conditional Requires still macroises; only BuildRequires is exempt."""
    assert (
        _cleaned_line(default_options, False, '%{?with_foo:Requires: /usr/bin/foo}')
        == '%{?with_foo:Requires: %{_bindir}/foo}'
    )


def test_conditional_pragma_requires_path_still_macroised_in_full_run(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A path in a conditional pragma Requires still macroises; only BuildRequires is exempt."""
    assert (
        _cleaned_line(default_options, False, '%{?with_foo:#!Requires: /usr/bin/foo}')
        == '%{?with_foo:#!Requires: %{_bindir}/foo}'
    )


def test_buildrequires_comment_slash_does_not_exempt(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A `/` in a trailing comment is not a path dependency (gh#519)."""
    assert (
        _cleaned_line(default_options, False, 'BuildRequires:  foo # needs /usr/bin/foo')
        == 'BuildRequires:  foo # needs %{_bindir}/foo'
    )


def test_path_buildrequires_comment_still_macroised(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A path in a trailing comment macroises even when the value is a path (gh#519)."""
    assert (
        _cleaned_line(
            default_options,
            False,
            'BuildRequires:  /usr/bin/foo # see /usr/bin/bar for details',
        )
        == 'BuildRequires:  /usr/bin/foo # see %{_bindir}/bar for details'
    )


def test_path_buildrequires_dnl_comment_still_macroised(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A path in a %dnl comment macroises even when the value is a path (gh#519)."""
    assert (
        _cleaned_line(default_options, False, 'BuildRequires:  /usr/bin/foo %dnl /usr/bin/bar')
        == 'BuildRequires:  /usr/bin/foo %dnl %{_bindir}/bar'
    )


def test_path_buildrequires_comment_separator_kept(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The whitespace before a trailing comment is kept verbatim (gh#519)."""
    assert (
        _cleaned_line(
            default_options,
            False,
            'BuildRequires:  /usr/bin/foo  # see /usr/bin/bar',
        )
        == 'BuildRequires:  /usr/bin/foo  # see %{_bindir}/bar'
    )


def test_dnl_inside_macro_body_is_not_a_comment(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A `%dnl` inside a macro body is body text; the next one starts the comment (gh#519)."""
    assert (
        _cleaned_line(
            default_options,
            False,
            'BuildRequires:  foo %{foo %dnl} bar %dnl /usr/bin/baz',
        )
        == 'BuildRequires:  foo %{foo %dnl} bar %dnl %{_bindir}/baz'
    )


def test_path_before_dnl_inside_macro_body_stays_literal(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A `%dnl` inside a macro body does not hide the path before it (gh#519)."""
    assert (
        _cleaned_line(
            default_options,
            False,
            'BuildRequires:  /usr/bin/foo %{foo %dnl} bar %dnl comment',
        )
        == 'BuildRequires:  /usr/bin/foo %{foo %dnl} bar %dnl comment'
    )


def test_buildroot_replaced_in_minimal_run(default_options: Callable[..., dict[str, Any]]) -> None:
    """$RPM_BUILD_ROOT is a variable substitution and is replaced in both modes."""
    line = 'install -D -m 0644 foo.conf $RPM_BUILD_ROOT/usr/share/foo/foo.conf'
    expected = 'install -D -m 0644 foo.conf %{buildroot}/usr/share/foo/foo.conf'
    assert _cleaned_line(default_options, True, line) == expected


# gh#491: curlification is only safe for a bare macro reference. A name
# carrying an argument list is an invocation, a name directly followed
# by '(' may also just carry a literal parenthesised suffix, and the
# %-forms inside a lua body are program text.
EMBRACE_INVOCATION_REWRITES = [
    # only the bare references around the invocation are braced
    (
        'Provides: %name(xfrm6_raw) = %version-%release',
        'Provides: %name(xfrm6_raw) = %{version}-%{release}',
    ),
    # a bare name is still braced, also in front of parenthesised text
    ('Summary: test %name (a library)', 'Summary: test %{name} (a library)'),
    ('echo %version (release %release)', 'echo %{version} (release %{release})'),
]

EMBRACE_INVOCATION_UNTOUCHED = [
    # an invocation with a parenthesised argument list
    '%lang_package(cryptsetup)',
    'Provides: %plainpython(abi) = 3',
    # the already braced invocation form is left alone as well
    '%{lang_package(cryptsetup)}',
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_INVOCATION_REWRITES)
def test_embrace_keeps_invocations_and_braces_bare_names(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Invocations keep their form while bare references around them are braced."""
    assert _cleaned_line(default_options, False, line) == expected


@pytest.mark.parametrize('line', EMBRACE_INVOCATION_UNTOUCHED)
def test_embrace_leaves_invocations_untouched(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """A macro invocation with an argument list is not braced as a plain reference."""
    assert _cleaned_line(default_options, False, line) == line


# gh#321: macros inside a python_module invocation are its arguments,
# so they are not braced even when the invocation starts the line.
@pytest.mark.parametrize(
    'line',
    [
        '%{python_module %name}',
        '%{?python_module %name}',
        '%python_module %name',
        '%{prefixed_python_module %name}',
    ],
)
def test_python_module_line_start_not_embraced(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """A python_module invocation at the start of the line keeps its macros unbraced."""
    assert _cleaned_line(default_options, False, line) == line


EMBRACE_VALUE_POSITIONS = [
    # a braced use of an argument-taking macro keeps its braces where
    # the following tokens belong to the surrounding grammar: unbraced,
    # rpm would hand them to the macro as its arguments (gh#500)
    ('Requires: %{typelib} = %{version}', 'Requires: %{typelib} = %{version}'),
    ('%files %{python_files} -f python-test.lang', '%files %{python_files} -f python-test.lang'),
    (
        'Summary: Haskell %{pkg_name} library documentation',
        'Summary: Haskell %{pkg_name} library documentation',
    ),
    # glued to a word character the suffix would merge into the macro
    # name of the unbraced form, so the use keeps its braces
    ('Requires: %{typelib}foo', 'Requires: %{typelib}foo'),
    # glued to a delimiter the use takes no arguments and still unbraces
    ('Name: ghc-%{pkg_name}', 'Name: ghc-%pkg_name'),
    # closing the line the use takes no arguments and still unbraces
    ('%package -n %{typelib}', '%package -n %typelib'),
    # an invocation in the space form keeps its form
    ('%python_module devel', '%python_module devel'),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_VALUE_POSITIONS)
def test_embrace_value_positions(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Braced uses in value positions keep their braces, the rest of the unbracing stays."""
    assert _cleaned_line(default_options, False, line) == expected


EMBRACE_COMMAND_POSITIONS = [
    # rpm passes no arguments to a braced use in command position
    # either: the tokens behind it stay on the command line the macro
    # expands to, while unbraced they would go to the macro's option
    # parser ('Unknown option - in cargo_build()')
    ('%{cargo_build} --locked -p foo', '%{cargo_build} --locked -p foo'),
    # the --all shape of gh#573: a long option directly behind the
    # braced use, with no -- separator, keeps its braces too
    ('%{cargo_build} --all', '%{cargo_build} --all'),
    ('%{cargo_test} --all', '%{cargo_test} --all'),
    ('%{cargo_test} -p foo', '%{cargo_test} -p foo'),
    ('%{ldconfig_scriptlets} -n foo', '%{ldconfig_scriptlets} -n foo'),
    # the same holds in the body of a conditional macro
    ('%{?with_check:%{cargo_test} -p foo}', '%{?with_check:%{cargo_test} -p foo}'),
    # closing the line the use takes no arguments and still unbraces
    ('%{cargo_build}', '%cargo_build'),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_COMMAND_POSITIONS)
def test_embrace_command_positions(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Braced uses in command position keep their braces when tokens follow them."""
    assert _cleaned_line(default_options, False, line) == expected


BARE_CARGO_ARGS = [
    # a bare %cargo_build / %cargo_test with arguments behind it is
    # broken rpm: the tokens are parsed as the macro's options, so the
    # -- separator is inserted and the rest becomes the macro's
    # positional arguments (gh#540)
    ('%cargo_build -p foo', '%cargo_build -- -p foo'),
    ('%cargo_test -p foo', '%cargo_test -- -p foo'),
    ('%cargo_build --locked -p foo', '%cargo_build -- --locked -p foo'),
    ('%cargo_build --all', '%cargo_build -- --all'),
    ('%cargo_test --all', '%cargo_test -- --all'),
    # macro and quoted arguments gain the separator too
    ('%cargo_build %{args}', '%cargo_build -- %{args}'),
    ('%cargo_build "--features foo"', '%cargo_build -- "--features foo"'),
    # the separator is not duplicated, and a use with no arguments
    # behind it stays as it is
    ('%cargo_build -- -p foo', '%cargo_build -- -p foo'),
    ('%cargo_test -- -p foo', '%cargo_test -- -p foo'),
    ('%cargo_build', '%cargo_build'),
    ('%cargo_build --', '%cargo_build --'),
    # the same holds mid-line and in the body of a conditional macro
    ('FOO=1 %cargo_build -p foo', 'FOO=1 %cargo_build -- -p foo'),
    ('%{?with_check:%cargo_test -p foo}', '%{?with_check:%cargo_test -- -p foo}'),
    # siblings taking real options keep their bare arguments
    ('%cargo_install -p foo', '%cargo_install -p foo'),
    # a comment is not a command line
    ('# %cargo_build -p foo', '# %cargo_build -p foo'),
]


@pytest.mark.parametrize(('line', 'expected'), BARE_CARGO_ARGS)
def test_bare_cargo_args(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Bare cargo build/test uses gain the -- separator before their arguments."""
    assert _cleaned_line(default_options, False, line) == expected


@pytest.mark.parametrize(
    ('line', 'full', 'minimal'),
    [
        ('%cargo_build --all', '%cargo_build -- --all', '%cargo_build --all'),
        ('%cargo_test --all', '%cargo_test -- --all', '%cargo_test --all'),
    ],
)
def test_bare_cargo_all_args_modes(
    default_options: Callable[..., dict[str, Any]], line: str, full: str, minimal: str
) -> None:
    """The bare --all shape gains the separator only in full mode."""
    assert _cleaned_line(default_options, False, line) == full
    assert _cleaned_line(default_options, True, line) == minimal


def test_bare_cargo_args_line_continuation(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A bare cargo use split over two lines still gains the separator."""
    section = _section(default_options, set())
    section.add('%cargo_build \\')
    section.add('-p foo')
    assert section.lines == ['%cargo_build -- \\', '-p foo']


EMBRACE_GLUED_KEYWORDS = [
    # a braced use of a plain keyword glued to a word character keeps
    # its braces: the unbraced form would merge the suffix into the
    # macro name, so rpm would read a different macro
    ('Requires: %{patch0}foo', 'Requires: %{patch0}foo'),
    ('echo %{setup}2', 'echo %{setup}2'),
    ('Summary: %{ghost}foo files', 'Summary: %{ghost}foo files'),
    # glued to a delimiter the use still unbraces
    ('echo %{patch0}-p1', 'echo %patch0-p1'),
    ('%{ghost}/run/foo', '%ghost/run/foo'),
    # closing the line the use still unbraces
    ('echo %{ghost}', 'echo %ghost'),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_GLUED_KEYWORDS)
def test_embrace_glued_keywords(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Braced uses of plain keywords glued to a word character keep their braces."""
    assert _cleaned_line(default_options, False, line) == expected


# gh#522: a find/stat -printf/-fprintf/--printf format string carries
# %-directives that belong to the tool, not to rpm. The brace-the-macros
# pass must leave them alone, or the build fails when GNU find rejects
# the braced form (%{ is reserved for future use). Only the format
# string is shielded, so a bare macro elsewhere on the line is braced.
EMBRACE_PRINTF_FORMATS = [
    # the util-linux case: %f is find's basename directive
    (
        '  -printf "%{_mandir}/man8/%f*\\n" >> %{name}.files',
        '  -printf "%{_mandir}/man8/%f*\\n" >> %{name}.files',
    ),
    (
        '  -printf "%{_bindir}/%f\\n" >> %{name}.files',
        '  -printf "%{_bindir}/%f\\n" >> %{name}.files',
    ),
    # single-quoted formats and other directives
    (
        'find . -xtype l -delete -printf "deleted \'%f\'\\n"',
        'find . -xtype l -delete -printf "deleted \'%f\'\\n"',
    ),
    ("find . -printf '%p#\\n'", "find . -printf '%p#\\n'"),
    ('find * -name \\*.so -printf "/%p\\n"', 'find * -name \\*.so -printf "/%p\\n"'),
    ("find $root -name FEATURE -printf ' -I%h'", "find $root -name FEATURE -printf ' -I%h'"),
    ("find -type l -printf '%f\\a%l\\n'", "find -type l -printf '%f\\a%l\\n'"),
    # -fprintf takes a file argument before the format string
    (
        'find . -type f -fprintf /tmp/out.txt "%p %s\\n"',
        'find . -type f -fprintf /tmp/out.txt "%p %s\\n"',
    ),
    # unquoted formats: the format runs to the next shell separator,
    # and a bare macro elsewhere on the line is still braced
    ('find . -type f -printf %p\\n', 'find . -type f -printf %p\\n'),
    ('find . -type f -fprintf f %p\\n', 'find . -type f -fprintf f %p\\n'),
    (
        'find . -type f -printf %p -o -type d -printf %d\\n',
        'find . -type f -printf %p -o -type d -printf %d\\n',
    ),
    (
        'find /usr/share/foo -type f -printf %p\\n >> %{name}.files',
        'find %{_datadir}/foo -type f -printf %p\\n >> %{name}.files',
    ),
    # stat --printf takes its format after = or a space; the format may
    # also be unquoted (--printf=%a), and the path is still macroised
    (
        'test 1777 = "$(stat --printf=\'%a\' /var/spool/mail/)" || exit 1',
        'test 1777 = "$(stat --printf=\'%a\' %{_localstatedir}/spool/mail/)" || exit 1',
    ),
    (
        "stat --printf '%a' /var/spool/mail/",
        "stat --printf '%a' %{_localstatedir}/spool/mail/",
    ),
    (
        'stat --printf=%a /var/spool/mail/',
        'stat --printf=%a %{_localstatedir}/spool/mail/',
    ),
    # a bare macro outside the format string is still braced
    (
        'install -D -m 0644 foo.conf %buildroot/usr/share/foo/foo.conf',
        'install -D -m 0644 foo.conf %{buildroot}%{_datadir}/foo/foo.conf',
    ),
    # a braced macro inside the format string stays verbatim: the format
    # shield runs before the braced-argument-macro shield, so the two
    # shields never nest and no placeholder is left behind
    (
        '-printf "%{cargo_build} %f\\n" >> %{name}.files',
        '-printf "%{cargo_build} %f\\n" >> %{name}.files',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_PRINTF_FORMATS)
def test_embrace_leaves_printf_format_directives(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """%-directives in a -printf/--printf format string stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


# gh#522: the same brace-the-macros pass also rewrote the %-directives of
# other tools' format strings. printf/sprintf (shell builtin,
# /usr/bin/printf, perl/ruby, awk) and awk's printf/sprintf inside the
# program carry %-directives that belong to the tool, not to rpm.
EMBRACE_SHELL_PRINTF_FORMATS = [
    # shell builtin / /usr/bin/printf, double- and single-quoted
    (
        'printf "%s\\n%s" "$MIN_TIME_VERSION" "$MIN_PG_VERSION"',
        'printf "%s\\n%s" "$MIN_TIME_VERSION" "$MIN_PG_VERSION"',
    ),
    ('printf "%d%02d" $maj $min', 'printf "%d%02d" $maj $min'),
    ('printf \'%s\' "6-zig-..."', 'printf \'%s\' "6-zig-..."'),
    (
        "printf 'Name: Proton Core\\nVersion: %{version}\\n'",
        "printf 'Name: Proton Core\\nVersion: %{version}\\n'",
    ),
    # perl/ruby paren form, and printf's -- and -v options
    ('return printf("%d.%d.%d\\n",', 'return printf("%d.%d.%d\\n",'),
    ('printf -- "%s\\n" foo', 'printf -- "%s\\n" foo'),
    ('printf -v var "%s\\n"', 'printf -v var "%s\\n"'),
    ('sprintf "%s" $x', 'sprintf "%s" $x'),
    # perl's printf takes an optional filehandle before the format
    ('perl -e \'printf STDERR "%s\\n", 1\'', 'perl -e \'printf STDERR "%s\\n", 1\''),
    ('printf $fh "%s\\n", $x;', 'printf $fh "%s\\n", $x;'),
    ('printf {$fh} "%d\\n", 1;', 'printf {$fh} "%d\\n", 1;'),
    ('printf(STDERR "%d\\n", 1);', 'printf(STDERR "%d\\n", 1);'),
    ('printf {*STDERR} "%d\\n", 1;', 'printf {*STDERR} "%d\\n", 1;'),
    # a shell variable reads as a filehandle, so its format is the shielded
    # argument and a later macro stays unbraced
    ('printf $FMT "%name"', 'printf $FMT "%name"'),
    # awk printf/sprintf inside the program
    (
        'awk -F. \'{ printf "%d.%03d%03d", $1, $2, $3 }\'',
        'awk -F. \'{ printf "%d.%03d%03d", $1, $2, $3 }\'',
    ),
    # a + inside the printf format must not be fragmented by the date
    # shield: the whole quoted string is shielded as one unit
    ('printf "%+d" $x', 'printf "%+d" $x'),
    # a bare macro outside the format string is still braced
    (
        'printf "%s\\n" /usr/share/foo',
        'printf "%s\\n" %{_datadir}/foo',
    ),
    # a '#' inside the format is not a comment
    ('printf "%s # x\\n" %name', 'printf "%s # x\\n" %{name}'),
    # a real comment is still left alone
    ('make %name # %foo', 'make %{name} # %foo'),
    # a date format nested in a printf format leaves no placeholder behind
    (
        'printf "Date: $(date "+%F") %name\\n"',
        'printf "Date: $(date "+%F") %name\\n"',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_SHELL_PRINTF_FORMATS)
def test_embrace_leaves_shell_printf_format_directives(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """%-directives in a printf/sprintf format string stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


# gh#522: date(1) '+FORMAT' carries strftime %-directives (%Y, %m, %d,
# %s, ...) that belong to date, not to rpm. The + sits either outside
# the quotes ('+%s', '+ "%s"') or inside them ('"+%s"', ''+%Y%m%d'').
EMBRACE_DATE_FORMATS = [
    # + outside the quotes, format unquoted
    ('date +%Y-%m-%d', 'date +%Y-%m-%d'),
    ('date -r LICENSE +%s', 'date -r LICENSE +%s'),
    ('date -u +%Y-%m-%dT%H:%M:%SZ', 'date -u +%Y-%m-%dT%H:%M:%SZ'),
    # + inside the quotes
    ('date "+%s"', 'date "+%s"'),
    ('date -u -d "..." "+%s"', 'date -u -d "..." "+%s"'),
    ("date '+%Y%m%d'", "date '+%Y%m%d'"),
    ("date -u '+%FT%T%z'", "date -u '+%FT%T%z'"),
    ('date --date="$..." \'+%%F %T%z\'', 'date --date="$..." \'+%%F %T%z\''),
    # + outside the quotes, format quoted
    (
        'date -r %{SOURCE1} "+%B %d, %Y"',
        'date -r %{SOURCE1} "+%B %d, %Y"',
    ),
    ("date --date=@... +'\\\\date{%B %Y}'", "date --date=@... +'\\\\date{%B %Y}'"),
    # a bare macro outside the format string is still braced
    (
        'date +%Y-%m-%d /usr/share/foo',
        'date +%Y-%m-%d %{_datadir}/foo',
    ),
    # the S: macro rewrite still applies outside the format string
    ('date +%s -r %{S:99}', 'date +%s -r %{SOURCE99}'),
    # a nested date command inside another date's option stays shielded
    (
        'date -u -d "@${SOURCE_DATE_EPOCH:-$(date +%s)}" "+%Y-%m-%d"',
        'date -u -d "@${SOURCE_DATE_EPOCH:-$(date +%s)}" "+%Y-%m-%d"',
    ),
    # a quoted '+' string that no date command precedes is not a date format
    ('echo "+%name" > update-me', 'echo "+%{name}" > update-me'),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_DATE_FORMATS)
def test_embrace_leaves_date_format_directives(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """Strftime %-directives in a date '+FORMAT' argument stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


def test_date_format_shield_is_linear(default_options: Callable[..., dict[str, Any]]) -> None:
    """An escaped quote opens no date format, so a long run of them stays fast."""
    section = _section(default_options, set())
    start = time.perf_counter()
    section.embrace_macros('date %name ' + '"+\\' * 20000)
    assert time.perf_counter() - start < 1


# gh#522: stat(1) -c/--format carries %-directives (%n, %s, %a, %Y, ...)
# that belong to stat, not to rpm. (stat --printf is covered by
# EMBRACE_PRINTF_FORMATS above.)
EMBRACE_STAT_FORMATS = [
    ("stat -c '%G' /usr/bin/foo", "stat -c '%G' %{_bindir}/foo"),
    ('stat -c "%a" /usr/bin/foo', 'stat -c "%a" %{_bindir}/foo'),
    ('stat -c %Y /usr/bin/foo', 'stat -c %Y %{_bindir}/foo'),
    # the format may be attached to the short -c with no separator
    ('stat -c%a /usr/bin/foo', 'stat -c%a %{_bindir}/foo'),
    ('stat --format="%y" /usr/bin/foo', 'stat --format="%y" %{_bindir}/foo'),
    ('stat -c %U:%G:%a /usr/bin/foo', 'stat -c %U:%G:%a %{_bindir}/foo'),
    ('stat -L -c "%i" /usr/bin/foo', 'stat -L -c "%i" %{_bindir}/foo'),
    ('stat --format=%Y /usr/bin/foo', 'stat --format=%Y %{_bindir}/foo'),
    # the git shield's format group reaches over the stat placeholder
    (
        'test "$(stat --format=%a %{buildroot}%{_bindir}/git)" = 755',
        'test "$(stat --format=%a %{buildroot}%{_bindir}/git)" = 755',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_STAT_FORMATS)
def test_embrace_leaves_stat_format_directives(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """%-directives in a stat -c/--format argument stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


# gh#522: git log/show/for-each-ref --format/--pretty/--date=format:
# carries %-placeholders (%H, %h, %s, %an, %cd, ...) that belong to git,
# not to rpm.
EMBRACE_GIT_FORMATS = [
    (
        "%define git_version %(git log '-n1' '--date=format:%Y%m%d' "
        '\'--no-show-signature\' "--pretty=format:+git%cd.%h")',
        "%define git_version %(git log '-n1' '--date=format:%Y%m%d' "
        '\'--no-show-signature\' "--pretty=format:+git%cd.%h")',
    ),
    # a --format option of some other command is not a git format
    (
        './configure --with-github --format=%name',
        './configure --with-github --format=%{name}',
    ),
    # the date shield runs first, and the git shield wraps its placeholder
    (
        'git log -1 --date=format:"+%Y" --format=%cd',
        'git log -1 --date=format:"+%Y" --format=%cd',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_GIT_FORMATS)
def test_embrace_leaves_git_format_placeholders(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """%-placeholders in a git --format/--pretty argument stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


# gh#524: the program argument of awk(1) (gawk, mawk) carries %-forms
# (regex literals matching spec text like %lang(...), printf formats,
# strftime formats) that belong to awk, not to rpm.
EMBRACE_AWK_PROGRAMS = [
    # the reported case: %lang inside the regex, %buildroot outside it
    (
        "awk -v P=%buildroot '/^(%lang|[^%])/{print P $NF}' libpq.files libecpg.files | xargs rm",
        "awk -v P=%{buildroot} '/^(%lang|[^%])/{print P $NF}' libpq.files libecpg.files | xargs rm",
    ),
    # a '#' inside the program is not a comment
    ('awk \'/%lang/ {print "#"}\' f', 'awk \'/%lang/ {print "#"}\' f'),
    # a printf format inside the program stays unbraced too
    (
        'awk -F. \'{ printf "%d.%03d%03d", $1, $2, $3 }\'',
        'awk -F. \'{ printf "%d.%03d%03d", $1, $2, $3 }\'',
    ),
    # gawk and mawk take the same shield
    (
        "gawk '/^(%lang|[^%])/{print}' file",
        "gawk '/^(%lang|[^%])/{print}' file",
    ),
    (
        "mawk -v x=%foo '/%bar/{print}'",
        "mawk -v x=%{foo} '/%bar/{print}'",
    ),
    # a double-quoted program is shielded as well
    (
        'awk "/^(%lang|[^%])/ {print}"',
        'awk "/^(%lang|[^%])/ {print}"',
    ),
    # a quoted field separator is an option, not the program
    (
        "awk -F '[<>]' '/%lang/{print}'",
        "awk -F '[<>]' '/%lang/{print}'",
    ),
    (
        'awk -F " - " \'/%lang/{print}\'',
        'awk -F " - " \'/%lang/{print}\'',
    ),
    # a quoted value attached to the short option is an option too
    (
        "awk -F'[<>]' '/%lang/{print}'",
        "awk -F'[<>]' '/%lang/{print}'",
    ),
    # long options, with the value attached or separate
    (
        "awk --field-separator=: '/%lang/{print}'",
        "awk --field-separator=: '/%lang/{print}'",
    ),
    (
        "awk --field-separator : '/%lang/{print}'",
        "awk --field-separator : '/%lang/{print}'",
    ),
    # a quoted long-option value is an option too, attached or separate
    (
        'awk --field-separator=":" \'/%lang/{print}\'',
        'awk --field-separator=":" \'/%lang/{print}\'',
    ),
    (
        'awk --field-separator ":" \'/%lang/{print}\'',
        'awk --field-separator ":" \'/%lang/{print}\'',
    ),
    # a macro-spelled awk is shielded the same way; the macro itself
    # expands to gawk in the util pass
    (
        "%{__awk} '/%lang/{print}'",
        "gawk '/%lang/{print}'",
    ),
    # a braced macro inside the program stays verbatim
    (
        'awk \'{print "%{name}"}\'',
        'awk \'{print "%{name}"}\'',
    ),
    # a bare macro outside the program is still braced
    (
        "awk '/%lang/{print}' /usr/share/foo",
        "awk '/%lang/{print}' %{_datadir}/foo",
    ),
    # no program argument, nothing to shield: macros brace normally
    (
        'awk -f %{SOURCE1} /usr/bin/foo',
        'awk -f %{SOURCE1} %{_bindir}/foo',
    ),
    # 'awk' inside another word is not the command
    (
        'echo awk-%name',
        'echo awk-%{name}',
    ),
]


@pytest.mark.parametrize(('line', 'expected'), EMBRACE_AWK_PROGRAMS)
def test_embrace_leaves_awk_program_directives(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """%-forms in an awk program argument stay unbraced."""
    assert _cleaned_line(default_options, False, line) == expected


EMBRACE_FORMAT_LINES = [
    line
    for table in (
        EMBRACE_PRINTF_FORMATS,
        EMBRACE_SHELL_PRINTF_FORMATS,
        EMBRACE_DATE_FORMATS,
        EMBRACE_STAT_FORMATS,
        EMBRACE_GIT_FORMATS,
        EMBRACE_AWK_PROGRAMS,
    )
    for line, _ in table
]


@pytest.mark.parametrize('line', EMBRACE_FORMAT_LINES)
def test_embrace_never_leaves_placeholders(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """No shield placeholder survives into the output, however the shields overlap."""
    assert '\x00' not in _cleaned_line(default_options, False, line)


def test_embrace_leaves_known_macro_function_unbraced(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A macro function (an rpm builtin here) keeps its space separated arguments."""
    options = RpmSpecCleaner(default_options()).options
    options['defined_macros'] = set()
    section = Section(options)
    section.reg = Regexp(['global', 'gsub'])
    line = '%global llvm_major %gsub %{llvm_version} %{quote:%..+} %{quote: }'
    section.add(line)
    assert section.lines[0] == line


def test_embrace_skips_lua_body_lines(default_options: Callable[..., dict[str, Any]]) -> None:
    """%-forms inside a multiline %{lua: ... } body are lua text, not macro references."""
    section = _section(default_options, set())
    lines = [
        '%global _pyver %{lua: \\',
        '  local ver = string.sub(rpm.expand("%python"), string.len("python") + 1, -1); \\',
        '    print(string.format("%s.%s", string.sub(ver, 1, 1), string.sub(ver, 2, -1))); \\',
        '  print(rpm.expand("%{_bindir}/python%_pyver")); \\',
        '}',
    ]
    for line in lines:
        section.add(line)
    assert section.lines == lines
    # the state ends with the body: the next line is cleaned again
    section.add('Name: %name')
    assert section.lines[-1] == 'Name: %{name}'


def test_embrace_skips_single_line_lua_body(default_options: Callable[..., dict[str, Any]]) -> None:
    """A lua body closed on the same line shields only its own text."""
    section = _section(default_options, set())
    section.add('%global x %{lua: print("%s")} suffix %name')
    assert section.lines[0] == '%global x %{lua: print("%s")} suffix %{name}'


def test_embrace_skips_lua_body_shell_expansion(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A shell expansion with nested parens inside a lua body is left verbatim."""
    section = _section(default_options, set())
    lines = [
        '%global _host_cpu %{lua: \\',
        '  local out = rpm.expand("%(echo (nested) done)"); \\',
        '  print(string.format("%s", out)); \\',
        '}',
    ]
    for line in lines:
        section.add(line)
    assert section.lines == lines
    # the state ends with the body: the next line is cleaned again
    section.add('Name: %name')
    assert section.lines[-1] == 'Name: %{name}'


def test_embrace_skips_lua_space_form(default_options: Callable[..., dict[str, Any]]) -> None:
    """In the %lua space form the arguments go to lua; they are lua text, not macro references."""
    section = _section(default_options, set())
    section.add('%global x %lua print("%s")')
    assert section.lines[0] == '%global x %lua print("%s")'
    # the arguments end with the line: the next line is cleaned again
    section.add('Name: %name')
    assert section.lines[-1] == 'Name: %{name}'


def test_embrace_skips_lua_space_form_with_macro_expansion(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A %{...} the %lua arguments close does not end their shielding early."""
    line = '%global x %lua print("%{name}") .. "%s"'
    section = _section(default_options, set())
    section.add(line)
    assert section.lines[0] == line


def test_embrace_skips_lua_body_with_spaced_colon(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """The %{lua : form with whitespace before the colon is dispatched as well."""
    section = _section(default_options, set())
    section.add('%global x %{lua : print("%s")} suffix %name')
    assert section.lines[0] == '%global x %{lua : print("%s")} suffix %{name}'


def test_embrace_escaped_percent_lua_is_no_opener(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """%% is an escaped percent: %%{lua: is literal text and opens no body."""
    section = _section(default_options, set())
    section.add('echo 100%%{lua: x')
    assert section.lines[0] == 'echo 100%%{lua: x'
    # no body was opened, so the next line is cleaned again
    section.add('cp %name %version')
    assert section.lines[-1] == 'cp %{name} %{version}'


def test_embrace_lua_opener_in_comment_opens_nothing(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """An opener behind the # boundary braces no comment text and leaks no body state."""
    section = _section(default_options, set())
    section.add('echo %name # %{lua: } %version')
    assert section.lines[0] == 'echo %{name} # %{lua: } %version'
    # an unclosed opener in a trailing comment leaves no state behind either
    section.add('echo done # %{lua: print(')
    assert section.lines[-1] == 'echo done # %{lua: print('
    section.add('cp %name %version')
    assert section.lines[-1] == 'cp %{name} %{version}'
    # the same holds on the slow path, behind a body closed earlier on the line
    section.add('%{lua: print("x")} echo %name # %{lua: } %version')
    assert section.lines[-1] == '%{lua: print("x")} echo %{name} # %{lua: } %version'
    section.add('%{lua: print("x")} echo done # %{lua: print(')
    assert section.lines[-1] == '%{lua: print("x")} echo done # %{lua: print('
    section.add('cp %name %version')
    assert section.lines[-1] == 'cp %{name} %{version}'


def test_embrace_lua_string_brace_does_not_hold_body_open(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A brace inside a quoted lua string is string content, not a brace."""
    section = _section(default_options, set())
    section.add('%global x %{lua: print("{")}')
    assert section.lines[0] == '%global x %{lua: print("{")}'
    # the body closed on its own line, so the next line is cleaned again
    section.add('echo %name and %version')
    assert section.lines[-1] == 'echo %{name} and %{version}'
    # the same holds for a closing brace inside the string
    section.add('%global y %{lua: print("}")}')
    section.add('echo %name')
    assert section.lines[-1] == 'echo %{name}'


def test_embrace_lua_comment_quote_does_not_hold_body_open(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A quote inside a lua -- comment is comment text, not a string opener."""
    section = _section(default_options, set())
    section.add("%global x %{lua: print(1) -- don't}")
    assert section.lines[0] == "%global x %{lua: print(1) -- don't}"
    # the body closed on its own line, so the next line is cleaned again
    section.add('echo %name')
    assert section.lines[-1] == 'echo %{name}'


def test_sed_grep_pattern_shield_covers_later_passes(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A macro-spelled tool name inside a shielded pattern is not expanded."""
    section = _section(default_options, set())
    # the pattern text stays literal through embrace and replace_utils
    section.add('grep -e "%{__sed} foo" file.txt')
    assert section.lines[0] == 'grep -e "%{__sed} foo" file.txt'
    section.add('grep -e "%__sed foo" file.txt')
    assert section.lines[-1] == 'grep -e "%__sed foo" file.txt'
    section.add('grep -e "/usr/bin/sed" file.txt')
    assert section.lines[-1] == 'grep -e "/usr/bin/sed" file.txt'
    # the tool word itself is still expanded; only its pattern is shielded
    section.add("%{__sed} -i 's|/usr/share/doc|x|' file")
    assert section.lines[-1] == "sed -i 's|/usr/share/doc|x|' file"
    # the shield is computed even when embrace is off
    options = RpmSpecCleaner(default_options(minimal=True)).options
    options['defined_macros'] = set()
    section = Section(options)
    section.add('grep -e "%{__sed} foo" file.txt')
    assert section.lines[0] == 'grep -e "%{__sed} foo" file.txt'


def test_lua_opener_after_quoted_hash_is_seen(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A %{lua: opener after a # inside quotes still opens the lua body."""
    section = _section(default_options, set())
    section.add('echo "a # b" %{lua: print("x")')
    section.add('print("%name")}')
    assert section.lines[-1] == 'print("%name")}'
    # a macro after a quoted # is still braced: the # is string text
    section.add('echo "a # b" %name')
    assert section.lines[-1] == 'echo "a # b" %{name}'
    # a real comment still cuts the bracing off
    section.add('echo %name # %version')
    assert section.lines[-1] == 'echo %{name} # %version'


def test_vendored_invocation_survives_full_run(
    default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A function from the vendored snapshot keeps its invocation form through the full run."""
    monkeypatch.setattr('spec_cleaner.rpmcleaner.load_macro_functions', lambda: ['lang_package'])
    assert (
        _cleaned_line(default_options, False, '%lang_package(cryptsetup)')
        == '%lang_package(cryptsetup)'
    )
    assert _cleaned_line(default_options, False, '%lang_package foo') == '%lang_package foo'


def test_undetected_invocation_is_left_alone_in_full_run(
    default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A function no source reports keeps its invocation form; only bare references are braced."""
    monkeypatch.setattr('spec_cleaner.rpmcleaner.load_macro_functions', lambda: [])
    assert _cleaned_line(default_options, False, '%other_macro(x)') == '%other_macro(x)'
    assert _cleaned_line(default_options, False, 'echo %frobnicate') == 'echo %{frobnicate}'


OPTFLAGS_QUOTED_USES = [
    # a bare use inside single quotes is literal text, not the flags
    ("echo '$RPM_OPT_FLAGS'", "echo '$RPM_OPT_FLAGS'"),
    # inside double quotes the shell expands it, so it is rewritten
    ('echo "$RPM_OPT_FLAGS"', 'echo "%{optflags}"'),
    # an assignment value inside single quotes is the template form
    # the quoting fixtures pin, so it is rewritten
    (
        "echo 'CFLAGS=$RPM_OPT_FLAGS -fPIC' >> config.mk",
        "echo 'CFLAGS=%{optflags} -fPIC' >> config.mk",
    ),
    (
        "sed -i 's|^CFLAGS = .*|CFLAGS = $RPM_OPT_FLAGS -fPIC|' Makefile",
        "sed -i 's|^CFLAGS = .*|CFLAGS = %{optflags} -fPIC|' Makefile",
    ),
    # an unquoted bare use is rewritten
    ('echo $RPM_OPT_FLAGS', 'echo %{optflags}'),
    # a comparison operator inside single quotes is literal text: the
    # shell expands neither side, so the '=' inside '==', '!=', '>=' or
    # '<=' is not an assignment and is left alone
    ("echo 'a == $RPM_OPT_FLAGS'", "echo 'a == $RPM_OPT_FLAGS'"),
    ("echo 'x != $RPM_OPT_FLAGS'", "echo 'x != $RPM_OPT_FLAGS'"),
    ("echo 'y >= $RPM_OPT_FLAGS'", "echo 'y >= $RPM_OPT_FLAGS'"),
    ("echo 'z <= $RPM_OPT_FLAGS'", "echo 'z <= $RPM_OPT_FLAGS'"),
    ("echo 'a == ${RPM_OPT_FLAGS}'", "echo 'a == ${RPM_OPT_FLAGS}'"),
    # a lone '=' stays an assignment value and is still rewritten
    (
        "echo 'CFLAGS=${RPM_OPT_FLAGS}'",
        "echo 'CFLAGS=%{optflags}'",
    ),
    # flags may precede the variable in the assignment value
    (
        "echo 'CFLAGS=-fPIC $RPM_OPT_FLAGS' >> config.mk",
        "echo 'CFLAGS=-fPIC %{optflags}' >> config.mk",
    ),
    (
        "echo 'CFLAGS=-fPIC ${RPM_OPT_FLAGS}' >> config.mk",
        "echo 'CFLAGS=-fPIC %{optflags}' >> config.mk",
    ),
    (
        "echo 'CFLAGS = -fPIC $RPM_OPT_FLAGS' >> config.mk",
        "echo 'CFLAGS = -fPIC %{optflags}' >> config.mk",
    ),
    # a second variable in the same assignment value is rewritten too
    (
        "echo 'CFLAGS=-fPIC $RPM_OPT_FLAGS ${RPM_OPT_FLAGS}'",
        "echo 'CFLAGS=-fPIC %{optflags} %{optflags}'",
    ),
    # a comparison after the flags still excludes the variable
    (
        "echo 'CFLAGS=-fPIC a == $RPM_OPT_FLAGS'",
        "echo 'CFLAGS=-fPIC a == $RPM_OPT_FLAGS'",
    ),
    (
        "echo 'CFLAGS=-fPIC x != $RPM_OPT_FLAGS'",
        "echo 'CFLAGS=-fPIC x != $RPM_OPT_FLAGS'",
    ),
    # a doubled comparison operator is still no assignment
    (
        "echo 'a === $RPM_OPT_FLAGS'",
        "echo 'a === $RPM_OPT_FLAGS'",
    ),
    (
        "echo 'a !== $RPM_OPT_FLAGS'",
        "echo 'a !== $RPM_OPT_FLAGS'",
    ),
]


@pytest.mark.parametrize(('line', 'expected'), OPTFLAGS_QUOTED_USES)
def test_replace_optflags_respects_quoting(
    default_options: Callable[..., dict[str, Any]], line: str, expected: str
) -> None:
    """$RPM_OPT_FLAGS is rewritten only where the shell would expand it."""
    assert _cleaned_line(default_options, False, line) == expected


def test_replace_optflags_skips_quoted_heredoc_body(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A quoted heredoc delimiter suppresses expansion in its body."""
    section = _section(default_options, set())
    lines = [
        "cat > script.sh <<'EOF'",
        'CFLAGS=$RPM_OPT_FLAGS',
        'EOF',
        'cat > config.mk <<EOF',
        'CFLAGS = $RPM_OPT_FLAGS -fPIC',
        'EOF',
    ]
    for line in lines:
        section.add(line)
    assert section.lines == [
        "cat > script.sh <<'EOF'",
        'CFLAGS=$RPM_OPT_FLAGS',
        'EOF',
        'cat > config.mk <<EOF',
        'CFLAGS = %{optflags} -fPIC',
        'EOF',
    ]


def test_replace_optflags_ignores_heredoc_opener_inside_quotes(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A heredoc spelling inside double quotes starts no heredoc body."""
    section = _section(default_options, set())
    lines = [
        'echo "usage: cat <<\'EOF\'"',
        'CFLAGS=$RPM_OPT_FLAGS',
        'CXXFLAGS=$RPM_OPT_FLAGS',
        'EOF',
    ]
    for line in lines:
        section.add(line)
    assert section.lines == [
        'echo "usage: cat <<\'EOF\'"',
        'CFLAGS="%{optflags}"',
        'CXXFLAGS="%{optflags}"',
        'EOF',
    ]


def test_replace_optflags_assignment_midline_forms(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """
    An assignment need not start the line to mark the variable.

    After a separator, in an environment prefix, or after 'env' it
    still marks the variable. A use that is no assignment (an argument,
    or an assignment to another variable) does not.
    """

    def _cleaned(lines: list[str]) -> list[str]:
        section = _section(default_options, set())
        for line in lines:
            section.add(line)
        return section.lines

    # compound assignments after a command separator
    for separator in (';', '&&', '||'):
        assert _cleaned(
            [
                f'FOO=1{separator} RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
                'CFLAGS="$RPM_OPT_FLAGS"',
            ]
        ) == [
            f'FOO=1{separator} RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    # 'export' after a separator, and '+=' after a separator
    assert _cleaned(
        [
            'FOO=1; export RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'FOO=1; export RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            'FOO=1; RPM_OPT_FLAGS+=" -x"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'FOO=1; RPM_OPT_FLAGS+=" -x"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    # in an environment prefix before the command, optionally led by
    # 'export', or after the 'env' command, or after a separator
    assert _cleaned(
        [
            'CFLAGS="-O2" RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'CFLAGS="-O2" RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            'export FOO=1 RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'export FOO=1 RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            'env RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'env RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            'cd src; CFLAGS="-O2" RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'cd src; CFLAGS="-O2" RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x" make',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    # no assignment: an argument, an assignment to another variable,
    # a use after the command name, or a longer variable name
    for first in (
        'echo RPM_OPT_FLAGS=x',
        'FOO=RPM_OPT_FLAGS=x',
        'make RPM_OPT_FLAGS=x',
        'FOO=bar make RPM_OPT_FLAGS=x',
        'RPM_OPT_FLAGS_EXTRA=x',
    ):
        assert _cleaned(
            [
                first,
                'CFLAGS="$RPM_OPT_FLAGS"',
            ]
        ) == [
            first,
            'CFLAGS="%{optflags}"',
        ]


def test_replace_optflags_keeps_assigned_variable(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """Once the section assigns to RPM_OPT_FLAGS, its references read the filtered value."""
    section = _section(default_options, set())
    lines = [
        # a use before any assignment still reads the environment value
        'CFLAGS="$RPM_OPT_FLAGS"',
        # the assignment itself keeps its right-hand side as well
        'RPM_OPT_FLAGS="$RPM_OPT_FLAGS -U_FORTIFY_SOURCE"',
        # the filtering chain reads the value built up so far
        "RPM_OPT_FLAGS=`echo $RPM_OPT_FLAGS | sed -e 's/-Wall//g'`",
        'RPM_OPT_FLAGS="${RPM_OPT_FLAGS//-O[s0-9]/-O}"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    for line in lines:
        section.add(line)
    assert section.lines == [
        'CFLAGS="%{optflags}"',
        'RPM_OPT_FLAGS="$RPM_OPT_FLAGS -U_FORTIFY_SOURCE"',
        "RPM_OPT_FLAGS=`echo $RPM_OPT_FLAGS | sed -e 's/-Wall//g'`",
        'RPM_OPT_FLAGS="${RPM_OPT_FLAGS//-O[s0-9]/-O}"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]


def test_replace_optflags_assignment_forms(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """'export' and '+=' assign the variable; a bare export and 'VAR = ...' do not."""

    def _cleaned(lines: list[str]) -> list[str]:
        section = _section(default_options, set())
        for line in lines:
            section.add(line)
        return section.lines

    # 'export' and '+=' are assignments too, indented or not
    assert _cleaned(
        [
            'export RPM_OPT_FLAGS="$RPM_OPT_FLAGS -std=gnu11"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'export RPM_OPT_FLAGS="$RPM_OPT_FLAGS -std=gnu11"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            'RPM_OPT_FLAGS+=" -Wno-error"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'RPM_OPT_FLAGS+=" -Wno-error"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    assert _cleaned(
        [
            '\tRPM_OPT_FLAGS="$RPM_OPT_FLAGS -fPIC"',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        '\tRPM_OPT_FLAGS="$RPM_OPT_FLAGS -fPIC"',
        'CFLAGS="$RPM_OPT_FLAGS"',
    ]
    # a bare 'export' marks the variable for export without assigning it
    assert _cleaned(
        [
            'export RPM_OPT_FLAGS',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'export RPM_OPT_FLAGS',
        'CFLAGS="%{optflags}"',
    ]
    # spaces around '=' make it a command invocation, not an assignment
    # (the trailing variable is still quoted and rewritten as usual)
    assert _cleaned(
        [
            'RPM_OPT_FLAGS = $RPM_OPT_FLAGS',
            'CFLAGS="$RPM_OPT_FLAGS"',
        ]
    ) == [
        'RPM_OPT_FLAGS ="%{optflags}"',
        'CFLAGS="%{optflags}"',
    ]


OPTFLAGS_KEPT_ASSIGNMENTS = [
    'if true; then RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"; fi',
    'for x in a; do RPM_OPT_FLAGS="$RPM_OPT_FLAGS -x"; done',
    'if false; then :; else RPM_OPT_FLAGS=x; fi',
    'if true; then :; elif RPM_OPT_FLAGS=x; then make; fi',
    '{ RPM_OPT_FLAGS=x; }',
    '(RPM_OPT_FLAGS=x; make)',
    'declare -x RPM_OPT_FLAGS="${RPM_OPT_FLAGS/-Werror/}"',
    'local RPM_OPT_FLAGS=x',
    'typeset RPM_OPT_FLAGS=x',
    'readonly RPM_OPT_FLAGS=x',
    'declare -x CFLAGS=1 RPM_OPT_FLAGS=x',
]

OPTFLAGS_NOT_ASSIGNMENTS = [
    'echo then RPM_OPT_FLAGS=x',
    'doit RPM_OPT_FLAGS=x',
    'make RPM_OPT_FLAGS="$RPM_OPT_FLAGS"',
]


@pytest.mark.parametrize('assignment', OPTFLAGS_KEPT_ASSIGNMENTS)
def test_replace_optflags_assignment_after_keyword_or_builtin(
    default_options: Callable[..., dict[str, Any]], assignment: str
) -> None:
    """An assignment after a shell keyword or declaration builtin keeps later references."""
    section = _section(default_options, set())
    section.add(assignment)
    section.add('CFLAGS="$RPM_OPT_FLAGS"')
    assert section.lines[-1] == 'CFLAGS="$RPM_OPT_FLAGS"'


@pytest.mark.parametrize('line', OPTFLAGS_NOT_ASSIGNMENTS)
def test_replace_optflags_non_assignment_still_macroised(
    default_options: Callable[..., dict[str, Any]], line: str
) -> None:
    """A word before the variable makes it an argument, not an assignment."""
    section = _section(default_options, set())
    section.add(line)
    section.add('CFLAGS="$RPM_OPT_FLAGS"')
    assert section.lines[-1] == 'CFLAGS="%{optflags}"'
