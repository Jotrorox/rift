package rift

import (
	"errors"

	"go.bytecodealliance.org/cm"

	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/handler"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/types"
)

// Each registered callback starts with a safe default.
var (
	onInit           = func(string) (Registration, error) { return Registration{}, nil }
	onReload         = func(string) error { return ErrNoReload }
	onShutdown       = func(string) {}
	onRoute          = func(Connection) RouteDecision { return RouteDefault() }
	onLogin          = func(Context) Decision { return Continue() }
	onInitialServer  = func(Context) Decision { return Continue() }
	onBeforeTransfer = func(Context) Decision { return Continue() }
	onCommand        = func(Context) Decision { return Continue() }
	onSuggest        = func(Context) []Suggestion { return nil }
	onStatus         = func(Ping) *StatusOverride { return nil }
	onHTTP           = func(HTTPRequest) *HTTPResponse { return nil }
	onChat           = func(ChatAttempt) Decision { return Continue() }
	onKick           = func(Context) Decision { return Continue() }
	onJoin           = func(Context) {}
	onAfterTransfer  = func(Context) {}
	onDisconnect     = func(Context) {}
	onMessage        = func(BusMessage) {}
	onTimer          = func(uint64) {}
	onEvent          = func(Event) {}
	onDialog         = func(DialogResponse) {}
	onMenu           = func(MenuEvent) {}
	onJobDone        = func(uint64, []byte, error) {}
	onWorkInit       = func(string) error { return nil }
	onWork           = func([]byte) ([]byte, error) { return nil, ErrNoWork }
)

// ErrNoReload rejects settings changes when no OnReload handler is installed.
var ErrNoReload = errors.New("hot reload requires a rift.OnReload handler")

// ErrNoWork is what the default work handler answers every job with.
var ErrNoWork = errors.New("this plugin has no background work")

// JobError is why a job started with Run failed: the error its OnWork
// handler returned, or the host's reason (a trap, a missed deadline).
type JobError string

func (e JobError) Error() string { return string(e) }

// handled records the hooks that have a handler, for registrations that
// leave Hooks nil.
var handled [HookKick + 1]bool

// OnInit sets the handler called once per instance with the plugin
// configuration as a JSON object ("{}" without one). Create subscriptions and
// timers here. A returned error fails the plugin load.
//
// Leave Registration.Hooks nil to register just the installed handlers.
// Background instances receive OnWorkInit instead.
func OnInit(f func(configJSON string) (Registration, error)) { onInit = f }

// OnReload receives the full new config_json on the running instance when
// hot_reload is true. Validate the settings before changing state. Returning
// an error rejects the configuration. Without a handler, reloads fail with
// ErrNoReload. Background workers keep their startup settings until restart.
func OnReload(f func(configJSON string) error) { onReload = f }

// OnShutdown sets the handler called before the instance is dropped.
func OnShutdown(f func(reason string)) { onShutdown = f }

// OnRoute sets the handler that can change the routed backend.
func OnRoute(f func(Connection) RouteDecision) {
	onRoute = f
	handled[HookRoute] = true
}

// OnLogin sets the handler that may deny an authenticated login.
func OnLogin(f func(Context) Decision) {
	onLogin = f
	handled[HookLogin] = true
}

// OnInitialServer sets the handler that may pick the first server.
func OnInitialServer(f func(Context) Decision) {
	onInitialServer = f
	handled[HookInitialServer] = true
}

// OnBeforeTransfer sets the handler that may deny a server switch.
func OnBeforeTransfer(f func(Context) Decision) {
	onBeforeTransfer = f
	handled[HookBeforeTransfer] = true
}

// OnCommand sets the handler for registered commands.
func OnCommand(f func(Context) Decision) {
	onCommand = f
	handled[HookCommand] = true
}

// OnSuggest sets the handler for commands registered with SuggestDynamic.
// Return up to 1024 suggestions, optionally with player text tooltips.
// Rift sends the first 100 distinct prefix matches.
func OnSuggest(f func(Context) []Suggestion) {
	onSuggest = f
	handled[HookSuggest] = true
}

// OnStatus sets the handler that may override a server-list ping response.
func OnStatus(f func(Ping) *StatusOverride) {
	onStatus = f
	handled[HookStatus] = true
}

// OnHTTP handles authorized /api/plugins/NAME and /ext requests. Returning nil
// gives a 404 for a named request or lets the next plugin handle /ext.
func OnHTTP(f func(HTTPRequest) *HTTPResponse) {
	onHTTP = f
	handled[HookHTTP] = true
}

// OnChat sees messages and unhandled commands on their way to the backend.
// Return Continue to forward a packet or Deny to drop it and show the reason.
func OnChat(f func(ChatAttempt) Decision) {
	onChat = f
	handled[HookChat] = true
}

// OnKick sets the handler called when a backend kicks a player in play.
// ctx.Server is the backend and ctx.Reason its reason without formatting.
// Continue keeps the configured policy, Deny disconnects with the
// text, Server moves them there. The registration must list HookKick (the SDK
// lists it when Hooks is nil).
func OnKick(f func(Context) Decision) {
	onKick = f
	handled[HookKick] = true
}

// OnJoin sets the handler called after a player joined.
func OnJoin(f func(Context)) {
	onJoin = f
	handled[HookJoin] = true
}

// OnAfterTransfer sets the handler called after a server switch.
func OnAfterTransfer(f func(Context)) {
	onAfterTransfer = f
	handled[HookAfterTransfer] = true
}

// OnDisconnect sets the handler called after a session closed.
func OnDisconnect(f func(Context)) {
	onDisconnect = f
	handled[HookDisconnect] = true
}

// OnMessage sets the handler for messages on subscriptions made with
// Subscribe.
func OnMessage(f func(BusMessage)) {
	onMessage = f
	handled[HookMessage] = true
}

