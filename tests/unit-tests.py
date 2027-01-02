#!/usr/bin/env python

import copy
import pickle
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

from spec_cleaner.rpmcleaner import RpmSpecCleaner
from spec_cleaner.rpmcopyright import RpmCopyright
from spec_cleaner.rpmexception import RpmExceptionError, RpmWrongArgsError
from spec_cleaner.rpmpreamble import RpmPreamble
from spec_cleaner.rpmprune import RpmClean
from spec_cleaner.rpmrequirestoken import RpmRequiresToken
from spec_cleaner.rpmsection import Section


class TestDetectNewSection:
    """Unit tests for RpmSpecCleaner._detect_new_section and its extracted helpers."""

    @pytest.fixture
    def cleaner(self, default_options: Callable[..., dict[str, Any]]) -> RpmSpecCleaner:
        """Create a cleaner with default options."""
        return RpmSpecCleaner(default_options())

    def test_is_multiline_active_true(self, cleaner: RpmSpecCleaner) -> None:
        """Multiline active when current section has multiline=True."""
        section = RpmPreamble(cleaner.options)
        section.multiline = True
        cleaner.current_section = section
        assert cleaner._is_multiline_active() is True

    def test_is_multiline_active_false(self, cleaner: RpmSpecCleaner) -> None:
        """Multiline inactive when current section has multiline=False."""
        section = RpmPreamble(cleaner.options)
        section.multiline = False
        cleaner.current_section = section
        assert cleaner._is_multiline_active() is False

    def test_is_multiline_active_no_attr(self, cleaner: RpmSpecCleaner) -> None:
        """Multiline inactive when current section has no multiline attribute."""
        cleaner.current_section = Section(cleaner.options)
        # Section has no multiline attribute
        assert not hasattr(cleaner.current_section, 'multiline')
        assert cleaner._is_multiline_active() is False

    def test_is_clean_codeblock_end_true(self, cleaner: RpmSpecCleaner) -> None:
        """Codeblock end detected in %clean with codeblocks active."""
        section = RpmClean(cleaner.options)
        section.codeblocks = True
        cleaner.current_section = section
        # re_endcodeblock matches manual section end markers
        assert cleaner._is_clean_codeblock_end('# /SECTION') is True
        assert cleaner._is_clean_codeblock_end('# MANUAL END') is True

    def test_is_clean_codeblock_end_wrong_section(self, cleaner: RpmSpecCleaner) -> None:
        """No codeblock end when not in RpmClean."""
        cleaner.current_section = RpmPreamble(cleaner.options)
        result = cleaner._is_clean_codeblock_end('%end')
        # Should be falsy (None or False) when not in clean section
        assert not result

    def test_check_section_start_preamble(self, cleaner: RpmSpecCleaner) -> None:
        """Section start detected for %description."""
        cleaner.current_section = RpmPreamble(cleaner.options)
        # section_starts contains regexps for section headers
        result = cleaner._check_section_start('%description')
        assert result is not None

    def test_check_section_start_no_match(self, cleaner: RpmSpecCleaner) -> None:
        """No section start for regular preamble line."""
        cleaner.current_section = RpmPreamble(cleaner.options)
        result = cleaner._check_section_start('Name: test')
        assert result is None

    def test_check_copyright_transition_non_comment(self, cleaner: RpmSpecCleaner) -> None:
        """Copyright transitions to preamble on non-comment line."""
        cleaner.current_section = RpmCopyright(cleaner.options)
        result = cleaner._check_copyright_transition('Name: test')
        assert result is RpmPreamble

    def test_check_copyright_transition_comment(self, cleaner: RpmSpecCleaner) -> None:
        """Copyright stays on comment lines."""
        cleaner.current_section = RpmCopyright(cleaner.options)
        result = cleaner._check_copyright_transition('# Copyright comment')
        assert result is None

    def test_check_copyright_transition_wrong_section(self, cleaner: RpmSpecCleaner) -> None:
        """No transition when not in copyright section."""
        cleaner.current_section = RpmPreamble(cleaner.options)
        result = cleaner._check_copyright_transition('Name: test')
        assert result is None

    def test_is_clean_section_end_true(self, cleaner: RpmSpecCleaner) -> None:
        """Clean section ends on blank line followed by a conditional opener."""
        cleaner.current_section = RpmClean(cleaner.options)
        cleaner.current_section.previous_line = ''
        assert cleaner._is_clean_section_end('%if %{with foo}') is True
        assert cleaner._is_clean_section_end('%ifarch x86_64') is True
        # a section header ends the section elsewhere, not here, and a
        # comment or any other macro line is still %clean body
        assert cleaner._is_clean_section_end('%files') is False
        assert cleaner._is_clean_section_end('# comment') is False
        assert cleaner._is_clean_section_end('%__rm') is False
        assert cleaner._is_clean_section_end('rm -rf /tmp/cleanleak') is False
        # a section-generating macro ends the section: it expands to
        # %post/%postun, so it belongs to what follows the %clean body
        assert cleaner._is_clean_section_end('%ldconfig_scriptlets -n libdemo1') is True
        assert cleaner._is_clean_section_end('%{ldconfig_scriptlets -n libdemo1}') is True
        assert cleaner._is_clean_section_end('%ldconfig_scriptlets') is True

    def test_is_clean_section_end_false_dunder(self, cleaner: RpmSpecCleaner) -> None:
        """Clean section does not end on dunder macros."""
        cleaner.current_section = RpmClean(cleaner.options)
        cleaner.current_section.previous_line = ''
        assert cleaner._is_clean_section_end('%__rm') is False
        assert cleaner._is_clean_section_end('%{__rm}') is False

    def test_is_clean_section_end_false_no_blank(self, cleaner: RpmSpecCleaner) -> None:
        """Clean section does not end without preceding blank line."""
        cleaner.current_section = RpmClean(cleaner.options)
        cleaner.current_section.previous_line = 'rm -rf %{buildroot}'
        assert cleaner._is_clean_section_end('%files') is False
        assert cleaner._is_clean_section_end('%ldconfig_scriptlets -n libdemo1') is False

    def test_is_clean_section_end_wrong_section(self, cleaner: RpmSpecCleaner) -> None:
        """No clean section end when not in RpmClean."""
        cleaner.current_section = RpmPreamble(cleaner.options)
        result = cleaner._is_clean_section_end('%files')
        assert result is False

    def test_clean_body_superfluous_only_buildroot_removal(self, cleaner: RpmSpecCleaner) -> None:
        """A %clean body doing other work is not superfluous."""
        section = RpmClean(cleaner.options)
        for lines, expected in [
            (['%clean', 'rm -rf %{buildroot}'], True),
            (['%clean', '%{?buildroot:%__rm -rf "%{buildroot}"}'], True),
            (['%clean', 'rm -rf \\', '    $RPM_BUILD_ROOT \\', '    %{buildroot}'], True),
            (['%clean'], True),
            # systemd removes generated files beside the buildroot
            (['%clean', 'rm -rf %{buildroot}', 'rm -f %{name}.lang debugfiles.list'], False),
            (['%clean', 'rm -rf \\', '    $RPM_BUILD_ROOT \\', '    debugfiles.list'], False),
            (['%clean', '%{__brp} -e %{buildroot}'], False),
            (['%clean', 'rm -rf %{buildroot} >/dev/null'], True),
            (['%clean', 'rm -rf %{buildroot} >%{name}.lang'], False),
            (['%clean', 'rm -rf -- -debugfiles.list %{buildroot}'], False),
            (['%clean', '# tidy up \\', 'rm -f %{name}.lang'], False),
            (['%clean', 'rm -rf %{buildroot} # tidy \\', 'rm -f %{name}.lang'], False),
            # a tab before the comment marker starts the comment too
            (['%clean', 'rm -rf %{buildroot}\t# tidy \\', 'rm -f %{name}.lang'], False),
            # a continued word stays one word: #foo glued onto the
            # buildroot operand is not a comment
            (['%clean', 'rm -rf %{buildroot}\\', '#foo'], False),
            (['%clean', 'rm -rf\\', ' %{buildroot}'], True),
            (['%clean', 'rm -rf \\', '\t%{buildroot}'], True),
            (['%clean', 'rm -rf - %{buildroot}'], False),
            (['%clean', ':'], True),
            (['%clean', 'rm -rf %{buildroot} > /dev/null'], True),
            (['%clean', 'rm -rf %{buildroot} > debug.log'], False),
            (['%clean', 'rm -rf %{buildroot} \\'], True),
            # a substitution glued to a flag is work, not a plain flag
            (['%clean', 'rm -rf$(touch debug.log) %{buildroot}'], False),
            (['%clean', 'rm --preserve-root=%{lua:print(1)} %{buildroot}'], False),
            # a quoted #foo is an operand file, not a comment, in
            # either quote spelling
            (['%clean', 'rm -rf %{buildroot} -- "#foo"'], False),
            (['%clean', "rm -rf %{buildroot} -- '#foo'"], False),
            # a quoted redirection is an operand file too, while a
            # quoted target still names where the output goes
            (['%clean', 'rm -rf %{buildroot} ">/dev/null"'], False),
            (['%clean', 'rm -rf %{buildroot} ">" /dev/null'], False),
            (['%clean', 'rm -rf %{buildroot} > "/dev/null"'], True),
            # single quotes stop $RPM_BUILD_ROOT expanding in the
            # shell; %{buildroot} expands before the shell either way
            (['%clean', "rm -rf '$RPM_BUILD_ROOT'"], False),
            (['%clean', 'rm -rf "$RPM_BUILD_ROOT"'], True),
            (['%clean', "rm -rf '%{buildroot}'"], True),
            # quoting a flag or the buildroot operand changes nothing
            (['%clean', 'rm "-rf" -- "%{buildroot}"'], True),
            # a hash inside quotes after a space is operand content,
            # not a comment: splitting the line blind turned the
            # quoted path into the buildroot plus a comment and
            # dropped the section
            (['%clean', 'rm -rf "%{buildroot} #"'], False),
            (['%clean', "rm -rf '%{buildroot} #foo'"], False),
            (['%clean', 'rm -rf %{buildroot} -- ";#"'], False),
            (['%clean', 'rm -rf "%{buildroot}'], False),
            (['%clean', 'rm -rf "%{buildroot}" # tidy'], True),
            # a quoted hash does not start a comment, so a trailing
            # backslash still continues the command onto the operand
            (['%clean', 'rm -rf "%{buildroot} #x" \\', '    %{buildroot}'], False),
            # separators and comments count only outside quotes
            (['%clean', 'rm -rf %{buildroot}; rm -rf %{buildroot}'], True),
            (['%clean', 'rm -rf %{buildroot} && rm -rf %{buildroot}'], True),
            (['%clean', 'rm -rf %{buildroot}||rm -rf /'], False),
            (['%clean', ':; rm -rf %{buildroot}'], True),
            (['%clean', 'true && rm -rf %{buildroot}'], True),
            (['%clean', 'rm -rf %{buildroot} # tidy; rm -rf /'], True),
            (['%clean', 'rm -rf %{buildroot}; # tidy'], True),
            (['%clean', 'rm -rf %{buildroot} \\;'], False),
            (['%clean', 'rm -rf %{buildroot} \\#foo'], False),
            (['%clean', 'rm -rf ""'], False),
            (['%clean', 'rm -rf "\\$RPM_BUILD_ROOT"'], False),
            (['%clean', 'rm -rf \\$RPM_BUILD_ROOT'], False),
            (['%clean', 'rm -rf %{buildroot} > "/dev/null" 2>&1'], True),
            (['%clean', "rm -rf '$RPM_BUILD_ROOT/x'"], False),
            (['%clean', 'rm\t-rf\t%{buildroot}'], True),
            (['%clean', '%{?buildroot:true}'], True),
            (['%clean', '%{?buildroot:rm -rf /}'], False),
            (['%clean', '%{?buildroot:rm -rf %{buildroot}; rm -rf /}'], False),
            (['%clean', 'rm -rf "%{buildroot}\\"x" # tidy \\', 'rm -f x.lang'], False),
            (['%clean', 'rm -rf %{buildroot}; rm -rf / # tidy \\', 'rm -f x.lang'], False),
            # an escape or quote boundary inside the operand spelling
            # reconstructs it from pieces nothing expands that way
            (['%clean', 'rm -rf $\\RPM_BUILD_ROOT'], False),
            (['%clean', "rm -rf $'RPM_BUILD_ROOT'"], False),
            (['%clean', 'rm -rf "$RPM"_BUILD_ROOT'], False),
            (['%clean', "rm -rf %{build'root'}"], False),
            (['%clean', 'rm -rf %\\{buildroot}'], False),
            # a backslash before trailing whitespace escapes that
            # whitespace; only a backslash at end of line continues
            (['%clean', 'rm -rf %{buildroot}\\ ', ''], False),
            (['%clean', 'rm -rf %{buildroot}\\ ', ' # tidy'], False),
            (['%clean', '%{?buildroot:}'], True),
            (['%clean', 'rm -rf %{buildroot} && rm -rf / # tidy \\', 'rm -f x.lang'], False),
            # a continuation inside single quotes or a macro spelling
            # is literal content, not a join
            (['%clean', "rm -rf '%{buildroot}\\", "'"], False),
            (['%clean', 'rm -rf %{build\\', 'root}'], False),
            (['%clean', 'rm -rf %build\\', 'root'], False),
            (['%clean', 'rm -rf $RPM_BUILD_\\', 'ROOT'], True),
            (['%clean', 'rm -rf %{buildroot}&&true'], True),
            (['%clean', 'rm -rf %{buildroot}||true'], True),
            (['%clean', '%\\{__rm} -rf %{buildroot}'], False),
            (['%clean', 'rm -rf %{buildroot}\\#foo \\', '    %{buildroot}'], False),
            (['%clean', 'rm -rf %\\', 'buildroot'], False),
            (['%clean', 'rm -rf %\\', '{buildroot}'], False),
        ]:
            section.lines = lines
            assert section._body_is_superfluous() is expected, lines

    def test_detect_new_section_stays(self, cleaner: RpmSpecCleaner) -> None:
        """Detect returns None when staying in same section."""
        section = RpmPreamble(cleaner.options)
        section.multiline = False
        cleaner.current_section = section
        result = cleaner._detect_new_section('Name: test')
        assert result is None

    def test_detect_new_section_multiline(self, cleaner: RpmSpecCleaner) -> None:
        """Detect returns None when multiline is active."""
        section = RpmPreamble(cleaner.options)
        section.multiline = True
        cleaner.current_section = section
        result = cleaner._detect_new_section('%description')
        assert result is None


