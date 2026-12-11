# Kalinka Renderer as a Flatpak

Use the Flatpak on x86_64 or aarch64 Linux when the renderer release has no native package for your platform, such as Ubuntu 24.04. On platforms covered by a native package, use [the renderer installer](../../../scripts/install-renderer.sh) for installation, boot startup and upgrades. The Flatpak uses the Freedesktop 26.08 runtime and is tested on Ubuntu 26.04.

## Install a release

Find your renderer version in the [renderer releases](https://github.com/Kalinka-Player/KalinkaPlayer/releases?q=kalinka-renderer-v&expanded=true). Download the bundle matching `uname -m` from **Assets**. A release carries a bundle only for the architectures whose build passed, and no release has an x86_64 bundle yet; `install-renderer.sh` names the bundle for your machine when the release has one.

On Ubuntu, install the Flatpak tooling with `sudo apt install flatpak`. Run the following as the user who will run the renderer, from the download directory. Flatpak fetches the Freedesktop runtime from Flathub.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user "./kalinka-renderer-$(uname -m).flatpak"
flatpak run io.github.Kalinka_Player.KalinkaRenderer
```

The sandbox gets `--device=all` (raw ALSA access to `hw:` devices), the PulseAudio socket (the system default and sound-server outputs) and network (mDNS discovery and audio streaming). The renderer id persists in `~/.var/app/io.github.Kalinka_Player.KalinkaRenderer/data/`.

A Flatpak renderer cannot upgrade itself: the Core lists it as behind instead of upgrading it, and `flatpak install` of the next release's bundle brings it forward.

## Autostart

Flatpak apps cannot register systemd system services, so the deb and rpm stay the better choice for a headless appliance. A systemd user service works: `kalinka-renderer.service` in this directory wraps `flatpak run` and `flatpak kill`.

```sh
install -D -m 644 kalinka-renderer.service ~/.config/systemd/user/kalinka-renderer.service
systemctl --user enable --now kalinka-renderer
sudo loginctl enable-linger $USER   # start at boot, without a login
```

## Build

With `flatpak-builder` (or `flatpak run org.flatpak.Builder`) and the Flathub remote, from the repository root:

```sh
flatpak-builder --user --install --install-deps-from=flathub --force-clean \
  build-flatpak packages/kalinka-renderer/flatpak/io.github.Kalinka_Player.KalinkaRenderer.yml
```

Or a single-file bundle:

```sh
flatpak-builder --install-deps-from=flathub --force-clean --repo=repo \
  build-flatpak packages/kalinka-renderer/flatpak/io.github.Kalinka_Player.KalinkaRenderer.yml
flatpak build-bundle --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo \
  repo kalinka-renderer.flatpak io.github.Kalinka_Player.KalinkaRenderer
```

A local build reports its version as `unknown`; the release workflow stamps the tag's version into the manifest first.
