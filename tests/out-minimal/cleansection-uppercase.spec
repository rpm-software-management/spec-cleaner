%install
make install

%CLEAN
rm -rf %{buildroot}
rm -f %{name}.lang debugfiles.list

%files
%{_bindir}/systemctl

%changelog