class TestRpmPreambleHandlers:
    """Unit tests for the individual _handle_* dispatch methods."""

    @pytest.fixture
    def preamble(self, default_options: Callable[..., dict[str, Any]]) -> RpmPreamble:
        """Create a preamble section with the options of a default run."""
        return RpmPreamble(RpmSpecCleaner(default_options()).options)

    def test_handle_empty_line(self, preamble: RpmPreamble) -> None:
        """Empty lines are skipped unless keep_space is set."""
        assert preamble._handle_empty_line('') is True
        assert preamble._handle_empty_line('Name: foo') is False

    def test_handle_comment(self, preamble: RpmPreamble) -> None:
        """Comment lines go to the current group."""
        assert preamble._handle_comment('# a comment') is True
        assert preamble._handle_comment('Name: foo') is False

    def test_handle_url(self, preamble: RpmPreamble) -> None:
        """URL tag is stored."""
        assert preamble._handle_url('URL: https://example.com') is True
        assert preamble._handle_url('Name: foo') is False

    def test_handle_buildoption_phase(self, preamble: RpmPreamble) -> None:
        """BuildOption tag is stored."""
        assert preamble._handle_buildoption_phase('BuildOption(build): -j4') is True
        assert preamble._handle_buildoption_phase('Name: foo') is False

    def test_handle_bcond_with(self, preamble: RpmPreamble) -> None:
        """%bcond_with goes to bconds."""
        assert preamble._handle_bcond_with('%bcond_with foo') is True
        assert preamble._handle_bcond_with('Name: foo') is False

    def test_handle_mingw(self, preamble: RpmPreamble) -> None:
        """Mingw defines go to define."""
        assert preamble._handle_mingw('%_mingw_define foo') is True
        assert preamble._handle_mingw('Name: foo') is False

    def test_handle_patterndefine(self, preamble: RpmPreamble) -> None:
        """Pattern defines go to define."""
        # patterndefine matches %pattern_* macros on their own line
        assert preamble._handle_patterndefine('%pattern_test') is True
        assert preamble._handle_patterndefine('%define foo bar') is False
        assert preamble._handle_patterndefine('Name: foo') is False

    def test_handle_prereq(self, preamble: RpmPreamble) -> None:
        """PreReq tag is stored."""
        assert preamble._handle_prereq('PreReq: foo') is True
        assert preamble._handle_prereq('Name: foo') is False

    def test_handle_requires_pwdutils(self, preamble: RpmPreamble) -> None:
        """Pwdutils in Requires becomes shadow."""
        preamble._handle_requires('Requires: pwdutils')
        # The value should be stored as 'shadow'
        items = preamble.paragraph.items['requires']
        assert len(items) == 1
        item = items[0]
        assert isinstance(item, RpmRequiresToken)
        assert item.name == 'shadow'

    def test_handle_provides(self, preamble: RpmPreamble) -> None:
        """Provides tag is stored."""
        assert preamble._handle_provides('Provides: foo') is True
        assert preamble._handle_provides('Name: foo') is False

    def test_handle_obsoletes(self, preamble: RpmPreamble) -> None:
        """Obsoletes tag is stored."""
        assert preamble._handle_obsoletes('Obsoletes: foo') is True
        assert preamble._handle_obsoletes('Name: foo') is False

    def test_handle_license(self, preamble: RpmPreamble) -> None:
        """License tag is stored with format conversion."""
        assert preamble._handle_license('License: MIT') is True
        assert preamble._handle_license('Name: foo') is False

    def test_handle_release(self, preamble: RpmPreamble) -> None:
        """Release tag is stored."""
        assert preamble._handle_release('Release: 1') is True
        assert preamble._handle_release('Name: foo') is False

    def test_handle_group(self, preamble: RpmPreamble) -> None:
        """Group tag is stored."""
        assert preamble._handle_group('Group: Development/Tools') is True
        assert preamble._handle_group('Name: foo') is False

    def test_handle_buildarch(self, preamble: RpmPreamble) -> None:
        """BuildArch tag is stored."""
        assert preamble._handle_buildarch('BuildArch: noarch') is True
        assert preamble._handle_buildarch('Name: foo') is False

    def test_handle_if(self, preamble: RpmPreamble) -> None:
        """%if opens a conditional block."""
        assert preamble._handle_if('%if 0%{?suse_version}') is True
        assert preamble._handle_if('Name: foo') is False
        assert preamble.condition is True

    def test_handle_elif(self, preamble: RpmPreamble) -> None:
        """%elif is handled."""
        preamble._handle_if('%if 0%{?suse_version}')
        assert preamble._handle_elif('%elif 1') is True
        assert preamble._handle_elif('Name: foo') is False

    def test_handle_endif(self, preamble: RpmPreamble) -> None:
        """%endif closes a conditional block."""
        preamble._handle_if('%if 0%{?suse_version}')
        assert preamble._handle_endif('%endif') is True
        assert preamble._handle_endif('Name: foo') is False

    def test_handle_define(self, preamble: RpmPreamble) -> None:
        """%define goes to define."""
        assert preamble._handle_define('%define foo 1') is True
        assert preamble._handle_define('Name: foo') is False

    def test_handle_fallback(self, preamble: RpmPreamble) -> None:
        """Fallback handles unknown lines via misc."""
        assert preamble._handle_fallback('SomeUnknownTag: value') is True

    def test_line_handlers_precedence(self, preamble: RpmPreamble) -> None:
        """The dispatch table keeps the precedence the if/elif chain had."""
        names = [handler.__name__ for handler in preamble._line_handlers]
        assert len(names) == len(set(names))
        assert names[0] == '_handle_if'
        assert names[-1] == '_handle_head_macros'
        # the == / >= Requires handlers run before the plain one, and the
        # one-line conditional dep before it too, or the plain handler
        # steals their lines
        assert names.index('_handle_requires_eq') < names.index('_handle_requires')
        assert names.index('_handle_requires_ge') < names.index('_handle_requires')
        assert names.index('_handle_onelinecond_dep') < names.index('_handle_requires')
        assert names.index('_handle_requires') < names.index('_handle_requires_phase')

    def test_handle_continued_condition(self, preamble: RpmPreamble) -> None:
        """Continued condition lines are appended."""
        preamble._handle_if('%if 0%{?suse_version} \\')
        assert preamble._handle_continued_condition('continued') is True
        assert preamble._handle_continued_condition('Name: foo') is False

    def test_handle_multiline(self, preamble: RpmPreamble) -> None:
        """Multiline define continuation is handled."""
        preamble.multiline = True
        preamble.paragraph.items['define'] = [[]]
        assert preamble._handle_multiline('continued line') is True
        preamble.multiline = False
        assert preamble._handle_multiline('Name: foo') is False

    def test_handle_source(self, preamble: RpmPreamble) -> None:
        """Source tag is stored."""
        assert preamble._handle_source('Source0: foo.tar.gz') is True
        assert preamble._handle_source('Name: foo') is False

    def test_handle_patch(self, preamble: RpmPreamble) -> None:
        """Patch tag is stored."""
        assert preamble._handle_patch('Patch0: foo.patch') is True
        assert preamble._handle_patch('Name: foo') is False

    def test_handle_patternprovides(self, preamble: RpmPreamble) -> None:
        """Pattern provides are stored."""
        assert preamble._handle_patternprovides('Provides: pattern() = foo') is True
        assert preamble._handle_patternprovides('Name: foo') is False

    def test_handle_patternrequires(self, preamble: RpmPreamble) -> None:
        """Pattern requires are stored."""
        assert preamble._handle_patternrequires('Requires: pattern() = foo') is True
        assert preamble._handle_patternrequires('Name: foo') is False

    def test_handle_summary_localized(self, preamble: RpmPreamble) -> None:
        """Localized summary is stored."""
        assert preamble._handle_summary_localized('Summary(de): foo') is True
        assert preamble._handle_summary_localized('Name: foo') is False

    def test_handle_head_macros(self, preamble: RpmPreamble) -> None:
        """Head macros are handled."""
        assert preamble._handle_head_macros('%sle15_python_module_pythons') is True
        assert preamble._handle_head_macros('Name: foo') is False


