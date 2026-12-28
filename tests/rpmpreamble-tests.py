#!/usr/bin/env python

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from unittest import mock
from urllib.request import Request

import pytest

from spec_cleaner.rpmcleaner import RpmSpecCleaner
from spec_cleaner.rpmhelpers import GroupLine, add_group, read_tex_changes
from spec_cleaner.rpmpreamble import RpmPreamble
from spec_cleaner.rpmrequirestoken import RpmRequiresToken


def kinds(line: GroupLine) -> str:
    """Spell the tags of the line: g for global, c for condition, e for eager."""
    tags = (('g', 'is_global'), ('c', 'is_cond'), ('e', 'is_eager'))
    return ''.join(tag for tag, attr in tags if getattr(line, attr, False))


def token_names(tokens: Sequence[GroupLine]) -> list[str]:
    """Names of the parsed dependency tokens."""
    names = []
    for token in tokens:
        assert isinstance(token, RpmRequiresToken)
        names.append(token.name)
    return names


def token_triples(tokens: Sequence[GroupLine]) -> list[tuple[str, str | None, str | None]]:
    """(name, operator, version) triples of the parsed dependency tokens."""
    triples = []
    for token in tokens:
        assert isinstance(token, RpmRequiresToken)
        triples.append((token.name, token.operator, token.version))
    return triples


