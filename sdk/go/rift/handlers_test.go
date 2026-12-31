package rift

import (
	"errors"
	"reflect"
	"testing"

	"go.bytecodealliance.org/cm"

	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/handler"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/types"
)

func TestRegistrationAndCallbacks(t *testing.T) {
	oldInit, oldLogin, oldHTTP, oldHandled := onInit, onLogin, onHTTP, handled
	t.Cleanup(func() {
		onInit, onLogin, onHTTP, handled = oldInit, oldLogin, oldHTTP, oldHandled
	})

	OnInit(func(config string) (Registration, error) {
		switch config {
		case "auto":
			return Registration{}, nil
		case "explicit":
			return Registration{Hooks: []Hook{HookHTTP}}, nil
		case "empty":
			return Registration{Hooks: []Hook{}}, nil
		default:
			return Registration{}, errors.New("bad config")
		}
	})
	OnHTTP(func(req HTTPRequest) *HTTPResponse {
		if req.Method != "GET" || req.Path != "/hello" {
			return nil
		}
		return &HTTPResponse{Status: 200, ContentType: "text/plain", Body: "ok"}
	})
	OnLogin(func(ctx Context) Decision {
		if ctx.DefaultServer != nil && *ctx.DefaultServer == "private" {
			return Deny(Plain("Denied " + ctx.Name))
		}
		return Continue()
	})
	for mode, expected := range map[string][]Hook{
		"auto":     {HookLogin, HookHTTP},
		"explicit": {HookHTTP},
		"empty":    {},
	} {
		reg := handler.Exports.Init(mode)
		if reg.Err() != nil {
			t.Fatalf("init(%q) failed: %s", mode, *reg.Err())
		}
		got := reg.OK().Hooks.Slice()
		if len(got) != len(expected) || (len(got) > 0 && !reflect.DeepEqual(got, expected)) {
			t.Errorf("init(%q) registered %v, want %v", mode, got, expected)
		}
	}
	bad := handler.Exports.Init("bad")
	if bad.Err() == nil || *bad.Err() != "bad config" {
		t.Errorf("unexpected failed init: %v", bad)
	}
	ctx := types.Context{Name: "Alex"}
	if decision := handler.Exports.Login(ctx); !decision.Continue() {
		t.Errorf("unexpected login decision: %v", decision)
	}
	ctx.DefaultServer = cm.Some("private")
	if decision := handler.Exports.Login(ctx); decision.Deny() == nil || *decision.Deny().Plain() != "Denied Alex" {
		t.Errorf("missing denial for private server: %v", decision)
	}
	if resp := handler.Exports.HTTP(types.HTTPRequest{}); resp.Some() != nil {
		t.Errorf("unexpected HTTP response: %v", resp)
	}
	req := types.HTTPRequest{Path: "/hello", Method: "GET"}
	if resp := handler.Exports.HTTP(req); resp.Some() == nil || resp.Some().Status != 200 || resp.Some().Body != "ok" {
		t.Errorf("missing HTTP response: %v", resp)
	}
}

func TestReload(t *testing.T) {
	oldReload := onReload
	t.Cleanup(func() { onReload = oldReload })

	if result := handler.Exports.Reload("{}"); result.Err() == nil || *result.Err() != ErrNoReload.Error() {
		t.Fatalf("reload without a handler: %v", result)
	}
	var current string
	OnReload(func(configJSON string) error {
		if configJSON == "{}" {
			return errors.New("missing name")
		}
		current = configJSON
		return nil
	})
	const settings = `{"name":"new"}`
	if result := handler.Exports.Reload(settings); result.Err() != nil || current != settings {
		t.Fatalf("reload: %v, settings: %q", result, current)
	}
	if result := handler.Exports.Reload("{}"); result.Err() == nil || *result.Err() != "missing name" {
		t.Fatalf("rejected reload: %v", result)
	}
}

func TestBackgroundCallbacks(t *testing.T) {
	oldInit, oldWork, oldDone := onWorkInit, onWork, onJobDone
	t.Cleanup(func() { onWorkInit, onWork, onJobDone = oldInit, oldWork, oldDone })

	OnWorkInit(func(config string) error {
		if config == "no" {
			return errors.New("disabled")
		}
		return nil
	})
	if init := handler.Exports.WorkInit("no"); init.Err() == nil || *init.Err() != "disabled" {
		t.Fatalf("worker init: %v", init)
	}
	OnWork(func(payload []byte) ([]byte, error) {
		if len(payload) == 0 {
			return nil, errors.New("empty job")
		}
		return append([]byte("ok "), payload...), nil
	})
	var calls int
	OnJobDone(func(handle uint64, result []byte, err error) {
		calls++
		switch handle {
		case 1:
			if string(result) != "ok a\x00b" || err != nil {
				t.Errorf("worker result %q, err=%v", result, err)
			}
		case 2:
			if result != nil || err != JobError("empty job") {
				t.Errorf("worker failure %q, err=%v", result, err)
			}
		default:
			t.Errorf("unexpected handle %d", handle)
		}
	})
	handler.Exports.JobDone(1, handler.Exports.Work(cm.ToList([]byte("a\x00b"))))
	handler.Exports.JobDone(2, handler.Exports.Work(cm.ToList([]byte{})))
	if calls != 2 {
		t.Errorf("on-job-done called %d times", calls)
	}
}