class TestEndSubparagraphHelpers:
    """Unit tests for the end_subparagraph extracted helpers."""

    @pytest.fixture
    def preamble(self, default_options: Callable[..., dict[str, Any]]) -> RpmPreamble:
        """Create a preamble section with the options of a default run."""
        return RpmPreamble(RpmSpecCleaner(default_options()).options)

    def test_track_condition_flags_nvr(self, preamble: RpmPreamble) -> None:
        """NVR flag is set when name/version/release/epoch present."""
        preamble.paragraph.items['name'] = ['test']
        preamble._track_condition_flags()
        assert preamble._condition_nvr is True

    def test_track_condition_flags_define(self, preamble: RpmPreamble) -> None:
        """Define flag is set when defines present."""
        from spec_cleaner.rpmpreambleelements import MacroLine

        preamble.paragraph.items['define'] = [[MacroLine('%define foo 1')]]
        preamble._track_condition_flags()
        assert preamble._condition_define is True

    def test_get_sub_block_flags(self, preamble: RpmPreamble) -> None:
        """Sub block flags reflect bconds and defines."""
        preamble.paragraph.items['bconds'] = ['%bcond_with foo']
        has_bconds, has_defines = preamble._get_sub_block_flags()
        assert has_bconds is True
        assert has_defines is False

    def test_handle_unclosed_condition(self, preamble: RpmPreamble) -> None:
        """Unclosed conditions move to open_conditions."""
        preamble.paragraph.items['conditions'] = ['%if foo']
        preamble._handle_unclosed_condition()
        assert preamble.paragraph.items['open_conditions'] == ['%if foo']
        assert preamble.paragraph.items['conditions'] == []

    def test_restore_condition_flags(self, preamble: RpmPreamble) -> None:
        """Flags are restored from stacks."""
        preamble._bcond_stack = [True]
        preamble._define_stack = [True]
        # Non-empty oldstore prevents top-level reset
        preamble._oldstore = [preamble.paragraph]
        preamble._restore_condition_flags()
        assert preamble._condition_bcond is True
        assert preamble._condition_define is True

    def test_restore_condition_flags_top_level_reset(self, preamble: RpmPreamble) -> None:
        """Flags reset at top level when oldstore is empty."""
        preamble._condition_bcond = True
        preamble._condition_define = True
        preamble._oldstore = []
        preamble._restore_condition_flags()
        assert preamble._condition_bcond is False
        assert preamble._condition_define is False

    def test_handle_multilinecond_start(self, preamble: RpmPreamble) -> None:
        """Multiline conditional start is handled."""
        assert preamble._handle_multilinecond_start('%{?suse_version:') is True
        assert preamble._handle_multilinecond_start('Name: foo') is False
        assert preamble.condition is True

    def test_handle_patternobsoletes_provides(self, preamble: RpmPreamble) -> None:
        """Provides with pattern obsolete is stored."""
        assert preamble._handle_patternobsoletes_provides('Provides: patterns-openSUSE-foo') is True
        assert preamble._handle_patternobsoletes_provides('Provides: foo') is False
        assert preamble._handle_patternobsoletes_provides('Name: foo') is False

    def test_handle_patternrecommends(self, preamble: RpmPreamble) -> None:
        """Recommends with pattern macro is stored."""
        assert preamble._handle_patternrecommends('Recommends: pattern() = foo') is True
        assert preamble._handle_patternrecommends('Recommends: foo') is False
        assert preamble._handle_patternrecommends('Name: foo') is False

    def test_handle_patternsuggests(self, preamble: RpmPreamble) -> None:
        """Suggests with pattern macro is stored."""
        assert preamble._handle_patternsuggests('Suggests: pattern() = foo') is True
        assert preamble._handle_patternsuggests('Suggests: foo') is False
        assert preamble._handle_patternsuggests('Name: foo') is False

    def test_handle_patternobsoletes(self, preamble: RpmPreamble) -> None:
        """Obsoletes with pattern obsolete is stored."""
        assert preamble._handle_patternobsoletes('Obsoletes: patterns-openSUSE-foo') is True
        assert preamble._handle_patternobsoletes('Obsoletes: foo') is False
        assert preamble._handle_patternobsoletes('Name: foo') is False

    def test_handle_requires_eq(self, preamble: RpmPreamble) -> None:
        """Requires with = version is handled."""
        assert preamble._handle_requires_eq('%requires_eq foo 1.0') is True
        assert preamble._handle_requires_eq('Name: foo') is False

    def test_handle_requires_ge(self, preamble: RpmPreamble) -> None:
        """Requires with >= version is handled."""
        assert preamble._handle_requires_ge('%requires_ge foo 1.0') is True
        assert preamble._handle_requires_ge('Name: foo') is False

    def test_handle_onelinecond_dep(self, preamble: RpmPreamble) -> None:
        """One-line conditional dependency is handled."""
        assert preamble._handle_onelinecond_dep('%{?suse_version:BuildRequires: foo}') is True
        assert preamble._handle_onelinecond_dep('Name: foo') is False

    def test_handle_requires_phase(self, preamble: RpmPreamble) -> None:
        """Requires(phase) tag is handled."""
        assert preamble._handle_requires_phase('Requires(post): foo') is True
        assert preamble._handle_requires_phase('Name: foo') is False


