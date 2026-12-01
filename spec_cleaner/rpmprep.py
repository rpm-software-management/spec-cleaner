# vim: set ts=4 sw=4 et: coding=UTF-8

import re

from .rpmsection import Section


class RpmPrep(Section):
    """
    A class providing methods for %prep section cleaning.

    It simplifies %setup and %patch lines.
    """

    shell_section = True

    def add(self, line: str) -> None:
        """Executes the format operations for the Prep phase."""
        line = self._complete_cleanup(line)
        line = self._cleanup_setup(line)
        if not self.minimal:
            line = self._cleanup_autosetup(line)
            line = self._prepare_patch(line)
            line = self._remove_dephell_call(line)
        # cleaned twice on purpose: the transforms above re-dirty the line
        Section.add(self, line)

    def _cleanup_setup(self, line: str) -> str:
        """
        Remove the useless stuff from %setup line.

        Args:
            line: A string representing a line to process.

        Return:
            The processed line.
        """
        # NOTE: not using regexp as this covers 99% cases for now
        if line.startswith('%setup'):
            # drop -q also from flag clusters like -qa1, it is re-added in front
            args = ['-' + arg[2:] if arg.startswith('-q') else arg for arg in line.split()]
            line = ' '.join(arg for arg in args if arg != '-')
            line = self.reg.re_setup.sub(' ', line)
            line = self.strip_useless_spaces(line)
            line = line.replace('%setup', '%setup -q')

        return line

    def _cleanup_autosetup(self, line: str) -> str:
        """
        Rewrite a bare %autosetup to %autosetup -p1.

        A bare %autosetup passes no -p option, so patch(1) falls back
        to its strip-all heuristic, which misroutes or skips hunks,
        notably for a patch touching a subdirectory file. This rewrite
        follows the policy that git-style a/ and b/ patches dominate:
        specs with plain-path or -p0-style patches must already spell
        -p0 explicitly. An explicit -p level of any value is left
        alone, and any other options are preserved.

        Args:
            line: A string representing a line to process.

        Return:
            The processed line.
        """
        if line.startswith('%autosetup') and (
            len(line) == len('%autosetup') or line[len('%autosetup')] in ' \t'
        ):
            if not self._has_autosetup_p_option(line.split()[1:]):
                line = line.replace('%autosetup', '%autosetup -p1', 1)

        return line

    @staticmethod
    def _has_autosetup_p_option(args: list[str]) -> bool:
        """
        Check whether %autosetup arguments already set a strip level.

        Args:
            args: The %autosetup arguments, without the macro itself.

        Return:
            True if a -p option is given, False otherwise.
        """
        args_iter = iter(args)
        for arg in args_iter:
            if arg.startswith('#'):
                # a trailing comment: nothing after it is an option
                return False
            if arg == '--':
                # end of options: nothing after it is an option
                return False
            if not arg.startswith('-') or arg.startswith('--') or len(arg) < 2:
                continue
            for index, letter in enumerate(arg[1:], start=1):
                if letter == 'p':
                    # -p with a separate value, a glued value, or inside
                    # a flag cluster, e.g. '-p 1', '-p1' and '-vp1'
                    return True
                if letter in 'abnS':
                    # the rest of this token is that option's argument,
                    # e.g. the 'p1' in '-np1'; a bare -a/-b/-n/-S takes
                    # the next token as its value instead
                    if index == len(arg) - 1:
                        next(args_iter, None)
                    break
        return False

    def _remove_dephell_call(self, line: str) -> str:
        """
        Replace direct dephell calls with macro call.

        Args:
            line: A string representing a line to process.

        Return:
            The processed line.
        """
        if self.reg.re_dephell_setup.match(line):
            # %dephell_gensetup generates setup.py from pyproject.toml,
            # so only rewrite a conversion in that direction; a reverse
            # conversion or custom file names must be left alone
            if re.search(
                r'--from(?:=|\s+)["\']?(?:\./)?pyproject\.toml["\']?(?:\s|$)', line
            ) and re.search(r'--to(?:=|\s+)["\']?(?:\./)?setup\.py["\']?(?:\s|$)', line):
                line = '%dephell_gensetup'

        return line

    def _prepare_patch(self, line: str) -> str:
        """
        Convert patchlines to something pretty.

        E.g. it converts "%patch50 -p10" to "%patch -P 50 -p10" and so on.

        Args:
            line: A string representing a line to process.

        Return:
            The line with pretty patchlines.
        """
        # -p0 is default, but only as a standalone token: a blind
        # substring replace would also eat '-p01' (strip level 1,
        # patch 0) or a '-b' suffix containing '-p0'
        if line.startswith('%patch'):
            line = re.sub(r'(?<!\S)-p0(?!\S)', '', line)
        # %patch without a patch number was %patch0 before, convert to %patch0 for the reges
        if (line.startswith('%patch ') or line == '%patch') and not self._has_patch_number(line):
            line = line.replace('%patch', '%patch0')

        # convert the %patch50 -p10 to %patch -P 50 -p10
        match = self.reg.re_patch_prep.match(line)
        if match:
            line = self.strip_useless_spaces(f'%patch -P {match.group(1)} {match.group(2)}')

        return line

    @staticmethod
    def _has_patch_number(line: str) -> bool:
        """
        Check whether a %patch line names its patch by -P or as a positional argument.

        Args:
            line: A string representing a line to process.

        Return:
            True if the patch number is given, False otherwise.
        """
        args = iter(line.split()[1:])
        for arg in args:
            if arg.startswith('-P'):
                return True
            if arg in ('-p', '-b', '-z', '-F', '-d', '-o'):
                # the option value is not a patch number
                next(args, None)
            elif not arg.startswith('-'):
                return True
        return False
