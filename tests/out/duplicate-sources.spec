Name:           duplicate-sources
Version:        1.0
Release:        0
Summary:        Merge duplicated sources without losing other sources
License:        MIT
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
# listed twice by mistake
Source:         %{name}-%{version}.tar.gz
Source1:        extra.tar.gz

%description
Duplicated sources are merged into one line, keeping the comment.

%changelog
