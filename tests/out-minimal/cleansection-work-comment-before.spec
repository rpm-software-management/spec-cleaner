%install
make install

# cleanup
%clean
rm -f extra

%files
%{_bindir}/main

%changelog
