%{?!_fillupdir:%define _fillupdir %{_localstatedir}/adm/fillup-templates}
%if 0%{?suse_version} == 1110
# _libexecdir points to /usr/lib64 for SLE11
%define _libexecdir /lib
%endif
Version:        2.8.2
%ifpython2
Release:        0
%endif
Summary:        AppArmor userlevel parser utility
License:        GPL-2.0-or-later
Group:          Productivity/Networking/Security
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source0:        apparmor-%{version}.tar.gz
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source1:        apparmor-%{version}.tar.gz.asc
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source2:        %{name}.keyring
BuildRequires:  bbb
BuildRequires:  pkgconfig
BuildRequires:  python
Requires:       insserv
%if %{distro} == "suse"
# FIXME: use proper Requires(pre/post/preun/...)
PreReq:         %insserv_prereq
PreReq:         aaa_base
%endif
%{if %{with editor}}
BuildRequires:  gcc-c++
BuildRequires:  update-desktop-files
%ifarch ppc64
Requires:       naughty-stuff
%endif # test commentary
%endif
%if (0%{?suse_version} && 0%{?suse_version} >= 1210)
Requires:       wine
%endif
%if %{?pkg_vcmp:%pkg_vcmp java-devel >= 9}%{!?pkg_vcmp:0}
Requires:       other
%endif
%if (0%{?sle_version} == 120100 && 0%{?is_opensuse} == 0) || 0%{?suse_version} == 1310
Requires:       something
%endif

%changelog