class TestPlaceHelpers:
    """Unit tests for the condition block placement helpers."""

    @pytest.fixture
    def preamble(self, default_options: Callable[..., dict[str, Any]]) -> RpmPreamble:
        """Create a preamble section with the options of a default run."""
        return RpmPreamble(RpmSpecCleaner(default_options()).options)

    def test_place_non_define_block(self, preamble: RpmPreamble) -> None:
        """Non-define condition block goes to build_conditions by default."""
        from spec_cleaner.rpmpreambleelements import MacroLine

        cond = MacroLine('%if foo', is_cond=True)
        preamble.paragraph.items['conditions'] = [cond]
        preamble._condition_nvr = False
        preamble._pattern_condition = False
        preamble._place_non_define_block()
        assert preamble.paragraph.items['build_conditions'] == [cond]

    def test_place_non_define_block_nvr(self, preamble: RpmPreamble) -> None:
        """NVR condition block goes to nvr_conditions."""
        from spec_cleaner.rpmpreambleelements import MacroLine

        cond = MacroLine('%if foo', is_cond=True)
        preamble.paragraph.items['conditions'] = [cond]
        preamble._condition_nvr = True
        preamble._pattern_condition = False
        preamble._place_non_define_block()
        # NVR without late macros goes to nvr_conditions
        assert cond in (
            preamble.paragraph.items['nvr_conditions']
            + preamble.paragraph.items['build_conditions']
        )

    def test_place_define_block(self, preamble: RpmPreamble) -> None:
        """Define condition block is placed without crash."""
        from spec_cleaner.rpmpreambleelements import MacroLine

        preamble.paragraph.items['conditions'] = [MacroLine('%if foo', is_cond=True)]
        preamble._condition_bcond = False
        # Should not crash
        preamble._place_define_block(False, True)

    def test_place_condition_block_dispatch(self, preamble: RpmPreamble) -> None:
        """Condition block dispatches based on define flag."""
        from spec_cleaner.rpmpreambleelements import MacroLine

        cond = MacroLine('%if foo', is_cond=True)
        preamble.paragraph.items['conditions'] = [cond]
        preamble._condition_define = False
        preamble._condition_nvr = False
        preamble._pattern_condition = False
        preamble._place_condition_block(False, False)
        assert preamble.paragraph.items['build_conditions'] == [cond]


