package rift

import (
	"fmt"

	"go.bytecodealliance.org/cm"

	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/background"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/bus"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/log"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/meta"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/permissions"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/players"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/servers"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/store"
	hosttext "github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/text"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/timers"
	"github.com/Jotrorox/rift/sdk/go/internal/gen/rift/plugin/types"
)

// HostError is an error the host returned from a host call.
type HostError string

func (e HostError) Error() string { return string(e) }

func unwrap[Shape, T any](r cm.Result[Shape, T, string]) (T, error) {
	if err := r.Err(); err != nil {
		var zero T
		return zero, HostError(*err)
	}
	return *r.OK(), nil
}

func optional(s string) cm.Option[string] {
	if s == "" {
		return cm.None[string]()
	}
	return cm.Some(s)
}

// Players lists joined players. An empty server includes every backend.
func Players(server string) ([]PlayerInfo, error) {
	list, err := unwrap(players.List(optional(server)))
	if err != nil {
		return nil, err
	}
	out := make([]PlayerInfo, 0, list.Len())
	for _, p := range list.Slice() {
		out = append(out, liftPlayerInfo(p))
	}
	return out, nil
}

// Player looks a player up by name, UUID or connection id; nil when offline.
func Player(target string) (*PlayerInfo, error) {
	found, err := unwrap(players.Get(target))
	if err != nil {
		return nil, err
	}
	if p := found.Some(); p != nil {
		info := liftPlayerInfo(*p)
		return &info, nil
	}
	return nil, nil
}

// Lookup returns what Rift remembers about a player who joined at least
// once, by UUID or by the name they last joined with (case-insensitive),
// online or not; nil for a player Rift never saw.
func Lookup(target string) (*PlayerRecord, error) {
	found, err := unwrap(players.Lookup(target))
	if err != nil {
		return nil, err
	}
	if r := found.Some(); r != nil {
		record := liftPlayerRecord(*r)
		return &record, nil
	}
	return nil, nil
}

// Search lists remembered players whose name starts with prefix, most
// recently seen first, at most limit (1..=100).
func Search(prefix string, limit uint32) ([]PlayerRecord, error) {
	list, err := unwrap(players.Search(prefix, limit))
	if err != nil {
		return nil, err
	}
	out := make([]PlayerRecord, 0, list.Len())
	for _, r := range list.Slice() {
		out = append(out, liftPlayerRecord(r))
	}
	return out, nil
}

// SetLanguage saves a language preference for a remembered player by name
// or UUID. Use an empty tag to return to the client locale. Language tags
// contain up to 32 ASCII letters, digits, underscores or hyphens.
func SetLanguage(target, language string) (bool, error) {
	return unwrap(players.SetLanguage(target, optional(language)))
}

// PlayerNames lists joined player names starting with prefix, sorted.
func PlayerNames(prefix string) []string {
	return players.Names(optional(prefix)).Slice()
}

// SendMessage sends a chat message to a player (name, UUID or connection
// id) and reports whether the player was online.
func SendMessage(target string, text Text) (bool, error) {
	return unwrap(players.Message(target, text.lower()))
}

// SendActionBar shows text above a player's hotbar.
func SendActionBar(target string, text Text) (bool, error) {
	return unwrap(players.ActionBar(target, text.lower()))
}

// SendTitle shows a title to a player:
//
//	rift.SendTitle(target, rift.Title{Title: rift.Mini("<gold>Welcome").Text(), FadeIn: 10, Stay: 70, FadeOut: 20})
func SendTitle(target string, t Title) (bool, error) {
	return unwrap(players.Title(target, types.TitleSpec{
		Title: t.Title.lowerOpt(), Subtitle: t.Subtitle.lowerOpt(), FadeIn: t.FadeIn, Stay: t.Stay, FadeOut: t.FadeOut,
	}))
}

// SetTabList sets a player's tab list header and footer; the zero Text
// leaves one out, and both zero restores the configured tab list.
func SetTabList(target string, header, footer Text) (bool, error) {
	return unwrap(players.TabList(target, header.lowerOpt(), footer.lowerOpt()))
}

