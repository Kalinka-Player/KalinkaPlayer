## KalinkaPlayer Development Makefile

.PHONY: supervisor-build supervisor-test supervisor-deb clean test test-playqueue test-plugin-template test-app-platforms e2e-test system-test system-test-large release-test install-test bench-sdd lint help venv-env require-venv kalinka-server-deb kalinka-server-rpm kalinka-plugins-deb build-all-deb copy-debs build-env dev-setup dev-run renderer-build renderer-bin renderer-clean renderer-deb renderer-rpm transcoder-build transcoder-clean transcoder-deb transcoder-rpm proto image-rpi234 image-rpi5 image-rpi234-display image-rpi5-display image-rpi1-renderer image-amd64 image-test

## --- Local-from-source dev environment (no root, no systemd) ------------------
## Everything lands in a per-user fakeroot under $(KALINKA_PREFIX) instead of the
## system FHS paths. Override the venv or prefix on the command line, e.g.
##   make dev-run KALINKA_PREFIX=$$HOME/kalinka VENV=.venv
##
## If a venv is already active ($VIRTUAL_ENV set) it is reused as-is — no second
## venv is created. Otherwise we fall back to ./.venv (created on first setup).
VENV ?= $(if $(VIRTUAL_ENV),$(VIRTUAL_ENV),.venv)
KALINKA_PREFIX ?= $(HOME)/kalinka
## Absolute, so a recipe that cds into a package still runs the venv's tools.
## The deb builds also put it first on PATH, so their bare `python3` / `pip`
## skip the system interpreter (whose pip refuses installs on PEP 668
## "externally managed" distros).
VENV_BIN := $(abspath $(VENV))/bin
PY := $(VENV_BIN)/python
PIP := $(VENV_BIN)/pip
## Interpreter used to create a fresh venv. Requires Python >= 3.11; the
## production image (Raspberry Pi) runs 3.13. Override to pick a specific
## interpreter, e.g. PYTHON=/opt/python3.13/bin/python3.
PYTHON ?= python3

## Every editable package in the workspace, SDK first. dev-setup installs them
## in a single pip run so the resolver sees one consistent set: installing the
## SDK alone leaves the previously-installed server and plugins pinned to the
## SDK major they were built against, and pip reports that as a conflict.
DEV_PACKAGES := packages/kalinka-plugin-sdk packages/kalinka-server \
	$(filter-out packages/kalinka-plugin-sdk,$(wildcard packages/kalinka-plugin-*))

## Create the venv (if missing) and give it the wheel-building toolchain (pip,
## build, setuptools-scm). Shared prerequisite of build-env and dev-setup,
## which differ only in what they install into it.
venv-env:
	@if [ -n "$(VIRTUAL_ENV)" ]; then \
		echo "Reusing active venv: $(VIRTUAL_ENV)"; \
	elif [ -d $(VENV) ]; then \
		echo "Reusing existing venv: $(VENV)"; \
	else \
		command -v $(PYTHON) >/dev/null 2>&1 || { \
			echo "ERROR: '$(PYTHON)' not found on PATH."; \
			echo "  Install Python >= 3.11 (e.g. 'sudo apt install python3 python3-venv')"; \
			echo "  or point PYTHON at it: make build-env PYTHON=/path/to/python3.13"; \
			exit 1; }; \
		echo "Creating venv at $(VENV) with $$($(PYTHON) --version)"; $(PYTHON) -m venv $(VENV); \
	fi
	@ver=$$($(PY) -c 'import sys; print("%d.%d" % sys.version_info[:2])'); \
	if $(PY) -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)'; then :; else \
		echo "ERROR: venv Python is $$ver, but >= 3.11 is required."; \
		echo "  Recreate it: rm -rf $(VENV) && make build-env PYTHON=python3.13"; \
		exit 1; \
	fi
	@echo "Using $$($(PY) --version)"
	@$(PIP) install --upgrade --quiet pip build setuptools-scm

