# vim: set ts=4 sw=4 et: coding=UTF-8

import logging
import os.path
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from http.client import HTTPException, HTTPResponse
from pathlib import PurePosixPath
from string import hexdigits
from typing import IO, Any, cast
from urllib import parse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pyrpm.spec  # type: ignore[import-untyped, unused-ignore]

from .dependency_parser import DependencyParser, DepParserError
from .rpmexception import NoMatchExceptionError
from .rpmhelpers import (
    GroupItem,
    GroupLine,
    fix_license,
    open_macro_bodies,
    trailing_comment_start,
)
from .rpmpreambleelements import MacroLine, RpmPreambleElements, Unit
from .rpmregexp import get_argument_macros
from .rpmrequirestoken import RpmRequiresToken
from .rpmsection import Section


@dataclass
class _MacroFrame:
    text: str
    matches: list[re.Match[str]]
    name: str | None
    index: int = 0
    pos: int = 0
    resolved: list[str] = field(default_factory=list)


logger = logging.getLogger(__name__)


class RpmPreamble(Section):
    """
    A class providing methods for preamble section cleaning.

        Only keep one empty line for many consecutive ones.
        Reorder lines.
        Fix bad licenses.
        Use one line per BuildRequires/Requires/etc.
        Standardize BuildRoot.

        This one is a bit tricky since we reorder things. We have a notion of
        paragraphs, categories, and groups.

        A paragraph is a list of non-empty lines. Conditional directives like
        %if/%else/%endif also mark paragraphs. It contains categories.
        A category is a list of lines on the same topic. It contains a list of
        groups.
        A group is a list of lines where the first few ones are comment lines,
        and the last one is a normal line.

        This means that comments will stay attached to one
        line, even if we reorder the lines.
    """

    def __init__(self, options: dict[str, Any]) -> None:
        """Initialize all the global variables and known categories."""
        Section.__init__(self, options)
        # Old storage
        self._oldstore: list[RpmPreambleElements] = []
        # Is the parsed variable multiline (ending with \\)
        # alternatively if a %{ or %( body of it ends on another line
        self.multiline = False
        # The %{ and %( bodies the multiline variable leaves open
        self._open_bodies = (0, 0)
        # Is the multiline macro a %global, expanded while parsing
        self._multiline_global = False
        # A backslash-continued dependency line waiting for its next line
        self._dep_continuation: str | None = None
        # Trailing comment split off a backslash-continued dependency line,
        # re-attached once the continuation joins or flushes
        self._dep_continuation_comment: str | None = None
        # Are we inside of conditional or not
        self.condition = False
        # Does the %if/%elif condition continue on the next line (ending with \)
        self._condition_continued = False
        # Is the condition with define/global variables
        self._condition_define = False
        # Is the condition based probably on bcond evaluation
        self._condition_bcond = False
        # Stack for _condition_bcond to prevent nested blocks from
        # contaminating outer blocks.
        self._bcond_stack: list[bool] = []
        # Stack for _condition_define so a nested bcond/define block does
        # not leak the flag to sibling blocks (only parents inherit it).
        self._define_stack: list[bool] = []
        # Is the condition based on the pattern
        self._pattern_condition = False
        # Does the condition hold Name/Version/Release/Epoch tags
        self._condition_nvr = False
        # How many multi-line %{?cond: ... } blocks are currently open, so we
        # know a lone } closes such a block instead of being misc content
        self._multilinecond_depth = 0
        self.options: dict[str, Any] = options
        # do we want pkgconfig and others?
        self.pkgconfig: bool = options['pkgconfig']
        self.perl: bool = options['perl']
        # the --perl expansion only runs on Perl packages; the
        # cleaner detects that from the spec itself (#538). Direct
        # users of this class without a full cleaner run keep the
        # old behaviour.
        self.perl_package: bool = options.get('perl_package', True)
        self.cmake: bool = options['cmake']
        self.tex: bool = options['tex']
        # names of the macros that take arguments, for the dependency
        # parser, which recognises an invocation of one of them in
        # either spelling; a braced use keeps its braces wherever the
        # following tokens would be captured as its arguments, and
        # wherever a word character follows, as the unbraced form
        # would merge it into the macro name; only the uses that close
        # the value or are glued to a delimiter are restored to the
        # unbraced form here
        self.macros_with_arg: list[str] = options['macros_with_arg']
        self._argument_macros = get_argument_macros(tuple(self.macros_with_arg))
        # are we supposed to keep empty lines intact?
        self.keep_space: bool = options['keep_space']
        # do we want to remove groups from the specfile?
        self.remove_groups: bool = options['remove_groups']
        # dict of license replacement options
        self.license_conversions: dict[str, str] = options['license_conversions']
        # dict of pkgconfig and other conversions
        self.pkgconfig_conversions: dict[str, str] = options['pkgconfig_conversions']
        self.perl_conversions: dict[str, str] = options['perl_conversions']
        self.cmake_conversions: dict[str, str] = options['cmake_conversions']
        self.tex_conversions: dict[str, str] = options['tex_conversions']
        # list of allowed groups
        self.allowed_groups: list[str] = options['allowed_groups']
        # start the object
        self.paragraph = RpmPreambleElements(options)
        # license handling
        self.subpkglicense: bool = options['subpkglicense']
        # License seen at any nesting level, so no placeholder is needed
        self._has_license = False
        # local macro definitions for PyPI URL rewriting: the raw
        # single-token value of each %define/%global and of the
        # Name/Version/Release/Epoch tags, or None for a macro that is
        # defined in a shape that cannot be resolved locally (a
        # conditional, parametric, multiline or multi-token definition,
        # or an %undefine), so resolving it fails closed
        self._macro_values: dict[str, str | None] = {}
        # the macros each recorded %global value reads, transitively:
        # %global expands eagerly at its output position, so a later
        # definition of a macro it reads does not change what it
        # expanded to and the %global becomes unresolvable instead of
        # resolving against the final definitions
        self._eager_macro_refs: dict[str, frozenset[str]] = {}
        # formatted Source lines whose PyPI URL is rewritten at output
        # time, once every definition in the preamble has been seen: a
        # definition after the Source line is hoisted above it in the
        # output, and a later redefinition is the value the output
        # expands, so resolving while parsing would use a stale value
        # and a second run would rewrite the URL again
        self._pending_pypi_sources: list[str] = []
        # comments separated from a removed tag by a blank line are kept
        self._comments_before_blank = 0

        # simple categories matching
        # missing categories have a special match in add() method (comments explain what and why is missing there)
        self.category_to_re = {
            'name': self.reg.re_name,
            'version': self.reg.re_version,
            'epoch': self.reg.re_epoch,
            # license need fix replacment
            'summary': self.reg.re_summary,
            # for url we have a special match - http -> https replacement
            'group': self.reg.re_group,
            'nosource': self.reg.re_nosource,
            # for source, we have a special match to keep the source number
            # for patch, we have a special match to keep the patch number
            'buildsystem': self.reg.re_buildsystem,
            'buildoption': self.reg.re_buildoption,
            'buildrequires': self.reg.re_buildrequires,
            'buildrequires_pragma': self.reg.re_buildrequires_pragma,
            'buildconflicts': self.reg.re_buildconflicts,
            'buildconflicts_pragma': self.reg.re_buildconflicts_pragma,
            'buildignores': self.reg.re_buildignores,
            'conflicts': self.reg.re_conflicts,
            # for prereq we append warning comment so we don't mess it there
            # requires has a special match - pwdutils -> shadow replacement
            'recommends': self.reg.re_recommends,
            'suggests': self.reg.re_suggests,
            'enhances': self.reg.re_enhances,
            'supplements': self.reg.re_supplements,
            # for provides/obsoletes, we have a special case because we group them
            # for build root, we have a special match because we force its value
            'removepath': self.reg.re_removepath,
            'buildarch': self.reg.re_buildarch,
            'excludearch': self.reg.re_excludearch,
            'exclusivearch': self.reg.re_exclusivearch,
            'tail': self.reg.re_tail_macros,
            'head': self.reg.re_head_macros,
        }

        # deprecated definitions that we no longer want to see
        self.category_to_clean = {
            'vendor': self.reg.re_vendor,
            'autoreqprov': self.reg.re_autoreqprov,
            'icon': self.reg.re_icon,
            'copyright': self.reg.re_copyright,
            'packager': self.reg.re_packager,
            'debugpkg': self.reg.re_debugpkg,
            'prefix': self.reg.re_preamble_prefix,
            'buildroot': self.reg.re_buildroot,
            'py_requires': self.reg.re_py_requires,
        }

        # the preamble line dispatch, in precedence order: the first
        # handler that claims the line wins. The order is the dispatch:
        # a one-line conditional dep is tried before the plain Requires
        # handler, and the == / >= Requires handlers before it, or the
        # plain handler steals their lines. The prologue in add()
        # (continued conditions, multiline values, dependency
        # continuations) runs before this table.
        self._line_handlers: list[Callable[[str], bool]] = [
            self._handle_if,
            self._handle_elif,
            self._handle_multilinecond_start,
            self._handle_endif,
            # the dep pragmas are normalized to the plain tags
            self._handle_dep_pragma,
            self._handle_comment,
            # replace 'http' with 'https' in URL if https is reachable (#246)
            self._handle_url,
            self._handle_source,
            self._handle_patch,
            self._handle_buildoption_phase,
            self._handle_bcond_with,
            self._handle_mingw,
            self._handle_patterndefine,
            self._handle_patternprovides,
            self._handle_patternobsoletes_provides,
            self._handle_patternrequires,
            self._handle_patternrecommends,
            self._handle_patternsuggests,
            self._handle_patternobsoletes,
            self._handle_requires_eq,
            self._handle_requires_ge,
            self._handle_onelinecond_dep,
            self._handle_undefine,
            self._handle_define,
            self._handle_prereq,
            # replace pwdutils with shadow in Requires (#247)
            self._handle_requires,
            # replace pwdutils with shadow in Requires(phase) (#247)
            self._handle_requires_phase,
            self._handle_provides,
            self._handle_obsoletes,
            self._handle_license,
            self._handle_release,
            self._handle_summary_localized,
            self._handle_group,
            self._handle_buildarch,
            self._handle_head_macros,
        ]

    @cached_property
    def re_macro_with_arg_braced(self) -> re.Pattern[str] | None:
        """Compile only for dependencies containing braced macros."""
        return self._argument_macros.patterns[1]

    def start_subparagraph(self) -> None:
        """Backup the paragraph and start a new one."""
        self._oldstore.append(self.paragraph)
        self.paragraph = RpmPreambleElements(self.options)

    def _prune_ppc_condition(self) -> None:
        """Check if we have ppc64 obsolete and delete it."""
        conditions = self.paragraph.items['conditions']
        if (
            not self.minimal
            and len(conditions) == 3
            and isinstance(conditions[0], list)
            and conditions[0][0] == '# bug437293'
        ):
            # the opener is the last line of the comment group: it must be
            # a ppc64 %ifarch, or any block under the comment would be pruned
            opener = cast(str, conditions[0][-1])
            # the body is the second condition element, maybe with its own comments
            body = conditions[1]
            body_line = cast(str, body[-1] if isinstance(body, list) else body)
            if (
                re.match(r'^\s*%{?ifarch\b', opener, re.IGNORECASE)
                and re.search(r'\bppc64\b', opener, re.IGNORECASE)
                and str(body_line).lower().startswith('obsoletes:')
                # a trailing comment is not part of the body: judge the
                # 64bit suffix on the code alone
                and self._split_trailing_comment(str(body_line))[0].endswith('64bit')
            ):
                self.paragraph.items['conditions'] = []

    @staticmethod
    def _is_comment_line(line: str) -> bool:
        """Whether the line is a plain comment (pragma #! lines are content)."""
        return line.startswith('#') and not line.startswith('#!')

    def _has_macro_invocation(self, line: str) -> bool:
        """Whether the line invokes an RPM macro, definitions included."""
        # %% is an escaped percent, not a macro invocation
        line = line.replace('%%', '')
        return bool(self.reg.re_macro_reference.search(line) or '%(' in line)

    def _prune_empty_condition(self) -> None:
        """Remove empty conditions."""
        conditions = self.paragraph.items['conditions']
        # check if we have just the if (maybe with comments) and its endif
        if len(conditions) < 2:
            return
        # a condition element is a line or a group ending in the line
        opener = conditions[0][-1] if isinstance(conditions[0], list) else conditions[0]
        # the last condition element is the %endif line itself
        closer = conditions[-1][-1] if isinstance(conditions[-1], list) else conditions[-1]
        if not str(opener).startswith('%if') or not self.reg.re_endif.match(str(closer)):
            return
        # a comment carrying an RPM macro invocation is not inert: rpm
        # expands macros inside comments, so %{error:...}, a %define or
        # a %(shell) expansion there still takes effect and the block
        # must stay, comments above the opener included
        for element in conditions:
            lines = element if isinstance(element, list) else [element]
            for line in lines:
                line = str(line)
                if self._is_comment_line(line) and self._has_macro_invocation(line):
                    return
        for element in conditions[1:-1]:
            if not (lines := element if isinstance(element, list) else [element]):
                continue
            *leading, last = [str(item) for item in lines]
            # leading lines of a middle element must be comments or blank
            if not all(not line or self._is_comment_line(line) for line in leading):
                return
            # the element itself must be a comment, blank, or an %elif/%else line
            if last and not self._is_comment_line(last) and not self.reg.re_else_elif.match(last):
                return
        self.paragraph.items['conditions'] = []

    PYPI_SOURCE_HOSTS = ('pypi.io', 'files.pythonhosted.org', 'pypi.python.org')

    def _fix_pypi_source(self, url: str) -> str:
        """
        Check if the source is URL that points to PyPI.

        If it is, return the canonical version.

        This function is almost completely self-contained and only processes
        the URL structure itself. On PyPI, the structure is predictable.
        The only bad thing that can happen is the packager choosing to use
        a macro instead of an explicit name of the file.
        (which doesn't really make much sense, given that the url contains
        the first letter of the name, so that is going to be explicit anyway)
        """
        parsed = parse.urlparse(url)
        # not an URL
        if not parsed.scheme:
            return url

        # urlparse strips tabs/newlines, so a macro carrying one would
        # come back mangled from the parsed components: a value the
        # parser cannot read losslessly is left alone, like any other
        # url this function cannot canonicalise
        if '\t' in url or '\r' in url or '\n' in url:
            return url

        # not pypi location; compare the hostname, not the netloc, so a
        # port or userinfo on the host does not hide a PyPI URL
        if parsed.hostname not in self.PYPI_SOURCE_HOSTS:
            return url

        # the /packages path shape off PurePosixPath parts: the first
        # directory after /packages is the package type, unless it is
        # the first two hex digits of the file hash of a hashed
        # download url, which is left alone whatever the hash length
        # or layout
        parts = PurePosixPath(parsed.path).parts
        is_packages_path = len(parts) >= 3 and parts[0] in ('/', '//') and parts[1] == 'packages'
        if (
            is_packages_path
            and len(parts) >= 4
            and len(parts[2]) == 2
            and all(char in hexdigits for char in parts[2])
        ):
            return url

        pkg_type = parts[2] if is_packages_path else 'source'

        filename = os.path.basename(parsed.path)
        if match := self.reg.re_pypi_modname.match(filename):
            modname = match.group('pkgname')
        else:
            # no modname -> can't compile url
            return url

        # a macro in the filename name, whole (%{srcname}) or embedded
        # (pytest-%{plugin}), resolves through the local definitions;
        # an unresolvable macro leaves the url alone
        if '%' in modname:
            resolved = self._resolve_macro_value(modname)
            if resolved is None or not self.reg.re_pypi_name.match(resolved):
                return url
            modname = resolved
        # a dot segment is not a package name: it would move the
        # canonical path out of /packages/<type>/
        if modname in ('.', '..') or pkg_type in ('.', '..'):
            return url
        path = f'/packages/{pkg_type}/{modname[0]}/{modname}/{filename}'
        # a bare trailing ';' is not a param, so urlparse drops it for
        # the schemes whose params it splits -- but it identifies a
        # different resource, so restore it on the canonical path; for
        # other schemes the delimiter stays in the parsed path (and so
        # in the filename), and a ';params' value survives through
        # parsed.params, so neither needs restoring
        if (
            not parsed.params
            and not parsed.path.endswith(';')
            and url.split('?', 1)[0].split('#', 1)[0].endswith(';')
        ):
            path += ';'
        # likewise a bare '?' or '#' with an empty query or fragment
        # parses to the same empty component as no delimiter at all,
        # and urlunparse only re-adds delimiters for non-empty
        # components, so restore them from the original text
        query = f'?{parsed.query}' if parsed.query or '?' in url.split('#', 1)[0] else ''
        fragment = f'#{parsed.fragment}' if parsed.fragment or '#' in url else ''
        base = parse.urlunparse(('https', 'files.pythonhosted.org', path, parsed.params, '', ''))
        return f'{base}{query}{fragment}'

    def _resolve_macro_value(self, text: str) -> str | None:
        """
        Resolve simple macro uses in text through the local definitions.

        Only %{name} and %name uses of macros with a recorded
        single-token value resolve, so a definition may itself read
        another local macro or a preamble tag. Anything else -- an
        unknown or conditionally defined macro, a conditional, shell
        or lua expansion, the %% escape, a cycle -- returns None and
        the caller leaves the url alone. The walk is iterative with
        an explicit stack: a definition chain thousands of links long
        must not hit the recursion limit and crash the CLI.
        """

        # name is the macro whose value the frame expands (None at top),
        # removed from the path set when the frame completes
        def frame(value: str, name: str | None) -> _MacroFrame:
            return _MacroFrame(value, list(self.reg.re_simple_macro_use.finditer(value)), name)

        stack = [frame(text, None)]
        path: set[str] = set()
        result: str | None = None
        while stack:
            current = stack[-1]
            value, matches, index, pos, resolved, name = (
                current.text,
                current.matches,
                current.index,
                current.pos,
                current.resolved,
                current.name,
            )
            if index < len(matches):
                match = matches[index]
                current.index += 1
                literal = value[pos : match.start()]
                if '%' in literal:
                    return None
                macro = match.group(1) or match.group(2)
                if macro in path:
                    return None
                recorded = self._macro_values.get(macro)
                if recorded is None:
                    return None
                resolved.append(literal)
                current.pos = match.end()
                # a package name is short; a definition chain expanding
                # past any plausible name is not one, and bounding the
                # expansion keeps a doubling chain from blowing up
                if sum(len(part) for part in resolved) > 200:
                    return None
                path.add(macro)
                stack.append(frame(recorded, macro))
                continue
            literal = value[pos:]
            if '%' in literal:
                return None
            resolved.append(literal)
            result = ''.join(resolved)
            if len(result) > 200:
                return None
            stack.pop()
            if name is not None:
                path.discard(name)
            if stack:
                stack[-1].resolved.append(result)
                if sum(len(part) for part in stack[-1].resolved) > 200:
                    return None
        return result

    def _rewrite_pending_pypi_sources(self) -> None:
        """
        Rewrite the recorded Source lines with the final definitions.

        The lines sit in the paragraph buckets, a conditional Source
        flattened into its block's bucket, so every bucket is walked
        recursively; each recorded line is rewritten once, however
        many identical lines the preamble holds.
        """
        if not self._pending_pypi_sources:
            return
        pending: dict[str, int] = {}
        for line in self._pending_pypi_sources:
            pending[line] = pending.get(line, 0) + 1
        self._pending_pypi_sources = []

        def rewrite(items: list[GroupItem]) -> None:
            for index, item in enumerate(items):
                if not pending:
                    return
                if isinstance(item, list):
                    rewrite(item)
                elif isinstance(item, str) and pending.get(item):
                    if pending[item] == 1:
                        del pending[item]
                    else:
                        pending[item] -= 1
                    if match := self.reg.re_source.match(item):
                        prefix = item[: len(item) - len(match.group(2))]
                        items[index] = prefix + self._fix_pypi_source(match.group(2))

        # the buckets a Source line can land in first, so an identical
        # line elsewhere (a define continuation) is never taken for it
        first = ('source', 'conditions', 'build_conditions', 'open_conditions')
        for paragraph in [self.paragraph, *self._oldstore]:
            categories = first + tuple(c for c in paragraph.items if c not in first)
            for category in categories:
                rewrite(paragraph.items[category])
            rewrite(paragraph.current_group)

    def _place_define_condition(self, sub_has_bconds: bool, sub_has_defines: bool) -> None:
        """
        Place a conditional block that defines macros.

        The destination is determined solely by the block's content, not by
        the parent's state, so placement is stable across passes.

        - Bcond tests (%if %{with foo}) go to bcond_conditions: they must stay
          below the bcond definitions, otherwise the switches have no effect.
        - Blocks defining only bconds (no %define) go with bcond definitions.
        - Blocks with %defines (possibly mixed with bconds) go with defines.
        """
        if self._condition_bcond:
            # Bcond test: must stay below bcond definitions.
            self.paragraph.items['bcond_conditions'] += self.paragraph.items['conditions']
        elif sub_has_bconds and not sub_has_defines:
            # Only bconds, no defines: with the bcond definitions.
            self.paragraph.items['bconds'] += self.paragraph.items['conditions']
        else:
            # Has defines: with the define definitions.
            self.paragraph.add_define_block(self.paragraph.items['conditions'])

    def end_subparagraph(self, endif: bool = False, unclosed: bool = False) -> None:
        """
        End the paragraph and flatten the output.

        If we are at the end we need to flatten and sort everything and give it
        in the layers to the paragraph above us. A block still open at the
        next section header goes after everything else, as its %endif follows
        that section.
        """
        if not self._oldstore:
            # A closer with no open block (mismatched closers): keep the
            # lines where they are instead of crashing on the empty stack.
            return
        nested = len(self._oldstore) > 0
        self._track_condition_flags()
        sub_has_bconds, sub_has_defines = self._get_sub_block_flags()
        lines = self.paragraph.flatten_output(False, nested)
        self.paragraph = self._oldstore.pop(-1)
        self.paragraph.items['conditions'] += lines

        if unclosed:
            self._handle_unclosed_condition()
            return

        # If we are on endif we check the condition content
        # and if we find the defines we put it on top.
        if endif or not self.condition:
            self._place_condition_block(sub_has_bconds, sub_has_defines)
            self._restore_condition_flags()
            self.paragraph.items['conditions'] = []

    def _track_condition_flags(self) -> None:
        """Track NVR and define/bcond flags from the current paragraph state."""
        if any(self.paragraph.items[i] for i in ('name', 'version', 'release', 'epoch')):
            self._condition_nvr = True
        # Track whether the sub block defines bconds (for placement).
        # This is based on the sub's content, not the parent's state.
        # (read before flattening, which moves late defines out of 'define')
        if len(self.paragraph.items['define']) > 0 or len(self.paragraph.items['bconds']) > 0:
            self._condition_define = True

    def _get_sub_block_flags(self) -> tuple[bool, bool]:
        """Get bcond and define flags for the sub block. Return (has_bconds, has_defines)."""
        sub_has_bconds = len(self.paragraph.items['bconds']) > 0
        sub_has_defines = len(self.paragraph.items['define']) > 0
        return sub_has_bconds, sub_has_defines

    def _handle_unclosed_condition(self) -> None:
        """Move conditions to open_conditions for unclosed blocks."""
        self.paragraph.items['open_conditions'] += self.paragraph.items['conditions']
        self.paragraph.items['conditions'] = []

    def _place_condition_block(self, sub_has_bconds: bool, sub_has_defines: bool) -> None:
        """Place the condition block in the appropriate paragraph section."""
        self._prune_empty_condition()
        self._prune_ppc_condition()
        if self._condition_define:
            self._place_define_block(sub_has_bconds, sub_has_defines)
        else:
            self._place_non_define_block()

    def _place_define_block(self, sub_has_bconds: bool, sub_has_defines: bool) -> None:
        """Place a condition block that contains defines."""
        # in source order; _split_late_globals moves it below the tags or bconds it reads
        if (
            self._condition_bcond
            or self.paragraph.has_late_globals(self.paragraph.items['conditions'])
            or (
                sub_has_bconds
                and self.paragraph.reads_moved_macros(self.paragraph.items['conditions'])
            )
        ):
            self.paragraph.add_define_block(self.paragraph.items['conditions'])
        else:
            self._place_define_condition(sub_has_bconds, sub_has_defines)

    def _place_non_define_block(self) -> None:
        """Place a condition block without defines based on NVR/pattern flags."""
        # the tags define %name/%version/..., which the later tags expand
        if self._condition_nvr and self.paragraph.reads_late_macros(
            self.paragraph.items['conditions']
        ):
            # in source order; _split_late_globals keeps it below the globals it reads
            self.paragraph.add_define_block(self.paragraph.items['conditions'])
        elif self._condition_nvr:
            self.paragraph.items['nvr_conditions'] += self.paragraph.items['conditions']
        elif self._pattern_condition:
            self.paragraph.items['patterncodeblock'] += self.paragraph.items['conditions']
        else:
            self.paragraph.items['build_conditions'] += self.paragraph.items['conditions']

    def _restore_condition_flags(self) -> None:
        """Restore bcond/define flags from stacks and reset at top level."""
        # Restore the outer block's bcond flag from the stack.
        # This prevents nested bcond conditionals from contaminating
        # the placement of outer blocks.
        if self._bcond_stack:
            self._condition_bcond = self._bcond_stack.pop()
        # Restore the outer block's define flag, keeping the "contains
        # defines" bit so parents of a nested bcond/define block still
        # move to the top; siblings start fresh instead of inheriting it.
        if self._define_stack:
            self._condition_define = self._define_stack.pop() or self._condition_define
        # top-level reset
        if len(self._oldstore) == 0:
            self._condition_bcond = False
            self._bcond_stack = []
            self._condition_define = False
            self._define_stack = []
            self._pattern_condition = False
            self._condition_nvr = False

    @staticmethod
    def _pkgname_to_brackety(
        token: RpmRequiresToken,
        brackety: str,
        conversions: dict[str, str],
        single_only: bool = False,
    ) -> RpmRequiresToken | list[RpmRequiresToken]:
        converted: list[RpmRequiresToken] = []
        # just never convert pkgconfig dependency
        # The same if we do not have a match
        if token.name == 'pkgconfig' or token.name not in conversions:
            return token
        # a bare 'perl' dependency must not expand into every module the
        # interpreter ships (#549): the perl: table entry lists them all,
        # so converting it emits hundreds of perl() lines. The plain
        # dependency is what the spec means, the interpreter spec included.
        if brackety == 'perl' and token.name == 'perl':
            return token
        else:
            # first split the data
            convers_list = conversions[token.name].split()
            # a single-only conversion expands just a 1:1 mapping: a
            # package whose mapping lists several files keeps its
            # package-name form, as the per-file form would name files
            # the built packages do not all provide
            if single_only and len(convers_list) > 1:
                return token
            # then add each pkgconfig to the list
            # print pkgconf_list
            #
            # A versioned --pkgconfig conversion copies the constraint
            # only onto the principal .pc (gh#560): the version numbers
            # the -devel package, which tracks the principal library,
            # while a sub-library may version on its own scheme
            # (libxslt-devel >= 1.1.9 must not constrain
            # pkgconfig(libexslt), whose .pc is 0.8.x). The principal
            # is the entry named after the package stem. If no entry
            # matches the stem the constraint stays on every entry, as
            # before: those libraries share the package version.
            # The libjpeg API-version packages are the exception:
            # libjpeg8-devel and libjpeg62-devel version on the
            # libjpeg API version (8.x / 62.x) while their .pc files
            # report the libjpeg-turbo release (3.x), so no pkgconfig()
            # form can express the constraint and it is dropped rather
            # than emitted unsatisfiable. A future libjpeg API-version
            # package needs its -devel name added to this tuple: the
            # API version and the turbo release are different schemes,
            # so no general rule can tell them apart.
            principal: str | None = None
            drop_version = False
            if brackety == 'pkgconfig' and token.operator is not None:
                if token.name in ('libjpeg62-devel', 'libjpeg8-devel'):
                    drop_version = True
                elif len(convers_list) > 1:
                    stem = token.name
                    if stem.casefold().endswith('-devel'):
                        stem = stem[: -len('-devel')]
                    matches = {
                        entry for entry in convers_list if entry.casefold() == stem.casefold()
                    }
                    if len(matches) == 1:
                        principal = matches.pop()
            for j in convers_list:
                name = f'{brackety}({j})'
                if drop_version or (principal is not None and j != principal):
                    converted.append(RpmRequiresToken(name, None, None))
                else:
                    converted.append(RpmRequiresToken(name, token.operator, token.version))
        return converted

    @staticmethod
    def _split_trailing_comment(value: str) -> tuple[str, str | None]:
        # Separate trailing %dnl or # comments before dependency parsing.
        # They are not part of the dependency and would crash the parser.
        # Judge the closure on the code before the comment, or a closed
        # one-liner such as %{?with_foo: # comment} looks like an open block.
        if (start := trailing_comment_start(value, skip_pragma=True)) < 0:
            return value, None
        return value[:start].strip(), value[start:].strip()

    @staticmethod
    def _attach_trailing_comment(
        tokens: list[RpmRequiresToken], trailing_comment: str | None
    ) -> None:
        if not trailing_comment or not tokens:
            return
        # flat_out() only yields RpmRequiresToken items, so the comment
        # belongs to the last token on the line
        tokens[-1].trailing_comment = trailing_comment

    def _fix_list_of_packages(self, value: str, category: str) -> list[GroupLine]:
        # we do fix the package list only if there is no rpm call there on line
        # otherwise print there warning about nicer content and skip
        if self.reg.re_rpm_command.search(value):
            if (
                category == 'requires'
                and not (self.previous_line and self.previous_line.startswith('#'))
                and not self.minimal
            ):
                self.paragraph.current_group.append('# FIXME: Use %requires_eq macro instead')
            return [value]
        # In minimal mode a pragma value stays as written; the build
        # service's '[arch]' or '[project]' suffix belongs to the entry before it
        if category in (
            'buildignores',
            'buildconflicts_pragma',
            'buildrequires_pragma',
        ) and (self.minimal or '[' in value):
            return [value]
        dependencies, trailing_comment = self._split_trailing_comment(value)
        if self._argument_macros.present_in(dependencies) and self.re_macro_with_arg_braced:
            dependencies = self.re_macro_with_arg_braced.sub(r'%\1', dependencies)
        try:
            tokens = DependencyParser(dependencies, self.macros_with_arg).flat_out()
        except (DepParserError, NoMatchExceptionError):
            # keep a value we cannot parse as it is instead of crashing on it
            return [value]
        self._attach_trailing_comment(tokens, trailing_comment)
        # loop over all and do formatting as we can get more deps for one
        expanded: list[GroupLine] = []
        for token in tokens:
            # skip all various rpm-macroed content as it
            # is usually not easy to determine how that should be
            # split
            if token.name.startswith('%'):
                expanded.append(token)
                continue
            # scriptlet deps and package names (Provides/Obsoletes, %requires_eq/ge)
            # stay as is; BuildIgnore entries are plain package names the build
            # service excludes, not dependency strings, so they stay as is too.
            # The #!BuildConflicts and #!BuildRequires pragma entries are
            # matched literally by the build service as well, so they stay as
            # is too
            # a conversion replaces the token by a list of tokens
            converted: RpmRequiresToken | list[RpmRequiresToken] = token
            if category not in (
                'prereq',
                'requires_phase',
                'provides_obsoletes',
                'requires_eq',
                'requires_ge',
                'buildignores',
                'buildconflicts_pragma',
                'buildrequires_pragma',
            ):
                # here we go with descending priority to find match and replace
                # the strings by some optimistic value of brackety dep
                # priority is based on the first come first serve
                if self.pkgconfig:
                    converted = self._pkgname_to_brackety(
                        token, 'pkgconfig', self.pkgconfig_conversions
                    )
                # checking if it is not list is simple avoidance of running
                # over already converted values
                if not isinstance(converted, list) and self.perl and self.perl_package:
                    converted = self._pkgname_to_brackety(converted, 'perl', self.perl_conversions)
                if not isinstance(converted, list) and self.tex:
                    converted = self._pkgname_to_brackety(
                        converted, 'tex', self.tex_conversions, single_only=True
                    )
                if not isinstance(converted, list) and self.cmake:
                    converted = self._pkgname_to_brackety(
                        converted, 'cmake', self.cmake_conversions
                    )
            if isinstance(converted, list):
                expanded += converted
            else:
                expanded.append(converted)
        return expanded

    def _add_line_value_to(self, category: str, value: str, key: str | None = None) -> None:
        """
        Change a key-value line, to make sure we have the right spacing.

        Note: since we don't have a key <-> category matching, we need to
        redo one. (Eg: Provides and Obsoletes are in the same category)
        """
        key = self.paragraph.compile_category_prefix(category, key)

        if category in self.paragraph.categories_with_package_tokens:
            values = self._fix_list_of_packages(value, category)
            for item in values:
                if isinstance(item, str):
                    item = key + item
                else:
                    item.prefix = key
                self._add_line_to(category, item)
        else:
            line = key + value
            self._add_line_to(category, line)

    def _add_line_to(self, category: str, line: GroupLine) -> None:
        # Tail macros (e.g. %python_subpackages) inside a conditional
        # must stay with their %if/%endif wrapper. Routing them to
        # 'conditions' keeps the block atomic; otherwise the macro escapes
        # to the top-level tail and the output is not idempotent.
        # Head macros already sort before the %endif and must stay above the tags.
        if category == 'tail' and self.condition:
            category = 'conditions'
        group: GroupItem = line
        if self.paragraph.current_group:
            if isinstance(line, RpmRequiresToken):
                # the current group holds the pending comment lines only
                line.comments = cast(list[str], self.paragraph.current_group)
            else:
                self.paragraph.current_group.append(line)
                group = self.paragraph.current_group
            self.paragraph.current_group = []
            self._comments_before_blank = 0
        # each define entry is a unit, which moves as a whole
        self.paragraph.items[category].append([group] if category == 'define' else group)

        self.previous_line = str(line)

    def _drop_pending_comments(self) -> None:
        """Drop the comments written directly above a tag that is removed."""
        del self.paragraph.current_group[self._comments_before_blank :]

    def _make_secure_url(
        self, orig_url: str, skip_availabilty_check: bool = False, force_https: bool = False
    ) -> str:
        retval: str | None = None
        secure_url: str | None = None
        parsed = parse.urlparse(orig_url)
        if not parsed.scheme and force_https:
            # a schemeless value names an authority, not a path, so the
            # https url keeps its '//'; a value that already starts with
            # '//' carries that separator itself. The value is kept byte
            # for byte: parsing it again would strip a literal tab or
            # newline inside an unexpanded macro and drop a bare
            # trailing ';', and a bracketed host needs no parse at all
            secure_url = 'https://' + orig_url.removeprefix('//')
        elif parsed.scheme in ('http', 'ftp') and orig_url.startswith(parsed.scheme + '://'):
            # the raw prefix keeps the old case-sensitive behaviour:
            # 'HTTP://...' stays untouched, as does a scheme without '//'.
            # Only the scheme itself is replaced: the parsed scheme
            # decides the upgrade, but the original text after it is
            # kept byte for byte -- urlunparse would strip a literal tab
            # inside an unexpanded macro and drop a bare trailing ';',
            # and a 200 for the stripped path proves nothing about the
            # original one
            secure_url = 'https' + orig_url[len(parsed.scheme) :]
        if skip_availabilty_check:
            return secure_url if secure_url else orig_url

        response: HTTPResponse | None = None
        try:
            if secure_url and not self.minimal:
                req = Request(url=secure_url, headers={'User-Agent': 'Mozilla/5.0'})
                # best-effort probe: retry transient failures (connection
                # errors, 5xx answers) as one network hiccup or a busy
                # server is not proof the url is unavailable; a definitive
                # answer (any other status, a malformed url) is final
                for attempt in range(3):
                    try:
                        response = urlopen(req, timeout=5)
                        break
                    except HTTPError as error:
                        if error.code < 500 or attempt == 2:
                            raise
                    except (OSError, HTTPException):
                        if attempt == 2:
                            raise
                # the retry loop only falls through with a response in
                # hand; every failure path raises out of it
                assert response is not None
                retval = secure_url if response.getcode() == 200 else orig_url
            else:
                retval = orig_url
        # best-effort probe: network, http.client and url encoding errors keep the original url
        except (OSError, HTTPException, ValueError):
            retval = orig_url
        finally:
            if response:
                response.close()
        return retval

    def _macro_line(self, line: str) -> MacroLine:
        """Tag a %define, %global or one-line condition line with when rpm expands it."""
        oneline = bool(self.reg.re_onelinecond.match(line))
        is_global = bool(self.reg.re_global.match(line)) or (oneline and '%global' in line)
        # a one-line condition is evaluated when parsed, even around %define
        return MacroLine(line, is_global=is_global, is_eager=is_global or oneline)

    def _is_dep_tag_line(self, line: str) -> bool:
        """
        Whether the line opens a dependency tag that may continue on the next line.

        A one-line conditional wraps the tag, so a conditional dep (or a
        conditional dep pragma) is a dep tag line too: without it, a
        backslash-continued conditional dependency is never recorded as a
        continuation and its fragment is cleaned as a stray line instead.
        """
        return any(
            regexp.match(line)
            for regexp in (
                self.reg.re_buildrequires,
                self.reg.re_buildconflicts,
                self.reg.re_prereq,
                self.reg.re_requires,
                self.reg.re_requires_phase,
                self.reg.re_requires_eq,
                self.reg.re_requires_ge,
                self.reg.re_recommends,
                self.reg.re_suggests,
                self.reg.re_enhances,
                self.reg.re_supplements,
                self.reg.re_conflicts,
                self.reg.re_provides,
                self.reg.re_obsoletes,
                self.reg.re_buildrequires_pragma,
                self.reg.re_buildconflicts_pragma,
                self.reg.re_buildignores,
                self.reg.re_onelinecond_dep,
                self.reg.re_onelinecond_dep_pragma,
            )
        )

    def _is_path_buildrequires(self, line: str) -> bool:
        """
        Whether the line is a BuildRequires tag naming an absolute file path.

        A backslash-continued dependency is cleaned fragment by fragment,
        so the base check cannot see the joined line: when the pending
        tag is a BuildRequires, a path in the fragment belongs to that
        BuildRequires and must stay literal. A dep pragma (#!BuildRequires:)
        converts to the plain tag, so its fragment is exempt the same way,
        and so does a BuildRequires wrapped in a one-line conditional
        (plain or pragma): the pending tag is recognised through the value
        lookup, which covers the plain, conditional and conditional-pragma
        forms alike.
        """
        if super()._is_path_buildrequires(line):
            return True
        if self._dep_continuation is not None and (
            super()._path_buildrequires_value(self._dep_continuation.lstrip()) is not None
            or self.reg.re_buildrequires_pragma.match(self._dep_continuation.lstrip())
        ):
            # A line opening a new statement is not the continuation
            # fragment: add() flushes the pending dependency first and
            # cleans this line on its own, so a path on it (e.g. a
            # Requires: /usr/bin/bar break line) macroises as usual.
            if self._is_block_closer_line(line) or self._is_dep_continuation_break_line(line):
                return False
            return self._has_path_token(self._strip_trailing_comment(line.lstrip()))
        return False

    def _is_block_closer_line(self, line: str) -> bool:
        """Whether the line closes a conditional or codeblock instead of continuing a dependency."""
        return bool(
            self.reg.re_endmultilinecond.match(line)
            or self.reg.re_endif.match(line)
            or self.reg.re_else_elif.match(line)
            or self.reg.re_endcodeblock.match(line)
        )

    def _is_dep_continuation_break_line(self, line: str) -> bool:
        """
        Whether the line starts a new statement instead of continuing a dependency.

        A backslash-continued dependency only joins a bare fragment: a plain
        dependency name, version relation or macro expansion. A line opening
        a new tag, conditional, codeblock or macro definition is a statement
        of its own; joining it would swallow the statement and invent a
        bogus dependency (e.g. `Requires: bar` becomes `BuildRequires:
        Requires:`).
        """
        return bool(
            self._is_dep_tag_line(line)
            or self.reg.re_if.match(line)
            or self.reg.re_codeblock.match(line)
            or self.reg.re_multilinecond.match(line)
            or self.reg.re_onelinecond_dep.match(line)
            or self.reg.re_onelinecond_define.match(line)
            or self.reg.re_tail_macros.match(line)
            or self.reg.re_head_macros.match(line)
            or self.reg.re_lang_package.match(line)
            or self.reg.re_define.match(line)
            or self.reg.re_global.match(line)
            or self.reg.re_bcond_with.match(line)
            or self.reg.re_preamble_tag.match(line)
        )

    def _flush_dep_continuation(self) -> None:
        """Feed a still-open backslash-continued dependency line through add()."""
        if self._dep_continuation is not None:
            pending, self._dep_continuation = self._dep_continuation, None
            comment, self._dep_continuation_comment = self._dep_continuation_comment, None
            if comment:
                pending = f'{pending} {comment}'
            self.add(pending)

    def _handle_continued_condition(self, line: str) -> bool:
        """Append a continued %if/%elif line to the open condition. Return True if handled."""
        if not self._condition_continued:
            return False
        self._condition_continued = line.endswith('\\')
        line = MacroLine(line, is_cond=True, is_eager=True)
        self._oldstore[-1].items['conditions'].append(line)
        if '%{with' in line or '%{without' in line:
            self._condition_bcond = True
        self.previous_line = line
        return True

    def _handle_multiline(self, line: str) -> bool:
        """Append to a multiline %define. Return True if handled."""
        if not self.multiline:
            return False
        line = MacroLine(line, is_global=self._multiline_global, is_eager=self._multiline_global)
        # the last define bucket element is the open multiline unit
        cast(Unit, self.paragraph.items['define'][-1]).append(line)
        self.previous_line = line
        # if it is no longer trailed with backslash
        # and all its %{ and %( bodies are closed then stop
        self._open_bodies = open_macro_bodies(line, self._open_bodies)
        if not (line.endswith('\\') or any(self._open_bodies)):
            self.multiline = False
        return True

    def _handle_if(self, line: str) -> bool:
        """Open a new conditional block. Return True if handled."""
        if not (self.reg.re_if.match(line) or self.reg.re_codeblock.match(line)):
            return False
        self._add_line_to('conditions', MacroLine(line, is_cond=True, is_eager=True))
        self.condition = True
        self._condition_continued = line.endswith('\\')
        # save the outer block's flag before setting this block's own
        self._bcond_stack.append(self._condition_bcond)
        # save the outer block's define flag and start this block fresh;
        # a nested bcond/define block must not leak the flag to the
        # sibling blocks parsed after it, only parents inherit it
        self._define_stack.append(self._condition_define)
        self._condition_define = False
        # check for possibility of the bcond conditional
        # Reset for each new block; the flag is sticky otherwise and
        # contaminates subsequent non-bcond conditionals.
        if '%{with' in line or '%{without' in line:
            self._condition_bcond = True
        else:
            self._condition_bcond = False
        self.start_subparagraph()
        self.previous_line = line
        return True

    def _handle_elif(self, line: str) -> bool:
        """Handle %elif/%else. Return True if handled."""
        if not self.reg.re_else_elif.match(line):
            return False
        if self.condition:
            self._add_line_to('conditions', MacroLine(line, is_cond=True, is_eager=True))
            self.end_subparagraph()
            self.start_subparagraph()
            self._condition_continued = line.endswith('\\')
        self.previous_line = line
        return True

    def _open_multilinecond(self, line: str) -> None:
        """Open a %{?cond: block as a condition, keeping the deps inside it."""
        # Multi-line %{?cond: block is an abbreviated %if cond block,
        # parse it as a condition so the dependencies inside keep it.
        self._add_line_to('conditions', MacroLine(line, is_cond=True, is_eager=True))
        self.condition = True
        self._multilinecond_depth += 1
        # the block keeps the outer block's flag, restored at its closing brace
        self._bcond_stack.append(self._condition_bcond)
        self._define_stack.append(self._condition_define)
        self._condition_define = False
        self.start_subparagraph()
        self.previous_line = line

    def _handle_multilinecond_start(self, line: str) -> bool:
        """Open a %{?cond: block. Return True if handled."""
        if not self.reg.re_multilinecond.match(line):
            return False
        # A closing brace on the line closes the wrapper: the line is a
        # closed one-liner, not a block opener. Judge the closure on the
        # code alone, or a # inside the wrapper hides its brace.
        code_line, _ = self._split_trailing_comment(line)
        if not open_macro_bodies(code_line)[0]:
            return False
        self._open_multilinecond(line)
        return True

    def _handle_endif(self, line: str) -> bool:
        """Close a conditional block. Return True if handled."""
        if not (
            self.reg.re_endif.match(line)
            or self.reg.re_endcodeblock.match(line)
            or (self._multilinecond_depth > 0 and self.reg.re_endmultilinecond.match(line))
        ):
            return False
        # A lone } closes a multi-line %{?cond: block.
        if self.reg.re_endmultilinecond.match(line):
            self._multilinecond_depth -= 1
        elif (
            self.reg.re_endif.match(line)
            and self._multilinecond_depth > 0
            and len(self._oldstore) == 1
        ):
            # A %endif closing the only open block closes the multi-line
            # %{?cond: block itself: the lone } that follows it is stray
            # content, not another closer.
            self._multilinecond_depth -= 1
        self._add_line_to('conditions', line)
        # Set conditions to false only if we are
        # closing last of the nested ones
        if len(self._oldstore) == 1:
            self.condition = False
        self.end_subparagraph(True)
        self.previous_line = line
        return True

    def _split_dep_pragma_entries(self, value: str) -> list[tuple[str, bool]] | None:
        """
        Split a dep pragma value into (entry, qualified) pairs.

        An entry is a package name with an optional version relation and
        an optional '[arch]' or '[project]' qualifier, mirroring the deps
        grammar of the build service. Return None when the value does not
        split into such entries (e.g. rich dependencies), in which case
        the line keeps its pragma form.
        """
        if '(' in value or ')' in value:
            return None
        entries: list[tuple[str, bool]] = []
        pos = 0
        for match in self.reg.re_dep_pragma_entry.finditer(value):
            if value[pos : match.start()].strip(' \t,'):
                return None
            entries.append((' '.join(match.group(0).split()), bool(match.group(3))))
            pos = match.end()
        if value[pos:].strip(' \t,'):
            return None
        return entries or None

    def _handle_dep_pragma(self, line: str) -> bool:
        """
        Convert a #!BuildRequires:/#!BuildConflicts: pragma to the plain tag. Return True if handled.

        The build service reads the pragmas as the plain tags, so the
        entries take the plain tag's category and join its sorting at the
        pragma's location. An entry carrying an '[arch]' or '[project]'
        qualifier has no plain rpm form, and a conditional macro may
        expand to nothing, so both stay pragma entries and go through
        the pragma category, which keeps them whole.
        """
        match = self.reg.re_buildrequires_pragma.match(line)
        category, pragma_category = 'buildrequires', 'buildrequires_pragma'
        if not match:
            match = self.reg.re_buildconflicts_pragma.match(line)
            category, pragma_category = 'buildconflicts', 'buildconflicts_pragma'
        if not match:
            return False
        # minimal mode (the format_spec_file service) keeps to
        # non-intrusive changes, and this conversion changes what rpm
        # reads, so the pragmas keep their form there
        if self.minimal:
            return False
        value, trailing_comment = self._split_trailing_comment(match.group(1))
        if not (entries := self._split_dep_pragma_entries(value)):
            return False
        plain: list[str] = []
        qualified: list[str] = []
        for text, is_qualified in entries:
            # a conditional macro may expand to nothing, which rpm rejects
            # as an empty tag once the entry is a plain tag, so the entry
            # stays a pragma entry like a qualified one
            if is_qualified or '%{?' in text or '%{!?' in text or '%?' in text or '%!?' in text:
                qualified.append(text)
            else:
                plain.append(text)
        if plain:
            converted = ' '.join(plain)
            # the trailing comment belongs to the whole line: keep it on
            # the plain line only when nothing stays a pragma, or a
            # converted plain entry dropped as a duplicate takes the
            # comment with it and the surviving pragma loses it
            if trailing_comment and not qualified:
                converted = f'{converted} {trailing_comment}'
            self._add_line_value_to(category, converted)
        if qualified:
            # a qualified entry has no plain rpm form: it stays a pragma
            # entry and takes the pragma category, which keeps it whole
            remainder = ' '.join(qualified)
            if trailing_comment:
                remainder = f'{remainder} {trailing_comment}'
            self._add_line_value_to(pragma_category, remainder)
        return True

    def _handle_comment(self, line: str) -> bool:
        """Add a comment line to the current group. Return True if handled."""
        if not (
            self.reg.re_comment.match(line)
            and not self.reg.re_buildignores.match(line)
            and not self.reg.re_buildconflicts_pragma.match(line)
            and not self.reg.re_buildrequires_pragma.match(line)
        ):
            return False
        if line or self.previous_line:
            self.paragraph.current_group.append(line)
            self.previous_line = line
        if not line:
            self._comments_before_blank = len(self.paragraph.current_group)
        return True

    def _handle_url(self, line: str) -> bool:
        """Handle URL tag, upgrading to https if reachable. Return True if handled."""
        if not (match := self.reg.re_url.match(line)):
            return False
        secure_url = self._make_secure_url(match.group(1), force_https=True)
        self._add_line_value_to('url', secure_url, key='URL')
        return True

    def _flag_macro_in_filename(self, value: str, tag: str) -> None:
        """
        Flag a macro inside a Patch:/Source: filename with a FIXME comment.

        A macro in the filename (gh#537) ties the file on disk to the
        macro's value: rpm expands the macro when it looks the file up,
        so when Version: moves the file on disk must be renamed to match,
        which the packaging skill forbids for patches. Only a local file
        counts: a Patch, or a Source naming a file shipped in the package.
        A URL source stays quiet even with a macro in its filename
        (https://example.org/%{name}-%{version}.tar.gz): the file is
        fetched from the URL, so nothing is renamed by hand when the
        macro value moves, and that form is the standard Source line.
        A `%{url}` or bare `%url` first component builds a URL as
        well, so it stays quiet too.
        A macro in the directory part of a URL, or one mentioned in a
        trailing comment, stays quiet as well, as does a macro invocation
        with arguments (%sbt_ivy_artifact process): it names no literal
        filename. Full mode only, like the other FIXME flags: minimal
        mode leaves the line alone, and a FIXME already above the line
        is not repeated, so a second run over flagged output is a no-op.
        """
        if self.minimal:
            return
        # a trailing comment is not part of the filename: a macro
        # mentioned in it must not flag the line
        value = self._split_trailing_comment(value)[0].strip()
        # %{url} builds a URL: the file is fetched, so nothing is
        # renamed by hand when the macro value moves
        if value.split('/', 1)[0] in ('%{url}', '%url'):
            return
        if parse.urlparse(value).scheme:
            return
        # a value with whitespace names no file: it is a macro invocation
        # with arguments (%sbt_ivy_artifact process), whose expansion,
        # not a literal filename, locates the file
        if any(char.isspace() for char in value):
            return
        # a macro in any path component flags the line: the on-disk
        # directory must be renamed when the macro moves, not just the file
        if not self._has_macro_invocation(value):
            return
        fixme = (
            f'# FIXME: do not use a macro in the {tag}: filename;'
            ' the file on disk must be renamed when the macro value changes'
        )
        # only this exact FIXME suppresses the flag: a foreign FIXME
        # above the line must not swallow it, and one separated from
        # the line by another comment still counts
        if self.previous_line == fixme:
            return
        if fixme in self.paragraph.current_group:
            return
        self.paragraph.current_group.append(fixme)

    def _handle_source(self, line: str) -> bool:
        """Handle Source tag with pypi and https enhancements. Return True if handled."""
        if not (match := self.reg.re_source.match(line)):
            return False
        source = match.group(2)
        secure_source_available = False

        # expand the spec file to get URLs that can be checked
        # (best-effort: pyrpm chokes on some valid spec files)
        try:
            # parse the spec once per run, not once per Source line
            if 'pyrpm_spec' not in self.options:
                self.options['pyrpm_spec'] = pyrpm.spec.Spec.from_file(self.options['specfile'])
            spec = self.options['pyrpm_spec']
            # expand the cleaned value, spec.sources holds the raw (not curlified) text
            expanded_source_url = pyrpm.spec.replace_macros(source, spec)
            if self._make_secure_url(expanded_source_url) != expanded_source_url:
                secure_source_available = True
        except Exception:
            # On pyrpm failure, continue with normal Source handling;
            # only the HTTPS availability enhancement is skipped.
            pass

        if not self.minimal and secure_source_available:
            source = self._make_secure_url(source, skip_availabilty_check=True)
        self._flag_macro_in_filename(source, 'Source')
        self._add_line_value_to('source', source, key=f'Source{match.group(1)}')
        if not self.minimal:
            # the PyPI rewrite waits for output(), when every local
            # definition in the preamble has been seen
            element = self.paragraph.items['source'][-1]
            stored: GroupItem = element[-1] if isinstance(element, list) else element
            self._pending_pypi_sources.append(str(stored))
        return True

    def _handle_patch(self, line: str) -> bool:
        """Handle Patch tag, numbering unnumbered patches. Return True if handled."""
        if not (match := self.reg.re_patch.match(line)):
            return False
        number = match.group(2)
        # %prep applies the bare %patch as '%patch -P 0'
        if not number and not match.group(1) and self.options['rename_unnumbered_patch']:
            number = '0'
            self.options['rename_unnumbered_patch'] = False
        self._flag_macro_in_filename(line.split(':', 1)[1].strip(), 'Patch')
        self._add_line_value_to(
            'patch',
            match.group(3),
            key=f'{match.group(1)}Patch{number}',
        )
        return True

    def _handle_buildoption_phase(self, line: str) -> bool:
        """Handle BuildOption tag. Return True if handled."""
        if not (match := self.reg.re_buildoption_phase.match(line)):
            return False
        value = match.group(2)
        self._add_line_value_to('buildoption_phase', value, key=f'BuildOption{match.group(1)}')
        return True

    def _handle_bcond_with(self, line: str) -> bool:
        """Handle %bcond_with line. Return True if handled."""
        if not self.reg.re_bcond_with.match(line):
            return False
        self._add_line_to('bconds', line)
        return True

    def _handle_mingw(self, line: str) -> bool:
        """Handle mingw define. Return True if handled."""
        if not self.reg.re_mingw.match(line):
            return False
        self._add_line_to('define', line)
        return True

    def _handle_patterndefine(self, line: str) -> bool:
        """Handle pattern define. Return True if handled."""
        if not self.reg.re_patterndefine.match(line):
            return False
        # A %pattern_* macro expands into a Provides (pattern-category),
        # so it belongs with the Provides, not with the defines hoisted
        # before the %bcond lines.
        self._add_line_to('patterndefine', line)
        return True

    def _handle_patternprovides(self, line: str) -> bool:
        """Handle Provides with pattern macro. Return True if handled."""
        if not (match := self.reg.re_provides.match(line)) or not self.reg.re_patternmacro.search(
            line
        ):
            return False
        self._add_line_value_to('patternprovides', match.group(1), key='Provides')
        return True

    def _handle_patternobsoletes_provides(self, line: str) -> bool:
        """Handle Provides with pattern obsolete. Return True if handled."""
        if not (
            match := self.reg.re_provides.match(line)
        ) or not self.reg.re_patternobsolete.search(line):
            return False
        self._add_line_value_to('patternobsoletes', match.group(1), key='Provides')
        return True

    def _handle_patternrequires(self, line: str) -> bool:
        """Handle Requires with pattern macro. Return True if handled."""
        if not (match := self.reg.re_requires.match(line)) or not self.reg.re_patternmacro.search(
            line
        ):
            return False
        self._add_line_value_to('patternrequires', match.group(1), key='Requires')
        return True

    def _handle_patternrecommends(self, line: str) -> bool:
        """Handle Recommends with pattern macro. Return True if handled."""
        if not (match := self.reg.re_recommends.match(line)) or not self.reg.re_patternmacro.search(
            line
        ):
            return False
        self._add_line_value_to('patternrecommends', match.group(1), key='Recommends')
        return True

    def _handle_patternsuggests(self, line: str) -> bool:
        """Handle Suggests with pattern macro. Return True if handled."""
        if not (match := self.reg.re_suggests.match(line)) or not self.reg.re_patternmacro.search(
            line
        ):
            return False
        self._add_line_value_to('patternsuggests', match.group(1), key='Suggests')
        return True

    def _handle_patternobsoletes(self, line: str) -> bool:
        """Handle Obsoletes with pattern obsolete. Return True if handled."""
        if not (
            match := self.reg.re_obsoletes.match(line)
        ) or not self.reg.re_patternobsolete.search(line):
            return False
        self._add_line_value_to('patternobsoletes', match.group(1), key='Obsoletes')
        return True

    def _handle_requires_eq(self, line: str) -> bool:
        """Handle Requires with = version. Return True if handled."""
        if not (match := self.reg.re_requires_eq.match(line)):
            return False
        # A trailing comment is not part of the value: judge the wrapper
        # brace on the code alone, or a comment after a closed wrapper
        # hides the brace and a brace in the comment unbalances the test.
        value, trailing_comment = self._split_trailing_comment(match.group(2))
        code_line, _ = self._split_trailing_comment(line)
        if match.group(1) and value.endswith('}') and code_line.count('{') == code_line.count('}'):
            # if we were wrapped in curly definition we need to remove
            # the trailing curly bracket; only strip it when the wrapper
            # is actually closed, or a macro at the end of an unclosed
            # value would lose its own brace
            value = value[:-1]
        if trailing_comment is not None:
            value = f'{value} {trailing_comment}'
        self._add_line_value_to('requires_eq', value)
        return True

    def _handle_requires_ge(self, line: str) -> bool:
        """Handle Requires with >= version. Return True if handled."""
        if not (match := self.reg.re_requires_ge.match(line)):
            return False
        # A trailing comment is not part of the value: judge the wrapper
        # brace on the code alone, or a comment after a closed wrapper
        # hides the brace and a brace in the comment unbalances the test.
        value, trailing_comment = self._split_trailing_comment(match.group(2))
        code_line, _ = self._split_trailing_comment(line)
        if match.group(1) and value.endswith('}') and code_line.count('{') == code_line.count('}'):
            # if we were wrapped in curly definition we need to remove
            # the trailing curly bracket; only strip it when the wrapper
            # is actually closed, or a macro at the end of an unclosed
            # value would lose its own brace
            value = value[:-1]
        if trailing_comment is not None:
            value = f'{value} {trailing_comment}'
        self._add_line_value_to('requires_ge', value)
        return True

    def _handle_onelinecond_dep(self, line: str) -> bool:
        """Handle one-line conditional dependency. Return True if handled."""
        if not self.reg.re_onelinecond_dep.match(line):
            return False
        # Without a closing brace the line is the opener of a multi-line
        # conditional block, not a one-liner: the following lines belong
        # to the conditional until its closing brace. A brace that only
        # closes an inner macro does not count as the closing brace.
        # Braces in a trailing comment are not part of the line: a `# {`
        # must not turn a closed one-liner into a block opener, and a
        # `# }` must not close an opener that has no closing brace.
        code_line, _ = self._split_trailing_comment(line)
        if code_line.count('{') > code_line.count('}'):
            self._open_multilinecond(line)
            return True
        # One-line conditional dependency (%{?cond:BuildRequires: ...}) is
        # an abbreviated %if cond ... %endif block, keep it with the
        # other conditions instead of the defines at the top.
        self._add_line_to('build_conditions', self._macro_line(line))
        return True

    def _handle_define(self, line: str) -> bool:
        """Handle %define/%global/%{?cond:...} lines. Return True if handled."""
        if not (
            self.reg.re_define.match(line)
            or self.reg.re_global.match(line)
            or self.reg.re_onelinecond.match(line)
        ):
            return False
        line = self._macro_line(line)
        self._multiline_global = line.is_global
        self._open_bodies = open_macro_bodies(line)
        if line.endswith('\\') or any(self._open_bodies):
            self.multiline = True
        # a kernel_module define stays at the bottom of the preamble, and
        # so does a line referencing one: an eager %global reading such a
        # macro must not be hoisted above its definition. A bare mention
        # of the text in a value is not a reference, so it stays put.
        below_source = not self.multiline and self._is_kernel_module_line(line)
        if below_source:
            self._add_line_to('misc', line)
        else:
            self._add_line_to('define', line)

        self._record_macro_definition(line, below_source=below_source)
        return True

    # the macros the preamble tags define; a %define/%global of one of
    # these is hoisted above the tag in the output, so the tag value is
    # the one the output expands and the definition is not recorded
    _TAG_MACROS = frozenset({'name', 'version', 'release', 'epoch'})

    def _macro_refs(self, value: str) -> frozenset[str]:
        """Return the macros a value reads, through the recorded definitions."""
        refs: set[str] = set()
        pending = [value]
        while pending:
            for match in self.reg.re_simple_macro_use.finditer(pending.pop()):
                name = match.group(1) or match.group(2)
                if name not in refs:
                    refs.add(name)
                    if recorded := self._macro_values.get(name):
                        pending.append(recorded)
        return frozenset(refs)

    def _set_macro_value(self, name: str, value: str | None, eager: bool = False) -> None:
        """Record a macro value, poisoning eager %globals that read it."""
        refs = self._macro_refs(value) if eager and value is not None else frozenset()
        for eager_name, eager_refs in list(self._eager_macro_refs.items()):
            if eager_name != name and name in eager_refs:
                self._macro_values[eager_name] = None
                del self._eager_macro_refs[eager_name]
        self._macro_values[name] = value
        if refs:
            self._eager_macro_refs[name] = refs
        else:
            self._eager_macro_refs.pop(name, None)

    def _record_macro_definition(self, line: str, below_source: bool = False) -> None:
        """Record a %define/%global value for PyPI URL rewriting."""
        if below_source or self.reg.re_onelinecond.match(line):
            # emitted below Source in the output, so the value is not
            # available where the Source rewrite would use it; a
            # definition or %undefine behind a one-line condition may
            # or may not take effect: unresolvable either way. A
            # %define of a tag macro is hoisted above the tag and
            # stays ignored, an %undefine of one is not
            for name in self.reg.re_macro_definition.findall(line):
                if name not in self._TAG_MACROS:
                    self._set_macro_value(name, None)
            for name in self.reg.re_macro_undefine.findall(line):
                self._set_macro_value(name, None)
            return
        if match := self.reg.re_macro_define.match(line):
            kind, name, params, value = match.groups()
            if name in self._TAG_MACROS:
                return
            # a parametric, multiline or conditional definition, and
            # one with no value, cannot be resolved locally
            if params or value is None or self.multiline or self.condition:
                self._set_macro_value(name, None)
            else:
                self._set_macro_value(name, value, eager=kind.lower() == 'global')
        elif match := self.reg.re_macro_definition.match(line.lstrip()):
            # a definition the single-token shape does not cover, eg a
            # multi-token value: unresolvable, and it replaces any
            # earlier resolvable definition
            name = match.group(1)
            if name not in self._TAG_MACROS:
                self._set_macro_value(name, None)

    def _record_tag_macro(self, name: str, value: str) -> None:
        """Record a Name/Version/Release/Epoch tag value as its macro."""
        # a %global reading a tag macro is relocated below the tag in
        # the output, so the first tag record does not poison it; a
        # repeated tag does, as which value it expanded against is
        # then unclear
        if name in self._macro_values:
            self._set_macro_value(name, None)
        # a conditional tag, and a value that is not one token, cannot
        # be resolved locally
        if self.condition or not value or any(char.isspace() for char in value):
            self._macro_values[name] = None
        else:
            self._macro_values[name] = value
        self._eager_macro_refs.pop(name, None)

    def _handle_undefine(self, line: str) -> bool:
        """Handle %undefine, dropping the recorded macro value."""
        if not (match := self.reg.re_undefine.match(line)):
            return False
        if name := match.group(1):
            self._set_macro_value(name, None)
        self._add_line_to('misc', line)
        return True

    def _is_kernel_module_line(self, line: str) -> bool:
        """Whether the line defines or references a kernel_module macro."""
        names = self.reg.re_macro_definition.findall(line)
        names += self.reg.re_macro_reference.findall(line)
        return any(self.reg.re_kernel_module_macro.search(name) for name in names)

    def _handle_prereq(self, line: str) -> bool:
        """Handle PreReq tag. Return True if handled."""
        if not (match := self.reg.re_prereq.match(line)):
            return False
        self._add_line_value_to('prereq', match.group(1))
        return True

    def _replace_pwdutils(self, value: str) -> str:
        """Replace a dependency named pwdutils with shadow in a Requires value."""
        # Rename only a dependency token named pwdutils; other forms
        # (bundled capability, version, path) are not the package.
        dependencies, trailing_comment = self._split_trailing_comment(value)
        try:
            tokens = DependencyParser(dependencies, self.macros_with_arg).flat_out()
        except (DepParserError, NoMatchExceptionError):
            return value
        if not tokens:
            return value
        renamed: list[str] = []
        for token in tokens:
            name = 'shadow' if token.name == 'pwdutils' else token.name
            if token.operator and token.version:
                renamed.append(f'{name} {token.operator} {token.version}')
            else:
                renamed.append(name)
        value = ' '.join(renamed)
        if trailing_comment:
            value = f'{value} {trailing_comment}'
        return value

    def _handle_requires(self, line: str) -> bool:
        """Handle Requires tag, replacing pwdutils with shadow. Return True if handled."""
        if not (match := self.reg.re_requires.match(line)):
            return False
        value = match.group(1)
        if not self.condition and not self.minimal:
            value = self._replace_pwdutils(value)
        self._add_line_value_to('requires', value, key='Requires')
        return True

    def _handle_requires_phase(self, line: str) -> bool:
        """Handle Requires(phase) tag. Return True if handled."""
        if not (match := self.reg.re_requires_phase.match(line)):
            return False
        # Put the requires content properly as key for formatting
        value = match.group(2)
        if not self.condition and not self.minimal:
            value = self._replace_pwdutils(value)
        self._add_line_value_to('requires_phase', value, key=f'Requires{match.group(1)}')
        return True

    def _handle_provides(self, line: str) -> bool:
        """Handle Provides tag. Return True if handled."""
        if not (match := self.reg.re_provides.match(line)):
            return False
        self._add_line_value_to('provides_obsoletes', match.group(1), key='Provides')
        return True

    def _handle_obsoletes(self, line: str) -> bool:
        """Handle Obsoletes tag. Return True if handled."""
        if not (match := self.reg.re_obsoletes.match(line)):
            return False
        self._add_line_value_to('provides_obsoletes', match.group(1), key='Obsoletes')
        return True

    def _handle_license(self, line: str) -> bool:
        """Handle License tag with format conversion. Return True if handled."""
        if not (match := self.reg.re_license.match(line)):
            return False
        # first convert the license string to proper format and then append
        value = match.groups()[len(match.groups()) - 1]
        value = fix_license(value, self.license_conversions)
        self._has_license = True
        # only store subpkgs if they have different licenses
        if not (type(self).__name__ == 'RpmPackage' and not self.subpkglicense):
            self._add_line_value_to('license', value)
        else:
            self._drop_pending_comments()
        return True

    def _handle_release(self, line: str) -> bool:
        """Handle Release tag. Return True if handled."""
        if not (match := self.reg.re_release.match(line)):
            return False
        value = match.group(1)
        # a numeric Release is rewritten to 0 in the output, so that
        # is the value %{release} expands to there; recording the raw
        # value would rewrite a PyPI path again on the second pass
        output_value = value if re.search(r'[a-zA-Z\s]', value) else '0'
        self._record_tag_macro('release', output_value)
        self._add_line_value_to('release', output_value)
        return True

    def _handle_summary_localized(self, line: str) -> bool:
        """Handle localized Summary tag. Return True if handled."""
        if not (match := self.reg.re_summary_localized.match(line)):
            return False
        # we need to know what language we need
        language = match.group(1)
        # and what value is there
        content = match.group(2)
        self._add_line_value_to('summary_localized', content, key=f'Summary{language}')
        return True

    def _handle_group(self, line: str) -> bool:
        """Handle Group tag with validation. Return True if handled."""
        if not (match := self.reg.re_group.match(line)):
            return False
        # remove groups if requested
        if not self.minimal and self.remove_groups:
            self._drop_pending_comments()
            return True

        # validate (if we have a list of groups)
        value = match.group(1)
        if not self.minimal and self.allowed_groups:
            if (
                # no previous line yet (first line) means no FIXME is present
                self.previous_line is None
                or (self.previous_line and not self.previous_line.startswith('# FIXME'))
            ) and value not in self.allowed_groups:
                self.paragraph.current_group.append(
                    '# FIXME: use correct group or remove it,'
                    ' see "https://en.opensuse.org/openSUSE:Package_group_guidelines"'
                )
        self._add_line_value_to('group', value)
        return True

    def _handle_buildarch(self, line: str) -> bool:
        """Handle BuildArch/ExclusiveArch tags. Return True if handled."""
        if not (match := self.reg.re_buildarch.match(line)):
            return False
        value = match.group(2)
        if value.startswith('noarch'):
            self._add_line_value_to('buildarch', value)
        else:
            self._add_line_value_to('exclusivearch', value)
        return True

    def _handle_head_macros(self, line: str) -> bool:
        """Handle head macros. Return True if handled."""
        if not self.reg.re_head_macros.match(line):
            return False
        self._add_line_value_to('head', line)
        return True

    def _handle_fallback(self, line: str) -> bool:
        """Handle remaining categories via table lookup, else misc. Always handles."""
        # Serial: is the obsolete name for Epoch:; rewrite to preserve the value
        # rather than dropping it (rpm >= 4.20 rejects Serial: as unknown tag).
        if match := self.reg.re_serial.match(line):
            self._record_tag_macro('epoch', match.group(1))
            self._add_line_value_to('epoch', match.group(1))
            return True
        # loop for all other matching categories which
        # do not require special attention
        # cleanup
        for _category, regexp in self.category_to_clean.items():
            if regexp.match(line):
                # Minimal mode keeps BuildRoot: as written; the full run
                # removes the obsolete tag.
                if _category == 'buildroot' and self.minimal:
                    self._add_line_to('buildroot', line)
                else:
                    self._drop_pending_comments()
                return True

        # simple matching
        for category, regexp in self.category_to_re.items():
            if match := regexp.match(line):
                # instead of matching first group as there is only one,
                # take the last group (including "whole match" if no groups present)
                # (so I can have more advanced regexp for RPM tags)
                # the tail macros regex has no groups, so group(0) is only
                # the matched prefix: keep the whole line instead, as the
                # sibling head macros do, or arguments and trailing
                # comments would be lost
                value = line if category == 'tail' else match.group(len(match.groups()))
                if category in self._TAG_MACROS:
                    self._record_tag_macro(category, value)
                self._add_line_value_to(category, value)
                return True

        self._add_line_to('misc', line)
        return True

    def _handle_empty_line(self, line: str) -> bool:
        """Skip empty lines unless keep_space is set. Return True if handled."""
        if self.keep_space or len(line) != 0:
            return False
        self._comments_before_blank = len(self.paragraph.current_group)
        return True

    def add(self, line: str) -> None:
        """Run over options and add the determined line to proper location."""
        # a } ending a line also closes a %{?cond: block; split it off so sorting keeps it last
        content = line.rstrip()
        if (
            self._multilinecond_depth > 0
            and not (self.multiline or self._condition_continued)
            and content.endswith('}')
            and content.count('}') > content.count('{')
            and content[:-1].strip()
        ):
            RpmPreamble.add(self, content[:-1])
            RpmPreamble.add(self, '}')
            return
        line = self._complete_cleanup(line)

        if self.condition and self.reg.re_patternmacro.search(line):
            self._pattern_condition = True

        # the continued condition stays right after its %if/%elif line
        if self._handle_continued_condition(line):
            return

        # if it is multiline variable then we need to append to previous content
        # also multiline is allowed only for define lines so just cheat and
        # know ahead
        if self._handle_multiline(line):
            return

        # Join a backslash-continued dependency with its next line; the
        # backslash is invalid rpm, so the join consumes it. Runs after the
        # define/condition handlers, so those continuations are not mistaken
        # for a dependency line.
        if self._dep_continuation is not None:
            if self._is_block_closer_line(line) or self._is_dep_continuation_break_line(line):
                # A closer or a new statement ends the continued dependency
                # first: joining it would swallow the statement.
                self._flush_dep_continuation()
            else:
                code_line, trailing_comment = self._split_trailing_comment(line)
                if not code_line:
                    # A comment-only line keeps the continuation open; its
                    # comment is carried and the fragment still follows.
                    if trailing_comment:
                        carried = self._dep_continuation_comment
                        self._dep_continuation_comment = (
                            f'{carried} {trailing_comment}' if carried else trailing_comment
                        )
                    return
                # Join with exactly one space at the seam: the fragment's
                # indentation is not meaningful, so keeping it would leave
                # a gap in the joined line.
                line = f'{self._dep_continuation.rstrip()} {code_line.lstrip()}'
                self._dep_continuation = None
                comments = [c for c in (self._dep_continuation_comment, trailing_comment) if c]
                self._dep_continuation_comment = None
                if comments:
                    line = f'{line} {" ".join(comments)}'
        # Judge a trailing backslash on the code part only; inside a comment
        # it is comment text. Skip the split when the line has no backslash.
        if '\\' in line:
            code_line, trailing_comment = self._split_trailing_comment(line)
            if code_line.endswith('\\') and self._is_dep_tag_line(line):
                self._dep_continuation = code_line[:-1]
                self._dep_continuation_comment = trailing_comment
                return

        # if the line is empty, just skip it, unless keep_space is true
        if self._handle_empty_line(line):
            return

        # If we match the if else or endif we create subgroup
        # this is basically our class again until we match
        # else where we mark end of paragraph or endif
        # which mark the end of our subclass and that we can
        # return the data to our main class for at-bottom placement
        # the first handler that claims the line wins, in the
        # precedence order the _line_handlers table declares
        for handler in self._line_handlers:
            if handler(line):
                return

        # loop for all other matching categories which
        # do not require special attention
        self._handle_fallback(line)

    def _needs_license_placeholder(self) -> bool:
        """Whether flatten_output should insert a placeholder License."""
        return self.subpkglicense and not self._has_license

    def output(self, fout: IO[str], newline: bool = True, new_class: str | None = None) -> None:
        """Dump the results to the output list."""
        self._flush_dep_continuation()
        self._rewrite_pending_pypi_sources()
        lines = self.paragraph.flatten_output(self._needs_license_placeholder())
        self.lines += lines
        # Section.output only compares the name against 'RpmScriptlets'
        Section.output(self, fout, newline, new_class or '')


class RpmPreambleChunk(RpmPreamble):
    """Preamble lines (%define, %global, %bcond) between sections, not a package header."""

    def _needs_license_placeholder(self) -> bool:
        """A chunk never takes a placeholder License."""
        return False
