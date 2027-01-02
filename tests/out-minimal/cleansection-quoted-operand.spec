%install
make install

%clean
rm -rf %{buildroot} -- "#foo"

%files
%{_bindir}/main

%changelog