class TestRpmPreamble:
    """We run few tests to ensure the preamble records the define units while parsing."""

    @pytest.fixture
    def preamble(self, tmp_path: Path) -> RpmPreamble:
        """Create a preamble section with the options of a default run."""
        specfile = tmp_path / 'test.spec'
        specfile.write_text('Name: test\n')
        options = {
            'specfile': str(specfile),
            'output': str(tmp_path / 'out.spec'),
            'pkgconfig': False,
            'inline': False,
            'diff': False,
            'diff_prog': 'vimdiff',
            'minimal': False,
            'no_curlification': False,
            'suse_copyright': False,
            'copyright_year': 2013,
            'remove_groups': False,
            'tex': False,
            'perl': False,
            'cmake': False,
            'keep_space': False,
        }
        return RpmPreamble(RpmSpecCleaner(options).options)

    @pytest.fixture
    def minimal_preamble(self, tmp_path: Path) -> RpmPreamble:
        """Create a preamble section with the options of a minimal run."""
        specfile = tmp_path / 'test.spec'
        specfile.write_text('Name: test\n')
        options = {
            'specfile': str(specfile),
            'output': str(tmp_path / 'out.spec'),
            'pkgconfig': False,
            'inline': False,
            'diff': False,
            'diff_prog': 'vimdiff',
            'minimal': True,
            'no_curlification': False,
            'suse_copyright': False,
            'copyright_year': 2013,
            'remove_groups': False,
            'tex': False,
            'perl': False,
            'cmake': False,
            'keep_space': False,
        }
        return RpmPreamble(RpmSpecCleaner(options).options)

    @staticmethod
    def units(preamble: RpmPreamble, *lines: str) -> list[list[tuple[str, str]]]:
        """Add the lines and list the define units as (line, tags) pairs."""
        for line in lines:
            preamble.add(line)
        return [
            [(str(line), kinds(line)) for line in add_group(unit)]
            for unit in preamble.paragraph.items['define']
        ]

    def test_single_lines(self, preamble: RpmPreamble) -> None:
        """Test that each define line is a unit and only a %global is expanded when parsed."""
        assert self.units(preamble, '%define a 1', '# b', '%global b 2') == [
            [('%define a 1', '')],
            [('# b', ''), ('%global b 2', 'ge')],
        ]

    def test_multiline_macros(self, preamble: RpmPreamble) -> None:
        """Test that a multiline macro is one unit tagged as its first line."""
        lines = (
            '%global a \\',
            'x \\',
            'y',
            '%define b \\',
            'z',
            '%global c %{expand:',
            '%{x}',
            '}',
        )
        assert self.units(preamble, *lines, '%global d %{expand:%{x}}') == [
            [('%global a \\', 'ge'), ('x \\', 'ge'), ('y', 'ge')],
            [('%define b \\', ''), ('z', '')],
            [('%global c %{expand:', 'ge'), ('%{x}', 'ge'), ('}', 'ge')],
            [('%global d %{expand:%{x}}', 'ge')],
        ]

    def test_open_macro_bodies(self, preamble: RpmPreamble) -> None:
        """Test that a macro continues while a lua or shell body is open, as rpm joins the lines."""
        lines = ('%define a %{lua:', 'print("{}")', '}', '%global b %(echo 1 |', 'tr 1 2)')
        assert self.units(preamble, *lines, '%define c 1') == [
            [('%define a %{lua:', ''), ('print("{}")', ''), ('}', '')],
            [('%global b %(echo 1 |', 'ge'), ('tr 1 2)', 'ge')],
            [('%define c 1', '')],
        ]

    def test_oneline_conditions(self, preamble: RpmPreamble) -> None:
        """Test that a one-line condition is expanded when parsed, even around %define."""
        assert self.units(preamble, '%{?with_a:%define a 1}', '%{?with_b:%global b 1}') == [
            [('%{?with_a:%define a 1}', 'e')],
            [('%{?with_b:%global b 1}', 'ge')],
        ]

    def test_condition_block(self, preamble: RpmPreamble) -> None:
        """Test that a %if block is one unit, continued conditions included."""
        lines = ('%if 0%{?a} || \\', '0%{?b}', '%define x 1', '%elif 0%{?c} || \\', '0%{?d}')
        assert self.units(preamble, *lines, '%define x 2', '%endif') == [
            [
                ('%if 0%{?a} || \\', 'ce'),
                ('0%{?b}', 'ce'),
                ('%define x 1', ''),
                ('%elif 0%{?c} || \\', 'ce'),
                ('0%{?d}', 'ce'),
                ('%define x 2', ''),
                ('%endif', ''),
            ]
        ]

    def test_multiline_condition_block(self, preamble: RpmPreamble) -> None:
        """Test that a %{?cond: block is one unit, split at its closing brace."""
        assert self.units(preamble, '%{?with_a:', '%global b 1}') == [
            [('%{?with_a:', 'ce'), ('%global b 1', 'ge'), ('}', '')]
        ]

    def test_nested_block(self, preamble: RpmPreamble) -> None:
        """Test that the lines of a nested block keep their tags in the outer unit."""
        lines = ('%if 0%{?a}', '%if 0%{?b}', '%global c 1', '%endif', '%endif')
        assert self.units(preamble, *lines) == [
            [
                ('%if 0%{?a}', 'ce'),
                ('%if 0%{?b}', 'ce'),
                ('%global c 1', 'ge'),
                ('%endif', ''),
                ('%endif', ''),
            ]
        ]

    def test_block_lines_outside_define(self, preamble: RpmPreamble) -> None:
        """Test that block lines placed outside the defines keep their tags."""
        lines = ('%if 0%{?a}', '%define x 1', '%{?with_b:BuildRequires:  b}')
        assert self.units(preamble, *lines, '%global kernel_module_v 1', '%endif') == [
            [
                ('%if 0%{?a}', 'ce'),
                ('%define x 1', ''),
                ('%global kernel_module_v 1', 'ge'),
                ('%{?with_b:BuildRequires:  b}', 'e'),
                ('%endif', ''),
            ]
        ]

    def test_tail_macro_before_block(self, preamble: RpmPreamble) -> None:
        """Test that a tail macro kept in a block is a unit apart from the nested block after it."""
        lines = ('%if 0%{?a}', '%python_subpackages', '%if 0%{?b}', '%define x 1', '%endif')
        assert self.units(preamble, *lines) == [
            [('%python_subpackages', '')],
            [('%if 0%{?b}', 'ce'), ('%define x 1', ''), ('%endif', '')],
        ]

    def test_pruned_block(self, preamble: RpmPreamble) -> None:
        """Test that a block pruned as empty adds no unit."""
        lines = ('%if 0%{?a}', '%if 0%{?b}', '%define x 1', '%endif', '%else', '%if 0%{?c}')
        assert self.units(preamble, *lines, '%endif') == []

    def test_late_global_units(self, preamble: RpmPreamble) -> None:
        """Test the flags of the units reading the tags or the bconds."""
        lines = (
            '%bcond_with foo',
            '%global v %{version}',
            '%define w %{v}',
            '%global z %{w}',
            '%define v 2',
            '%define lazy %{with foo}',
            '%global eager %{with foo}',
            '%global reader %{lazy}',
        )
        self.units(preamble, *lines)
        paragraph = preamble.paragraph
        flagged = paragraph._late_global_units(paragraph.items['define'], paragraph._bcond_macros())
        assert [(late, after_bconds) for _, late, after_bconds in flagged] == [
            (True, False),
            (False, False),
            (True, False),
            (True, False),
            (False, False),
            (False, True),
            (False, True),
        ]

    def test_late_global_units_conditions(self, preamble: RpmPreamble) -> None:
        """Test that conditions and one-line conditions pass on what they read."""
        lines = (
            '%bcond_with foo',
            '%global v %{version}',
            '%if 0%{?v}',
            '%define a 1',
            '%endif',
            '%{?with_foo:%define d 1}',
        )
        self.units(preamble, *lines)
        paragraph = preamble.paragraph
        flagged = paragraph._late_global_units(paragraph.items['define'], paragraph._bcond_macros())
        assert [(late, after_bconds) for _, late, after_bconds in flagged] == [
            (True, False),
            (True, False),
            (False, True),
        ]

    def test_late_global_units_tail_macro(self, preamble: RpmPreamble) -> None:
        """Test that a unit invoking a section-generating macro is late."""
        lines = (
            '%if %{with python}',
            '%define python_subpackage_only 1',
            '%python_subpackages',
            '%endif',
            '%define plain 1',
        )
        self.units(preamble, *lines)
        paragraph = preamble.paragraph
        flagged = paragraph._late_global_units(paragraph.items['define'], paragraph._bcond_macros())
        assert [(late, after_bconds) for _, late, after_bconds in flagged] == [
            (True, True),
            (False, False),
        ]

    def test_late_global_units_tail_macro_conditional(self, preamble: RpmPreamble) -> None:
        """Test that the conditional tail-macro spelling is late too."""
        lines = (
            '%if %{with python}',
            '%define python_subpackage_only 1',
            '%{?python_subpackages}',
            '%endif',
            '%define plain 1',
        )
        self.units(preamble, *lines)
        paragraph = preamble.paragraph
        flagged = paragraph._late_global_units(paragraph.items['define'], paragraph._bcond_macros())
        assert [(late, after_bconds) for _, late, after_bconds in flagged] == [
            (True, True),
            (False, False),
        ]

    def test_prune_ppc_condition_prunes_intended(self, preamble: RpmPreamble) -> None:
        """Test that a ppc64 %ifarch block with an Obsoletes body is pruned."""
        for line in ['# bug437293', '%ifarch ppc64', 'Obsoletes: libcap-64bit', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_ppc_condition_prunes_commented_body(self, preamble: RpmPreamble) -> None:
        """Test that an Obsoletes body with a trailing comment is still pruned."""
        lines = ['# bug437293', '%ifarch ppc64', 'Obsoletes: libcap-64bit # note', '%endif']
        for line in lines:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_ppc_condition_keeps_non_ppc(self, preamble: RpmPreamble) -> None:
        """Test that a block under a non-ppc condition is kept even with a 64bit body."""
        for line in ['# bug437293', '%if %{with foo}', 'Requires: bar-64bit', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            '# bug437293',
            '%if %{with foo}',
            'Requires:       bar-64bit',
            '%endif',
        ]

    def test_prune_ppc_condition_keeps_non_obsoletes(self, preamble: RpmPreamble) -> None:
        """Test that a ppc64 block whose body is not an Obsoletes line is kept."""
        for line in ['# bug437293', '%ifarch ppc64', '%bcond_with 64bit', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            '# bug437293',
            '%ifarch ppc64',
            '%bcond_with 64bit',
            '%endif',
        ]

    def test_mismatched_closers_do_not_crash(self, preamble: RpmPreamble) -> None:
        """Test that a %endif closing a multiline conditional block keeps the stray }."""
        for line in ['%{?with_foo:', 'BuildRequires: bar', '%endif', '}']:
            preamble.add(line)
        # the stray } lands in misc, which flattens ahead of the block
        assert preamble.paragraph.flatten_output() == [
            '}',
            '%{?with_foo:',
            'BuildRequires:  bar',
            '%endif',
        ]

    def test_prune_empty_condition_comment_only(self, preamble: RpmPreamble) -> None:
        """Test that a condition with only a comment body is pruned."""
        for line in ['%if 0%{?a}', '# just a comment', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_empty_condition_keeps_macro_comment(self, preamble: RpmPreamble) -> None:
        """Test that a comment-only condition with an RPM macro is kept."""
        for line in ['%if 1', '# %{error:stop build}', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            '%if 1',
            '# %{error:stop build}',
            '%endif',
        ]

    def test_prune_empty_condition_keeps_define_comment(self, preamble: RpmPreamble) -> None:
        """Test that a comment-only condition defining a macro is kept."""
        for line in ['%if 1', '# %define guard 1', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            '%if 1',
            '# %define guard 1',
            '%endif',
        ]

    @pytest.mark.skipif(shutil.which('rpmspec') is None, reason='rpmspec not installed')
    def test_prune_empty_condition_keeps_macro_comment_rpm_parse(
        self, preamble: RpmPreamble, tmp_path: Path
    ) -> None:
        """Test that the cleaned spec still fails rpm parsing like the original."""
        lines = ['%if 1', '# %{error:stop build}', '%endif']
        for line in lines:
            preamble.add(line)
        cleaned = preamble.paragraph.flatten_output()
        assert cleaned == lines
        header = (
            'Name:           probe\nVersion:        1.0\nRelease:        0\n'
            'Summary:        probe\nLicense:        MIT\n'
        )
        footer = '\n%description\nprobe\n'
        original = tmp_path / 'original.spec'
        original.write_text(header + '\n'.join(lines) + footer)
        cleaned_spec = tmp_path / 'cleaned.spec'
        cleaned_spec.write_text(header + '\n'.join(cleaned) + footer)
        # the guard macro fires in both specs: pruning it would let the
        # cleaned spec parse
        original_rc = subprocess.run(
            ['rpmspec', '-P', str(original)], capture_output=True
        ).returncode
        cleaned_rc = subprocess.run(
            ['rpmspec', '-P', str(cleaned_spec)], capture_output=True
        ).returncode
        assert original_rc != 0
        assert cleaned_rc != 0

    def test_prune_empty_condition_elif_only(self, preamble: RpmPreamble) -> None:
        """Test that a condition with only an elif branch is pruned."""
        for line in ['%if 0%{?a}', '%elif 0%{?b}', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_empty_condition_else_only(self, preamble: RpmPreamble) -> None:
        """Test that a condition with only an else branch is pruned."""
        for line in ['%if 0%{?a}', '%else', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_empty_condition_elif_comment(self, preamble: RpmPreamble) -> None:
        """Test that a condition with only an elif branch and a comment is pruned."""
        for line in ['%if 0%{?a}', '%elif 0%{?b}', '# c', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_empty_condition_comment_before_elif(self, preamble: RpmPreamble) -> None:
        """Test that a comment attached to the elif line does not save the block."""
        for line in ['%if 0%{?a}', '# c', '%elif 0%{?b}', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == []

    def test_prune_empty_condition_keeps_real_body(self, preamble: RpmPreamble) -> None:
        """Test that a condition with a real dependency in a branch is kept."""
        for line in ['%if 0%{?a}', '%elif 0%{?b}', 'BuildRequires: x', '%endif']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            '%if 0%{?a}',
            '%elif 0%{?b}',
            'BuildRequires:  x',
            '%endif',
        ]

    def test_prune_empty_condition_keeps_pragma_body(self, minimal_preamble: RpmPreamble) -> None:
        """Test that a condition with only pragma lines is not pruned as empty."""
        lines = [
            '%if %{with bootstrap}',
            '#!BuildRequires: foo',
            '%else',
            '#!BuildRequires: bar',
            '%endif',
        ]
        for line in lines:
            minimal_preamble.add(line)
        assert minimal_preamble.paragraph.flatten_output() == lines

    def test_tail_macro_keeps_arguments(self, preamble: RpmPreamble) -> None:
        """Test that a tail macro keeps its arguments instead of only the macro name."""
        preamble.add('%python_subpackages -a foo')
        assert [str(item) for item in preamble.paragraph.items['tail']] == [
            '%python_subpackages -a foo'
        ]

    def test_tail_macro_keeps_trailing_comment(self, preamble: RpmPreamble) -> None:
        """Test that a tail macro keeps its trailing comment instead of dropping it."""
        preamble.add('%python_subpackages # keep me')
        assert [str(item) for item in preamble.paragraph.items['tail']] == [
            '%python_subpackages # keep me'
        ]

    def test_requires_eq_unclosed_keeps_version(self, preamble: RpmPreamble) -> None:
        """Test that an unclosed requires_eq wrapper does not eat the last version character."""
        preamble.add('%{?requires_eq: %requires_eq foo = 1.0')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = 1.0'
        ]

    def test_requires_ge_unclosed_keeps_version(self, preamble: RpmPreamble) -> None:
        """Test that an unclosed requires_ge wrapper does not eat the last version character."""
        preamble.add('%{?requires_ge: %requires_ge foo >= 1.0')
        assert [str(item) for item in preamble.paragraph.items['requires_ge']] == [
            '%requires_ge    foo >= 1.0'
        ]

    def test_requires_eq_closed_strips_brace(self, preamble: RpmPreamble) -> None:
        """Test that a closed requires_eq wrapper still loses its closing brace."""
        preamble.add('%{?requires_eq: %requires_eq foo = 1.0}')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = 1.0'
        ]

    def test_requires_eq_closed_with_trailing_comment(self, preamble: RpmPreamble) -> None:
        """Test that a closed requires_eq wrapper with a trailing comment still loses its brace."""
        preamble.add('%{?requires_eq: %requires_eq foo = 1.0} # note')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = 1.0 # note'
        ]

    def test_requires_ge_closed_with_comment_brace(self, preamble: RpmPreamble) -> None:
        """Test that a brace in a trailing comment does not hide a closed requires_ge wrapper."""
        preamble.add('%{?requires_ge: %requires_ge foo >= 1.0} # {')
        assert [str(item) for item in preamble.paragraph.items['requires_ge']] == [
            '%requires_ge    foo >= 1.0 # {'
        ]

    def test_requires_eq_unclosed_with_trailing_comment(self, preamble: RpmPreamble) -> None:
        """Test that an unclosed requires_eq wrapper with a trailing comment keeps its version."""
        preamble.add('%{?requires_eq: %requires_eq foo = 1.0 # note')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = 1.0 # note'
        ]

    def test_requires_eq_closed_macro_with_trailing_comment(self, preamble: RpmPreamble) -> None:
        """Test that a closed wrapper ending in a macro strips only the wrapper brace with a comment."""
        preamble.add('%{?requires_eq: %requires_eq foo = %{version}} # note')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = %{version} # note'
        ]

    def test_requires_eq_unclosed_macro_value(self, preamble: RpmPreamble) -> None:
        """Test that an unclosed wrapper ending in a macro keeps the macro brace."""
        preamble.add('%{?requires_eq: %requires_eq foo = %{version}')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = %{version}'
        ]

    def test_requires_eq_closed_macro_value(self, preamble: RpmPreamble) -> None:
        """Test that a closed wrapper ending in a macro strips only the wrapper brace."""
        preamble.add('%{?requires_eq: %requires_eq foo = %{version}}')
        assert [str(item) for item in preamble.paragraph.items['requires_eq']] == [
            '%requires_eq    foo = %{version}'
        ]

    def test_requires_pwdutils_versioned(self, preamble: RpmPreamble) -> None:
        """Test that pwdutils with a version relation is replaced by shadow too."""
        preamble.add('Requires: pwdutils >= 1.0')
        assert [str(item) for item in preamble.paragraph.items['requires']] == [
            'Requires:       shadow >= 1.0'
        ]

    def test_requires_pwdutils_only_exact_name(self, preamble: RpmPreamble) -> None:
        """Test that only a dependency named pwdutils becomes shadow."""
        preamble.add('Requires: bundled(pwdutils)')
        preamble.add('Requires: foo = pwdutils')
        preamble.add('Requires: /usr/bin/pwdutils')
        preamble.add('Requires: pwdutils-util')
        preamble.add('Requires: %{pwdutils}')
        preamble.add('Requires: pwdutils # keep me')
        assert [str(item) for item in preamble.paragraph.items['requires']] == [
            'Requires:       bundled(pwdutils)',
            'Requires:       foo = pwdutils',
            'Requires:       %{_bindir}/pwdutils',
            'Requires:       pwdutils-util',
            'Requires:       %{pwdutils}',
            'Requires:       shadow # keep me',
        ]

    def test_requires_phase_pwdutils_only_exact_name(self, preamble: RpmPreamble) -> None:
        """Test that a phased Requires renames only a pwdutils token."""
        preamble.add('Requires(post): bundled(pwdutils) pwdutils')
        assert [str(item) for item in preamble.paragraph.items['requires_phase']] == [
            'Requires(post): bundled(pwdutils)',
            'Requires(post): shadow',
        ]

    def test_bogus_if_word_is_not_a_condition(self, preamble: RpmPreamble) -> None:
        """Test that a bogus %if<word> line does not open a conditional block."""
        preamble.add('%iffy bar')
        assert not preamble.condition
        preamble.add('%ifdef foo')
        assert not preamble.condition

    def test_bogus_if_word_does_not_reorder(self, preamble: RpmPreamble) -> None:
        """Test that a bogus %if<word> block does not hoist following lines above it."""
        for line in ['%iffy bar', 'BuildRequires: zzz', '%endif', 'BuildRequires: aaa']:
            preamble.add(line)
        assert preamble.paragraph.flatten_output() == [
            'BuildRequires:  aaa',
            'BuildRequires:  zzz',
            '%iffy bar',
            '%endif',
        ]

    def test_group_fixme_on_first_line(self, preamble: RpmPreamble) -> None:
        """Test that an invalid Group on the first preamble line gets a FIXME."""
        preamble.add('Group: Bogus/Group')
        assert preamble.paragraph.items['group'] == [
            [
                '# FIXME: use correct group or remove it,'
                ' see "https://en.opensuse.org/openSUSE:Package_group_guidelines"',
                'Group:          Bogus/Group',
            ]
        ]

    def test_group_fixme_after_name(self, preamble: RpmPreamble) -> None:
        """Test that an invalid Group after another tag gets a FIXME."""
        preamble.add('Name: test')
        preamble.add('Group: Bogus/Group')
        assert preamble.paragraph.items['group'] == [
            [
                '# FIXME: use correct group or remove it,'
                ' see "https://en.opensuse.org/openSUSE:Package_group_guidelines"',
                'Group:          Bogus/Group',
            ]
        ]

    def test_group_fixme_not_duplicated(self, preamble: RpmPreamble) -> None:
        """Test that a FIXME already above an invalid Group is not added again."""
        preamble.add(
            '# FIXME: use correct group or remove it,'
            ' see "https://en.opensuse.org/openSUSE:Package_group_guidelines"'
        )
        preamble.add('Group: Bogus/Group')
        assert preamble.paragraph.items['group'] == [
            [
                '# FIXME: use correct group or remove it,'
                ' see "https://en.opensuse.org/openSUSE:Package_group_guidelines"',
                'Group:          Bogus/Group',
            ]
        ]

    def test_group_valid_no_fixme(self, preamble: RpmPreamble) -> None:
        """Test that a valid Group gets no FIXME."""
        preamble.add('Group: System/Libraries')
        assert preamble.paragraph.items['group'] == ['Group:          System/Libraries']

    def test_dep_pragma_entries(self, preamble: RpmPreamble) -> None:
        """Test that a dep pragma value splits into entries and marks the qualified ones."""
        split = preamble._split_dep_pragma_entries
        assert split('foo bar >= 1.0') == [('foo', False), ('bar >= 1.0', False)]
        assert split('foo [x86_64], bar') == [('foo [x86_64]', True), ('bar', False)]
        assert split('foo >= 1.0 [home:proj]') == [('foo >= 1.0 [home:proj]', True)]
        assert split('%{base_name}-bootstrap') == [('%{base_name}-bootstrap', False)]
        # rich dependencies and empty values do not split into plain entries
        assert split('(foo or bar)') is None
        assert split('') is None
        # a qualifier cannot lead the entries, and only spaces, tabs and
        # commas separate them: anything else keeps the value unsplit
        assert split('[i586] foo') is None
        assert split('foo\rbar') is None
        assert split('foo\r') is None

    def test_dep_pragma_normalization(self, preamble: RpmPreamble) -> None:
        """Test that dep pragmas convert to the plain tags and qualified entries stay pragmas."""
        preamble.add('#!BuildRequires: foo [x86_64] bar >= 1.0')
        preamble.add('#!BuildConflicts: oldthing')
        preamble.add('#!BuildRequires: (foo or bar)')
        preamble.add('#!BuildRequires: [i586] foo')
        items = preamble.paragraph.items
        assert [str(item) for item in items['buildrequires']] == ['BuildRequires:  bar >= 1.0']
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: foo [x86_64]',
            '#!BuildRequires: (foo or bar)',
            '#!BuildRequires: [i586] foo',
        ]
        assert [str(item) for item in items['buildconflicts']] == ['BuildConflicts: oldthing']
        assert items['buildconflicts_pragma'] == []

    def test_dep_pragma_conditional_entries(self, preamble: RpmPreamble) -> None:
        """Test that entries with conditional macros stay pragmas while plain entries convert."""
        preamble.add('#!BuildRequires: %{?with_x:condpkg}')
        preamble.add('#!BuildRequires: %{!?with_x:condpkg}')
        preamble.add('#!BuildRequires: plainpkg %{?with_y:otherpkg}')
        preamble.add('#!BuildConflicts: %{?with_x:oldpkg}')
        items = preamble.paragraph.items
        assert [str(item) for item in items['buildrequires']] == ['BuildRequires:  plainpkg']
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: %{?with_x:condpkg}',
            '#!BuildRequires: %{!?with_x:condpkg}',
            '#!BuildRequires: %{?with_y:otherpkg}',
        ]
        assert items['buildconflicts'] == []
        assert [str(item) for item in items['buildconflicts_pragma']] == [
            '#!BuildConflicts: %{?with_x:oldpkg}'
        ]

    def test_dep_pragma_unbraced_conditional_entries(self, preamble: RpmPreamble) -> None:
        """Test that entries with unbraced conditional macros stay pragmas."""
        preamble.add('#!BuildRequires: %?foo')
        preamble.add('#!BuildRequires: %!?foo')
        preamble.add('#!BuildRequires: plainpkg %?bar')
        preamble.add('#!BuildConflicts: %?oldpkg')
        items = preamble.paragraph.items
        assert [str(item) for item in items['buildrequires']] == ['BuildRequires:  plainpkg']
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: %?foo',
            '#!BuildRequires: %!?foo',
            '#!BuildRequires: %?bar',
        ]
        assert items['buildconflicts'] == []
        assert [str(item) for item in items['buildconflicts_pragma']] == [
            '#!BuildConflicts: %?oldpkg'
        ]

    def test_dep_pragma_comment_on_one_split_line(self, preamble: RpmPreamble) -> None:
        """Test that a trailing comment is attached once on a plain+qualified split."""
        preamble.add('#!BuildConflicts: mixold mixq [i586] # legacy combo')
        preamble.add('#!BuildRequires: plainpkg %?bar # needed sometimes')
        items = preamble.paragraph.items
        # the comment stays with the qualified pragma: a converted plain
        # entry may be dropped as a duplicate, and the comment with it
        assert [str(item) for item in items['buildconflicts']] == ['BuildConflicts: mixold']
        assert [str(item) for item in items['buildconflicts_pragma']] == [
            '#!BuildConflicts: mixq [i586] # legacy combo'
        ]
        assert [str(item) for item in items['buildrequires']] == ['BuildRequires:  plainpkg']
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: %?bar # needed sometimes'
        ]

    def test_dep_pragma_comment_survives_duplicate_plain(self, preamble: RpmPreamble) -> None:
        """Test that a split pragma comment stays on the surviving qualified entry."""
        preamble.add('BuildRequires: foo')
        preamble.add('#!BuildRequires: foo bar [x86_64] # explanation')
        assert preamble.paragraph.flatten_output() == [
            'BuildRequires:  foo',
            '#!BuildRequires: bar [x86_64] # explanation',
        ]

    def test_dep_pragma_comment_stays_when_no_plain_line(self, preamble: RpmPreamble) -> None:
        """Test that a trailing comment stays on the pragma line when nothing converts."""
        preamble.add('#!BuildRequires: onlyq [x86_64] # keep this')
        preamble.add('#!BuildRequires: plainonly # plain note')
        items = preamble.paragraph.items
        assert [str(item) for item in items['buildrequires']] == [
            'BuildRequires:  plainonly # plain note'
        ]
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: onlyq [x86_64] # keep this'
        ]

    def test_dep_pragma_malformed_entries(self, preamble: RpmPreamble) -> None:
        """Test that malformed dep pragma values do not split into tags rpm rejects."""
        split = preamble._split_dep_pragma_entries
        # a version relation after a qualifier is not an entry of its own:
        # brackets and operators cannot start a token
        assert split('foo [x86_64] >= 1.0') is None
        # a bracket glued to the name is the entry's qualifier
        assert split('nospace[x86_64]') == [('nospace[x86_64]', True)]
        # only the operators the dependency parser accepts split an
        # entry; the rest keep the value a pragma instead of becoming
        # a tag carrying an operator rpm rejects (<> and >> pass
        # through verbatim, so they would be emitted as-is)
        assert split('foo <> 1.0') is None
        assert split('foo >> 1.0') is None
        assert split('foo << 1.0') is None
        assert split('foo === 1.0') is None
        assert split('foo => 1.0') == [('foo => 1.0', False)]
        assert split('foo =< 1.0') == [('foo =< 1.0', False)]
        assert split('foo == 1.0') == [('foo == 1.0', False)]
        preamble.add('#!BuildRequires: foo [x86_64] >= 1.0')
        preamble.add('#!BuildRequires: nospace[x86_64]')
        preamble.add('#!BuildRequires: foo <> 1.0')
        items = preamble.paragraph.items
        assert items['buildrequires'] == []
        assert [str(item) for item in items['buildrequires_pragma']] == [
            '#!BuildRequires: foo [x86_64] >= 1.0',
            '#!BuildRequires: nospace[x86_64]',
            '#!BuildRequires: foo <> 1.0',
        ]

    def test_pragma_values_kept_whole_in_minimal_mode(
        self, preamble: RpmPreamble, minimal_preamble: RpmPreamble
    ) -> None:
        """Test that a minimal run keeps pragma values whole while a full run splits them."""
        fix = minimal_preamble._fix_list_of_packages
        assert fix('foo >= 1.0 bar', 'buildrequires_pragma') == ['foo >= 1.0 bar']
        assert fix('libacl-devel pkg-config', 'buildconflicts_pragma') == [
            'libacl-devel pkg-config'
        ]
        assert fix('zeta alpha beta gamma', 'buildignores') == ['zeta alpha beta gamma']
        # a qualified value stays whole in both modes, so the gate changes nothing there
        assert fix('qualified [i586] other', 'buildrequires_pragma') == ['qualified [i586] other']
        full = preamble._fix_list_of_packages
        assert full('qualified [i586] other', 'buildrequires_pragma') == ['qualified [i586] other']
        tokens = full('foo >= 1.0 bar', 'buildrequires_pragma')
        assert token_triples(tokens) == [
            ('foo', '>=', '1.0'),
            ('bar', None, None),
        ]
        tokens = full('zeta alpha beta gamma', 'buildignores')
        assert token_names(tokens) == ['zeta', 'alpha', 'beta', 'gamma']

    def test_tex_converts_only_single_file_mappings(self) -> None:
        """Test that --tex expands just 1:1 mappings and keeps multi-file bundles (gh#539)."""
        # a 1:1 mapping expands to its tex() form
        token = RpmRequiresToken('texlive-abstyles', None, None)
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'tex', {'texlive-abstyles': 'apreambl.tex'}, single_only=True
        )
        assert isinstance(converted, list)
        assert token_names(converted) == ['tex(apreambl.tex)']
        # a multi-file bundle keeps its package-name form
        token = RpmRequiresToken('texlive-2up', None, None)
        assert (
            RpmPreamble._pkgname_to_brackety(
                token, 'tex', {'texlive-2up': '2up.sty 2up.tex'}, single_only=True
            )
            is token
        )
        # a versioned multi-file bundle keeps its relation too
        token = RpmRequiresToken('texlive-2up', '>=', '2023')
        kept = RpmPreamble._pkgname_to_brackety(
            token, 'tex', {'texlive-2up': '2up.sty 2up.tex'}, single_only=True
        )
        assert isinstance(kept, RpmRequiresToken)
        assert token_triples([kept]) == [('texlive-2up', '>=', '2023')]
        # a package whose rows share no file loads no mapping and stays put
        token = RpmRequiresToken('texlive-litetable', None, None)
        assert (
            RpmPreamble._pkgname_to_brackety(token, 'tex', read_tex_changes(), single_only=True)
            is token
        )
        # without the single-only guard a multi-file mapping still
        # expands, so the other brackety conversions keep their behaviour
        token = RpmRequiresToken('texlive-2up', None, None)
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'tex', {'texlive-2up': '2up.sty 2up.tex'}
        )
        assert isinstance(converted, list)
        assert token_names(converted) == ['tex(2up.sty)', 'tex(2up.tex)']

    def test_pkgconfig_versions_only_principal_pc(self) -> None:
        """Test that a versioned --pkgconfig conversion constrains just the principal .pc (gh#560)."""
        # libxslt-devel >= 1.1.9: libexslt versions on its own 0.8.x
        # scheme, so only pkgconfig(libxslt) keeps the constraint
        token = RpmRequiresToken('libxslt-devel', '>=', '1.1.9')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libxslt-devel': 'libexslt libxslt'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(libexslt)', None, None),
            ('pkgconfig(libxslt)', '>=', '1.1.9'),
        ]
        # the stem match is case-insensitive: Catch2-devel constrains
        # pkgconfig(catch2) only, not pkgconfig(catch2-with-main)
        token = RpmRequiresToken('Catch2-devel', '>=', '3.0')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'Catch2-devel': 'catch2 catch2-with-main'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(catch2)', '>=', '3.0'),
            ('pkgconfig(catch2-with-main)', None, None),
        ]
        # an unversioned conversion stays unversioned everywhere
        token = RpmRequiresToken('libxslt-devel')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libxslt-devel': 'libexslt libxslt'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(libexslt)', None, None),
            ('pkgconfig(libxslt)', None, None),
        ]
        # a single-file mapping keeps its constraint
        token = RpmRequiresToken('tcl-devel', '>=', '8.5')
        converted = RpmPreamble._pkgname_to_brackety(token, 'pkgconfig', {'tcl-devel': 'tcl'})
        assert isinstance(converted, list)
        assert token_triples(converted) == [('pkgconfig(tcl)', '>=', '8.5')]
        # no entry matches the package stem: the constraint stays on
        # every entry, as before (those libraries share the package version)
        token = RpmRequiresToken('389-ds-devel', '>=', '3.0')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'389-ds-devel': 'dirsrv svrcore'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(dirsrv)', '>=', '3.0'),
            ('pkgconfig(svrcore)', '>=', '3.0'),
        ]
        # the constraint operator does not matter: = and <= constrain
        # the principal only, too
        token = RpmRequiresToken('libxslt-devel', '=', '1.1.9')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libxslt-devel': 'libexslt libxslt'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(libexslt)', None, None),
            ('pkgconfig(libxslt)', '=', '1.1.9'),
        ]
        token = RpmRequiresToken('libxslt-devel', '<=', '1.1.9')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libxslt-devel': 'libexslt libxslt'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(libexslt)', None, None),
            ('pkgconfig(libxslt)', '<=', '1.1.9'),
        ]
        # libjpeg8-devel versions on the libjpeg API version (8.x)
        # while its .pc files report the libjpeg-turbo release (3.x):
        # no pkgconfig() form can express the constraint, so it is
        # dropped rather than emitted unsatisfiable (gh#560)
        token = RpmRequiresToken('libjpeg8-devel', '>=', '8.3.2')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libjpeg8-devel': 'libjpeg libturbojpeg'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [
            ('pkgconfig(libjpeg)', None, None),
            ('pkgconfig(libturbojpeg)', None, None),
        ]
        # same for the libjpeg62 compat package (single entry)
        token = RpmRequiresToken('libjpeg62-devel', '>=', '62.1.0')
        converted = RpmPreamble._pkgname_to_brackety(
            token, 'pkgconfig', {'libjpeg62-devel': 'libjpeg'}
        )
        assert isinstance(converted, list)
        assert token_triples(converted) == [('pkgconfig(libjpeg)', None, None)]

    def test_tex_fix_list_keeps_multifile_bundles(self, preamble: RpmPreamble) -> None:
        """Test that a full --tex run keeps multi-file bundles and expands 1:1 mappings."""
        options = dict(preamble.options)
        options['tex'] = True
        tex_preamble = RpmPreamble(RpmSpecCleaner(options).options)
        tokens = tex_preamble._fix_list_of_packages('texlive-2up texlive-abstyles', 'buildrequires')
        assert token_names(tokens) == ['texlive-2up', 'tex(apreambl.tex)']

    def test_empty_macros_with_arg(self, preamble: RpmPreamble) -> None:
        """Test that an empty macro set parses an invocation as separate dependencies."""
        options = dict(preamble.options)
        options['macros_with_arg'] = []
        empty = RpmPreamble(options)
        # without a known macro the parser cannot tell the braced form is
        # an invocation, so it and its argument stay separate dependencies
        tokens = empty._fix_list_of_packages('%{python_module} devel', 'buildrequires')
        assert token_names(tokens) == ['%{python_module}', 'devel']
        # with the macro known the parser recognises the invocation in
        # the braced spelling as written, no unbracing needed
        tokens = preamble._fix_list_of_packages('%{python_module} devel', 'buildrequires')
        assert token_names(tokens) == ['%{python_module} devel']
        # a version relation after a braced use is a relation, not an
        # argument of the macro (gh#500)
        tokens = preamble._fix_list_of_packages('%{typelib} = %{version}', 'requires')
        assert token_triples(tokens) == [
            ('%{typelib}', '=', '%{version}'),
        ]
        # a braced use that closes the value captures nothing and
        # unbraces like any other macro name
        tokens = preamble._fix_list_of_packages('foo >= %{pkg_version}', 'requires')
        assert token_triples(tokens) == [
            ('foo', '>=', '%pkg_version'),
        ]
        # plain values parse the same with and without the macro set
        for section in (preamble, empty):
            tokens = section._fix_list_of_packages('foo >= 1.0 bar', 'buildrequires')
            assert token_triples(tokens) == [
                ('foo', '>=', '1.0'),
                ('bar', None, None),
            ]

    def test_glued_macro_with_arg(self, preamble: RpmPreamble) -> None:
        """Test that a use glued to a word character keeps its braces."""
        # unbraced, the suffix would merge into the macro name and rpm
        # would read a different macro, so the braced form stays
        for line in ('%{pkg_version}foo', '%{typelib}foo'):
            tokens = preamble._fix_list_of_packages(line, 'requires')
            assert token_triples(tokens) == [
                (line, None, None),
            ]
        # a relation behind a glued use is still the dependency's own
        tokens = preamble._fix_list_of_packages('%{typelib}foo >= 1.0', 'requires')
        assert token_triples(tokens) == [
            ('%{typelib}foo', '>=', '1.0'),
        ]
        tokens = preamble._fix_list_of_packages('foo >= %{pkg_version}foo', 'requires')
        assert token_triples(tokens) == [
            ('foo', '>=', '%{pkg_version}foo'),
        ]
        # each glued use in a list keeps its braces
        tokens = preamble._fix_list_of_packages('%{typelib}foo, bar', 'requires')
        assert token_triples(tokens) == [
            ('%{typelib}foo', None, None),
            ('bar', None, None),
        ]
        # a delimiter behind the use ends the macro name in rpm too, so
        # those uses restore to the unbraced form as before
        for line, name in (
            ('%{pkg_version}-1', '%pkg_version-1'),
            ('%{pkg_version}.1', '%pkg_version.1'),
            ('%{pkg_version}/foo', '%pkg_version/foo'),
            ('%{pkg_version}', '%pkg_version'),
        ):
            tokens = preamble._fix_list_of_packages(line, 'requires')
            assert token_triples(tokens) == [
                (name, None, None),
            ]
        tokens = preamble._fix_list_of_packages('%{pkg_version}, foo', 'requires')
        assert token_triples(tokens) == [
            ('%pkg_version', None, None),
            ('foo', None, None),
        ]

    @pytest.mark.parametrize(
        ('lines', 'expected'),
        [
            # a bare fragment joins, with a space when neither side has one
            (
                ['BuildRequires: foo\\', 'bar'],
                ['BuildRequires:  bar', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', 'bar'],
                ['BuildRequires:  bar', 'BuildRequires:  foo'],
            ),
            # a fragment ending in a backslash continues again
            (
                ['BuildRequires: foo \\', 'bar \\', 'baz'],
                ['BuildRequires:  bar', 'BuildRequires:  baz', 'BuildRequires:  foo'],
            ),
            # a path in the fragment belongs to the BuildRequires and stays literal (gh#519)
            (
                ['BuildRequires: foo \\', '    /usr/bin/bar'],
                ['BuildRequires:  /usr/bin/bar', 'BuildRequires:  foo'],
            ),
            # a path in a dep pragma fragment belongs to the BuildRequires too (gh#519)
            (
                ['#!BuildRequires: foo \\', '    /usr/bin/bar'],
                ['BuildRequires:  /usr/bin/bar', 'BuildRequires:  foo'],
            ),
            # a BuildConflicts fragment is not a BuildRequires and still macroises
            (
                ['#!BuildConflicts: foo \\', '    /usr/bin/bar'],
                ['BuildConflicts: %{_bindir}/bar', 'BuildConflicts: foo'],
            ),
            # a path in a conditional BuildRequires fragment stays literal (gh#519):
            # the conditional dep line continues like a plain tag, so the
            # fragment joins the one-liner instead of being cleaned alone
            (
                ['%{?with_foo:BuildRequires: foo \\', '    /usr/bin/bar}'],
                ['%{?with_foo:BuildRequires: foo /usr/bin/bar}'],
            ),
            (
                ['%{?with_foo:BuildRequires: foo \\', '    bar}'],
                ['%{?with_foo:BuildRequires: foo bar}'],
            ),
            (
                ['%{!?with_foo:BuildRequires: foo \\', '    /usr/bin/bar}'],
                ['%{!?with_foo:BuildRequires: foo /usr/bin/bar}'],
            ),
            # a path in a conditional dep pragma fragment stays literal too (gh#519)
            (
                ['%{?with_foo:#!BuildRequires: foo \\', '    /usr/bin/bar}'],
                ['%{?with_foo:#!BuildRequires: foo /usr/bin/bar}'],
            ),
            # a conditional BuildConflicts fragment joins but still macroises
            (
                ['%{?with_foo:#!BuildConflicts: foo \\', '    /usr/bin/bar}'],
                ['%{?with_foo:#!BuildConflicts: foo %{_bindir}/bar}'],
            ),
            # a conditional Requires fragment joins but still macroises
            (
                ['%{?with_foo:Requires: foo \\', '    /usr/bin/bar}'],
                ['%{?with_foo:Requires: foo %{_bindir}/bar}'],
            ),
            # a comment-only line keeps the continuation open; its comment is carried
            (
                ['BuildRequires: foo \\', '# note', 'bar'],
                ['BuildRequires:  bar # note', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '# n1', '# n2', 'bar'],
                ['BuildRequires:  bar # n1 # n2', 'BuildRequires:  foo'],
            ),
            # a comment-only line before a break flushes with the comment attached
            (
                ['BuildRequires: foo \\', '# note', 'Requires: bar'],
                ['BuildRequires:  foo # note', 'Requires:       bar'],
            ),
            # a comment-only line at the end flushes with the comment attached
            (['BuildRequires: foo \\', '# note'], ['BuildRequires:  foo # note']),
            # a plain one-line conditional is a macro fragment, so it joins
            (
                ['BuildRequires: foo \\', '%{?foo:bar}'],
                ['BuildRequires:  %{?foo:bar}', 'BuildRequires:  foo'],
            ),
            # a one-line conditional carrying a dependency breaks instead
            (
                ['BuildRequires: foo \\', '%{?with_bar:Requires: baz}'],
                ['BuildRequires:  foo', '%{?with_bar:Requires: baz}'],
            ),
            (
                ['BuildRequires: foo \\', '%{!?with_bar:BuildRequires: baz}'],
                ['BuildRequires:  foo', '%{!?with_bar:BuildRequires: baz}'],
            ),
            # a one-line conditional wrapping a define breaks instead
            (
                ['BuildRequires: foo \\', '%{?with_bar:%define qux 1}'],
                ['%{?with_bar:%define qux 1}', 'BuildRequires:  foo'],
            ),
            # a dep pragma continues like a plain tag
            (
                ['#!BuildRequires: foo \\', 'bar'],
                ['BuildRequires:  bar', 'BuildRequires:  foo'],
            ),
            (
                ['#!BuildRequires: foo \\ # c1', 'bar'],
                ['BuildRequires:  bar # c1', 'BuildRequires:  foo'],
            ),
            # a %dnl inside a # comment is comment text, not the comment start
            (
                ['BuildRequires: foo \\ # use %dnl here', 'bar'],
                ['BuildRequires:  bar # use %dnl here', 'BuildRequires:  foo'],
            ),
            # carried and trailing comments keep their original order
            (
                ['BuildRequires: foo \\ # c1', 'bar # c2'],
                ['BuildRequires:  bar # c1 # c2', 'BuildRequires:  foo'],
            ),
            # a trailing comment on the first line stays with the joined line
            (
                ['BuildRequires: foo \\ # comment', 'bar'],
                ['BuildRequires:  bar # comment', 'BuildRequires:  foo'],
            ),
            # a backslash inside a trailing comment is comment text, not a continuation
            (
                ['BuildRequires: foo # comment \\', 'bar'],
                ['BuildRequires:  foo # comment \\', 'bar'],
            ),
            # a new tag, define or conditional breaks the continuation
            (
                ['BuildRequires: foo \\', 'Requires: bar'],
                ['BuildRequires:  foo', 'Requires:       bar'],
            ),
            # a break line after a continued BuildRequires is not the
            # fragment: its own path macroises as usual (gh#519)
            (
                ['BuildRequires: foo \\', 'Requires: /usr/bin/bar'],
                ['BuildRequires:  foo', 'Requires:       %{_bindir}/bar'],
            ),
            (
                ['BuildRequires: foo \\', '%{?with_bar:Requires: /usr/bin/baz}'],
                ['BuildRequires:  foo', '%{?with_bar:Requires: %{_bindir}/baz}'],
            ),
            # a new BuildRequires break line is a path BuildRequires itself
            # and stays literal (gh#519)
            (
                ['BuildRequires: foo \\', 'BuildRequires: /usr/bin/bar'],
                ['BuildRequires:  /usr/bin/bar', 'BuildRequires:  foo'],
            ),
            # a define break line macroises its path as usual (gh#519)
            (
                ['BuildRequires: foo \\', '%define myfoo /usr/bin/bar'],
                ['%define myfoo %{_bindir}/bar', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '%define myfoo bar'],
                ['%define myfoo bar', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '%global myfoo bar'],
                ['%global myfoo bar', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '%bcond_with foo'],
                ['%bcond_with foo', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', 'Name: test'],
                ['Name:           test', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '%if 0', 'BuildRequires: baz', '%endif'],
                ['BuildRequires:  foo', '%if 0', 'BuildRequires:  baz', '%endif'],
            ),
            (
                ['BuildRequires: foo \\', '%endif'],
                ['BuildRequires:  foo', '%endif'],
            ),
            (
                ['BuildRequires: foo \\', '# MANUAL END'],
                ['BuildRequires:  foo', '# MANUAL END'],
            ),
            (
                ['# MANUAL BEGIN', 'BuildRequires: foo \\', '# MANUAL END'],
                ['# MANUAL BEGIN', 'BuildRequires:  foo', '# MANUAL END'],
            ),
            (
                ['%{?with_foo:', 'BuildRequires: bar \\', '}', 'BuildRequires: after'],
                ['BuildRequires:  after', '%{?with_foo:', 'BuildRequires:  bar', '}'],
            ),
            (
                ['BuildRequires: foo \\', '%{?with_foo:', 'BuildRequires: bar', '}'],
                ['BuildRequires:  foo', '%{?with_foo:', 'BuildRequires:  bar', '}'],
            ),
            # preamble macros break the continuation
            (
                ['BuildRequires: foo \\', '%python_subpackages'],
                ['BuildRequires:  foo', '%python_subpackages'],
            ),
            (
                ['BuildRequires: foo \\', '%lang_package'],
                ['BuildRequires:  foo', '%lang_package'],
            ),
            (
                ['BuildRequires: foo \\', '%sle15_python_module_pythons'],
                ['%{sle15_python_module_pythons}', 'BuildRequires:  foo'],
            ),
            (
                ['BuildRequires: foo \\', '%requires_eq libfoo libbar'],
                ['BuildRequires:  foo', '%requires_eq    libbar', '%requires_eq    libfoo'],
            ),
            # an open continuation at the end flushes
            (['BuildRequires: foo \\'], ['BuildRequires:  foo']),
        ],
        ids=[
            'adjacent-join',
            'spaced-join',
            'multi-line-join',
            'path-fragment-kept',
            'pragma-path-fragment-kept',
            'pragma-buildconflicts-fragment-macroised',
            'onelinecond-path-fragment-kept',
            'onelinecond-plain-fragment-kept',
            'onelinecond-negated-path-fragment-kept',
            'onelinecond-pragma-path-fragment-kept',
            'onelinecond-pragma-buildconflicts-fragment-macroised',
            'onelinecond-requires-fragment-macroised',
            'comment-only-keeps-open',
            'two-comments-kept-in-order',
            'comment-only-then-break',
            'comment-only-then-eof',
            'plain-onelinecond-joins',
            'onelinecond-dep-breaks',
            'onelinecond-negated-breaks',
            'onelinecond-define-breaks',
            'pragma-continues',
            'pragma-comment',
            'hash-before-dnl',
            'comment-order',
            'comment-join',
            'backslash-in-comment',
            'requires-breaks',
            'requires-path-break-macroises',
            'onelinecond-requires-path-break-macroises',
            'buildrequires-path-break-kept',
            'define-path-break-macroises',
            'define-breaks',
            'global-breaks',
            'bcond-breaks',
            'name-breaks',
            'if-breaks',
            'endif-breaks',
            'codeblock-end-flushes',
            'codeblock-end-inside',
            'closer-flushes',
            'multilinecond-breaks',
            'python-subpackages-breaks',
            'lang-package-breaks',
            'head-macro-breaks',
            'requires-eq-breaks',
            'open-at-eof-flushes',
        ],
    )
    def test_dep_continuation(
        self, preamble: RpmPreamble, lines: list[str], expected: list[str]
    ) -> None:
        """Test the backslash-continued dependency join/flush matrix."""
        for line in lines:
            preamble.add(line)
        preamble._flush_dep_continuation()
        assert [str(item) for item in preamble.paragraph.flatten_output()] == expected

    # A macro inside a Patch:/Source: filename (gh#537): the flag is a
    # FIXME comment above the line, in full mode only.
    PATCH_FIXME = (
        '# FIXME: do not use a macro in the Patch: filename;'
        ' the file on disk must be renamed when the macro value changes'
    )
    SOURCE_FIXME = (
        '# FIXME: do not use a macro in the Source: filename;'
        ' the file on disk must be renamed when the macro value changes'
    )

    @staticmethod
    def _flatten(preamble: RpmPreamble, lines: list[str]) -> list[str]:
        for line in lines:
            preamble.add(line)
        return [str(item) for item in preamble.paragraph.flatten_output()]

    def test_macro_in_patch_source_filename_flagged(self, preamble: RpmPreamble) -> None:
        """Test that a macro in a Patch:/Source: filename is flagged in full mode."""
        lines = [
            'Patch1:         plain.patch',
            'Patch0:         fix-%{version}.patch',
            'Patch:          unnumbered-%{version}.patch',
            'Source1:        plain.tar.gz',
            'Source0:        %{name}-%{version}.tar.gz',
            'Source2:        https://example.org/%{name}-%{version}.tar.gz',
            'Source3:        https://example.org/%{name}/%{version}/file.tar.gz',
        ]
        assert self._flatten(preamble, lines) == [
            self.SOURCE_FIXME,
            'Source0:        %{name}-%{version}.tar.gz',
            'Source1:        plain.tar.gz',
            'Source2:        https://example.org/%{name}-%{version}.tar.gz',
            'Source3:        https://example.org/%{name}/%{version}/file.tar.gz',
            self.PATCH_FIXME,
            'Patch0:         fix-%{version}.patch',
            'Patch1:         plain.patch',
            self.PATCH_FIXME,
            'Patch:          unnumbered-%{version}.patch',
        ]

    def test_macro_in_patch_source_filename_boundaries(self, preamble: RpmPreamble) -> None:
        """Test the filename boundary: bare macros fire, escapes and comments stay quiet."""
        lines = [
            'Patch0:         fix-%version.patch',
            'Patch1:         100%%-coverage.patch',
            'Source0:        https://example.org/foo.tar.gz # uses %{version} here',
            'Source1:        %{name}-%{version}.tar.gz',
            'Source2:        %sbt_ivy_artifact process',
        ]
        assert self._flatten(preamble, lines) == [
            'Source0:        https://example.org/foo.tar.gz # uses %{version} here',
            self.SOURCE_FIXME,
            'Source1:        %{name}-%{version}.tar.gz',
            'Source2:        %{sbt_ivy_artifact} process',
            self.PATCH_FIXME,
            # the brace-the-macros pass runs before the handler, so the
            # bare macro reaches the flag already braced
            'Patch0:         fix-%{version}.patch',
            'Patch1:         100%%-coverage.patch',
        ]

    def test_macro_in_patch_source_filename_directory_and_url_macro(
        self, preamble: RpmPreamble
    ) -> None:
        """Test the directory macro flag, the %{url} and %url quiet, and Patch args quiet."""
        lines = [
            'Patch0:         patches/%{version}/fix.patch',
            'Patch1:         %sbt_ivy_artifact process',
            'Source0:        subdir/%{version}/file.tar.gz',
            'Source1:        %{url}/archive/%{version}.tar.gz',
            'Source2:        %url/archive/%{version}.tar.gz',
        ]
        assert self._flatten(preamble, lines) == [
            self.SOURCE_FIXME,
            'Source0:        subdir/%{version}/file.tar.gz',
            'Source1:        %{url}/archive/%{version}.tar.gz',
            'Source2:        %{url}/archive/%{version}.tar.gz',
            self.PATCH_FIXME,
            'Patch0:         patches/%{version}/fix.patch',
            'Patch1:         %{sbt_ivy_artifact}',
        ]

    def test_macro_in_patch_source_filename_fixme_dedup(self, preamble: RpmPreamble) -> None:
        """Test that only the exact FIXME above a line suppresses its flag."""
        lines = [
            '# FIXME: check the URL by hand',
            'Source0:        %{name}-%{version}.tar.gz',
            self.SOURCE_FIXME,
            '# kept note',
            'Source1:        other-%{version}.tar.gz',
        ]
        assert self._flatten(preamble, lines) == [
            '# FIXME: check the URL by hand',
            self.SOURCE_FIXME,
            'Source0:        %{name}-%{version}.tar.gz',
            self.SOURCE_FIXME,
            '# kept note',
            'Source1:        other-%{version}.tar.gz',
        ]

    def test_macro_in_patch_source_filename_rerun(self, preamble: RpmPreamble) -> None:
        """Test that a second run over flagged output adds no second FIXME."""
        flagged = [
            self.SOURCE_FIXME,
            'Source0:        %{name}-%{version}.tar.gz',
            self.PATCH_FIXME,
            'Patch0:         fix-%{version}.patch',
        ]
        assert self._flatten(preamble, flagged) == flagged

    def test_macro_in_patch_source_filename_minimal_quiet(
        self, minimal_preamble: RpmPreamble
    ) -> None:
        """Test that minimal mode leaves macro filenames alone."""
        lines = [
            'Patch0:         fix-%{version}.patch',
            'Source0:        https://example.org/%{name}-%{version}.tar.gz',
            'Source0:        %{name}-%{version}.tar.gz',
        ]
        assert self._flatten(minimal_preamble, lines) == lines

    @pytest.mark.parametrize(
        ('url', 'force_https', 'expected'),
        [
            # canonical upgrades, pinned by the acceptance fixtures
            ('http://example.com/foo.tar.gz', True, 'https://example.com/foo.tar.gz'),
            ('http://example.com/foo.tar.gz', False, 'https://example.com/foo.tar.gz'),
            ('https://example.com/foo.tar.gz', True, 'https://example.com/foo.tar.gz'),
            ('https://example.org', True, 'https://example.org'),
            (
                'http://pypi.python.org/packages/source/s/src/src-1.0.tar.bz2',
                False,
                'https://pypi.python.org/packages/source/s/src/src-1.0.tar.bz2',
            ),
            ('ftp://example.com/foo.tar.gz', True, 'https://example.com/foo.tar.gz'),
            # schemeless values name an authority: the https url keeps '//'
            ('example.com/foo.tar.gz', True, 'https://example.com/foo.tar.gz'),
            ('example.com', True, 'https://example.com'),
            ('foo.tar.gz', True, 'https://foo.tar.gz'),
            ('%{name}-%{version}.tar.gz', True, 'https://%{name}-%{version}.tar.gz'),
            ('/abs/path/foo.tar.gz', True, 'https:///abs/path/foo.tar.gz'),
            ('', True, 'https://'),
            # the old prefix test was case-sensitive and wanted '//'
            ('HTTP://example.com/foo.tar.gz', True, 'HTTP://example.com/foo.tar.gz'),
            ('http:example.com/foo', True, 'http:example.com/foo'),
            ('http:/one-slash', True, 'http:/one-slash'),
            ('httpx://example.com/foo', True, 'httpx://example.com/foo'),
            # userinfo, port, query and fragment survive the scheme swap
            (
                'http://user:pass@example.com:8080/p?q=1#f',
                True,
                'https://user:pass@example.com:8080/p?q=1#f',
            ),
            # the text after the scheme is kept byte for byte: a trailing
            # ';' or an empty '?'/'#' can identify a different resource,
            # so the upgrade replaces the scheme and nothing else
            ('http://example.com?', True, 'https://example.com?'),
            ('http://example.com#', True, 'https://example.com#'),
            ('http://example.com/foo;', True, 'https://example.com/foo;'),
            # a literal tab inside an unexpanded macro survives the swap
            (
                'http://example.org/%{lua:print(1\tand 2)}/a',
                True,
                'https://example.org/%{lua:print(1\tand 2)}/a',
            ),
            # a bracketed host the parser rejects keeps the old concat
            ('[::1', True, 'https://[::1'),
            # a schemeless value keeps its text too, tab included, and a
            # leading '//' is the separator, not a third slash
            ('//example.com/foo', True, 'https://example.com/foo'),
            (
                'example.org/%{lua:print(1\tand 2)}/a',
                True,
                'https://example.org/%{lua:print(1\tand 2)}/a',
            ),
        ],
    )
    def test_make_secure_url_scheme(
        self, preamble: RpmPreamble, url: str, force_https: bool, expected: str
    ) -> None:
        """Test the https upgrade is a parser-driven scheme swap."""
        assert (
            preamble._make_secure_url(url, skip_availabilty_check=True, force_https=force_https)
            == expected
        )

    @pytest.mark.parametrize(
        'url',
        [
            'http://example.org/%{lua:print(1\tand 2)}/a',
            'http://example.org/file.tar.gz;',
        ],
    )
    def test_make_secure_url_probe_preserves_original_text(
        self, preamble: RpmPreamble, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        """Test the https probe requests the original text, tab and ';' included."""
        requested: list[str] = []
        response = mock.Mock()
        response.getcode.return_value = 200

        def fake_urlopen(request: Request, timeout: int = 5) -> mock.Mock:
            requested.append(request.full_url)
            return response

        monkeypatch.setattr('spec_cleaner.rpmpreamble.urlopen', fake_urlopen)
        expected = 'https' + url[len('http') :]
        assert preamble._make_secure_url(url) == expected
        assert requested == [expected]

    @pytest.mark.parametrize(
        ('url', 'expected'),
        [
            # canonical pypi urls, pinned by the acceptance fixtures
            (
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz',
            ),
            (
                'http://pypi.python.org/packages/source/s/src/src-1.0.tar.bz2',
                'https://files.pythonhosted.org/packages/source/s/src/src-1.0.tar.bz2',
            ),
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz?download=1',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz?download=1',
            ),
            (
                'https://pypi.io/packages/source/F/Foo/%{modname}-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/F/Foo/%{modname}-1.0.tar.gz',
            ),
            # a filename macro that is not %modname resolves through the
            # local definitions, whole, bare, embedded or chained, and
            # %{name} through the Name tag (#571)
            (
                'https://pypi.io/packages/source/r/%{srcname}/%{srcname}-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/r/requests/%{srcname}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/r/%srcname/%srcname-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/r/requests/%srcname-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/p/pytest-%{plugin}/pytest-%{plugin}-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/p/pytest-xdist/pytest-%{plugin}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/p/pytest-%plugin/pytest-%plugin-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/p/pytest-xdist/pytest-%plugin-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/f/%{name}/%{name}-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/%{name}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/p/%{chain}/%{chain}-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/p/pytest-xdist/%{chain}-1.0.tar.gz',
            ),
            # an unresolvable filename macro leaves the url alone: an
            # unknown macro, a conditional expansion, a definition
            # recorded as unresolvable, a shell body, a cycle, and a
            # value that is not one path segment
            (
                'https://pypi.io/packages/source/u/%{unknown}/%{unknown}-1.0.tar.gz',
                'https://pypi.io/packages/source/u/%{unknown}/%{unknown}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/p/pytest-%{?plugin}/pytest-%{?plugin}-1.0.tar.gz',
                'https://pypi.io/packages/source/p/pytest-%{?plugin}/pytest-%{?plugin}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/c/%{conditional}/%{conditional}-1.0.tar.gz',
                'https://pypi.io/packages/source/c/%{conditional}/%{conditional}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/s/%{shellname}/%{shellname}-1.0.tar.gz',
                'https://pypi.io/packages/source/s/%{shellname}/%{shellname}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/c/%{cyclic}/%{cyclic}-1.0.tar.gz',
                'https://pypi.io/packages/source/c/%{cyclic}/%{cyclic}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/s/%{slashy}/%{slashy}-1.0.tar.gz',
                'https://pypi.io/packages/source/s/%{slashy}/%{slashy}-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/f/foo%%bar/foo%%bar-1.0.tar.gz',
                'https://pypi.io/packages/source/f/foo%%bar/foo%%bar-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/source/b/%{big}/%{big}-1.0.tar.gz',
                'https://pypi.io/packages/source/b/%{big}/%{big}-1.0.tar.gz',
            ),
            # a dot segment is not a package name or a package type
            (
                'https://pypi.io/packages/source/./..-1.0.tar.gz',
                'https://pypi.io/packages/source/./..-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/../f/foo-1.0.tar.gz',
                'https://pypi.io/packages/../f/foo-1.0.tar.gz',
            ),
            # hashed download urls stay alone
            (
                'https://files.pythonhosted.org/packages/b5/1a/b51a2bf7780ad2d390a8d301ad0b550f1581eadbd9a20f896afe06353c2a2913/inspektor-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/b5/1a/b51a2bf7780ad2d390a8d301ad0b550f1581eadbd9a20f896afe06353c2a2913/inspektor-1.0.tar.gz',
            ),
            (
                'https://files.pythonhosted.org/packages/B5/1A/B51A2BF7780AD2D390A8D301AD0B550F1581EADBD9A20F896AFE06353C2A2913/inspektor-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/B5/1A/B51A2BF7780AD2D390A8D301AD0B550F1581EADBD9A20F896AFE06353C2A2913/inspektor-1.0.tar.gz',
            ),
            # a dotted type such as py2.py3 is one segment
            (
                'https://files.pythonhosted.org/packages/py2.py3/i/ipyleaflet/ipyleaflet-1.0-py2.py3-none-any.whl',
                'https://files.pythonhosted.org/packages/py2.py3/i/ipyleaflet/ipyleaflet-1.0-py2.py3-none-any.whl',
            ),
            # no /packages/ at all defaults to the source type
            (
                'https://files.pythonhosted.org/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz',
            ),
            # a port or userinfo on the host does not hide a PyPI url
            (
                'https://files.pythonhosted.org:443/packages/source/f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz',
            ),
            (
                'https://user@pypi.io/packages/source/f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz',
            ),
            # not a url, or not a pypi host: untouched
            ('not-a-url', 'not-a-url'),
            (
                'https://example.org/packages/source/f/foo/foo-1.0.tar.gz',
                'https://example.org/packages/source/f/foo/foo-1.0.tar.gz',
            ),
            # no modname, no canonical url
            (
                'https://files.pythonhosted.org/packages/source/f/foo/foo.tar.gz',
                'https://files.pythonhosted.org/packages/source/f/foo/foo.tar.gz',
            ),
            # a type with a dash is one segment, not truncated at the dash
            (
                'https://pypi.io/packages/sour-ce/f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/sour-ce/f/foo/foo-1.0.tar.gz',
            ),
            # a bare trailing ';' identifies a different resource: it stays
            # on the canonical path, before a query as well as at the end
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;',
            ),
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;?download=1',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;?download=1',
            ),
            # for schemes whose params urlparse does not split, the
            # delimiter stays in the path: it is kept exactly once,
            # never doubled, whatever follows it
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;',
            ),
            (
                'git://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;;',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;params;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;params;',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;?download=1',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;?download=1',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-%{version}.tar.gz;',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-%{version}.tar.gz;',
            ),
            # a bare '?' or '#' with an empty query or fragment is a
            # delimiter too: it stays, in either scheme class
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz?',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz?',
            ),
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz#',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz#',
            ),
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz?#frag',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz?#frag',
            ),
            (
                'https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz?q#',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz?q#',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;?',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;?',
            ),
            (
                'ftps://pypi.io/packages/source/f/foo/foo-1.0.tar.gz;#',
                'https://files.pythonhosted.org/packages/source/f/foo/foo-1.0.tar.gz;#',
            ),
            # a tab the parser would strip leaves the url alone: the
            # canonical rebuild is built from parsed parts
            (
                'https://pypi.io/packages/sour%{lua:print(1\tand 2)}ce/f/foo/foo-1.0.tar.gz',
                'https://pypi.io/packages/sour%{lua:print(1\tand 2)}ce/f/foo/foo-1.0.tar.gz',
            ),
            # empty and dot segments collapse to the next real segment
            (
                'https://pypi.io/packages//f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/f/f/foo/foo-1.0.tar.gz',
            ),
            (
                'https://pypi.io/packages/./f/foo/foo-1.0.tar.gz',
                'https://files.pythonhosted.org/packages/f/f/foo/foo-1.0.tar.gz',
            ),
        ],
    )
    def test_fix_pypi_source(self, preamble: RpmPreamble, url: str, expected: str) -> None:
        """Test the PyPI source canonicalisation reads the /packages path."""
        preamble._macro_values = {
            'modname': 'Foo',
            'srcname': 'requests',
            'plugin': 'xdist',
            'name': 'foo',
            'base': 'pytest',
            'chain': '%{base}-%{plugin}',
            'conditional': None,
            'shellname': '%(echo foo)',
            'cyclic': '%{cyclic}',
            'slashy': 'foo/bar',
            'big': 'x' * 201,
        }
        assert preamble._fix_pypi_source(url) == expected

    @pytest.mark.parametrize('tag', ['name', 'version', 'release', 'epoch'])
    def test_define_of_tag_macro_not_recorded(self, preamble: RpmPreamble, tag: str) -> None:
        """Test a %define of a tag macro does not replace the tag value."""
        preamble._macro_values = {tag: 'from-tag'}
        preamble._record_macro_definition(f'%define {tag} from-define')
        assert preamble._macro_values == {tag: 'from-tag'}

    @pytest.mark.parametrize(
        ('lines', 'expected'),
        [
            # %global expands eagerly: a later redefinition of a macro
            # it reads, directly or through a lazy %define, or a first
            # definition after it, makes it unresolvable
            (
                ['%define base pytest', '%global chain %{base}-xdist', '%define base other'],
                None,
            ),
            (
                [
                    '%define base pytest',
                    '%define lazy %{base}',
                    '%global chain %{lazy}-xdist',
                    '%define base other',
                ],
                None,
            ),
            (['%global chain %{base}-xdist', '%define base pytest'], None),
            # a lazy %define chain reads the final definition
            (
                ['%define base pytest', '%define chain %{base}-xdist', '%global base other'],
                'other-xdist',
            ),
            # an untouched %global chain still resolves
            (['%define base pytest', '%global chain %{base}-xdist'], 'pytest-xdist'),
        ],
    )
    def test_global_chain_eager(
        self, preamble: RpmPreamble, lines: list[str], expected: str | None
    ) -> None:
        """Test an eager %global does not resolve against later definitions."""
        for line in lines:
            preamble._record_macro_definition(line)
        assert preamble._resolve_macro_value('%{chain}') == expected

    def test_global_chain_tag_macro(self, preamble: RpmPreamble) -> None:
        """Test a %global reading a tag macro resolves through the tag."""
        preamble._record_macro_definition('%global chain %{name}-xdist')
        preamble._record_tag_macro('name', 'python-foo')
        assert preamble._resolve_macro_value('%{chain}') == 'python-foo-xdist'

    @pytest.mark.parametrize(
        'line', ['%{?with_x:%undefine srcname}', '%{!?with_x:%undefine srcname}']
    )
    def test_oneline_conditional_undefine_poisons(self, preamble: RpmPreamble, line: str) -> None:
        """Test a one-line conditional %undefine makes the macro unresolvable."""
        preamble._record_macro_definition('%define srcname plainname')
        preamble._record_macro_definition(line)
        assert preamble._resolve_macro_value('%{srcname}') is None

    def test_numeric_release_records_output_value(self, preamble: RpmPreamble) -> None:
        """Test a numeric Release records the 0 the output rewrites it to."""
        assert preamble._handle_release('Release:        1')
        assert preamble._resolve_macro_value('foo%{release}') == 'foo0'

    def test_long_macro_chain_resolves(self, preamble: RpmPreamble) -> None:
        """Test a macro chain thousands of links long does not crash."""
        for index in range(5000):
            preamble._record_macro_definition(f'%define m{index} %{{m{index + 1}}}')
        preamble._record_macro_definition('%define m5000 foo')
        assert preamble._resolve_macro_value('%{m0}') == 'foo'

    @pytest.mark.parametrize(
        ('values', 'text'),
        [
            # the literal before the macro already passes the bound
            ({'foo': 'bar'}, 'x' * 201 + '%{foo}'),
            # each expansion fits, together they pass the bound
            ({'a': 'x' * 150, 'b': 'y' * 100}, '%{a}%{b}'),
        ],
    )
    def test_macro_expansion_past_bound_unresolvable(
        self, preamble: RpmPreamble, values: dict[str, str | None], text: str
    ) -> None:
        """Test an expansion past the name bound does not resolve."""
        preamble._macro_values = values
        assert preamble._resolve_macro_value(text) is None

    def test_macro_in_patch_source_filename_dot_slash_url_macro(
        self, preamble: RpmPreamble
    ) -> None:
        """Test a './%{url}/...' value still flags: it is a relative path, not a URL."""
        lines = [
            'Source0:        ./%{url}/archive/%{version}.tar.gz',
            'Source1:        %{url}/archive/%{version}.tar.gz',
        ]
        assert self._flatten(preamble, lines) == [
            self.SOURCE_FIXME,
            'Source0:        ./%{url}/archive/%{version}.tar.gz',
            'Source1:        %{url}/archive/%{version}.tar.gz',
        ]


