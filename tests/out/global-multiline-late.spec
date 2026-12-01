%global desc \
Some long text \
continued here.
%define lazy \
%global notmoved %{version}
Name:           globalmultiline
Version:        1.0
Release:        0
%global tarver %{version}
%global short_version %(echo %{version} | cut -d. -f1-2)
%global _description %{expand:
Built from version %{version}.
}
%global longdesc \
Version %{version} text \
continued here.
Summary:        Multiline global order
License:        MIT
URL:            https://example.org
# FIXME: do not use a macro in the Source: filename; the file on disk must be renamed when the macro value changes
Source:         foo-%{tarver}.tar.gz

%description %{_description}

%changelog
