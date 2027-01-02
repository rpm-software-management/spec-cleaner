%install
%make_install

%clean
# tidy up \
rm -f %{name}.lang

%files
%{_bindir}/systemctl

%changelog
