// The plugin keeps a counter per player in its private Rift store.
package main

import (
	"errors"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/Jotrorox/rift/sdk/go/rift"
)

func init() {
	var greeting string
	configure := func(settings string) error {
		value, ok, err := rift.ConfigString(settings, "greeting")
		if err != nil {
			return err
		}
		if !ok {
			value = "Hello"
		}
		greeting = value
		return nil
	}
	rift.OnReload(configure)
	// Rift serializes calls to this instance. Job completions arrive after
	// the command callback, even when the worker finishes immediately.
	tickets := make(map[uint64]uint64)
	rift.OnInit(func(settings string) (rift.Registration, error) {
		if err := configure(settings); err != nil {
			return rift.Registration{}, err
		}
		return rift.Registration{
			Commands: []rift.CommandSpec{{
				Name: "hello", Aliases: []string{"hi"}, Console: true,
				Suggest: rift.SuggestFixed("banner"),
			}},
		}, nil
	})
	rift.OnCommand(func(ctx rift.Context) rift.Decision {
		if ctx.Console {
			return rift.Message(rift.Plain(greeting + " from " + rift.Name()))
		}
		if ctx.Args == "banner" {
			job, err := rift.Run([]byte(greeting + ", " + ctx.Name + "!"))
			if err != nil {
				return rift.Message(rift.Plain("Banner worker unavailable."))
			}
			ticket, err := rift.Defer()
			if err != nil {
				return rift.Message(rift.Plain("Could not wait for the banner."))
			}
			tickets[job] = ticket
			return rift.Continue()
		}
		count, err := rift.StoreIncrement("greetings", ctx.UUID, 1)
		if err != nil {
			return rift.Message(rift.Plain("Could not save your greeting."))
		}
		return rift.Message(rift.Plain(greeting + ", " + ctx.Name + "! #" + strconv.FormatInt(count, 10)))
	})
	rift.OnWork(func(line []byte) ([]byte, error) {
		width := utf8.RuneCount(line)
		if width > 64 {
			return nil, errors.New("greeting too wide for a banner")
		}
		edge := strings.Repeat("=", width)
		return []byte(edge + "\n" + string(line) + "\n" + edge), nil
	})
	rift.OnJobDone(func(job uint64, result []byte, err error) {
		ticket, ok := tickets[job]
		if !ok {
			return
		}
		delete(tickets, job)
		line := string(result)
		if err != nil {
			line = "Could not render your banner."
		}
		// Expired tickets have no waiting player and need no further reply.
		_, _ = rift.Resolve(ticket, rift.Message(rift.Plain(line)))
	})
}

func main() {}
