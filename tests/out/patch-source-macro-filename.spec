#
# A macro inside a Patch:/Source: filename ties the file on disk to the
# macro value: when Version: moves, the file must be renamed to match.
# Full mode flags such local files with a FIXME comment. A URL source
# stays quiet even with a macro in its filename: the file is fetched
# from the URL, so nothing is renamed by hand, and that form is the
# standard Source line. A macro in the directory part of a URL, one
# mentioned in a trailing comment, and a macro call with arguments
# all stay quiet as well, as do plain filenames.
#
Name:           patch-source-macro-filename
Version:        1.0
Release:        0
Summary:        Macros in Patch/Source filenames are flagged
License:        MIT
URL:            https://example.org/patch-source-macro-filename
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source0:        %{name}-%{version}.tar.gz
Source1:        plain.tar.gz
Source2:        https://example.org/%{name}-%{version}.tar.gz
Source3:        https://example.org/%{name}/%{version}/file.tar.gz
Source4:        https://example.org/foo.tar.gz # uses %{version} here
Source5:        %{sbt_ivy_artifact} process
# FIXME: do not use a macro in the Patch: filename; the file on disk must be renamed when the macro value changes
Patch0:         fix-%{version}.patch
Patch1:         plain.patch
# FIXME: do not use a macro in the Patch: filename; the file on disk must be renamed when the macro value changes
Patch2:         fix-%{version}.patch
Patch3:         100%%-coverage.patch
# FIXME: do not use a macro in the Patch: filename; the file on disk must be renamed when the macro value changes
Patch:          unnumbered-%{version}.patch

%description
Macros in Patch/Source filenames are flagged.

%changelog
