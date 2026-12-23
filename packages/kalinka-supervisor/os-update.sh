#!/bin/bash
# The check and installation run in separate units, outside the supervisor's read-only mount.
set -euo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none

stop() {
    echo "OS update stopped. $*" >&2
    exit 1
}

check_sources() {
    local targets suite codename trusted origin base=no
    # shellcheck disable=SC2016 # APT expands these fields.
    targets=$(apt-get indextargets --format '$(RELEASE) $(CODENAME) $(TRUSTED) $(ORIGIN)' 'Created-By: Packages')
    [[ -n $targets ]] || stop "No package indexes found."
    while read -r suite codename trusted origin; do
        # DietPi publishes board support shared across Debian releases in its "all" suite.
        if [[ $suite == all && $codename == all && $trusted == yes && $origin == DietPi ]]; then
            continue
        fi
        case "$suite" in
            "$VERSION_CODENAME") base=yes ;;
            "$VERSION_CODENAME-updates"|"$VERSION_CODENAME-security"|"$VERSION_CODENAME-backports") ;;
            *) stop "APT source '$suite' is outside the $VERSION_CODENAME release. Check the configured sources." ;;
        esac
        case "$origin" in
            Debian|"Debian Backports"|Raspbian|"Raspberry Pi Foundation"|DietPi|Ubuntu) ;;
            *) stop "Unknown origin for $suite. Check the configured sources." ;;
        esac
        # Ubuntu's updates and security pockets carry the base codename.
        [[ $trusted == yes && ( $codename == "$suite" || $codename == "$VERSION_CODENAME" ) ]] ||
            stop "Cannot verify the $suite index for $VERSION_CODENAME."
    done <<< "$targets"
    [[ $base == yes ]] || stop "Missing the $VERSION_CODENAME package index."
}

