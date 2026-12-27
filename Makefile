# Command-line overrides: make GYR=/path/to/gyr PYTHON=python3.12
PIN := $(shell cat gyr.version)
PINNED_GYR := $(shell ./scripts/bootstrap-gyr --path)
GYR := $(PINNED_GYR)
ifndef PYTHON
PYTHON := $(shell for python in .venv/bin/python build/venv/bin/python python3 python3.15 python3.14 python3.13 python3.12 python3.11; do \
    if "$$python" -c 'import sys; sys.exit(sys.version_info < (3,11))' >/dev/null 2>&1; then echo "$$python"; exit; fi; \
    done; echo python3)
endif
HOST ?= native
MUSL_HOSTS := linux-x86_64-musl linux-aarch64-musl
GYR_HOST := $(if $(filter $(MUSL_HOSTS),$(HOST)),$(patsubst %-musl,%,$(HOST)),$(HOST))
ZIG ?= zig
OUT ?= .
DIST ?= dist
SUFFIX := $(if $(findstring windows,$(HOST)),.exe,)
RIFT := $(OUT)/rift$(SUFFIX)
COMPONENT := $(OUT)/rift-component$(SUFFIX)
DATABASE := $(OUT)/rift-database$(SUFFIX)
SDK_OUT ?= $(abspath build/sdk)
BACKEND_OUT ?= $(abspath sdk/backend/target)
# Linux containers may disable io_uring. Use epoll for the distributed
# programs and the test executor, including on native Linux builders.
LINUX_WAKE ?= epoll
WAKE := --wake $(LINUX_WAKE)
STD := --std "$(abspath build/.rift-std/std)"
NATIVE_WAKE := $(if $(filter Linux,$(shell uname -s)),$(WAKE))
FLAGS := --locked $(STD) --host $(GYR_HOST) $(if $(filter native,$(HOST)),$(NATIVE_WAKE),$(if $(filter linux-%,$(HOST)),$(WAKE)))
SOURCES := src tests components/src components/protocol/src database/src database/protocol/src
SUITES ?= tests src

.PHONY: all build proxy component database toolchain check test unit wire matrix quic dashboard sdk sdk-c sdk-go sdk-rust capacity integration bench stress package source fmt fmt-check docs-check clean
all: build
build: proxy component database

ifeq ($(GYR),$(PINNED_GYR))
toolchain: $(PINNED_GYR)
	./scripts/prepare-std "$(GYR)"

$(PINNED_GYR): gyr.version scripts/bootstrap-gyr scripts/gyr-compiler.patch
	./scripts/bootstrap-gyr
else
toolchain:
	"$(GYR)" --version
	./scripts/prepare-std "$(GYR)"
endif

ifneq (,$(filter $(MUSL_HOSTS),$(HOST)))
proxy component database: toolchain
	GYR="$(GYR)" STD="$(abspath build/.rift-std/std)" PYTHON="$(PYTHON)" ZIG="$(ZIG)" LINUX_WAKE="$(LINUX_WAKE)" \
		./scripts/build-musl "$(GYR_HOST)" "$(OUT)" "$(if $(filter proxy,$@),rift,rift-$@)"
else
proxy: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(RIFT)" .

component: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(COMPONENT)" components

database: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(DATABASE)" database
endif

check: toolchain
	"$(GYR)" check $(FLAGS) .
	"$(GYR)" check $(FLAGS) components
	"$(GYR)" check $(FLAGS) database

fmt: toolchain
	"$(GYR)" fmt $(SOURCES)

fmt-check: toolchain
	"$(GYR)" fmt --check $(SOURCES)

docs-check:
	"$(PYTHON)" scripts/check-docs.py

.PHONY: site site-check
site-check: docs-check
	npm ci --prefix site --ignore-scripts --no-audit --no-fund
	npm --prefix site test

site: site-check
	npm --prefix site run build

unit: toolchain
	"$(GYR)" test --locked $(STD) --host native $(NATIVE_WAKE) $(SUITES)

wire: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)"

