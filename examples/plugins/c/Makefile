OUT ?= ../../../build/sdk/c/upper.wasm
SDK := ../../../sdk/c
.PHONY: all clean
all:
	mkdir -p "$(dir $(OUT))"
	"$(SDK)/build.sh" -o "$(OUT)" upper.c

clean:
	rm -f "$(OUT)"
