# shellcheck shell=bash
#
# Builds the deb or rpm of a C++ program, on (a container of) the distribution
# it is for: the binary links that one's library versions.
#
# Run from the package's directory, which holds DEBIAN/{control.in,postinst,prerm}
# and rpm/<name>.spec.

# Usage: build_native_deb <name> <version> <stage function>
# The stage function gets the package's root, with what CMake installs in it.
# BUILD_DIR moves the build tree.
build_native_deb() {
    local name=$1 version=$2 stage=$3
    local build_dir="${BUILD_DIR:-build-release}" root="$PWD/$1-$2"
    local arch platform target shlib_work shlibdeps

    echo "Building $name $version"
    arch=$(dpkg --print-architecture)
    # Subshell: os-release defines a VERSION of its own.
    platform=$(
        # shellcheck disable=SC1091
        [ -r /etc/os-release ] && . /etc/os-release
        echo "${ID:-unknown}-${VERSION_ID:-${VERSION_CODENAME:-unknown}}"
    )
    target="$name-$version.$platform.$arch.deb"

    cmake -S . -B "$build_dir" -DCMAKE_BUILD_TYPE=Release -DKALINKA_VERSION="$version"
    cmake --build "$build_dir" -j "$(nproc)" --target "$name"

    rm -rf "$root"
    mkdir -p "$root/DEBIAN"
    DESTDIR="$root" cmake --install "$build_dir" --prefix /usr
    strip --strip-unneeded "$root/usr/bin/$name"
    "$stage" "$root"

    # Depends from what the stripped binary actually links on this distro.
    shlib_work=$(mktemp -d)
    mkdir -p "$shlib_work/debian"
    # shellcheck disable=SC2016
    printf 'Source: %s\n\nPackage: %s\nArchitecture: any\nDepends: ${shlibs:Depends}\n' \
        "$name" "$name" > "$shlib_work/debian/control"
    shlibdeps=$(cd "$shlib_work" \
        && dpkg-shlibdeps -O --ignore-missing-info "$root/usr/bin/$name" 2> /dev/null \
        | sed -n 's/^shlibs:Depends=//p') || true
    rm -rf "$shlib_work"
    if [ -z "$shlibdeps" ]; then
        echo "Error: dpkg-shlibdeps must resolve this distribution's library dependencies." >&2
        return 1
    fi
    echo "Library deps: $shlibdeps"

    sed "s/@ARCH@/$arch/; s/@VERSION@/$version/; s|@SHLIBDEPS@|$shlibdeps|" \
        DEBIAN/control.in > "$root/DEBIAN/control"
    install -m 755 DEBIAN/postinst DEBIAN/prerm "$root/DEBIAN/"

    dpkg-deb --root-owner-group --build "$root" "$target"
    rm -rf "$root"
    echo "Successfully built: $target"
}

# rpmbuild --build-in-place litters the source dir with find-debuginfo lists
# and its cmake build tree. Cleared going in as well as coming out: that tree
# caches the source path, the path carries the version, and one left behind by
# an interrupted build fails the next one at a different version.
_clean_rpm_litter() {
    rm -rf redhat-linux-build
    rm -f debugfiles.list debuglinks.list debugsourcefiles.list debugsources.list elfbins.list
}

# Usage: build_native_rpm <name> <version>
# The spec gets the version as %{package_version}. Symbols go to -debuginfo.
build_native_rpm() {
    local name=$1 version=$2 topdir="$PWD/build-rpm" rpm

    echo "Building $name $version"
    rm -rf "$topdir"
    _clean_rpm_litter
    rpmbuild -bb --build-in-place \
        --define "package_version $version" \
        --define "_topdir $topdir" \
        "rpm/$name.spec"

    rpm=$(find "$topdir/RPMS" -name "$name-$version*.rpm" \
        ! -name '*debuginfo*' ! -name '*debugsource*' -print -quit)
    if [ -z "$rpm" ]; then
        echo "Error: rpmbuild produced no package." >&2
        return 1
    fi
    cp "$rpm" .
    _clean_rpm_litter
    echo "Successfully built: $(basename "$rpm")"
}