// SetBossBar shows the boss bar called name to a player; nil removes it.
func SetBossBar(target, name string, bar *BossBar) (bool, error) {
	spec := cm.None[types.BossBarSpec]()
	if bar != nil {
		spec = cm.Some(types.BossBarSpec{
			Text: bar.Text.lower(), Progress: bar.Progress, Color: bar.Color, Style: bar.Style,
			DarkenSky: bar.DarkenSky, PlayMusic: bar.PlayMusic, CreateFog: bar.CreateFog,
		})
	}
	return unwrap(players.BossBar(target, name, spec))
}

// ShowDialog shows a player a dialog given as JSON in the vanilla dialog
// format (Minecraft 1.21.6+), replacing any open one. Buttons whose custom
// or dynamic/custom action has an id without a namespace come back to the
// OnDialog handler. It reports false for an offline or pre-1.21.6 player; an
// invalid dialog is an error.
func ShowDialog(target, dialogJSON string) (bool, error) {
	return unwrap(players.Dialog(target, dialogJSON))
}

// ClearDialog closes the dialog Rift showed the player, if it is still open.
func ClearDialog(target string) (bool, error) { return unwrap(players.ClearDialog(target)) }

// ShowMenu shows a player an inventory menu (Minecraft 1.12 or newer), or
// redraws the open menu with the same ID in place. Clicks, typing and the end
// of the menu come back to the OnMenu handler. A player has one Rift screen at
// a time: a menu replaces an open menu or dialog. It reports false for an
// offline player, one older than 1.12 or one with too many undelivered
// actions; an invalid menu is an error.
func ShowMenu(target string, menu Menu) (bool, error) { return ShowMenuJSON(target, menu.JSON()) }

// ShowMenuJSON is ShowMenu with the menu definition written as JSON text (see
// docs/menus.md).
func ShowMenuJSON(target, menuJSON string) (bool, error) {
	return unwrap(players.Menu(target, menuJSON))
}

// UpdateMenu changes part of the menu with this ID, for a clock or a
// countdown. It reports false, and does nothing, when the player no longer
// has that menu open.
func UpdateMenu(target, id string, patch MenuPatch) (bool, error) {
	return UpdateMenuJSON(target, id, patch.JSON())
}

// UpdateMenuJSON is UpdateMenu with the patch written as JSON text.
func UpdateMenuJSON(target, id, patchJSON string) (bool, error) {
	return unwrap(players.UpdateMenu(target, id, patchJSON))
}

// CloseMenu closes this plugin's menu with that ID, if the player still has it
// open. With "" it closes whatever Rift menu is open, for any plugin.
func CloseMenu(target, id string) (bool, error) {
	return unwrap(players.CloseMenu(target, optional(id)))
}

// Kick disconnects a player with a reason.
func Kick(target string, reason Text) (bool, error) {
	return unwrap(players.Kick(target, reason.lower()))
}

// Transfer moves a player to a server.
func Transfer(target, server string) (bool, error) { return unwrap(players.Transfer(target, server)) }

// Broadcast messages every joined player and returns how many received it.
func Broadcast(text Text) (uint32, error) { return unwrap(players.Broadcast(text.lower())) }

// Each component has a private persistent store.

// StoreGet reads a value; ok is false when the key is missing.
func StoreGet(namespace, key string) (value []byte, ok bool, err error) {
	found, err := unwrap(store.Get(namespace, key))
	if err != nil {
		return nil, false, err
	}
	if v := found.Some(); v != nil {
		return v.Slice(), true, nil
	}
	return nil, false, nil
}

// StoreSet writes a value.
func StoreSet(namespace, key string, value []byte) error {
	_, err := unwrap(store.Set(namespace, key, cm.ToList(value)))
	return err
}

// StoreDelete removes a value and reports whether it existed.
func StoreDelete(namespace, key string) (bool, error) { return unwrap(store.Delete(namespace, key)) }

// StoreIncrement adds delta to an integer entry (missing counts as 0) and
// returns the new value.
func StoreIncrement(namespace, key string, delta int64) (int64, error) {
	return unwrap(store.Increment(namespace, key, delta))
}

// StoreEntry is one key-value pair from StoreList.
type StoreEntry struct {
	Key   string
	Value []byte
}

// StoreList returns the entries whose key starts with prefix, sorted by key.
func StoreList(namespace, prefix string) ([]StoreEntry, error) {
	list, err := unwrap(store.List(namespace, prefix))
	if err != nil {
		return nil, err
	}
	out := make([]StoreEntry, 0, list.Len())
	for _, e := range list.Slice() {
		out = append(out, StoreEntry{Key: e.F0, Value: e.F1.Slice()})
	}
	return out, nil
}

