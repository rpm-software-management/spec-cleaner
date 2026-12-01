%define plain 1
Name:           global-late-multiline-condition
Version:        1.0
Release:        0
%global tarver %{version}
%{?with_foo:
%global fooflags --foo-%{tarver}
BuildRequires:  bar
}
Summary:        Test a multi-line conditional block moves whole
License:        MIT
URL:            https://example.org
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source:         foo-%{tarver}.tar.gz

%description
Test.

%changelog