## Prerequisite of the targets that run the venv's Python without making it,
## so a missing venv says what to do instead of "No such file or directory".
require-venv:
	@[ -x "$(PY)" ] || { \
		echo "ERROR: no venv at $(VENV)."; \
		echo "  Run 'make dev-setup', activate a venv, or point VENV at an"; \
		echo "  environment that has the packages, e.g. make test VENV=/path/to/env"; \
		exit 1; }

## venv-env plus the SDK, which the plugin deb builds need importable: their
## manifest-export step imports kalinka_plugin_sdk (pulling pydantic/pyyaml).
## Installing it editable lets pip track those deps — no hardcoded list to
## drift.
build-env: venv-env
	@echo "Installing kalinka-plugin-sdk (editable)..."
	@$(PIP) install --quiet --constraint constraints.txt -e packages/kalinka-plugin-sdk

## One-shot setup: create venv (unless one is active/exists), install sdk +
## server + all plugins (editable) and the test and lint tools, and seed the
## fakeroot directory tree + config. The server is pure Python — audio output
## lives in the renderer (make renderer-build).
##
## The tools go in after the import check, so none of them can stand in for an
## undeclared runtime dependency.
dev-setup: venv-env
	@echo "Installing sdk, server and plugins (editable)..."
	@$(PIP) install --constraint constraints.txt $(addprefix -e ,$(DEV_PACKAGES))
	@echo "Verifying the server imports (catches missing runtime deps)..."
	@$(PY) -c "import kalinka_server.__main__" || { \
		echo "ERROR: kalinka_server failed to import after install — likely an"; \
		echo "  undeclared runtime dependency. See the traceback above."; \
		exit 1; }
	@echo "Installing the test and lint tools (requirements-dev.txt)..."
	@$(PIP) install --quiet --constraint constraints.txt -r requirements-dev.txt
	@echo "Seeding fakeroot under $(KALINKA_PREFIX)..."
	@mkdir -p \
		$(KALINKA_PREFIX)/opt/kalinka \
		$(KALINKA_PREFIX)/etc/kalinka \
		$(KALINKA_PREFIX)/var/lib/kalinka \
		$(KALINKA_PREFIX)/srv/kalinka/music \
		$(KALINKA_PREFIX)/var/log/kalinka \
		$(KALINKA_PREFIX)/run/kalinka \
		$(KALINKA_PREFIX)/var/cache/kalinka/numba \
		$(KALINKA_PREFIX)/var/cache/kalinka/artwork
	@cp constraints.txt $(KALINKA_PREFIX)/opt/kalinka/
	@echo ""
	@echo "Dev environment ready. Start the server with:  make dev-run"
	@echo "  config: $(KALINKA_PREFIX)/etc/kalinka/kalinka_conf.cfg"
	@echo "  logs:   $(KALINKA_PREFIX)/var/log/kalinka/server.log"

## Run the server in the foreground against the fakeroot (Ctrl-C to stop).
## Forward args via ARGS, e.g.  make dev-run ARGS=--debug
##
## Logs use the full timestamped format here; KALINKA_LOG_FORMAT=journal shows
## the terser one systemd gets instead (dev-run pipes stdout through tee, so
## that format is never auto-detected).
dev-run:
	@KALINKA_PREFIX=$(KALINKA_PREFIX) VENV=$(abspath $(VENV)) scripts/dev_run.sh $(ARGS)

## -----------------------------------------------------------------------------

## --- Native renderer (packages/kalinka-renderer) ------------------------------
## C++ protobuf sources are generated at build time by CMake; the Python
## bindings for the server are committed (make proto regenerates them).
RENDERER_DIR := packages/kalinka-renderer
RENDERER_BUILD := $(RENDERER_DIR)/build
## A bare -j under the Makefiles generator has no limit and exhausts memory.
RENDERER_JOBS ?= $(shell nproc)

