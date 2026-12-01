%global srcname requests
%global upstream_version 2.3.4
%global unrelated foo
Name:           python-%{srcname}
Version:        %{upstream_version}
Release:        0
%global majmin %(echo %{version} | cut -d. -f1-2)
%global docdir %{srcname}-%{majmin}
%if "%{majmin}" == "2.3"
%define newapi 1
%endif
Summary:        Global dependencies
License:        MIT
URL:            https://example.org
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source:         %{srcname}-%{version}.tar.gz
Requires:       %docdir

%description
Test.

%changelog
