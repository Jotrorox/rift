CARGO ?= cargo
export CARGO_TARGET_DIR ?= $(abspath ../../build/sdk/rust/target)

.PHONY: test docs
test:
	$(CARGO) test --locked

docs:
	$(CARGO) doc --locked --no-deps
