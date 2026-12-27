#!/usr/bin/env python

import logging
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from spec_cleaner import dependency_parser, main, process_args, rpmpreamble
from spec_cleaner.rpmexception import RpmWrongArgsError

SPEC = """\
Name:           cli-test
Version:        1.0
Release:        0
Summary:        Test package
License:        MIT
URL:            https://example.org/cli-test

%description
Test package.

%changelog
"""


@pytest.fixture
def specfile(tmp_path: Path) -> Path:
    """Write a minimal spec file and hand back its path."""
    path = tmp_path / 'cli-test.spec'
    path.write_text(SPEC)
    return path


def test_missing_spec_is_refused(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Test that a nonexistent spec is refused with a message and a failing exit code."""
    missing = tmp_path / 'nope.spec'
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, 'argv', ['spec-cleaner', str(missing)])
        assert main() == 1
    assert capsys.readouterr().err == f'ERROR: {missing} does not exist.\n'


def test_clean_run_exits_zero(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    specfile: Path,
    tmp_path: Path,
) -> None:
    """Test that a successful run reports success and writes the output file."""
    out = tmp_path / 'out.spec'
    monkeypatch.setattr(sys, 'argv', ['spec-cleaner', '-o', str(out), str(specfile)])
    assert main() == 0
    assert capsys.readouterr().err == ''
    assert out.read_text().startswith('Name:           cli-test')


def test_debug_flag_defaults_off_and_parses(
    capsys: pytest.CaptureFixture[str], specfile: Path
) -> None:
    """Test that --debug is off by default and parses when given."""
    assert process_args([str(specfile)])['debug'] is False
    assert process_args([str(specfile), '--debug'])['debug'] is True
    with pytest.raises(SystemExit):
        process_args(['--help', str(specfile)])
    assert '--debug' in capsys.readouterr().out


def test_debug_logging_goes_to_stderr_and_does_not_leak(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    specfile: Path,
) -> None:
    """Test that --debug logs to stderr, stdout stays the spec, plain runs stay quiet."""
    specfile.write_text(SPEC.replace('%description', 'BuildRequires:  gcc >= 12\n\n%description'))
    monkeypatch.setattr(sys, 'argv', ['spec-cleaner', '--debug', str(specfile)])
    assert main() == 0
    captured = capsys.readouterr()
    assert 'DEBUG:spec_cleaner.dependency_parser:' in captured.err
    assert 'chunk:' in captured.err
    assert captured.out.startswith('Name:           cli-test')
    assert 'chunk:' not in captured.out

    monkeypatch.setattr(sys, 'argv', ['spec-cleaner', str(specfile)])
    assert main() == 0
    captured = capsys.readouterr()
    assert captured.err == ''
    assert captured.out.startswith('Name:           cli-test')


def test_module_loggers_have_no_hardcoded_level() -> None:
    """Test that module loggers inherit their level instead of pinning ERROR."""
    assert dependency_parser.logger.name == 'spec_cleaner.dependency_parser'
    assert rpmpreamble.logger.name == 'spec_cleaner.rpmpreamble'
    assert dependency_parser.logger.level == logging.NOTSET
    assert rpmpreamble.logger.level == logging.NOTSET


def test_output_must_not_be_overwritten(tmp_path: Path, specfile: Path) -> None:
    """Test that an existing output file is only replaced with --force."""
    out = tmp_path / 'out.spec'
    out.write_text('untouched\n')
    with pytest.raises(RpmWrongArgsError, match='already exists.'):
        process_args([str(specfile), '-o', str(out)])
    assert process_args([str(specfile), '-o', str(out), '--force'])['force'] is True


def test_output_directory_is_refused(tmp_path: Path, specfile: Path) -> None:
    """Test that an existing directory is refused as output, even with --force."""
    with pytest.raises(RpmWrongArgsError, match='is a directory.'):
        process_args([str(specfile), '-o', str(tmp_path), '--force'])
    # without --force the pre-existing guard still fires first
    with pytest.raises(RpmWrongArgsError, match='already exists.'):
        process_args([str(specfile), '-o', str(tmp_path)])


def test_output_to_directory_reports_error(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    specfile: Path,
) -> None:
    """Test that a run to a directory output fails cleanly, without a traceback."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, 'argv', ['spec-cleaner', '-o', str(tmp_path), '--force', str(specfile)])
        assert main() == 1
    assert capsys.readouterr().err == f'ERROR: {tmp_path} is a directory.\n'


def test_output_parent_directory_must_exist(tmp_path: Path, specfile: Path) -> None:
    """Test that an output path under a nonexistent directory is refused."""
    out = tmp_path / 'no-such-dir' / 'out.spec'
    with pytest.raises(RpmWrongArgsError, match='does not exist.'):
        process_args([str(specfile), '-o', str(out)])


def test_output_parent_that_is_a_file_is_refused(tmp_path: Path, specfile: Path) -> None:
    """Test that an output path under a regular file is refused as not a directory."""
    blocker = tmp_path / 'existing-file'
    blocker.write_text('')
    out = blocker / 'out.spec'
    with pytest.raises(RpmWrongArgsError, match='is not a directory.'):
        process_args([str(specfile), '-o', str(out)])


def test_output_to_missing_directory_reports_error(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    specfile: Path,
) -> None:
    """Test that a run to a missing output directory fails cleanly, without a traceback."""
    out = tmp_path / 'no-such-dir' / 'out.spec'
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, 'argv', ['spec-cleaner', '-o', str(out), str(specfile)])
        assert main() == 1
    assert capsys.readouterr().err == f'ERROR: {tmp_path / "no-such-dir"} does not exist.\n'


