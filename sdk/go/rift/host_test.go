package rift

import "testing"

func TestPermissionOptions(t *testing.T) {
	// False denies a permission. Only a missing value removes the node.
	if denied := liftOpt(lowerOpt(Ptr(false))); denied == nil || *denied {
		t.Fatal("explicit denial was lost")
	}
	if removed := liftOpt(lowerOpt[bool](nil)); removed != nil {
		t.Fatal("a removal must have no permission value")
	}
	if empty := liftOpt(lowerOpt(Ptr(""))); empty == nil || *empty != "" {
		t.Fatal("an empty metadata value must remain present")
	}
	if global := liftOpt(optional("")); global != nil {
		t.Fatal("global metadata must omit the context object")
	}
	if permanent := liftOpt(expiry(0)); permanent != nil {
		t.Fatal("permanent membership must omit the expiry")
	}
	const future = uint64(1<<32 + 1)
	if expires := liftOpt(expiry(future)); expires == nil || *expires != future {
		t.Fatal("expiry must retain the full Unix timestamp")
	}
}
