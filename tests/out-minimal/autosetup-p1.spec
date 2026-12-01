Name:           autosetup-p1
Version:        1.0
Release:        0
Summary:        Rewrite bare %autosetup to %autosetup -p1
License:        MIT
URL:            https://example.com
Patch0:         zero.patch
Patch1:         one.patch

%description
A bare %autosetup passes no -p option, so patch(1) falls back to its
strip-all heuristic, which misroutes or skips hunks, notably for a
patch touching a subdirectory file, so it is rewritten to
%autosetup -p1.

%prep
%autosetup
%autosetup -p1
%autosetup -p0
%autosetup -p 1
%autosetup -n %{name}-%{version}
%autosetup -S git_am
%autosetup -vp1
%autosetup -Tp1
%autosetup -p%{level}
%autosetup -np1
%autosetup -Sp1
%autosetup # use -p1

%autosetup foo -p1
%autosetup --quiet
%autosetup -
%autosetup -- -p1

%changelog