renderer-build:
	@cmake -S $(RENDERER_DIR) -B $(RENDERER_BUILD)
	@cmake --build $(RENDERER_BUILD) -j $(RENDERER_JOBS)

renderer-bin:
	@cmake -S $(RENDERER_DIR) -B $(RENDERER_BUILD)
	@cmake --build $(RENDERER_BUILD) -j $(RENDERER_JOBS) --target kalinka-renderer

renderer-clean:
	@rm -rf $(RENDERER_BUILD) $(RENDERER_DIR)/build-release $(RENDERER_DIR)/build-rpm

## --- Transcoder (packages/kalinka-transcoder) ---------------------------------
## Builds the renderer's audio graph again, without ALSA, in its own directory.
TRANSCODER_DIR := packages/kalinka-transcoder

transcoder-build:
	@cmake -S $(TRANSCODER_DIR) -B $(TRANSCODER_DIR)/build
	@cmake --build $(TRANSCODER_DIR)/build -j $(RENDERER_JOBS)

transcoder-clean:
	@rm -rf $(TRANSCODER_DIR)/build $(TRANSCODER_DIR)/build-release $(TRANSCODER_DIR)/build-rpm

transcoder-deb:
	@cd $(TRANSCODER_DIR) && ./scripts/build_deb.sh

transcoder-rpm:
	@cd $(TRANSCODER_DIR) && ./scripts/build_rpm.sh

## Platform-specific renderer packages: stripped Release binary + systemd
## unit. Build on (a container of) the distro you target.
renderer-deb:
	@cd $(RENDERER_DIR) && ./scripts/build_deb.sh

renderer-rpm:
	@cd $(RENDERER_DIR) && ./scripts/build_rpm.sh

## Regenerate the committed Python protobuf bindings (needs grpcio-tools in
## the venv: pip install grpcio-tools).
## protoc imports by the path of the .proto file, which is no package here, so
## the generated files move and their import of the shared messages with them.
PROTO_OUT := packages/kalinka-server/src/kalinka_server

proto: require-venv
	@set -e; out="$$(mktemp -d)"; trap 'rm -r "$$out"' EXIT; \
	$(PY) -m grpc_tools.protoc \
		-I $(RENDERER_DIR)/proto -I $(TRANSCODER_DIR)/proto --python_out="$$out" \
		kalinka/audio/v1/audio.proto kalinka/renderer/v1/renderer.proto \
		kalinka/transcoder/v1/transcoder.proto; \
	for name in audio renderer transcoder; do \
		sed 's/^from kalinka\.audio\.v1 import/from ..audio_proto import/' \
			"$$out/kalinka/$$name/v1/$${name}_pb2.py" \
			>"$(PROTO_OUT)/$${name}_proto/$${name}_pb2.py"; \
	done
	@echo "Regenerated kalinka_server/{audio,renderer,transcoder}_proto"
## -----------------------------------------------------------------------------

## Remove Python bytecode caches and egg-info directories
clean:
	@echo "Cleaning build artifacts..."
	@find . -name "*.pyc" -delete
	@find . -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
	@find . -name "*.egg-info" -type d -exec rm -rf {} + 2>/dev/null || true

## Run the SDK, server, plugin, benchmark and plugin template suites, each
## from its own package so its conftest.py applies. The play queue suite is
## slow and flaky, so it runs on its own (make test-playqueue) when the play
## queue changes.
## Extra pytest args via ARGS, e.g. make test ARGS="-q -rfE"
PLUGIN_TEST_DIRS := $(filter-out packages/kalinka-plugin-sdk,$(patsubst %/tests/,%,$(wildcard packages/kalinka-plugin-*/tests/)))

