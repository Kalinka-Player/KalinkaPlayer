# Kalinka Renderer as a Flatpak

The Flatpak runs on any distro with `flatpak`, including those the deb and rpm do not cover, such as Ubuntu 24.04. It brings its own glibc and libraries from the Freedesktop 26.08 runtime, so the host's library versions do not matter.

## Install a release

Renderer releases carry `kalinka-renderer-x86_64.flatpak` and `kalinka-renderer-aarch64.flatpak`. With Flathub configured for your user (`flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo`), install the one for your machine; flatpak fetches the runtime from Flathub:

```sh
flatpak install --user ./kalinka-renderer-x86_64.flatpak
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