matrix: proxy
	"$(PYTHON)" tests/translate_matrix.py --binary "$(RIFT)" --deep

quic: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)" --quic

test: unit wire

dashboard: build
	npm ci --prefix tests/dashboard --ignore-scripts --no-audit --no-fund
	"$(PYTHON)" tests/dashboard.py --binary "$(RIFT)"

capacity: build
	"$(PYTHON)" tests/cluster_admission_capacity.py --gyr "$(GYR)" $(STD)
	"$(PYTHON)" tests/cluster_routes.py --binary "$(RIFT)" --gyr "$(GYR)" $(STD)
	"$(PYTHON)" tests/cluster_capacity.py --binary "$(RIFT)"
	"$(PYTHON)" tests/database_gyr.py --binary "$(RIFT)" --directory-rows 131073

# Guest toolchains are optional. The resulting components run on the same
# proxy and sandbox as the hand-written fixtures in the standard suite.
sdk: sdk-c sdk-go sdk-rust

sdk-c: proxy component
	$(MAKE) -C examples/plugins/c OUT="$(SDK_OUT)/c/upper.wasm"
	"$(PYTHON)" tests/sdk_c.py --binary "$(RIFT)" --guest "$(SDK_OUT)/c/upper.wasm"
	@set -e; for fixture in permissions servers bus profile deferred files; do \
		./sdk/c/build.sh -o "$(SDK_OUT)/c/$$fixture.wasm" "tests/fixtures/guests/$$fixture.c"; \
		case "$$fixture" in permissions) set -- --cluster;; servers) set -- --quic;; *) set --;; esac; \
		"$(PYTHON)" "tests/component_$${fixture}.py" --binary "$(RIFT)" --guest "$(SDK_OUT)/c/$$fixture.wasm" "$$@"; \
	done

sdk-go: proxy component
	$(MAKE) -C sdk/go check-bindings test
	$(MAKE) -C examples/plugins/go all policy OUT="$(SDK_OUT)/go/hello.wasm" POLICY="$(SDK_OUT)/go/policy.wasm"
	"$(PYTHON)" tests/sdk_go.py --binary "$(RIFT)" --guest "$(SDK_OUT)/go/hello.wasm" --policy "$(SDK_OUT)/go/policy.wasm"

sdk-rust: proxy component
	$(MAKE) -C sdk/rust test
	$(MAKE) -C examples/plugins/rust OUT="$(SDK_OUT)/rust/welcome.wasm"
	"$(PYTHON)" tests/sdk_rust.py --binary "$(RIFT)" --guest "$(SDK_OUT)/rust/welcome.wasm"

# Backend clients use their own Rust workspace, independent of the guest SDK.
.PHONY: sdk-backend
sdk-backend: build
	cargo test --locked --manifest-path sdk/backend/Cargo.toml --target-dir "$(BACKEND_OUT)" --workspace
	cargo build --locked --manifest-path sdk/backend/Cargo.toml --target-dir "$(BACKEND_OUT)" --workspace --lib --example backend
	"$(PYTHON)" tests/permissions_backends.py --binary "$(RIFT)" --sdk "$(BACKEND_OUT)/debug"
	cargo build --locked --manifest-path sdk/backend/Cargo.toml --target-dir "$(BACKEND_OUT)" --release -p rift-permissions-ffi

integration: build
	"$(PYTHON)" tests/pumpkin.py --binary "$(RIFT)"

bench: proxy
	"$(PYTHON)" tests/bench.py --binary "$(RIFT)"

stress: proxy
	"$(PYTHON)" tests/stress.py --binary "$(RIFT)"

package: build
	"$(PYTHON)" scripts/package.py --binary "$(RIFT)" --component "$(COMPONENT)" --database "$(DATABASE)" --host "$(HOST)" --dist "$(DIST)"

source:
	"$(PYTHON)" scripts/package.py --host source --dist "$(DIST)"

clean:
	rm -f "$(RIFT)" "$(COMPONENT)" "$(DATABASE)"