class TestRpmPreambleOrder:
    """We run few tests to ensure minimal mode keeps the preamble order."""

    @pytest.fixture(params=[False, True], ids=['full', 'minimal'])
    def preamble_mode(self, tmp_path: Path, request: pytest.FixtureRequest) -> RpmPreamble:
        """Create a preamble section, in a full and in a minimal run."""
        specfile = tmp_path / 'test.spec'
        specfile.write_text('Name: test\n')
        options = {
            'specfile': str(specfile),
            'output': str(tmp_path / 'out.spec'),
            'pkgconfig': False,
            'inline': False,
            'diff': False,
            'diff_prog': 'vimdiff',
            'minimal': request.param,
            'no_curlification': False,
            'suse_copyright': False,
            'copyright_year': 2013,
            'remove_groups': False,
            'tex': False,
            'perl': False,
            'cmake': False,
            'keep_space': False,
        }
        return RpmPreamble(RpmSpecCleaner(options).options)

    SCRAMBLED: list[str] = [
        'Requires:       zzz-package',
        '%define mydef 1',
        'Name:           scramble',
        'BuildRequires:  zlib-devel',
        'Version:        1.0',
        'Release:        0',
        'Summary:        Scramble test',
        'License:        MIT',
        '%if %{with foo}',
        '%define incond 1',
        '%endif',
        'Source0:        scramble.tar.gz',
        '%bcond_with foo',
    ]

    @staticmethod
    def _flatten(preamble: RpmPreamble, lines: list[str]) -> list[str]:
        for line in lines:
            preamble.add(line)
        return preamble.paragraph.flatten_output()

    def test_preserves_source_order(self, preamble_mode: RpmPreamble) -> None:
        """Test that minimal mode emits the preamble in source order."""
        if not preamble_mode.minimal:
            pytest.skip('source order is a minimal mode property')
        assert self._flatten(preamble_mode, self.SCRAMBLED) == self.SCRAMBLED

    def test_full_mode_reorders(self, preamble_mode: RpmPreamble) -> None:
        """Test that a full run still emits the canonical category order."""
        if preamble_mode.minimal:
            pytest.skip('canonical order is a full run property')
        assert self._flatten(preamble_mode, self.SCRAMBLED) == [
            '%define mydef 1',
            '%bcond_with foo',
            '%if %{with foo}',
            '%define incond 1',
            '%endif',
            'Name:           scramble',
            'Version:        1.0',
            'Release:        0',
            'Summary:        Scramble test',
            'License:        MIT',
            'Source0:        scramble.tar.gz',
            'BuildRequires:  zlib-devel',
            'Requires:       zzz-package',
        ]

    def test_onelinecond_dep_without_closing_brace(self, preamble_mode: RpmPreamble) -> None:
        """Test that a conditional dep opener without } keeps the following lines inside the block."""
        lines = ['%{?with_foo: BuildRequires: bar', 'Requires: baz', '}']
        assert self._flatten(preamble_mode, lines) == [
            '%{?with_foo: BuildRequires: bar',
            'Requires:       baz',
            '}',
        ]

    def test_onelinecond_dep_commented_opener(self, preamble_mode: RpmPreamble) -> None:
        """Test that an opener with only a trailing comment opens the block as well."""
        lines = ['%{?with_foo: # comment', 'BuildRequires: bar', '}']
        assert self._flatten(preamble_mode, lines) == [
            '%{?with_foo: # comment',
            'BuildRequires:  bar',
            '}',
        ]

    def test_onelinecond_dep_comment_open_brace(self, preamble_mode: RpmPreamble) -> None:
        """Test that a `{` in a trailing comment does not turn a closed one-liner into a block."""
        lines = ['%{?with_foo: BuildRequires: bar} # {', 'Requires: baz']
        if preamble_mode.minimal:
            assert self._flatten(preamble_mode, lines) == [
                '%{?with_foo: BuildRequires: bar} # {',
                'Requires:       baz',
            ]
        else:
            assert self._flatten(preamble_mode, lines) == [
                'Requires:       baz',
                '%{?with_foo: BuildRequires: bar} # {',
            ]
        assert not preamble_mode.condition

    def test_onelinecond_dep_comment_close_brace(self, preamble_mode: RpmPreamble) -> None:
        """Test that a `}` after a # inside the wrapper closes the one-liner."""
        lines = ['%{?with_foo: BuildRequires: bar # }', 'Requires: baz', '}']
        # the # is inside the %{...} body, so rpm closes the wrapper at
        # the } (rpm 6.1.0: the line expands to ` BuildRequires: bar # `);
        # the following Requires is outside the conditional, and the
        # trailing } is stray content, not a block closer
        if preamble_mode.minimal:
            assert self._flatten(preamble_mode, lines) == [
                '%{?with_foo: BuildRequires: bar # }',
                'Requires:       baz',
                '}',
            ]
        else:
            assert self._flatten(preamble_mode, lines) == [
                'Requires:       baz',
                '}',
                '%{?with_foo: BuildRequires: bar # }',
            ]
        assert not preamble_mode.condition

    def test_multilinecond_closed_wrapper_comment(self, preamble_mode: RpmPreamble) -> None:
        """Test that a closed %{?cond: # comment} line does not open a block."""
        lines = ['%if 0', '%{?with_foo: # comment}', '%endif', 'Requires: bbb']
        # the } closes the wrapper, so the %endif still closes the %if 0
        # block and the unconditional Requires stays outside it
        assert self._flatten(preamble_mode, lines) == [
            '%if 0',
            '%{?with_foo: # comment}',
            '%endif',
            'Requires:       bbb',
        ]
        assert not preamble_mode.condition

    def test_multilinecond_closed_wrapper_is_oneliner(self, preamble_mode: RpmPreamble) -> None:
        """Test that a closed %{?cond: # comment} line stays a one-liner."""
        lines = ['%{?with_foo: # comment}', 'Requires: baz']
        assert self._flatten(preamble_mode, lines) == [
            '%{?with_foo: # comment}',
            'Requires:       baz',
        ]
        assert not preamble_mode.condition

    def test_split_trailing_comment_dnl_inside_macro_body(self) -> None:
        """Test that a %dnl inside a %{...} body is body text, not the trailing comment."""
        value, comment = RpmPreamble._split_trailing_comment('foo %{bar %dnl} baz %dnl comment')
        assert value == 'foo %{bar %dnl} baz'
        assert comment == '%dnl comment'

    def test_multilinecond_balanced_brace_line_is_not_opener(
        self, preamble_mode: RpmPreamble
    ) -> None:
        """Test that a re_multilinecond-matching line with balanced braces does not open a block."""
        lines = ['%{foo}bar?baz:', 'Requires: baz']
        if preamble_mode.minimal:
            # minimal mode preserves source order
            assert self._flatten(preamble_mode, lines) == [
                '%{foo}bar?baz:',
                'Requires:       baz',
            ]
        else:
            assert self._flatten(preamble_mode, lines) == [
                'Requires:       baz',
                '%{foo}bar?baz:',
            ]
        assert not preamble_mode.condition

    def test_onelinecond_dep_inner_macro_brace_closed(self, preamble_mode: RpmPreamble) -> None:
        """Test that a brace closing only an inner macro still leaves a closed one-liner."""
        assert self._flatten(preamble_mode, ['%{?with_foo: BuildRequires: %{bar}}']) == [
            '%{?with_foo: BuildRequires: %{bar}}'
        ]
        assert not preamble_mode.condition

    def test_onelinecond_dep_inner_macro_brace_open(self, preamble_mode: RpmPreamble) -> None:
        """Test that a brace closing only an inner macro does not close the conditional."""
        assert self._flatten(preamble_mode, ['%{?with_foo: BuildRequires: %{bar}', '}']) == [
            '%{?with_foo: BuildRequires: %{bar}',
            '}',
        ]

    def test_minimal_block_below_name_stays(self, preamble_mode: RpmPreamble) -> None:
        """Test that a block defining subpackages stays below the Name tag."""
        if not preamble_mode.minimal:
            pytest.skip('source order is a minimal mode property')
        lines = [
            'Name:           blocktest',
            'Version:        1.0',
            'Release:        0',
            'Summary:        Block test',
            'License:        MIT',
            '%if %{with python}',
            '%define python_subpackage_only 1',
            '%python_subpackages',
            '%endif',
        ]
        assert self._flatten(preamble_mode, lines) == lines