def test_output_to_file_parent_reports_error(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    specfile: Path,
) -> None:
    """Test that a run to an output path under a regular file fails cleanly."""
    blocker = tmp_path / 'existing-file'
    blocker.write_text('')
    out = blocker / 'out.spec'
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, 'argv', ['spec-cleaner', '-o', str(out), str(specfile)])
        assert main() == 1
    assert capsys.readouterr().err == f'ERROR: {blocker} is not a directory.\n'


def test_output_path_is_expanded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, specfile: Path
) -> None:
    """Test that a ~ in the output path is expanded before the file is looked up."""
    # the expansion must not depend on what the developer's home holds
    monkeypatch.setenv('HOME', str(tmp_path))
    options = process_args([str(specfile), '-o', '~/cli-test-out.spec'])
    assert options['output'] == os.path.expanduser('~/cli-test-out.spec')
    assert not options['output'].startswith('~')


@pytest.mark.parametrize('argv', [['-d', '-o', 'out'], ['-i', '-o', 'out']])
def test_output_modes_are_exclusive(argv: list[str], specfile: Path) -> None:
    """Test that diff and inline cannot be combined with an output file."""
    with pytest.raises(SystemExit):
        process_args([str(specfile), *argv])


def test_no_arguments_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Test that an empty argument list prints the help and exits successfully."""
    with pytest.raises(SystemExit) as exit_info:
        process_args([])
    assert exit_info.value.code == 0
    assert '--pkgconfig' in capsys.readouterr().out


def test_version_exits_successfully(capsys: pytest.CaptureFixture[str], specfile: Path) -> None:
    """Test that --version prints the package version and exits successfully."""
    with pytest.raises(SystemExit) as exit_info:
        process_args(['--version', str(specfile)])
    assert exit_info.value.code == 0
    printed = capsys.readouterr().out.strip()
    # the literal value is release data and pinning it would duplicate the
    # release process, so only the shape is asserted
    assert re.fullmatch(r'\d+\.\d+\.\d+', printed)


def test_copyright_year_must_be_a_number(specfile: Path) -> None:
    """Test that a non-numeric copyright year is rejected by the parser."""
    with pytest.raises(SystemExit):
        process_args([str(specfile), '--copyright-year', 'notayear'])


def test_defaults(capsys: pytest.CaptureFixture[str], specfile: Path) -> None:
    """Test the defaults that the rest of the tool is built on."""
    options = process_args([str(specfile)])
    assert options['copyright_year'] == datetime.now().year
    assert options['diff_prog'] == 'vimdiff'
    assert options['output'] == ''
    with pytest.raises(SystemExit):
        process_args(['--help', str(specfile)])
    assert '(default:' in capsys.readouterr().out


def test_direct_main_module_execution(tmp_path: Path) -> None:
    """Running spec_cleaner/__main__.py directly works from any directory."""
    main_py = Path(__file__).resolve().parent.parent / 'spec_cleaner' / '__main__.py'
    result = subprocess.run(
        [sys.executable, str(main_py), '--help'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout
