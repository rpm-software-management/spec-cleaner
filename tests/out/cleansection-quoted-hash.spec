%install
%make_install

%clean
rm -rf "%{buildroot} #"

%files
%{_bindir}/main

%changelog
