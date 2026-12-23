#!/bin/bash
set -euo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none

stop() {
    echo "Cleanup stopped. $*" >&2
    exit 1
}

check_boot() {
    [[ ! -e /run/reboot-required && ! -e /run/kalinka-os-updated ]] ||
        stop "Restart the streamer before cleanup."
    if [[ -e $STATE_DIRECTORY/os-cleanup-pending ]]; then
        local previous current
        previous=$(cat "$STATE_DIRECTORY/os-cleanup-pending")
        current=$(cat /proc/sys/kernel/random/boot_id)
        [[ ${#current} == 36 && ${#previous} == 36 && $current != "$previous" ]] ||
            stop "The streamer has not restarted since the update."
    fi
}

# APT runs this hook under the package lock, immediately before calling dpkg.
verify() {
    local line pkg old arch direction new next action
    if ! IFS= read -r line || [[ $line != 'VERSION 3' ]]; then
        stop "Unexpected APT hook version."
    fi
    while IFS= read -r line && [[ -n $line ]]; do :; done
    while read -r pkg old arch _ direction new next _ action; do
        [[ $direction == '>' && $new == - && $next == - && $action == '**REMOVE**' ]] ||
            stop "Unexpected change to $pkg."
        echo "$pkg $old $arch"
    done | sort > "$KALINKA_CLEANUP_DIR/actual"
    cmp -s "$KALINKA_CLEANUP_DIR/plan" "$KALINKA_CLEANUP_DIR/actual" ||
        stop "APT changed its removal plan."
    check_boot
    touch "$KALINKA_CLEANUP_DIR/verified"
}

check_kernels() {
    local plan=$1 installed=$2 running current flavour fallback="" release pkg
    local abi='^([0-9]+\.[0-9]+\.[0-9]+(-[0-9]+)?(\+[a-zA-Z0-9.]+)?)(-.*)?$'
    if ! grep -q '^linux-' "$plan"; then return; fi
    running=$(uname -r)
    [[ $running =~ $abi ]] || stop "Unrecognised running kernel $running."
    current=${BASH_REMATCH[1]}
    flavour=${BASH_REMATCH[4]}
    grep -Fq "installed|linux-image-$running|" "$installed" ||
        stop "Cannot identify the installed package for $running."
    while IFS='|' read -r state pkg _; do
        [[ $state == installed && $pkg == linux-image-* ]] || continue
        release=${pkg#linux-image-}
        [[ $release =~ $abi && ${BASH_REMATCH[4]} == "$flavour" ]] || continue
        release=${BASH_REMATCH[1]}
        if dpkg --compare-versions "$release" gt "$current"; then
            stop "A newer kernel is installed. Boot it before cleanup."
        fi
        if dpkg --compare-versions "$release" lt "$current" &&
            { [[ -z $fallback ]] || dpkg --compare-versions "$release" gt "$fallback"; }; then
            fallback=$release
        fi
    done < "$installed"
    [[ -n $fallback ]] || stop "No fallback kernel found for $running."
    echo ">> Keeping running kernel $running and fallback $fallback$flavour"
    while read -r pkg _; do
        [[ $pkg == linux-* ]] || continue
        [[ $pkg =~ ^linux-(base|headers|image|kbuild|modules|modules-extra)-([0-9].*)$ ]] ||
            stop "Cannot safely remove $pkg."
        release=${BASH_REMATCH[2]}
        if [[ ! $release =~ $abi ]] || ! dpkg --compare-versions "${BASH_REMATCH[1]}" lt "$fallback"; then
            stop "$pkg is not older than the fallback kernel."
        fi
    done < "$plan"
}

validate() {
    awk '
        function stop(reason) { failed=1; print "Cleanup stopped. " reason > "/dev/stderr"; exit 1 }
        FILENAME == ARGV[1] { auto[$1]=1; next }
        FILENAME == ARGV[2] {
            split($0, f, "|")
            if (f[1] != "installed") next
            name=f[2]; arch=f[4]
            if (f[5] == "yes" || f[6] == "yes" || f[7] ~ /^(required|important)$/) protected[name]=1
            if (auto[name] || auto[name ":" arch]) {
                versions[name ":" arch]=f[3]
                if (name in arches) arches[name]="ambiguous"
                else arches[name]=arch
            }
            next
        }
        /^0 upgraded, 0 newly installed, [0-9]+ to remove/ { expected=$6; summary=1 }
        /^(Inst|Purg|Conf) / { stop("Unexpected change to " $2 ".") }
        /^Remv / {
            split($2, p, ":")
            name=p[1]; arch=(p[2] ? p[2] : arches[name])
            if (name ~ /^(kalinka|libpython3|python3([.][0-9]+)?(-minimal|-venv)?$|linux-firmware|raspi-firmware|raspberrypi-|firmware-|grub-|systemd|network-manager|libasound2)/ || protected[name])
                stop("Protected package " name ".")
            version=versions[name ":" arch]
            if (!version || $3 != "[" version "]") stop("Cannot verify automatic installation of " $2 ".")
            print name, version, arch
            count++
        }
        END { if (!failed && (!summary || count != expected)) stop("Cannot verify the complete APT removal plan.") }
    ' "$1/auto" "$1/installed" "$1/simulation" | sort > "$1/plan"
    check_kernels "$1/plan" "$1/installed"
}

cleanup() {
    local request="$STATE_DIRECTORY/os-cleanup-request" saved="$STATE_DIRECTORY/os-cleanup-plan"
    local pending="$STATE_DIRECTORY/os-cleanup-pending" mode audit dir
    mode=$(cat "$request")
    rm -f "$request"
    check_boot
    if [[ $mode == automatic ]]; then
        [[ -e $pending && -e $STATE_DIRECTORY/os-cleanup-enabled && $(cat "$STATE_DIRECTORY/os-update-result") == success ]] ||
            stop "No successful update is waiting for cleanup."
        rm -f "$pending"
    elif [[ $mode != preview ]]; then
        [[ $mode =~ ^[a-f0-9]{64}$ && -s $saved && $(sha256sum < "$saved") == "$mode  -" ]] ||
            stop "Review unused packages again."
    fi
    KALINKA_CLEANUP_DIR=$(mktemp -d "$STATE_DIRECTORY/cleanup.XXXXXXXX")
    export KALINKA_CLEANUP_DIR
    dir=$KALINKA_CLEANUP_DIR
    trap 'rm -rf "$KALINKA_CLEANUP_DIR"' EXIT
    if [[ -e $saved ]]; then mv "$saved" "$dir/previous"; fi
    echo ">> Checking unused packages"
    audit=$(dpkg --audit)
    [[ -z $audit ]] || stop "dpkg found incomplete packages. $audit"
    apt-get check
    apt-mark showauto > "$dir/auto"
    # shellcheck disable=SC2016
    dpkg-query -W -f='${db:Status-Status}|${Package}|${Version}|${Architecture}|${Essential}|${Protected}|${Priority}\n' > "$dir/installed"
    local -a remove=(apt-get -y -o APT::Protect-Kernels=true
        -o DPkg::Lock::Timeout=300 -o DPkg::Use-Pty=0 autoremove)
    "${remove[@]}" -s | tee "$dir/simulation"
    validate "$dir"
    if [[ $mode == preview ]]; then
        mv "$dir/plan" "$saved"
        echo ">> Review complete. No packages removed."
        return
    fi
    if [[ $mode != automatic ]]; then
        cmp -s "$dir/previous" "$dir/plan" || stop "The package list changed. Review unused packages again."
    fi
    if [[ ! -s $dir/plan ]]; then
        echo ">> No unused packages found."
        return
    fi
    echo ">> Removing unused packages"
    "${remove[@]}" -o "DPkg::Pre-Install-Pkgs::=$0 --verify" -o "DPkg::Tools::Options::$0::Version=3"
    [[ -f $dir/verified ]] || stop "APT did not verify the removal plan."
    audit=$(dpkg --audit)
    [[ -z $audit ]] || stop "dpkg found incomplete packages. $audit"
    apt-get check
    echo ">> Cleanup complete."
}

if [[ ${1:-} == --verify ]]; then
    verify
else
    cleanup 2>&1 | sed -u -E 's|[[:alpha:]][[:alnum:]+.-]*://[^[:space:]]+|[repository]|g'
fi