test: require-venv
	@echo "Running tests..."
	@cd packages/kalinka-plugin-sdk && $(PY) -m pytest tests/ -v $(ARGS)
	@cd packages/kalinka-server && $(PY) -m pytest tests/ -v --ignore=tests/test_playqueue.py $(ARGS)
	@for dir in $(PLUGIN_TEST_DIRS); do \
		echo "Testing $$dir..."; \
		(cd $$dir && $(PY) -m pytest tests/ -v $(ARGS)) || exit 1; \
	done
	@$(PY) -m pytest benchmarks/sdd/tests -v $(ARGS)
	@$(PY) -m pytest benchmarks/smart-search/relevance-review/tests -v $(ARGS)
	@$(PY) -m pytest .claude/skills/assess-ai-search/tests -v $(ARGS)
	@$(PY) -m pytest template/cookiecutter-kalinka-plugin/tests -v $(ARGS)
	@$(PY) -m pytest tests/release/unit -v $(ARGS)

## The server's play queue suite. Extra pytest args via ARGS, e.g.
## make test-playqueue ARGS=--last-failed
test-playqueue: require-venv
	@cd packages/kalinka-server && $(PY) -m pytest tests/test_playqueue.py -v $(ARGS)

## Render the plugin template as each plugin type and run the generated tests.
## Slow and needs the network, so not part of make test.
test-plugin-template:
	@bash scripts/test-plugin-template.sh

## Check the docs' lists of the app's platforms against the app's README on
## GitHub (tests/test_app_platforms.py), so a platform the app gains does not
## go missing here. Needs the network, so not part of make test.
APP_README_URL ?= https://raw.githubusercontent.com/Kalinka-Player/KalinkaAI/main/README.md

test-app-platforms: require-venv
	@readme="$$(mktemp)"; trap 'rm -f "$$readme"' EXIT; \
	curl -fsSL --retry 3 "$(APP_README_URL)" -o "$$readme" && \
	cd packages/kalinka-server && \
	KALINKA_APP_README="$$readme" $(PY) -m pytest tests/test_app_platforms.py -v $(ARGS)

## Retrieval-quality benchmark (benchmarks/sdd): indexes the Song Describer
## Dataset through the shipped pipeline and scores the search endpoint against
## its captions. Long-running and needs the network; artifacts land under
## tmp/sdd_bench. Extra args via ARGS, e.g. make bench-sdd ARGS="--runs mood_on"
bench-sdd: require-venv
	@$(PY) benchmarks/sdd/run.py $(ARGS)

## End-to-end tests (tests/e2e): a server from this checkout, started through
## scripts/dev_run.sh in a throwaway fakeroot, indexes an album the tests
## write and plays it on a simulated renderer, all through its HTTP and
## WebSocket API. Needs neither a sound card nor the network. Extra pytest
## args via ARGS, e.g. make e2e-test ARGS=-x
e2e-test: require-venv
	@$(PY) -m pytest tests/e2e $(ARGS)

## Full-stack system test (tests/system): fakeroot + Samba in podman + real
## indexing, enrichment and AI search over downloaded recordings. Opt-in
## because it is slow and needs podman and the network. Extra pytest args via
## ARGS, e.g. make system-test ARGS=-x
system-test: require-venv
	@KALINKA_SYSTEM_TEST=1 $(PY) -m pytest tests/system -o log_cli=true --log-cli-level=INFO $(ARGS)

## Large-library system test (tests/system/test_large_library.py): the real
## indexer builds a library of 19,000 synthetic tracks, then real albums are
## enriched, embedded and moved beside it while a probe checks that nothing
## keeps the library's write lock out of reach. Opt-in on its own: it takes
## minutes more, and longer on a disk (ARGS=--basetemp=<folder>). Needs the
## network, not podman.
system-test-large: require-venv
	@KALINKA_SYSTEM_TEST=1 KALINKA_SYSTEM_TEST_LARGE=1 $(PY) -m pytest tests/system/test_large_library.py -o log_cli=true --log-cli-level=INFO $(ARGS)