// OnTimer sets the handler for timers started with Every or After.
func OnTimer(f func(handle uint64)) {
	onTimer = f
	handled[HookTimer] = true
}

// OnEvent sets the handler for rift.events.* publications.
func OnEvent(f func(Event)) {
	onEvent = f
	handled[HookEvent] = true
}

// OnDialog sets the handler for clicks on plugin actions of dialogs shown
// with ShowDialog. It needs no hook in the registration.
func OnDialog(f func(DialogResponse)) { onDialog = f }

// OnMenu sets the handler for everything a player does in a menu shown with
// ShowMenu: MenuEvent.Kind says whether it was a click, typing or the end of
// the menu. Ignore the kinds you do not know. It needs no hook in the
// registration.
func OnMenu(f func(MenuEvent)) { onMenu = f }

// OnJobDone sets the handler called when a job started with Run finished:
// result is what the worker's OnWork handler returned, or err is a JobError
// saying why it failed. It needs no hook in the registration.
func OnJobDone(f func(handle uint64, result []byte, err error)) { onJobDone = f }

// OnWorkInit receives the configuration JSON in the separate background
// instance, which has its own memory and receives no regular hooks.
func OnWorkInit(f func(configJSON string) error) { onWorkInit = f }

// OnWork handles payloads queued with Run in the primary instance.
// Without a handler, jobs fail with ErrNoWork.
func OnWork(f func(payload []byte) ([]byte, error)) { onWork = f }

type (
	unitResult  = cm.Result[string, struct{}, string]
	bytesResult = cm.Result[cm.List[uint8], cm.List[uint8], string]
)

func lowerUnit(err error) unitResult {
	if err != nil {
		return cm.Err[unitResult](err.Error())
	}
	return cm.OK[unitResult](struct{}{})
}

func init() {
	e := &handler.Exports
	e.Init = func(configJSON string) cm.Result[handler.RegistrationShape, types.Registration, string] {
		reg, err := onInit(configJSON)
		if err != nil {
			return cm.Err[cm.Result[handler.RegistrationShape, types.Registration, string]](err.Error())
		}
		if reg.Hooks == nil {
			for hook, ok := range handled {
				if ok {
					reg.Hooks = append(reg.Hooks, Hook(hook))
				}
			}
		}
		return cm.OK[cm.Result[handler.RegistrationShape, types.Registration, string]](reg.lower())
	}
	e.Reload = func(configJSON string) unitResult { return lowerUnit(onReload(configJSON)) }
	e.Shutdown = func(reason string) { onShutdown(reason) }
	e.Route = func(c types.Connection) types.RouteDecision { return onRoute(liftConnection(c)).lower() }
	e.Login = func(c types.Context) types.Decision { return onLogin(liftContext(c)).lower() }
	e.InitialServer = func(c types.Context) types.Decision { return onInitialServer(liftContext(c)).lower() }
	e.BeforeTransfer = func(c types.Context) types.Decision { return onBeforeTransfer(liftContext(c)).lower() }
	e.Command = func(c types.Context) types.Decision { return onCommand(liftContext(c)).lower() }
	e.Suggest = func(c types.Context) cm.List[types.Suggestion] {
		suggestions := onSuggest(liftContext(c))
		out := make([]types.Suggestion, len(suggestions))
		for i, s := range suggestions {
			out[i] = types.Suggestion{Text: s.Text, Tooltip: s.Tooltip.lowerOpt()}
		}
		return cm.ToList(out)
	}
	e.Status = func(p types.Ping) cm.Option[types.StatusOverride] {
		if o := onStatus(liftPing(p)); o != nil {
			return cm.Some(o.lower())
		}
		return cm.None[types.StatusOverride]()
	}
	e.HTTP = func(r types.HTTPRequest) cm.Option[types.HTTPResponse] {
		if resp := onHTTP(liftHTTPRequest(r)); resp != nil {
			return cm.Some(types.HTTPResponse{Status: resp.Status, ContentType: resp.ContentType, Body: resp.Body})
		}
		return cm.None[types.HTTPResponse]()
	}
	e.Chat = func(a types.ChatAttempt) types.Decision { return onChat(liftChatAttempt(a)).lower() }
	e.Kick = func(c types.Context) types.Decision { return onKick(liftContext(c)).lower() }
	e.Join = func(c types.Context) { onJoin(liftContext(c)) }
	e.AfterTransfer = func(c types.Context) { onAfterTransfer(liftContext(c)) }
	e.Disconnect = func(c types.Context) { onDisconnect(liftContext(c)) }
	e.Message = func(m types.BusMessage) { onMessage(liftBusMessage(m)) }
	e.Timer = func(h uint64) { onTimer(h) }
	e.Event = func(ev types.RiftEvent) { onEvent(Event{Subject: ev.Subject, PayloadJSON: ev.PayloadJSON}) }
	e.Dialog = func(r types.DialogResponse) { onDialog(liftDialogResponse(r)) }
	e.Menu = func(ev types.MenuEvent) { onMenu(liftMenuEvent(ev)) }
	e.JobDone = func(handle uint64, outcome bytesResult) {
		if err := outcome.Err(); err != nil {
			onJobDone(handle, nil, JobError(*err))
			return
		}
		onJobDone(handle, outcome.OK().Slice(), nil)
	}
	e.WorkInit = func(configJSON string) unitResult { return lowerUnit(onWorkInit(configJSON)) }
	e.Work = func(payload cm.List[uint8]) bytesResult {
		result, err := onWork(payload.Slice())
		if err != nil {
			return cm.Err[bytesResult](err.Error())
		}
		return cm.OK[bytesResult](cm.ToList(result))
	}
}
