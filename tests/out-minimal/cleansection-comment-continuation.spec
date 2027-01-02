%install
make install

%clean
# tidy up \
rm -f %{name}.lang

%files
%{_bindir}/systemctl

%changelog
