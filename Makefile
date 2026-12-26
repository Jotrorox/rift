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
# Linux containers may disable io_uring. Use epoll for the distributed
# programs and the test executor, including on native Linux builders.
LINUX_WAKE ?= epoll
WAKE := --wake $(LINUX_WAKE)
NATIVE_WAKE := $(if $(filter Linux,$(shell uname -s)),$(WAKE))
FLAGS := --locked --host $(HOST) $(if $(filter native,$(HOST)),$(NATIVE_WAKE),$(if $(filter linux-%,$(HOST)),$(WAKE)))
SOURCES := src tests components/src components/protocol/src
SUITES ?= tests src

.PHONY: all build proxy component toolchain check test unit wire matrix quic integration bench stress package source fmt fmt-check docs-check clean
all: build
build: proxy component

ifeq ($(GYR),$(PINNED_GYR))
toolchain: $(PINNED_GYR)

$(PINNED_GYR): gyr.version scripts/bootstrap-gyr
	./scripts/bootstrap-gyr
else
toolchain:
	"$(GYR)" --version
endif

proxy: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(RIFT)" .

component: toolchain
	mkdir -p "$(OUT)"
	"$(GYR)" build --release $(FLAGS) -o "$(COMPONENT)" components

check: toolchain
	"$(GYR)" check $(FLAGS) .
	"$(GYR)" check $(FLAGS) components

fmt: toolchain
	"$(GYR)" fmt $(SOURCES)

fmt-check: toolchain
	"$(GYR)" fmt --check $(SOURCES)

docs-check:
	"$(PYTHON)" scripts/check-docs.py

unit: toolchain
	"$(GYR)" test --locked --host native $(NATIVE_WAKE) $(SUITES)

wire: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)"

matrix: proxy
	"$(PYTHON)" tests/translate_matrix.py --binary "$(RIFT)" --deep

quic: build
	"$(PYTHON)" scripts/test.py --binary "$(RIFT)" --quic

test: unit wire

integration: build
	"$(PYTHON)" tests/pumpkin.py --binary "$(RIFT)"

bench: proxy
	"$(PYTHON)" tests/bench.py --binary "$(RIFT)"

stress: proxy
	"$(PYTHON)" tests/stress.py --binary "$(RIFT)"

package: build
	"$(PYTHON)" scripts/package.py --binary "$(RIFT)" --component "$(COMPONENT)" --host "$(HOST)" --dist "$(DIST)"

source:
	"$(PYTHON)" scripts/package.py --host source --dist "$(DIST)"

clean:
	rm -f "$(RIFT)" "$(COMPONENT)"
