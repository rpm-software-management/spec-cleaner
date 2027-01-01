%install
%make_install

%clean
rm -rf %{buildroot}
rm -f %{name}.lang debugfiles.list debuglinks.list debugsourcefiles.list debugsources.list elfbins.list

%files
%{_bindir}/systemctl

%changelog
