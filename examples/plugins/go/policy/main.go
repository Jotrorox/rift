// Package main demonstrates a login policy on the local message bus.
package main

import (
	"errors"

	"github.com/Jotrorox/rift/sdk/go/rift"
)

func init() {
	var blocked string
	configure := func(settings string) error {
		name, ok, err := rift.ConfigString(settings, "blocked_name")
		if err != nil {
			return err
		}
		if !ok || name == "" {
			return errors.New("set blocked_name to a test player")
		}
		blocked = name
		return nil
	}
	rift.OnReload(configure)
	rift.OnInit(func(settings string) (rift.Registration, error) {
		if err := configure(settings); err != nil {
			return rift.Registration{}, err
		}
		_, err := rift.Subscribe("policy.login", "policy")
		return rift.Registration{}, err
	})
	rift.OnMessage(func(msg rift.BusMessage) {
		if msg.Reply == nil {
			return
		}
		name, ok, err := rift.ConfigString(string(msg.Payload), "name")
		verdict := `{"action":"deny","reason":"Invalid policy request"}`
		if err == nil && ok && name != "" {
			if name == blocked {
				verdict = `{"action":"deny","reason":"Login refused by Go"}`
			} else {
				verdict = `{"action":"continue"}`
			}
		}
		_, _ = rift.Reply(msg, []byte(verdict))
	})
}

func main() {}