## Release system test (tests/release): builds what the next release would
## publish, upgrades a used streamer to it, builds a new image from it, and
## checks both, on virtual machines, or with ARGS=--box on a Raspberry Pi, whose
## card it erases. Publishes nothing. Slow; needs KVM, podman and the network.
## APP=<KalinkaAI checkout> includes the web player; other arguments of run.py
## via ARGS, e.g. make release-test ARGS="--ref origin/main"
release-test: require-venv
	@$(PY) tests/release/run.py all $(if $(APP),--app $(APP)) $(ARGS)

## Release installer test (tests/install): scripts/install-release.sh on
## throwaway Debian 13 systems, plain and DietPi-like, against the latest
## published release, on an Ubuntu 22.04 whose Python it has to refuse, and on a
## Debian 12 whose BlueZ is too old for the Bluetooth plugin, one container
## each. Opt-in because it is slow and needs podman or docker and the network;
## each system's log lands in tmp/install-test.
INSTALL_TEST_BASE ?= $(IMAGE_TEST_BASE)
INSTALL_TEST_OLD_PYTHON_BASE ?= public.ecr.aws/docker/library/ubuntu:22.04
INSTALL_TEST_BOOKWORM_BASE ?= public.ecr.aws/docker/library/debian:bookworm

install-test:
	@if command -v podman >/dev/null 2>&1 || command -v docker >/dev/null 2>&1; then \
		engine=$$(command -v podman || command -v docker); \
		bash tests/install/run.sh "$$engine" debian="$(INSTALL_TEST_BASE)" dietpi="$(INSTALL_TEST_BASE)" \
			old-python="$(INSTALL_TEST_OLD_PYTHON_BASE)" bookworm="$(INSTALL_TEST_BOOKWORM_BASE)"; \
	else \
		echo "No podman or docker: install-test runs install-release.sh only in throwaway containers, so nothing ran."; \
	fi

