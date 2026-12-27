# vim: set ts=4 sw=4 et: coding=UTF-8

# Copyright (c) 2015, SUSE LINUX Products GmbH, Nuernberg, Germany
# All rights reserved.
# See COPYING for details.

"""Spec-cleaner formatting module."""

import argparse
import logging
import os
import sys
from datetime import datetime
from typing import Any

from .rpmcleaner import RpmSpecCleaner
from .rpmexception import RpmExceptionError, RpmWrongArgsError

__version__ = '1.3.4'


def process_args(argv: list[str]) -> dict[str, Any]:
    """
    Parse and process commandline arguments.

    Args:
        argv: A list of passed arguments.

    Returns:
        A dict mapping arguments to the corresponding values.

    Raises:
        RpmWrongArgsError: If the specfile doesn't exist or
                      if the output file already exists but '--force' option (overwrite the output) wasn't used.
    """
    parser = argparse.ArgumentParser(
        prog='spec-cleaner',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description='Cleans the given spec file according to style guide and returns the result. If "#nospeccleaner"'
        'tag is used in the spec file than the spec file will not be cleaned. A spec file whose header comment'
        'block declares it auto generated will not be cleaned either.',
    )

    # Make the -d, -i, and -o exclusive as we can do only one of those
    output_group = parser.add_mutually_exclusive_group()

    parser.add_argument('specfile', metavar='SPEC', type=str, help='spec file to beautify')
    parser.add_argument(
        '-c',
        '--cmake',
        action='store_true',
        help='convert dependencies to their cmake() counterparts, requires bit more of cleanup in spec afterwards.',
    )
    output_group.add_argument(
        '-d',
        '--diff',
        action='store_true',
        help='run the diff program to show differences between new and original specfile.',
    )
    parser.add_argument(
        '--diff-prog',
        default='vimdiff',
        help='specify the diff binary to call with diff option.',
    )
    parser.add_argument(
        '--debug',
        action='store_true',
        help='enable debug logging to stderr.',
    )
    parser.add_argument(
        '-f',
        '--force',
        action='store_true',
        help='overwrite the output file if already exist.',
    )
    output_group.add_argument(
        '-i',
        '--inline',
        action='store_true',
        help='inline the changes directly to the parsed file.',
    )
    parser.add_argument(
        '-m',
        '--minimal',
        action='store_true',
        help='run in minimal mode that does not do anything intrusive (ie. just sets the Copyright)',
    )
    parser.add_argument(
        '--no-curlification',
        action='store_true',
        help='do not convert variables bracketing (%%{macro}) and keep it as it was on the input',
    )
    parser.add_argument(
        '--no-copyright',
        action='store_true',
        help='does nothing, existing option to keep compatibility with older versions, use --suse-copyright to modify the copyright header.',
    )
    parser.add_argument(
        '--suse-copyright',
        action='store_true',
        help='Include official SUSE copyright',
    )
    parser.add_argument(
        '--remove-groups', action='store_true', help='remove groups from the specfile.'
    )
    parser.add_argument(
        '--copyright-year',
        metavar='YYYY',
        type=int,
        default=datetime.now().year,
        help='year to insert into the copyright header when re-generating it',
    )
    output_group.add_argument(
        '-o',
        '--output',
        default='',
        help='specify the output file for the cleaned spec content.',
    )
    parser.add_argument(
        '-p',
        '--pkgconfig',
        action='store_true',
        help='convert dependencies to their pkgconfig() counterparts, requires bit more of cleanup in spec afterwards.',
    )
    parser.add_argument(
        '--perl',
        action='store_true',
        help='convert dependencies to their perl() counterparts on Perl packages, highly expansive use carefully',
    )
    parser.add_argument(
        '-t',
        '--tex',
        action='store_true',
        help='convert dependencies to their tex() counterparts (only packages mapping to a single file), requires verification of the output afterwards.',
    )
    parser.add_argument(
        '-v',
        '--version',
        action='version',
        version=__version__,
        help='show package version and exit',
    )
    parser.add_argument(
        '-k',
        '--keep-space',
        action='store_true',
        help='keep empty lines in preamble intact.',
    )

    # print help if there is no argument
    if len(argv) < 1:
        parser.print_help()
        sys.exit(0)

    options = parser.parse_args(args=argv)

    # the spec must exist for us to do anything
    if not os.path.exists(options.specfile):
        raise RpmWrongArgsError(f'{options.specfile} does not exist.')

    # the path for output must exist and the file must not be there unless
    # force is specified
    if options.output:
        options.output = os.path.expanduser(options.output)
        if not options.force and os.path.exists(options.output):
            raise RpmWrongArgsError(f'{options.output} already exists.')
        if os.path.isdir(options.output):
            raise RpmWrongArgsError(f'{options.output} is a directory.')
        parent = os.path.dirname(options.output) or '.'
        if not os.path.isdir(parent):
            if os.path.exists(parent):
                raise RpmWrongArgsError(f'{parent} is not a directory.')
            raise RpmWrongArgsError(f'{parent} does not exist.')

    # convert options to dict
    options_dict = vars(options)
    return options_dict


def _configure_logging(debug: bool) -> None:
    """
    Apply the CLI logging level to the spec_cleaner logger hierarchy.

    Debug records go to stderr so stdout stays the cleaned spec. The level
    is set on every run, so a debug run does not leak into a later plain
    run in the same process, and the handler is replaced so it writes to
    the current stderr rather than one captured by an earlier run.
    """
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.DEBUG if debug else logging.ERROR)
    logger.propagate = False
    for handler in list(logger.handlers):
        if handler.name == 'spec-cleaner-cli':
            logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name('spec-cleaner-cli')
    handler.setFormatter(logging.Formatter('%(levelname)s:%(name)s:%(message)s'))
    logger.addHandler(handler)


def main() -> int:
    """
    Run main function.

    It calls argument parsing ensures their sanity and then creates
    RpmSpecCleaner object that works with passed spec file.
    """
    try:
        options = process_args(sys.argv[1:])
    except RpmWrongArgsError as exception:
        sys.stderr.write(f'ERROR: {exception}\n')
        return 1

    _configure_logging(options['debug'])

    try:
        cleaner = RpmSpecCleaner(options)
        cleaner.run()
    except RpmExceptionError as exception:
        sys.stderr.write(f'ERROR: {exception}\n')
        return 1

    return 0
