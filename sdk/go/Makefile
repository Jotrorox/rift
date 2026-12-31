GO ?= go

.PHONY: test generate check-bindings
test:
	$(GO) test ./...
	$(GO) vet ./...

generate:
	./regenerate.sh

check-bindings:
	./regenerate.sh --check
