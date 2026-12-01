Name:           global-late-conditional-version
Release:        0
%if 0%{?suse_version} > 1500
Version:        2.0.1
%global shortver %(echo %{version} | cut -d. -f1-2)
%else
Version:        1.0.1
%global shortver %(echo %{version} | cut -d. -f1-2)
%endif
Summary:        Test a global stays below the Version tag of its own branch
License:        MIT
URL:            https://example.org
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source:         foo-%{version}.tar.gz
Provides:       short(%{shortver})

%description
Test.

%changelog
