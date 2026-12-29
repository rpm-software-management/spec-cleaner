%define plugin xdist
%define kernel_chain %{kernel_ref}
%define stale old
  %define stale foo bar
%global srcname requests
%define base pytest
%define chain %{base}-%{plugin}
%define cyclic_a %{cyclic_b}
%define cyclic_b %{cyclic_a}
%define gone gone
%define param(x) param
%define shellname %(echo shellname)
%{?with_oneline:%define oneline_name oneline}
%if 0%{?suse_version}
%define conditional_name conditional
%endif
%define late_name late
%define plugin other
Name:           python-%{srcname}
Version:        1.0
Source0:        https://files.pythonhosted.org/packages/source/r/requests/%{srcname}-%{version}.tar.gz
Source1:        https://files.pythonhosted.org/packages/source/p/pytest-other/pytest-%{plugin}-%{version}.tar.gz
Source2:        https://files.pythonhosted.org/packages/source/p/python-requests/%{name}-%{version}.tar.gz
Source3:        https://files.pythonhosted.org/packages/source/p/pytest-other/%{chain}-%{version}.tar.gz
Source4:        https://files.pythonhosted.org/packages/source/l/late/%{late_name}-%{version}.tar.gz
Source5:        https://pypi.io/packages/source/u/%{unknown}/%{unknown}-%{version}.tar.gz
Source6:        https://pypi.io/packages/source/c/%{conditional_name}/%{conditional_name}-%{version}.tar.gz
Source7:        https://pypi.io/packages/source/c/%{cyclic_a}/%{cyclic_a}-%{version}.tar.gz
Source8:        https://pypi.io/packages/source/g/%{gone}/%{gone}-%{version}.tar.gz
Source9:        https://pypi.io/packages/source/p/%param/%param-%{version}.tar.gz
Source10:       https://pypi.io/packages/source/s/%{shellname}/%{shellname}-%{version}.tar.gz
Source11:       https://pypi.io/packages/source/o/%{oneline_name}/%{oneline_name}-%{version}.tar.gz
Source12:       https://pypi.io/packages/source/o/%{stale}/%{stale}-%{version}.tar.gz
Source13:       https://pypi.io/packages/source/r/%{kernel_module_name}/%{kernel_module_name}-%{version}.tar.gz
Source14:       https://pypi.io/packages/source/r/%{kernel_ref}/%{kernel_ref}-%{version}.tar.gz
Source15:       https://pypi.io/packages/source/r/%{kernel_chain}/%{kernel_chain}-%{version}.tar.gz
%define kernel_module_name requests
%define kernel_ref %{kernel_module_name}
%undefine gone

%changelog
