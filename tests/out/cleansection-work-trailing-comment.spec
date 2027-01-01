%install
%make_install

%clean
rm -f extra
# files
%files
%{_bindir}/main

%changelog
