#!/usr/bin/env python

import io
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO, cast

import pytest

from spec_cleaner.rpmcleaner import RpmSpecCleaner
from spec_cleaner.rpmexception import RpmExceptionError


def test_macro_scans_share_the_input_snapshot(
    default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replacement after the first read must not mix two specs in one run."""
    options = default_options()
    path = Path(options['specfile'])
    original = '%define local_declared() %1\n%global local_wrapper %*\nName: original\n'
    path.write_text(original)

    def open_spec(name: str, *, encoding: str) -> TextIO:
        if Path(name) != path:
            return open(name, encoding=encoding)
        contents = path.read_text(encoding=encoding)
        path.write_text('Name: replacement\n')
        return io.StringIO(contents)

    monkeypatch.setattr('spec_cleaner.fileutils.open', open_spec, raising=False)
    cleaner = RpmSpecCleaner(options)
    assert 'local_declared' in cleaner.options['macros_with_arg']
    assert 'local_wrapper' not in cleaner.options['macros_with_arg']
    assert 'local_wrapper' in cleaner.options['argument_macros']
    assert cleaner.fin.read() == original


@pytest.mark.parametrize(
    'diff_prog, expected',
    [
        ('vimdiff', 'vimdiff'),
        ('vimdiff -f', 'vimdiff -f'),
        ('gvimdiff', 'gvimdiff -f'),
        ('gvimdiff -f', 'gvimdiff -f'),
        # the guard looks for a lowercase -f, so an uppercase one still gets one
        ('gvimdiff -F', 'gvimdiff -F -f'),
    ],
)
def test_gvim_diff_prog_is_run_in_the_foreground(
    default_options: Callable[..., dict[str, Any]], diff_prog: str, expected: str
) -> None:
    """Test that gvim gets a -f so it does not fork, and that nothing else is touched."""
    assert RpmSpecCleaner(default_options(diff_prog=diff_prog)).options['diff_prog'] == expected


def test_diff_argv_is_prog_then_original_then_cleaned(
    default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that the diff program is handed the original spec and the cleaned copy, in that order."""
    options = default_options(output='', diff=True)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        'spec_cleaner.rpmcleaner.subprocess.call', lambda *a, **kw: calls.append((a, kw))
    )
    cleaner = RpmSpecCleaner(options)
    cleaner.run()
    ((args, kwargs),) = calls
    (cmd,) = args
    assert kwargs == {'shell': False}
    assert cmd == ['vimdiff', options['specfile'], cleaner.fout.name]
    # the diff branch is the only one that builds a named temp file, so the
    # right hand side of the diff is always that file
    assert os.path.isfile(cmd[1])


