#
# The match-pattern argument of sed(1)/grep(1) carries literals that
# match upstream text or source-tree paths: the path-rewrite pass
# must leave them alone, while paths elsewhere on the line are still
# rewritten. A file argument after the pattern still rewrites.
#
Name:           sed-grep-pattern
Version:        1.0
Release:        0
Summary:        sed/grep match patterns keep their paths literal
License:        MIT
URL:            https://example.org/sed-grep-pattern

%description
Sed/grep match patterns keep their paths literal.

%install
sed -i 's|/usr/share/doc|/usr/share/man|' file
grep -r '/usr/share/doc' .
sed 's:/usr/bin/foo:/usr/bin/bar:' /usr/share/doc/file
grep -e '/usr/share/a' -e '/usr/lib64/b' file
sed -e 's|/usr/share/a|x|' /usr/share/doc/file
sed -i -e 's|/usr/lib|y|' \
  -e 's|/usr/share|z|' file
sed -i \
  's|/usr/lib64|x|' file
install -D foo /usr/share/doc/foo
bash -lc 'sed "s|/usr/share/doc|x|" file'
env -S "sed 's|/usr/share/doc|x|' file"
bash -c "sed 's|/usr/share/doc|x|' /usr/share/doc/file"

%changelog
