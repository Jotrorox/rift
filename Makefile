# Command-line overrides: make GYR=/path/to/gyr PYTHON=python3.12
PIN := $(shell cat gyr.version)
PINNED_GYR := build/.gyr-$(PIN)/bin/gyr
GYR := $(PINNED_GYR)
ifndef PYTHON
PYTHON := $(shell for python in .venv/bin/python build/venv/bin/python python3 python3.15 python3.14 python3.13 python3.12 python3.11; do \
    if "$$python" -c 'import sys; sys.exit(sys.version_info < (3,11))' >/dev/null 2>&1; then echo "$$python"; exit; fi; \
    done; echo python3)
endif
HOST ?= native
OUT ?= .
DIST ?= dist
SUFFIX := $(if $(findstring windows,$(HOST)),.exe,)
RIFT := $(OUT)/rift$(SUFFIX)
COMPONENT := $(OUT)/rift-component$(SUFFIX)
DATABASE := $(OUT)/rift-database$(SUFFIX)
SDK_OUT ?= $(abspath build/sdk)
# Linux containers may disable io_uring. Use epoll for the distributed
# programs and the test executor, including on native Linux builders.
LINUX_WAKE ?= epoll
WAKE := --wake $(LINUX_WAKE)
STD := --std "$(abspath build/.rift-std/std)"
NATIVE_WAKE := $(if $(filter Linux,$(shell uname -s)),$(WAKE))
FLAGS := --locked $(STD) --host $(HOST) $(if $(filter native,$(HOST)),$(NATIVE_WAKE),$(if $(filter linux-%,$(HOST)),$(WAKE)))
SOURCES := src tests components/src components/protocol/src database/src database/protocol/src
SUITES ?= tests src

.PHONY: all build proxy component database toolchain check test unit wire matrix quic dashboard sdk sdk-c sdk-go sdk-rust capacity integration bench stress package source fmt fmt-check docs-check clean
all: build
build: proxy component database

ifeq ($(GYR),$(PINNED_GYR))
toolchain: $(PINNED_GYR)
	./scripts/prepare-std "$(GYR)"

$(PINNED_GYR): gyr.version scripts/bootstrap-gyr
	./scripts/bootstrap-gyr
else
toolchain:
	"$(GYR)" --version
	./scripts/prepare-std "$(GYR)"
endif

proxy: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(RIFT)" .

component: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(COMPONENT)" components

database: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(DATABASE)" database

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

unit: toolchain
	"$(GYR)" test --locked $(STD) --host native $(NATIVE_WAKE) $(SUITES)

wire: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)"

matrix: proxy
	"$(PYTHON)" tests/translate_matrix.py --binary "$(RIFT)" --deep

quic: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)" --quic

test: unit wire

dashboard: proxy
	npm ci --prefix tests/dashboard --ignore-scripts --no-audit --no-fund
	"$(PYTHON)" tests/dashboard.py --binary "$(RIFT)"

capacity: proxy
	"$(PYTHON)" tests/cluster_capacity.py --binary "$(RIFT)"

# Guest toolchains are optional. The resulting components run on the same
# proxy and sandbox as the hand-written fixtures in the standard suite.
sdk: sdk-c sdk-go sdk-rust

sdk-c: proxy component
	$(MAKE) -C examples/plugins/c OUT="$(SDK_OUT)/c/upper.wasm"
	"$(PYTHON)" tests/sdk_c.py --binary "$(RIFT)" --guest "$(SDK_OUT)/c/upper.wasm"
	@set -e; for fixture in permissions servers bus profile deferred; do \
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
