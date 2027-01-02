%clean
rm -rf %{buildroot}

%{__brp} -e %{buildroot}
rm -f %{buildroot}%{_datadir}/doc

   # an indented comment is kept above the next section

%post
echo installed

%changelog
