%install
make install

%clean
rm -rf "%{buildroot} #"

%files
%{_bindir}/main
