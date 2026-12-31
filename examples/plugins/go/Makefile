TINYGO ?= tinygo
WASM_TOOLS ?= wasm-tools
OUT ?= ../../../build/sdk/go/hello.wasm
POLICY ?= ../../../build/sdk/go/policy.wasm
FLAGS := -target=wasip2 -scheduler=none -no-debug --wit-package ../../../wit --wit-world plugin

.PHONY: all policy
all:
	mkdir -p "$(dir $(OUT))"
	$(TINYGO) build $(FLAGS) -o "$(OUT)" .
	$(WASM_TOOLS) validate "$(OUT)"

policy:
	mkdir -p "$(dir $(POLICY))"
	$(TINYGO) build $(FLAGS) -o "$(POLICY)" ./policy
	$(WASM_TOOLS) validate "$(POLICY)"
