%install
%make_install

%clean
%if 0%{?suse_version}
rm -f extra
%else
%files
%{_bindir}/main
%endif

%changelog
