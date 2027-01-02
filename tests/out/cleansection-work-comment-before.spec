%install
%make_install

# cleanup
%clean
rm -f extra

%files
%{_bindir}/main

%changelog