// Permissions

// HasPermission reports whether a player (by UUID) has a permission node.
func HasPermission(uuid, node string) bool { return permissions.Has(uuid, node) }

// SetPermission grants or denies a global node on this user. Pass nil
// to remove the direct entry and resume normal permission inheritance.
func SetPermission(uuid, node string, value *bool) error {
	_, err := unwrap(permissions.Set(uuid, node, lowerOpt(value)))
	return err
}

func expiry(seconds uint64) cm.Option[uint64] {
	if seconds == 0 {
		return cm.None[uint64]()
	}
	return cm.Some(seconds)
}

// AddGroup sets membership until expiresAt (Unix seconds, 0 for permanent)
// and reports whether membership or its expiry changed.
func AddGroup(uuid, group string, expiresAt uint64) (bool, error) {
	return unwrap(permissions.AddGroup(uuid, group, expiry(expiresAt)))
}

// RemoveGroup removes direct membership and reports whether it changed.
func RemoveGroup(uuid, group string) (bool, error) {
	return unwrap(permissions.RemoveGroup(uuid, group))
}

// Groups returns the user's effective groups, including inherited groups.
func Groups(uuid string) []string { return permissions.Groups(uuid).Slice() }

// ListGroupsJSON returns the group definitions as a JSON object.
func ListGroupsJSON() string { return permissions.ListGroups() }

// VisibleToKey names the permission metadata used to restrict visibility.
const VisibleToKey = "rift.visible-to"

// Meta returns one meta value in the player's current contexts, and false
// when it is unset.
func Meta(uuid, key string) (string, bool) {
	value := permissions.Meta(uuid, key)
	if found := value.Some(); found != nil {
		return *found, true
	}
	return "", false
}

// SetMeta updates a user's metadata and reports whether it changed. Pass
// nil to remove the value, "" for global contexts and 0 for no expiry.
// Other expiresAt values are absolute Unix seconds.
func SetMeta(uuid, key string, value *string, contextsJSON string, expiresAt uint64) (bool, error) {
	return unwrap(permissions.SetMeta(uuid, key, lowerOpt(value), optional(contextsJSON), expiry(expiresAt)))
}

// Bus

// Publish sends a message, with an optional reply subject ("" for none), and
// returns how many subscribers received it.
func Publish(subject string, payload []byte, reply string) (uint32, error) {
	return unwrap(bus.Publish(subject, cm.ToList(payload), optional(reply)))
}

// Reply publishes to msg's reply subject, returning false if the message
// has no reply address or the broker reported zero deliveries.
func Reply(msg BusMessage, payload []byte) (bool, error) {
	if msg.Reply == nil {
		return false, nil
	}
	n, err := Publish(*msg.Reply, payload, "")
	return n > 0, err
}

// Request waits for the first reply. Use a timeout of 1 through 60000 ms
// and a separate responder on the primary. Rift reserves at least 100 ms
// of the remaining callback or job budget for subsequent guest work.
func Request(subject string, payload []byte, timeoutMS uint32) ([]byte, error) {
	reply, err := unwrap(bus.Request(subject, cm.ToList(payload), timeoutMS))
	if err != nil {
		return nil, err
	}
	return reply.Slice(), nil
}

// Subscribe in OnInit to deliver messages to OnMessage with the
// returned handle. A non-empty queueGroup load-balances between subscribers
// of the same group. Each plugin can hold up to 256 subscriptions.
func Subscribe(subject, queueGroup string) (uint64, error) {
	return unwrap(bus.Subscribe(subject, optional(queueGroup)))
}

// Unsubscribe ends a subscription and reports whether it existed.
func Unsubscribe(handle uint64) bool { return bus.Unsubscribe(handle) }

// StreamPublish appends to the single stream matching subject and returns
// its retained sequence number. The same remaining callback or job budget
// limits as Request apply when waiting for an acknowledgement.
func StreamPublish(subject string, payload []byte) (uint64, error) {
	return unwrap(bus.StreamPublish(subject, cm.ToList(payload)))
}

// ServerCreate creates an instance in a managed group.
func ServerCreate(group string) (string, error) { return unwrap(servers.Create(group)) }

