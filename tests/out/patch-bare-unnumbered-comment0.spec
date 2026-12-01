# an unnumbered Patch applied by a bare %patch must be renumbered to Patch0
Name:           patch-bare-unnumbered-comment0
Version:        1.0
Release:        0
Summary:        Test package
License:        MIT
URL:            https://example.org/patch-bare-unnumbered-comment0
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source0:        foo-%{version}.tar.gz
#Patch0:        commented-out.patch
Patch0:         unnumbered.patch

%description
Test package.

%prep
%setup -q
%patch -P 0

%build

%files

%changelog
