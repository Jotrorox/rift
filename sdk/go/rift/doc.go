// Package rift builds Go components for the Rift Gyr host and the
// rift:plugin@0.3.0 contract. Register callbacks in init and leave main empty.
//
//	func init() {
//		rift.OnInit(func(string) (rift.Registration, error) {
//			return rift.Registration{
//				Commands: []rift.CommandSpec{{Name: "hello"}},
//			}, nil
//		})
//		rift.OnCommand(func(ctx rift.Context) rift.Decision {
//			return rift.Message(rift.Plain("Hello, " + ctx.Name + "!"))
//		})
//	}
//
//	func main() {}
//
// The SDK installs the complete handler interface and registers the
// callbacks you choose. The host checks a component's imports against
// its allowlist and serializes calls to each instance.
//
// Use Plain for literal input, Mini for markup and Msg for messages from
// the proxy catalogue. ShowMenu and ShowDialog deliver responses to
// OnMenu and OnDialog. Background jobs use Run, OnWork and OnJobDone.
// Use Defer and Resolve to answer a decision from a later callback.
// Server management, permission mutations, Request and StreamPublish
// require explicit grants in the component allowlist.
//
// See docs/plugins-go.md for build and deployment instructions.
package rift