# APT's v3 hook sees the actual transaction under the package lock. Never echo its configuration.
verify_transaction() {
    local line pkg old direction new arch action
    if ! IFS= read -r line || [[ $line != 'VERSION 3' ]]; then
        stop "Unexpected APT hook version."
    fi
    while IFS= read -r line && [[ -n $line ]]; do :; done
    local -A allowed=()
    while read -r pkg old new arch _; do
        allowed["$pkg $old $new $arch"]=1
    done < "$KALINKA_OS_PLAN"
    local -A installing=()
    while read -r pkg old _ _ direction new arch _ action; do
        [[ $direction == '<' && ( $action == /*.deb || $action == '**CONFIGURE**' ) &&
           -n ${allowed["$pkg $old $new $arch"]:-} ]] ||
            stop "APT changed its plan for $pkg or proposed a removal or downgrade."
        if [[ $action == /*.deb ]]; then installing["$pkg $old $new $arch"]=1; fi
    done
    (( ${#installing[@]} > 0 && ${#installing[@]} == ${#allowed[@]} )) || stop "APT changed the set of packages."
    check_sources
    touch "$KALINKA_OS_PLAN.verified"
}

validate_plan() {
    awk '
        function stop(reason) { failed=1; print "OS update stopped. " reason > "/dev/stderr"; exit 1 }
        function abi(version) {
            sub(/^[0-9]+:/, "", version)
            if (!match(version, /^[0-9]+\.[0-9]+/)) stop("Cannot determine Python version.")
            return substr(version, 1, RLENGTH)
        }
        /^[0-9]+ upgraded, [0-9]+ newly installed, 0 to remove/ { expected=$1+$3; summary=1 }
        /^(Remv|Purg) / { stop("APT would remove " $2 ".") }
        /^(Inst|Conf) kalinka/ { stop("APT would change " $2 ". Update Kalinka separately.") }
        /^Inst / {
            pkg = $2
            sub(/:.*/, "", pkg)
            old = "-"
            if ($3 ~ /^\[/) old = substr($3, 2, length($3)-2)
            version = (old == "-" ? $3 : $4)
            if (sub(/^\(/, "", version) != 1 || !match($0, /\[[a-z0-9-]+\]\)/)) stop("Cannot verify " pkg ".")
            arch = substr($0, RSTART+1, RLENGTH-3)
            if ($0 ~ /-backports/) stop(pkg " would install a backport.")
            if (pkg == "base-files" && old != "-" && int(old) != int(version))
                stop("The base system would change major version.")
            if (pkg ~ /^(lib)?python3(\.[0-9]+)?(-minimal|-stdlib|-venv)?$/ && old != "-" && abi(old) != abi(version))
                stop(pkg " would change the Python version used by Kalinka.")
            print pkg, old, version, arch, ($0 ~ /-security[ ,]/ ? "security" : "regular")
            count++
        }
        END {
            if (!failed && (!summary || count != expected)) stop("Cannot verify the complete APT plan.")
        }
    '
}

check_packages() {
    local audit
    audit=$(dpkg --audit)
    [[ -z $audit ]] || stop "dpkg found incomplete packages. $audit"
    apt-get check
}

changelogs() {
    local -a packages
    mapfile -t packages < <(awk '{print $1 "=" $3}' "$KALINKA_OS_PLAN")
    (( ${#packages[@]} )) || return 0
    # Some repositories publish no changelog. Only ask APT for links, without fetching them.
    apt-get --print-uris changelog "${packages[@]}" 2>/dev/null |
        awk '$2 ~ /[.]changelog$/ { sub(/[.]changelog$/, "", $2); print $2, substr($1,2,length($1)-2) }' |
        sort -u || true
}

update() {
    local saved="$STATE_DIRECTORY/os-update-plan" mode
    case "$1" in
        --check) rm -f "$saved" "$STATE_DIRECTORY/os-update-changelogs" ;;
        --install)
            mode=$(cat "$STATE_DIRECTORY/os-update-request")
            rm -f "$STATE_DIRECTORY/os-update-request"
            [[ $mode == manual || $mode == automatic ]] || stop "Missing install request."
            [[ -s $saved ]] || stop "Check for system updates first."
            ;;
        *) stop "Unknown operation." ;;
    esac
    KALINKA_OS_PLAN=$(mktemp "$STATE_DIRECTORY/plan.XXXXXXXX")
    export KALINKA_OS_PLAN
    trap 'rm -f "$KALINKA_OS_PLAN" "$KALINKA_OS_PLAN.verified" "$KALINKA_OS_PLAN.previous"' EXIT
    if [[ $1 == --install ]]; then
        mv "$saved" "$KALINKA_OS_PLAN.previous"
    fi
    case "${VERSION_CODENAME:-}" in
        stable|oldstable|testing|unstable|sid) stop "A fixed release codename is required." ;;
    esac
    [[ ${VERSION_CODENAME:-} =~ ^[a-z][a-z0-9-]+$ && ${VERSION_ID:-} =~ ^[0-9]+([.][0-9]+)?$ ]] ||
        stop "Cannot identify a fixed OS release."
    if [[ $1 == --check ]]; then
        echo ">> Refreshing package indexes for $VERSION_CODENAME"
        apt-get --error-on=any update
    fi
    check_sources
    check_packages

    local -a upgrade=(apt-get -y --no-remove --with-new-pkgs --no-install-recommends
        -o DPkg::Lock::Timeout=300 -o DPkg::Use-Pty=0 -o Dpkg::Options::=--force-confold upgrade)
    echo ">> Checking the upgrade plan"
    "${upgrade[@]}" -s | tee /dev/stderr | validate_plan | sort > "$KALINKA_OS_PLAN"
    if [[ $1 == --check ]]; then
        changelogs > "$STATE_DIRECTORY/os-update-changelogs"
        mv "$KALINKA_OS_PLAN" "$saved"
        echo ">> Check complete. $(wc -l < "$saved") packages available."
        return
    fi
    cmp -s "$KALINKA_OS_PLAN" "$KALINKA_OS_PLAN.previous" ||
        stop "Available packages have changed. Check for updates again."
    echo ">> Installing updates for $VERSION_CODENAME"
    "${upgrade[@]}" -o "DPkg::Pre-Install-Pkgs::=$0 --verify" -o "DPkg::Tools::Options::$0::Version=3"
    [[ -f $KALINKA_OS_PLAN.verified ]] || stop "No packages were installed. Check again."
    echo ">> Verifying installed packages"
    check_packages
    : > "$saved"
    rm -f "$STATE_DIRECTORY/os-cleanup-plan" "$STATE_DIRECTORY/os-cleanup-pending"
    if [[ -e $STATE_DIRECTORY/os-cleanup-enabled ]]; then
        cat /proc/sys/kernel/random/boot_id > "$STATE_DIRECTORY/os-cleanup-pending"
    fi
    printf '%s\n' "$mode" > /run/kalinka-os-updated
    echo ">> OS update complete. Restart the streamer to finish applying updates."
}

# shellcheck source=/dev/null
. /etc/os-release
if [[ ${1:-} == --verify ]]; then
    verify_transaction
else
    # APT can print repository URLs containing credentials, including on errors.
    update "${1:-}" 2>&1 | sed -u -E 's|[[:alpha:]][[:alnum:]+.-]*://[^[:space:]]+|[repository]|g'
fi
