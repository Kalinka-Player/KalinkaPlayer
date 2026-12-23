#!/bin/bash
set -euo pipefail
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
script=$(dirname "$0")/../os-cleanup.sh
export STATE_DIRECTORY="$root" PATH="$root:$PATH"
# shellcheck disable=SC2016  # The staged helper expands its own state directory.
sed -e 's|/run/kalinka-os-updated|"$STATE_DIRECTORY/updated"|g' \
    -e 's|/run/reboot-required|"$STATE_DIRECTORY/reboot"|g' \
    -e 's|/proc/sys/kernel/random/boot_id|"$STATE_DIRECTORY/boot"|g' "$script" > "$root/helper"
cd "$root"
cat > apt-get <<'SH'
#!/bin/bash
set -eu
if [[ $1 == check ]]; then exit 0; fi
[[ $* == *"APT::Protect-Kernels=true"* && $* != *"APT::NeverAutoRemove::KernelCount="* && $* == *" autoremove "* ]]
if [[ ${!#} == -s ]]; then
    cat simulation
else
    [[ $* == *"DPkg::Pre-Install-Pkgs::=$STATE_DIRECTORY/helper --verify"* ]]
    { printf 'VERSION 3\n\n'; cat actual; } | ./helper --verify
    touch removed
fi
SH
cat >dpkg <<'SH'
#!/bin/bash
if [[ $1 == --audit ]]; then exit 0; fi
[[ $1 == --compare-versions ]] && exec /usr/bin/dpkg "$@"
SH
printf '#!/bin/sh\ncat packages\n' >dpkg-query
printf '#!/bin/sh\ncat auto\n' >apt-mark
printf '#!/bin/sh\ncat running\n' >./uname
chmod +x helper apt-get dpkg dpkg-query apt-mark uname
touch os-cleanup-enabled
echo success >os-update-result
echo 00000000-0000-0000-0000-000000000001 >boot
echo 6.18.65+rpt-rpi-v8 >running
for pkg in linux-image-6.18.{50,60,65}+rpt-rpi-v8 linux-headers-6.18.60+rpt-common-rpi kalinka-supervisor example python3; do
    echo "installed|$pkg|1.0|arm64|no|no|optional" >>packages
    echo "$pkg" >>auto
done
echo "installed|important|1.0|arm64|yes|no|required" >>packages
echo "important" >>auto
echo "installed|manual|1.0|arm64|no|no|optional" >>packages

propose() {
    printf '0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\nRemv %s [1.0]\n' "$1" >simulation
    echo "$1 1.0 arm64 none > - - none **REMOVE**" >actual
}

run_cleanup() {
    echo "$1" >os-cleanup-request
    "$STATE_DIRECTORY/helper" >log 2>&1
}

reject_cleanup() {
    if run_cleanup "$1" || [[ -e removed ]] || ! grep -Fq "$2" log; then
        cat log
        echo "Expected cleanup to stop with $2" >&2
        exit 1
    fi
}

confirm_plan() {
    sha256sum os-cleanup-plan | cut -d' ' -f1
}

old=linux-image-6.18.50+rpt-rpi-v8
propose "$old"
run_cleanup preview
[[ ! -e removed && $(cat os-cleanup-plan) == "$old 1.0 arm64" ]]
id=$(confirm_plan)
propose example
reject_cleanup "$id" "package list changed"
run_cleanup preview
echo 'kalinka-server 2.0 arm64 none > - - none **REMOVE**' >>actual
reject_cleanup "$(confirm_plan)" "APT changed its removal plan"
propose example
run_cleanup preview
echo 'example 1.0 arm64 none < 1.1 arm64 none /tmp/example.deb' >actual
reject_cleanup "$(confirm_plan)" "Unexpected change"
for pkg in kalinka-supervisor important python3; do
    propose "$pkg"
    reject_cleanup preview "Protected package"
done
propose manual
reject_cleanup preview "Cannot verify automatic"
propose "$old"
echo 6.18.60+rpt-rpi-v8 >running
reject_cleanup preview "newer kernel"
echo 6.18.65+rpt-rpi-v8 >running
for pkg in linux-image-6.18.{60,65}+rpt-rpi-v8 linux-headers-6.18.60+rpt-common-rpi; do
    propose "$pkg"
    reject_cleanup preview "not older than the fallback"
done
propose "$old"
touch reboot
reject_cleanup preview "Restart the streamer"
rm reboot
run_cleanup preview
run_cleanup "$(confirm_plan)"
[[ -e removed && ! -e os-cleanup-plan ]]
rm removed
cp boot os-cleanup-pending
reject_cleanup automatic "has not restarted"
echo 00000000-0000-0000-0000-000000000002 >boot
echo exit-code >os-update-result
reject_cleanup automatic "No successful update"
echo success >os-update-result
run_cleanup automatic
[[ -e removed && ! -e os-cleanup-pending ]]
rm removed
reject_cleanup automatic "No successful update"
echo "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded." >simulation
run_cleanup preview
[[ -e os-cleanup-plan && ! -s os-cleanup-plan && ! -e removed ]]
echo "Package cleanup review, boot checks and removal guards passed."