def test_diff_temp_file_is_named_after_the_spec(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """Test that the diff buffer is titled after the spec, not a random temp name."""
    cleaner = RpmSpecCleaner(default_options(output='', diff=True))
    name = os.path.basename(cleaner.fout.name)
    # pin the prefix and suffix; the random middle is tempfile's business
    assert re.fullmatch(r'test\.spec\..+\.spec', name), name
    fout = cast('TextIO', cleaner.fout)
    assert fout.encoding == 'utf-8'


def test_missing_diff_prog_names_the_program(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """Test that a diff program which cannot be run is reported by name."""
    options = default_options(output='', diff=True, diff_prog='no-such-diff-program')
    with pytest.raises(RpmExceptionError, match='no-such-diff-program'):
        RpmSpecCleaner(options).run()


def test_stdout_mode_takes_over_stdout_as_utf8(
    default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that with no output target the tool writes to stdout, forced to UTF-8."""
    stream = io.TextIOWrapper(io.BytesIO(), encoding='ascii')
    monkeypatch.setattr(sys, 'stdout', stream)
    cleaner = RpmSpecCleaner(default_options(output=''))
    assert cleaner.fout is stream
    # the spec is UTF-8 whatever the locale charset is
    assert stream.encoding == 'utf-8'


def test_nospeccleaner_is_reported_and_the_spec_copied_verbatim(
    default_options: Callable[..., dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test that a skipped spec is copied through untouched and said so on stderr."""
    options = default_options()
    spec = options['specfile']
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write('#nospeccleaner\nName: skipped\n')
    RpmSpecCleaner(options).run()
    # asserted whole, not as a substring: a substring cannot catch a mutation
    # inside the part it matches
    assert capsys.readouterr().err == (
        f".spec file {spec} is not being processed due to definition of 'nospeccleaner'\n"
    )
    with open(options['output'], encoding='utf-8') as out:
        assert out.read() == '#nospeccleaner\nName: skipped\n'


def test_nospeccleaner_with_trailing_note_is_reported_and_the_spec_copied_verbatim(
    default_options: Callable[..., dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test that a trailing note after the tag still skips the spec."""
    options = default_options()
    spec = options['specfile']
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write('#nospeccleaner - do not touch\nName: skipped\n')
    RpmSpecCleaner(options).run()
    # asserted whole, not as a substring, same as the nospeccleaner test above
    assert capsys.readouterr().err == (
        f".spec file {spec} is not being processed due to definition of 'nospeccleaner'\n"
    )
    with open(options['output'], encoding='utf-8') as out:
        assert out.read() == '#nospeccleaner - do not touch\nName: skipped\n'


@pytest.mark.parametrize(
    ('first_line', 'skips'),
    [
        ('#nospeccleaner', True),
        ('#nospeccleaner - do not touch', True),
        ('#nospeccleaner: do not touch', True),
        ('#nospeccleaner- do not touch', True),
        ('#nospeccleaner:', True),
        ('#nospeccleaner-', True),
        ('#nospeccleaner:foo', True),
        ('#nospeccleanerfoo', False),
        ('#nospeccleaner-foo', False),
    ],
)
def test_nospeccleaner_separator_spellings(
    default_options: Callable[..., dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    first_line: str,
    skips: bool,
) -> None:
    """A ':' or '-' separator after the tag still skips; a suffixed tag does not."""
    options = default_options()
    spec = options['specfile']
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write(f'{first_line}\nName: skipped\n')
    RpmSpecCleaner(options).run()
    err = capsys.readouterr().err
    if skips:
        # asserted whole, not as a substring, same as the nospeccleaner test above
        assert err == (
            f".spec file {spec} is not being processed due to definition of 'nospeccleaner'\n"
        )
        with open(options['output'], encoding='utf-8') as out:
            assert out.read() == f'{first_line}\nName: skipped\n'
    else:
        assert err == ''


def test_autogenerated_is_reported_and_the_spec_copied_verbatim(
    default_options: Callable[..., dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    """Test that a spec declaring itself auto generated is copied through untouched."""
    options = default_options()
    spec = options['specfile']
    content = (
        '#\n'
        '# spec file for package generated\n'
        '#\n'
        '##### WARNING: Please do not edit this auto generated spec file.\n'
        '#\n'
        '\n'
        'Name:           generated\n'
        'Version:        1.0\n'
    )
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write(content)
    RpmSpecCleaner(options).run()
    # asserted whole, not as a substring, same as the nospeccleaner test above
    assert capsys.readouterr().err == (
        f'.spec file {spec} is not being processed because it is auto generated\n'
    )
    with open(options['output'], encoding='utf-8') as out:
        assert out.read() == content


def test_autogenerated_variant_wording_is_skipped(
    default_options: Callable[..., dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    """Test that the java-cup style variant of the warning also skips the spec."""
    options = default_options()
    spec = options['specfile']
    content = (
        '#\n'
        '# spec file for package java-cup-bootstrap\n'
        '#\n'
        '\n'
        '##### WARNING: please do not edit this auto generated spec file.'
        ' Use the java-cup.spec! #####\n'
        '%global with_bootstrap 1\n'
        'Name:           java-cup-bootstrap\n'
    )
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write(content)
    RpmSpecCleaner(options).run()
    assert capsys.readouterr().err == (
        f'.spec file {spec} is not being processed because it is auto generated\n'
    )
    with open(options['output'], encoding='utf-8') as out:
        assert out.read() == content


@pytest.mark.parametrize(
    'content',
    [
        # the phrase in a scriptlet comment talks about the script, not the file
        'Name: test\n\n%build\n# do not edit this auto generated spec file\nmake\n',
        # a comment after the first tag is outside the header comment block
        '#\nName: test\n# do not edit this auto generated spec file\n',
        # a different declaration in the header: the branding specs' template note
        '# Do not edit this auto generated file! Edit test.spec.in.\nName: test\n',
        # the myspell banner wording: measured in #485 to be treated gently by
        # the service run, so this declaration stays processed
        '## DO NOT EDIT THIS SPEC FILE\n## Generate: sh update.sh\nName: test\n',
        # the words of the phrase, in another order, are not the phrase
        '# this is part of the auto generated spec file, but opensuse\nName: test\n',
    ],
)
def test_autogenerated_lookalikes_are_processed(
    default_options: Callable[..., dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    """Test that only the header warning skips; lookalikes are cleaned as usual."""
    options = default_options()
    spec = options['specfile']
    with open(spec, 'w', encoding='utf-8') as specfile:
        specfile.write(content)
    RpmSpecCleaner(options).run()
    assert capsys.readouterr().err == ''
    with open(options['output'], encoding='utf-8') as out:
        assert out.read() != content


@pytest.mark.parametrize(
    'line, expected',
    [
        ('%post -p /sbin/ldconfig', ('%post', '')),
        ('%postun -p /sbin/ldconfig -n libfoo1', ('%postun', '-n libfoo1')),
        ('%POST libs -p /sbin/ldconfig', ('%post', 'libs')),
        # plain macros in the name pair up fine
        ('%post -n %{name}%{sover} -p /sbin/ldconfig', ('%post', '-n %{name}%{sover}')),
        ('%post -n libfoo%{sover} -p /sbin/ldconfig', ('%post', '-n libfoo%{sover}')),
        ('%post -n libfoo%sover -p /sbin/ldconfig', ('%post', '-n libfoo%sover')),
        ('%post -n %lname -p /sbin/ldconfig', ('%post', '-n %lname')),
        # a conditional in the name does not survive the trip through
        # %ldconfig_scriptlets, so the pair is not merged
        ('%post -n libtorch%{?pkg_suffix} -p /sbin/ldconfig', None),
        ('%postun -n libfoo%{?bar:baz} -p /sbin/ldconfig', None),
        ('%post -n libfoo%{!?bar} -p /sbin/ldconfig', None),
        # the unbraced conditional forms expand the same way
        ('%post -n libtorch%?pkg_suffix -p /sbin/ldconfig', None),
        ('%post -n libfoo%!?bar -p /sbin/ldconfig', None),
        ('%post -n libfoo%?!bar -p /sbin/ldconfig', None),
        # the macro forwards no other option, and no second name
        ('%post -n libfoo1 -e -p /sbin/ldconfig', None),
        ('%post -n -p /sbin/ldconfig', None),
        ('%post libs extra -p /sbin/ldconfig', None),
        # a header continued inside a macro definition
        ('%post -p /sbin/ldconfig \\', None),
        ('%post -p /bin/bash', None),
        ('%post -n libfoo1', None),
        ('%pre -p /sbin/ldconfig', None),
        (' %post -p /sbin/ldconfig', None),
    ],
)
def test_ldconfig_half(line: str, expected: tuple[str, str] | None) -> None:
    """Test which scriptlet headers count as half of an %ldconfig_scriptlets pair."""
    assert RpmSpecCleaner._ldconfig_half(line) == expected


def test_ldconfig_pairing_keeps_mixed_spellings(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A bare-name half and a '-n NAME' half name different packages and do not merge."""
    cleaner = RpmSpecCleaner(default_options())
    lines = [
        '%post foo -p /sbin/ldconfig',
        '%postun -n foo -p /sbin/ldconfig',
        '',
        '%post -n bar -p /sbin/ldconfig',
        '%postun bar -p /sbin/ldconfig',
        '',
        '%post baz -p /sbin/ldconfig',
        '%postun baz -p /sbin/ldconfig',
    ]
    assert cleaner._pair_ldconfig_scriptlets(lines) == [
        '%post foo -p /sbin/ldconfig',
        '%postun -n foo -p /sbin/ldconfig',
        '',
        '%post -n bar -p /sbin/ldconfig',
        '%postun bar -p /sbin/ldconfig',
        '',
        '%ldconfig_scriptlets baz',
    ]


@pytest.mark.parametrize(
    'lines, expected',
    [
        # the other branch of a conditional opened before the header is not its body
        (['%endif', '%files'], True),
        (['%else', '%if 0', 'echo', '%endif', 'echo', '%endif', '%files'], True),
        # both branches of a conditional opened after the header are
        (['%if 0', '%files', '%endif'], True),
        (['%if 0', '%else', 'echo', '%endif', '%files'], False),
        (['', '# comment', 'echo'], False),
        (['', '# comment'], True),
    ],
)
def test_is_lone_scriptlet(
    default_options: Callable[..., dict[str, Any]], lines: list[str], expected: bool
) -> None:
    """Test that only a scriptlet without a body before the next section is lone."""
    cleaner = RpmSpecCleaner(default_options())
    assert cleaner._is_lone_scriptlet(['%post -p /sbin/ldconfig', *lines], 0) is expected


def test_section_resume_carries_scan_state(
    default_options: Callable[..., dict[str, Any]],
) -> None:
    """A lua body or continued sed invocation open across a conditional breakout resumes where it left off."""
    spec = """Name:           test
Version:        1.0
Release:        0
Summary:        Test
License:        MIT

%description
Test.

%if 0%{?suse_version}
%build
%{lua: print("x")
%endif
print("%name")}
echo %version
sed -e \\
%endif
  's|/usr/lib|y|' file
echo %name

%changelog
"""
    options = default_options()
    with open(options['specfile'], 'w') as handle:
        handle.write(spec)
    RpmSpecCleaner(options).run()
    with open(options['output']) as handle:
        cleaned = handle.read()
    # the resumed lua body still holds: the macro inside it is not braced
    assert 'print("%name")}' in cleaned
    assert 'print("%{name}")}' not in cleaned
    # the resumed sed walk still holds: the continued pattern is not rewritten
    assert "'s|/usr/lib|y|' file" in cleaned
    assert '%{_prefix}/lib' not in cleaned
