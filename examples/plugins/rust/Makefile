CARGO ?= cargo
WASM_TOOLS ?= wasm-tools
OUT ?= ../../../build/sdk/rust/welcome.wasm
export CARGO_TARGET_DIR ?= $(abspath ../../../build/sdk/rust/target)
GUEST := $(CARGO_TARGET_DIR)/wasm32-wasip2/release/rift_welcome.wasm

.PHONY: all
all:
	$(CARGO) build --locked --release --target wasm32-wasip2
	$(WASM_TOOLS) validate "$(GUEST)"
	mkdir -p "$(dir $(OUT))"
	cp "$(GUEST)" "$(OUT)"
