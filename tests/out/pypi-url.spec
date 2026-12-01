Source0:        https://files.pythonhosted.org/packages/source/s/src/src-%{version}.tar.bz2
Source1:        http://github.com/release/src-%{version}.tar.bz2
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source2:        src-%{version}.tar.bz2
Source3:        http://pypi.python.org/packages/source/s/src/%{modname}-%{version}.tar.bz2

%changelog