// ServerRemove removes a managed instance.
func ServerRemove(name string) (string, error) { return unwrap(servers.Remove(name)) }

// ServerStart starts a managed instance.
func ServerStart(name string) (string, error) { return unwrap(servers.Start(name)) }

// ServerStop stops a managed instance.
func ServerStop(name string) (string, error) { return unwrap(servers.Stop(name)) }

// TemplateDownload requests a download for a configured template.
func TemplateDownload(template string) (string, error) { return unwrap(servers.Download(template)) }

// Control sends a management operation with a JSON object of at most
// 8192 bytes. Pass "{}" for status, nodes, servers, groups or templates.
// Console and HTTP operators need the servers permission to list nodes.
// Mutations also require explicit grants for their underlying actions.
func Control(operation, payloadJSON string) (string, error) {
	return unwrap(servers.Control(operation, payloadJSON))
}

// Timers fire through the OnTimer handler with the returned handle.

// Every starts a timer repeating every ms milliseconds (at least 10).
func Every(ms uint32) uint64 { return timers.Every(ms) }

// After starts a timer firing once after ms milliseconds.
func After(ms uint32) uint64 { return timers.After(ms) }

// CancelTimer stops a timer and reports whether it existed.
func CancelTimer(handle uint64) bool { return timers.Cancel(handle) }

// Defer reserves a ticket during OnLogin, OnInitialServer, OnBeforeTransfer,
// OnCommand, OnChat or OnKick. It replaces the callback's return value.
// Resolve on the primary within one second of admission, usually from OnJobDone.
func Defer() (ticket uint64, err error) { return unwrap(background.Defer()) }

// Resolve submits the decision for a ticket. It returns false when the
// ticket is no longer waiting, for example after a timeout.
func Resolve(ticket uint64, decision Decision) (bool, error) {
	return unwrap(background.Resolve(ticket, decision.lower()))
}

// Run queues payload for OnWork in a separate instance. Enable background
// in the component configuration and handle results in OnJobDone.
func Run(payload []byte) (handle uint64, err error) {
	return unwrap(background.Run(cm.ToList(payload)))
}

// IsWorker reports whether this instance is a background worker.
func IsWorker() bool { return background.IsWorker() }

// Logging, prefixed with the plugin name by the host.

// Log writes message at level.
func Log(level Level, message string) { log.Log(level, message) }

func Tracef(format string, args ...any) { log.Log(LevelTrace, fmt.Sprintf(format, args...)) }
func Debugf(format string, args ...any) { log.Log(LevelDebug, fmt.Sprintf(format, args...)) }
func Infof(format string, args ...any)  { log.Log(LevelInfo, fmt.Sprintf(format, args...)) }
func Warnf(format string, args ...any)  { log.Log(LevelWarn, fmt.Sprintf(format, args...)) }
func Errorf(format string, args ...any) { log.Log(LevelError, fmt.Sprintf(format, args...)) }

// Plugin metadata

// Name returns the component name configured in Rift.
func Name() string { return meta.Name() }

// Version returns the running Rift release. API reports the WIT version.
func Version() string { return meta.Version() }

// Clock returns monotonic seconds since component startup.
func Clock() float64 { return meta.Clock() }

// Time returns Unix time in seconds.
func Time() int64 { return meta.Time() }

// API returns the rift:plugin version the host implements, such as "0.3.0".
func API() string { return meta.API() }

// Text conversions

// RenderText returns the JSON text component t becomes, with markup, legacy
// codes and messages resolved in language. Use "" for the default.
func RenderText(t Text, language string) (string, error) {
	return unwrap(hosttext.Render(t.lower(), optional(language)))
}

// PlainText returns the words of t without formatting, with messages
// resolved in language ("" for the default).
func PlainText(t Text, language string) (string, error) {
	return unwrap(hosttext.Plain(t.lower(), optional(language)))
}

// ToLegacy returns t with § codes, for surfaces that only take strings, with
// messages resolved in language ("" for the default).
func ToLegacy(t Text, language string) (string, error) {
	return unwrap(hosttext.ToLegacy(t.lower(), optional(language)))
}

// ToMini converts text to Rift markup in language ("" for the default).
func ToMini(t Text, language string) (string, error) {
	return unwrap(hosttext.ToMini(t.lower(), optional(language)))
}
