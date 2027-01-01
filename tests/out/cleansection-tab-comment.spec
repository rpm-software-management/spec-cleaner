%install
%make_install

%clean
rm -rf %{buildroot}	# tidy \
rm -f %{name}.lang

%files
%{_bindir}/systemctl

%changelog