## Catch names that do not exist before a user does, and code that could log a
## credential (the same check every pull request runs)
lint: require-venv
	@echo "Checking for undefined names..."
	@$(PY) -m flake8 --select=F821,F822 packages/*/src
	@echo "Checking for credentials in logs..."
	@$(PY) scripts/check_credential_logging.py

## Helper function to move debs to debs directory
copy-debs:
	@rm -rf debs
	@mkdir -p debs
	@for dir in packages/*/; do \
		for deb in "$$dir"/*.deb; do \
			if [ -f "$$deb" ]; then \
				echo "Moving $$(basename $$deb) to debs/"; \
				mv "$$deb" debs/; \
			fi; \
		done; \
	done

## Build kalinka-server deb package. Runs with the venv's bin first on PATH
## so the script's bare `python3` builds the wheel from the venv.
kalinka-server-deb: build-env
	@echo "Building kalinka-server deb package..."
	@cd packages/kalinka-server && PATH="$(VENV_BIN):$$PATH" ./scripts/build_deb.sh

## Noarch RPM carrying the whole app bundle (server + SDK + plugin wheels).
kalinka-server-rpm: build-env
	@echo "Building kalinka-server rpm package..."
	@cd packages/kalinka-server && PATH="$(VENV_BIN):$$PATH" ./scripts/build_rpm.sh

## Build all bundled plugin deb packages and the SDK
kalinka-plugins-deb: build-env
	@echo "Building plugin deb packages..."
	@for dir in packages/kalinka-plugin-*; do \
		if [ -f "$$dir/scripts/build_deb.sh" ]; then \
			echo "Building $$(basename $$dir)..."; \
			(cd "$$dir" && PATH="$(VENV_BIN):$$PATH" ./scripts/build_deb.sh) || exit 1; \
		fi; \
	done

## Build all deb packages (server, plugins, renderer and transcoder)
build-all-deb: kalinka-server-deb kalinka-plugins-deb renderer-deb transcoder-deb copy-debs
	@echo "All deb packages built successfully!"
	@echo "Debs moved to debs/ directory"

## Independent Go supervisor: no Python environment is needed.
GO ?= go
supervisor-build:
	@GO="$(GO)" packages/kalinka-supervisor/build.sh

supervisor-test:
	@cd packages/kalinka-supervisor && "$(GO)" test -race ./... && "$(GO)" vet ./... && bash tests/test_soundcard.sh && bash tests/test_dietpi_conf.sh && bash tests/test_os_cleanup.sh

supervisor-deb:
	@GO="$(GO)" packages/kalinka-supervisor/build-deb.sh

## --- Appliance images (packages/kalinka-image) ---------------------------------
## Bootable images with the whole player already installed, for the Raspberry
## Pi (headless, or -display with the now-playing screen) and x86-64 PCs.
## The PC image's build needs root for loop devices and mounts; the Pi images
## are built with rpi-image-gen under podman, as you. Building for another
## architecture needs qemu-user-static registered with binfmt_misc:
##   make image-rpi234                    # latest published release
##   sudo make image-amd64 KALINKA_VERSION=4.3.2
IMAGE_DIR := packages/kalinka-image
KALINKA_VERSION ?=
# Prefer the mirror; the test launcher falls back if that registry is unavailable.
IMAGE_TEST_BASE ?= public.ecr.aws/docker/library/debian:trixie

image-rpi234:
	@KALINKA_VERSION=$(KALINKA_VERSION) $(IMAGE_DIR)/rpi-image-gen/build.sh config/kalinka-rpi234.yaml

image-rpi5:
	@KALINKA_VERSION=$(KALINKA_VERSION) $(IMAGE_DIR)/rpi-image-gen/build.sh config/kalinka-rpi5.yaml

image-rpi234-display:
	@KALINKA_VERSION=$(KALINKA_VERSION) $(IMAGE_DIR)/rpi-image-gen/build.sh config/kalinka-rpi234-display.yaml

image-rpi5-display:
	@KALINKA_VERSION=$(KALINKA_VERSION) $(IMAGE_DIR)/rpi-image-gen/build.sh config/kalinka-rpi5-display.yaml

## The renderer alone, for a Pi 1 on Ethernet; RENDERER_DEB= installs a local armhf package.
image-rpi1-renderer:
	@RENDERER_DEB="$(RENDERER_DEB)" $(IMAGE_DIR)/rpi-image-gen/build.sh config/kalinka-rpi1-renderer.yaml

image-amd64:
	@$(IMAGE_DIR)/build-image.sh amd64 $(KALINKA_VERSION)

## The tests that edit /etc run in a throwaway Debian container.
image-test:
	@if command -v podman >/dev/null 2>&1 || command -v docker >/dev/null 2>&1; then \
		engine=$$(command -v podman || command -v docker); \
		image=$$(bash "$(IMAGE_DIR)/tests/pull-base.sh" "$$engine" "$(IMAGE_TEST_BASE)") || exit $$?; \
		echo "Running the image tests in $$image via $$(basename $$engine)"; \
		$$engine run --pull=never --rm -v "$(CURDIR)/$(IMAGE_DIR):/packages/kalinka-image:z" \
			-v "$(CURDIR)/packages/kalinka-supervisor:/packages/kalinka-supervisor:z" \
			-v "$(CURDIR)/scripts:/scripts:ro,z" -w /packages/kalinka-image \
			-e KALINKA_IMAGE_TEST_DISPOSABLE=1 -e DEBIAN_FRONTEND=noninteractive \
			"$$image" bash -c 'apt-get update -qq >/dev/null && \
				apt-get install -y -qq --no-install-recommends \
					python3 util-linux fdisk dosfstools mtools e2fsprogs tzdata >/dev/null && \
				bash tests/run-tests.sh'; \
	else \
		echo "No podman or docker: running only the tests that need neither root nor a container."; \
		$(IMAGE_DIR)/tests/run-tests.sh; \
	fi
## -----------------------------------------------------------------------------

## Show help
help:
	@echo "KalinkaPlayer Development Commands:"
	@echo ""
	@echo "  dev-setup         One-shot local setup: venv + editable installs + test tools + ~/kalinka fakeroot"
	@echo "  dev-run           Run the server in the foreground against the fakeroot (Ctrl-C to stop)"
	@echo "  e2e-test          A server from this checkout indexes a folder and plays it on a simulated renderer, over its API"
	@echo "  system-test       Full-stack indexing test: fakeroot + Samba in podman + real enrichment/AI search"
	@echo "  system-test-large New albums arriving in a 19,000-track library; nothing may be locked out of it"
	@echo "  release-test      Upgrade a used streamer to this commit, build a new image from it, and check both, on virtual machines"
	@echo "  install-test      Run install-release.sh on throwaway Debian 12, Debian 13 and Ubuntu 22.04 systems in podman or docker"
	@echo "  bench-sdd         Retrieval-quality benchmark on the Song Describer Dataset (benchmarks/sdd)"
	@echo ""
	@echo "  renderer-build    Build the renderer (C++), and its tests when GoogleTest and GoogleMock are installed"
	@echo "  renderer-bin      Build only the renderer binary, without its tests"
	@echo "  transcoder-build  Build the transcoder (C++), and its tests when GoogleTest is installed"
	@echo "  renderer-clean    Remove the renderer's build directories"
	@echo "  transcoder-clean  Remove the transcoder's build directories"
	@echo "  renderer-deb      Build the renderer deb package for this distro and architecture"
	@echo "  renderer-rpm      Build the renderer rpm package for this Fedora release and architecture"
	@echo "  transcoder-deb    Build the transcoder deb package for this distro and architecture"
	@echo "  transcoder-rpm    Build the transcoder rpm package for this Fedora release and architecture"
	@echo "  proto             Regenerate the server's Python protocol bindings (needs grpcio-tools)"
	@echo "  venv-env          Create the venv (if missing) with the wheel-build toolchain"
	@echo "  build-env         venv-env plus the editable SDK (what the deb builds need)"
	@echo "  kalinka-server-deb  Build kalinka-server deb package"
	@echo "  kalinka-server-rpm  Build the noarch kalinka-server rpm (server, SDK and plugin wheels)"
	@echo "  kalinka-plugins-deb Build all plugin deb packages (including SDK)"
	@echo "  build-all-deb     Build all deb packages (server, plugins, renderer, transcoder) and move to debs/"
	@echo "  supervisor-build  Build the Go supervisor into packages/kalinka-supervisor/build"
	@echo "  supervisor-test   Run the supervisor's Go tests (with -race), go vet and its shell tests"
	@echo "  supervisor-deb    Build the supervisor deb package (amd64 or arm64)"
	@echo "  image-rpi234      Build the Raspberry Pi 3/4/400/Zero 2 W image (needs podman)"
	@echo "  image-rpi5        Build the Raspberry Pi 5 image (needs podman)"
	@echo "  image-rpi234-display  The rpi234 image with the now-playing display (needs podman)"
	@echo "  image-rpi5-display    The rpi5 image with the now-playing display (needs podman)"
	@echo "  image-rpi1-renderer   The renderer alone, for a Raspberry Pi 1 on Ethernet (needs podman)"
	@echo "  image-amd64       Build the x86-64 appliance image (needs root)"
	@echo "  image-test        Run the appliance image tests"
	@echo "  copy-debs         Move built deb packages to debs/ directory"
	@echo "  test              Run the SDK, server, plugin, benchmark and plugin template tests (not the play queue)"
	@echo "  test-playqueue    Run the server's slow play queue tests"
	@echo "  test-plugin-template  Render the plugin template and run what it generates"
	@echo "  test-app-platforms    Check the docs list every platform the app's README installs on (needs the network)"
	@echo "  lint              Check for undefined names (F821/F822) and credentials in logs"
	@echo "  clean             Remove Python bytecode caches and egg-info directories"
	@echo "  help              Show this help message"