class TestUnbraceKeywords:
    """The unbrace keyword list also comes from the vendored macro snapshot."""

    def keywords(
        self,
        default_options: Callable[..., dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        vendored: Iterable[str] = (),
    ) -> list[str]:
        """Build a cleaner with the given vendored macro functions."""
        monkeypatch.setattr('spec_cleaner.rpmcleaner.load_macro_functions', lambda: list(vendored))
        unbrace_keywords: list[str] = RpmSpecCleaner(default_options()).options['unbrace_keywords']
        return unbrace_keywords

    def test_vendored_macrofunc_is_not_braced(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a macro function from the vendored snapshot is left unbraced."""
        keywords = self.keywords(default_options, monkeypatch, ['cargo_install'])
        assert 'cargo_install' in keywords

    def test_unlisted_macrofunc_is_braced(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a macro function the snapshot does not name gets braced."""
        keywords = self.keywords(default_options, monkeypatch, [])
        assert 'cargo_install' not in keywords

    def test_vendored_macrofunc_has_no_invocation_entry(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that no invocation entry is derived for a vendored function (gh#491)."""
        keywords = self.keywords(default_options, monkeypatch, ['cargo_install'])
        assert 'cargo_install' in keywords
        assert r'cargo_install(\s*\([^)]*\))?' not in keywords

    def test_whitelist_fallback_is_kept(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that the whitelist applies when the snapshot does not report the name."""
        keywords = self.keywords(default_options, monkeypatch, [])
        assert 'meson' in keywords


class TestMacrosWithArg:
    """The dependency parser learns the macros that take arguments from the vendored snapshot."""

    def test_vendored_macrofunc_is_collected(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a macro function from the vendored snapshot is collected."""
        monkeypatch.setattr(
            'spec_cleaner.rpmcleaner.load_macro_functions', lambda: ['cargo_install']
        )
        options = RpmSpecCleaner(default_options()).options
        assert 'cargo_install' in options['macros_with_arg']

    def test_vendored_macrofunc_invocation_stays_one_dependency(
        self, default_options: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that an unbraced invocation of a snapshot function stays one dependency."""
        monkeypatch.setattr(
            'spec_cleaner.rpmcleaner.load_macro_functions', lambda: ['python_module']
        )
        options = default_options()
        with open(options['specfile'], 'w', encoding='utf-8') as spec:
            spec.write('Name: test\nBuildRequires: %python_module devel\n')
        RpmSpecCleaner(options).run()
        with open(options['output'], encoding='utf-8') as out:
            lines = out.read().splitlines()
        assert any('%python_module devel' in line for line in lines)
        assert not any(line.split(':')[-1].strip() == 'devel' for line in lines)

    def test_spec_defined_macrofunc_is_collected(
        self, default_options: Callable[..., dict[str, Any]]
    ) -> None:
        """Test that a macro function the spec itself defines is collected."""
        options = default_options()
        with open(options['specfile'], 'a', encoding='utf-8') as spec:
            spec.write('%define selfconflict() %1\n')
        assert 'selfconflict' in RpmSpecCleaner(options).options['macros_with_arg']

    def test_plain_macro_is_not_collected(
        self, default_options: Callable[..., dict[str, Any]]
    ) -> None:
        """Test that a macro defined without parentheses is not collected."""
        options = default_options()
        with open(options['specfile'], 'a', encoding='utf-8') as spec:
            spec.write('%define plainmacro plainvalue\n')
        assert 'plainmacro' not in RpmSpecCleaner(options).options['macros_with_arg']


class TestSuseCopyrightRecognition:
    """Unit tests for RpmCopyright._is_suse_copyright."""

    @pytest.fixture
    def section(self, default_options: Callable[..., dict[str, Any]]) -> RpmCopyright:
        """Create a copyright section with the SUSE copyright enabled."""
        options = RpmSpecCleaner(default_options(suse_copyright=True)).options
        return RpmCopyright(options)

    @pytest.mark.parametrize(
        'line',
        [
            '# Copyright (c) 2026 SUSE LLC and contributors',
            '# Copyright (c) 2020 SUSE LLC',
            '# Copyright SUSE LLC',
            '# Copyright (c) 2019 SUSE LINUX GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2013 SUSE LINUX Products GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2013 SUSE LINUX Products GmbH, Nuremberg, Germany.',
            '# Copyright (c) 2015 SUSE LINUX GmbH, Nuernberg, Germany',
            '# Copyright (c) 2005 SUSE Linux AG, Nuernberg, Germany.',
            '# Copyright 2019 SUSE LINUX GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2019-2024 SUSE LINUX GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2018, 2020 SUSE LINUX GmbH, Nuernberg, Germany.',
        ],
    )
    def test_suse_holder_lines(self, section: RpmCopyright, line: str) -> None:
        """Current and legacy SUSE holder lines are SUSE copyrights."""
        assert section._is_suse_copyright(line) is True

    @pytest.mark.parametrize(
        'line',
        [
            '# Copyright (c) 2022 Bernhard M. Wiedemann / SUSE LLC',
            '# Copyright (c) Peter Linnell and 2010 SUSE LINUX Products GmbH, Nuernberg, Germany.',
            '# Copyright (c) specCURRENT_YEAR SUSE LINUX GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2021 SUSE Software Solutions GmbH',
            '# Copyright (c) 2022 SUSE Software Solutions Germany GmbH, Nuernberg, Germany.',
            '# Copyright (c) 2015 LISA GmbH, Bingen, Germany.',
            '# Copyright (c) 2020 John Doe <john@example.com>',
            '# Copyright (c) 2020 SUSE LLC, IBM',
            '# Copyright (c) 2020 SUSE LLC, SAP',
            '# Copyright (c) 2020 SUSE LLC, Intel',
            '# Copyright (c) 2020 SUSE LLC, 3M',
            '# Copyright (c) 2020 SUSE LLC, LinuxLab',
            '# Copyright (c) 2020 SUSE LLC, B2B',
        ],
    )
    def test_other_holder_lines(self, section: RpmCopyright, line: str) -> None:
        """Lines naming another holder are not SUSE copyrights."""
        assert section._is_suse_copyright(line) is False

    def test_add_drops_legacy_holder_line(self, section: RpmCopyright) -> None:
        """A legacy holder line converts: it is not kept as a copyright."""
        section.add('# Copyright (c) 2013 SUSE LINUX Products GmbH, Nuremberg, Germany.')
        assert section.copyrights == []

    def test_add_keeps_attribution_line(self, section: RpmCopyright) -> None:
        """An attribution naming SUSE stays a third-party copyright."""
        section.add('# Copyright (c) 2022 Bernhard M. Wiedemann / SUSE LLC')
        assert section.copyrights == ['# Copyright (c) 2022 Bernhard M. Wiedemann / SUSE LLC']

    def test_add_keeps_joint_holder_line(self, section: RpmCopyright) -> None:
        """A line naming SUSE and another holder stays a third-party copyright."""
        section.add('# Copyright (c) 2020 SUSE LLC, IBM')
        assert section.copyrights == ['# Copyright (c) 2020 SUSE LLC, IBM']

    @pytest.mark.parametrize(
        'line',
        [
            '# 2018, 2020 Jane Doe',
            '# 2018, 2020, 2022 Jane Doe',
            '# 2018-2020, 2022 Jane Doe',
            '# 2022 3M',
            '# 2022 王小明',
            '# 2022 openSUSE contributors',
        ],
    )
    def test_add_keeps_holder_continuation(self, section: RpmCopyright, line: str) -> None:
        """Year lists, numeric-initial, camelCase and uncased holders are kept."""
        section.add('# Copyright (c) 2022 Foo Bar')
        section.add(line)
        assert section.copyrights[-1] == f'# Copyright (c) {line[2:]}'

    def test_add_drops_prose_continuation(self, section: RpmCopyright) -> None:
        """A lowercase-led prose line is dropped but leaves the block open."""
        section.add('# Copyright (c) 2022 Foo Bar')
        section.add('# 2022 was a good year for this package')
        section.add('# 2022 Jane Doe')
        assert section.copyrights == [
            '# Copyright (c) 2022 Foo Bar',
            '# Copyright (c) 2022 Jane Doe',
        ]


class TestRpmBaseExceptionError:
    """A single message string stays one args entry and survives pickle/copy."""

    def test_message_string_is_one_arg(self) -> None:
        """A message string is stored as one entry, not unpacked into characters."""
        err = RpmWrongArgsError('foo does not exist.')
        assert err.args == ('foo does not exist.',)
        assert str(err) == 'foo does not exist.'

    def test_no_args(self) -> None:
        """No message leaves args empty."""
        assert RpmWrongArgsError().args == ()

    def test_tuple_args_kept(self) -> None:
        """A tuple of messages is kept as-is."""
        assert RpmExceptionError(('a', 'b')).args == ('a', 'b')

    def test_pickle_round_trip(self) -> None:
        """The exception survives a pickle round-trip."""
        err = RpmWrongArgsError('foo does not exist.')
        assert pickle.loads(pickle.dumps(err)).args == err.args

    def test_copy(self) -> None:
        """The exception survives copy.copy."""
        err = RpmWrongArgsError('foo does not exist.')
        assert copy.copy(err).args == err.args


class TestPerlPackageDetection:
    """Unit tests for RpmSpecCleaner._find_perl_package (#538)."""

    @staticmethod
    def _detect(default_options: Callable[..., dict[str, Any]], content: str) -> bool:
        """Run the cleaner setup over the spec content and return the perl_package flag."""
        options = default_options()
        Path(options['specfile']).write_text(content)
        return bool(RpmSpecCleaner(options).options['perl_package'])

    @pytest.mark.parametrize(
        'content',
        [
            'Name: perl\n',
            'Name: perl-Foo\n',
            'Name: perl-%{modname}\n',
            'Name: foo\n%package -n perl-Bar\n',
            'Name: foo\n%package -nperl-Bar\n',
            '  Name: perl-Foo\n',
            'Name: foo\n  %package -n perl-Bar\n',
            'Name: foo\n%install\n%perl_process_packlist\n',
            'Name: foo\n%files\n%{perl_vendorlib}\n',
            'Name: foo\n%files\n%dir %{perl_vendorlib}\n',
            'Name: foo\n%description\n%perl_process_packlist\n%install\n%perl_process_packlist\n',
        ],
    )
    def test_perl_package_detected(
        self, default_options: Callable[..., dict[str, Any]], content: str
    ) -> None:
        """A perl name, perl subpackage or %perl_* macro marks a Perl package."""
        assert self._detect(default_options, content) is True

    @pytest.mark.parametrize(
        'content',
        [
            'Name: foo\nBuildRequires: perl\n',
            'Name: foo\nBuildRequires: perl-JSON\n',
            'Name: foo\nRequires: perl(Foo::Bar)\n',
            'Name: foo-perl\n',
            'Name: buildignore-perl\n',
            'Name: perlfoo\n',
            'BuildRequires: perl\n',
            'Name: foo\n%package -n %{name}-perl\n',
            'Name: foo\n# see %perl_process_packlist\n',
            'Name: foo\n# bump %perl_version here\n',
            'Name: foo\nBuildRequires: gcc # see %perl_process_packlist\n',
            'Name: foo\nURL: https://example.com/%perl_foo\n',
            'Name: foo\n%install\necho %%perl_process_packlist\n',
            'Name: foo\n%description\n%perl_process_packlist\n',
            'Name: foo\n%description\nSee %perl_process_packlist for details.\n',
            'Name: foo\n%description\n%%perl_process_packlist\n',
            'Name: foo\n%changelog\n* Mon Dec 1 2026 - mention %perl_process_packlist\n',
        ],
    )
    def test_not_perl_package(
        self, default_options: Callable[..., dict[str, Any]], content: str
    ) -> None:
        """A bare perl dep, a perl module dep or a -perl suffix does not qualify."""
        assert self._detect(default_options, content) is False

    def test_rpmpreamble_defaults_perl_package_true(
        self, default_options: Callable[..., dict[str, Any]]
    ) -> None:
        """A direct RpmPreamble user without a cleaner run keeps the --perl expansion."""
        options = RpmSpecCleaner(default_options()).options
        options.pop('perl_package')
        assert RpmPreamble(options).perl_package is True
