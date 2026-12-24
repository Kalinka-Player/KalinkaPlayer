# Built in-place from the source tree (no tarball):
#   rpmbuild -bb --build-in-place --define "package_version X.Y.Z" \
#     rpm/kalinka-transcoder.spec
# See scripts/build_rpm.sh. Symbols land in the -debuginfo subpackage, so the
# main package ships a stripped binary.

Name:           kalinka-transcoder
Version:        %{package_version}
Release:        1%{?dist}
Summary:        Kalinka Music Player transcoder
License:        GPL-3.0-or-later
URL:            https://github.com/Kalinka-Player/KalinkaPlayer

BuildRequires:  cmake >= 3.28
BuildRequires:  gcc-c++
BuildRequires:  protobuf-devel
BuildRequires:  protobuf-lite-devel
BuildRequires:  protobuf-compiler
BuildRequires:  boost-devel
BuildRequires:  spdlog-devel
BuildRequires:  openssl-devel
BuildRequires:  libcurl-devel
BuildRequires:  curlpp-devel
BuildRequires:  flac-devel
BuildRequires:  libvorbis-devel
BuildRequires:  libxml2-devel
BuildRequires:  faad2-devel
BuildRequires:  libmpcdec-devel
BuildRequires:  soxr-devel
BuildRequires:  highway-devel
BuildRequires:  pkgconf-pkg-config
BuildRequires:  systemd-rpm-macros
%{?systemd_requires}

%description
Converts tracks for the Kalinka server on the same machine, for outputs that
cannot play them as they are, and decodes audio for its plugins.

%build
%cmake -DCMAKE_BUILD_TYPE=Release -DKALINKA_VERSION="%{package_version}"
%cmake_build --target kalinka-transcoder

%install
%cmake_install
install -D -m 644 scripts/kalinka-transcoder.service %{buildroot}%{_unitdir}/kalinka-transcoder.service
install -D -m 644 rpm/kalinka-transcoder.sysusers %{buildroot}%{_sysusersdir}/kalinka-transcoder.conf

%pre
%sysusers_create_compat rpm/kalinka-transcoder.sysusers

%post
%systemd_post kalinka-transcoder.service
# Mirror the deb: a fresh install brings the transcoder up immediately.
if [ $1 -eq 1 ]; then
    systemctl enable --now kalinka-transcoder.service || :
fi

%preun
%systemd_preun kalinka-transcoder.service

%postun
%systemd_postun_with_restart kalinka-transcoder.service

%files
%license %{_docdir}/%{name}/PFFFT-LICENSE.txt
%license %{_docdir}/%{name}/libsmb2-COPYING.txt
%license %{_docdir}/%{name}/libsmb2-LGPL-2.1.txt
%{_bindir}/kalinka-transcoder
%{_unitdir}/kalinka-transcoder.service
%{_sysusersdir}/kalinka-transcoder.conf

%changelog
* Thu Dec 24 2026 Dmitry Savin <envelsavinds@gmail.com> - 0.1.0-1
- Initial package
