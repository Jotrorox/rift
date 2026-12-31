;; A self-contained, no-libc component for Rift's end-to-end tests.
;; Select login, join, command, suggest, chat, status, timer, message, HTTP and event.
;; Regenerate guard.wasm with the commands in docs/plugins.md.
(module
  (import "rift:plugin/players@0.3.0" "message" (func $tell (param i32 i32 i32 i32 i32 i32)))
  (import "rift:plugin/timers@0.3.0" "after" (func $later (param i32) (result i64)))
  (import "rift:plugin/log@0.3.0" "log" (func $log (param i32 i32 i32)))
  (import "rift:plugin/bus@0.3.0" "subscribe" (func $subscribe (param i32 i32 i32 i32 i32 i32)))
  (import "rift:plugin/store@0.3.0" "increment" (func $increment (param i32 i32 i32 i32 i64 i32)))
  (import "rift:plugin/store@0.3.0" "get" (func $read (param i32 i32 i32 i32 i32)))
  (import "rift:plugin/store@0.3.0" "set" (func $write (param i32 i32 i32 i32 i32 i32 i32)))
  (import "rift:plugin/store@0.3.0" "delete" (func $delete (param i32 i32 i32 i32 i32)))
  (import "rift:plugin/store@0.3.0" "list" (func $entries (param i32 i32 i32 i32 i32)))
  (import "rift:plugin/players@0.3.0" "get" (func $player (param i32 i32 i32)))
  (import "rift:plugin/players@0.3.0" "names" (func $names (param i32 i32 i32 i32)))
  (import "rift:plugin/players@0.3.0" "action-bar" (func $action (param i32 i32 i32 i32 i32 i32)))
  (import "rift:plugin/permissions@0.3.0" "has" (func $has (param i32 i32 i32 i32) (result i32)))
  (import "rift:plugin/text@0.3.0" "plain" (func $plain (param i32 i32 i32 i32 i32 i32 i32)))
  (import "rift:plugin/players@0.3.0" "menu" (func $show-menu (param i32 i32 i32 i32 i32)))
  (import "rift:plugin/players@0.3.0" "dialog" (func $show-dialog (param i32 i32 i32 i32 i32)))
  (memory (export "memory") 10)
  (global $next (mut i32) (i32.const 4096))
  ;; No retained input. Wrap the scratch space after completed hook calls.
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (local $p i32)
    global.get $next i32.const 524288 i32.gt_u
    if i32.const 4096 global.set $next end
    global.get $next local.tee $p local.get 3 i32.add i32.const 7 i32.add i32.const -8 i32.and global.set $next
    local.get $p)

  ;; result<registration, string> at 64, one command at 128, hooks at 256.
  (data (i32.const 68)  "\80\00\00\00\01\00\00\00\00\01\00\00\0a\00\00\00")
  (data (i32.const 128) "\00\02\00\00\05\00\00\00")
  (data (i32.const 136) "\10\01\00\00\01\00\00\00\10\03\00\00\09\00\00\00")
  (data (i32.const 272) "\00\03\00\00\04\00\00\00")
  (data (i32.const 152) "\04")
  (data (i32.const 164) "\01") ;; Console invocation allowed.
  (data (i32.const 256) "\01\04\05\06\08\0b\0c\0e\07\0d")
  ;; deny(plain(...)) at 320, message(plain(...)) at 352.
  (data (i32.const 320) "\01\00\00\00\00\00\00\00\20\02\00\00\0c\00\00\00")
  (data (i32.const 352) "\03\00\00\00\00\00\00\00\40\02\00\00\0a\00\00\00")
  (data (i32.const 512) "greet")
  (data (i32.const 544) "Guard denied")
  (data (i32.const 576) "Guard here")
  (data (i32.const 608) "Guard joined")
  (data (i32.const 640) "Guard tick")
  (data (i32.const 672) "Guard stopped")
  (data (i32.const 704) "Guard message")
  (data (i32.const 736) "guard.ping")
  (data (i32.const 768) "wave")
  (data (i32.const 784) "guard.use")
  (data (i32.const 832) "visits")
  (data (i32.const 864) "runs")
  (data (i32.const 928) "scratch")
  (data (i32.const 960) "{\"mini\":\"<green>Guard ready\"}")

  ;; Opening and clicking a component-owned screen exercises the proxy's
  ;; shared validators, packet encoder, session snapshot and event queue.
  (data (i32.const 1800) "{\"id\":\"guard\",\"title\":\"Guard menu\",\"type\":\"hopper\",\"slots\":[{\"slot\":2,\"item\":\"stone\",\"id\":\"apply\",\"clicks\":\"all\",\"close\":true,\"payload\":{\"secret\":17}}],\"state\":{\"id\":42}}")
  (data (i32.const 2100) "{\"type\":\"notice\",\"title\":\"Guard dialog\",\"inputs\":[{\"type\":\"boolean\",\"key\":\"ready\",\"label\":\"Ready?\"}],\"action\":{\"label\":\"Confirm\",\"action\":{\"type\":\"dynamic/custom\",\"id\":\"confirm\",\"additions\":{\"secret\":17}}}}")
  (data (i32.const 2400) "Guard menu clicked")
  (data (i32.const 2440) "Guard dialog replied")
  (func $shown
    i32.const 896 i32.load8_u if unreachable end
    i32.const 900 i32.load8_u i32.eqz if unreachable end)

  (func (export "rift:plugin/handler@0.3.0#init") (param i32 i32) (result i32)
    ;; The proxy only publishes this write after successful validation.
    i32.const 832 i32.const 6 i32.const 864 i32.const 4 i64.const 1 i32.const 896 call $increment
    i32.const 896 i32.load8_u if unreachable end
    ;; Validate byte storage, sorted key listing and deletion.
    i32.const 832 i32.const 6 i32.const 928 i32.const 7 i32.const 576 i32.const 10 i32.const 896 call $write
    i32.const 896 i32.load8_u if unreachable end
    i32.const 832 i32.const 6 i32.const 928 i32.const 7 i32.const 896 call $read
    i32.const 896 i32.load8_u if unreachable end
    i32.const 908 i32.load i32.const 10 i32.ne if unreachable end
    i32.const 832 i32.const 6 i32.const 0 i32.const 0 i32.const 896 call $entries
    i32.const 896 i32.load8_u if unreachable end
    i32.const 904 i32.load i32.const 2 i32.ne if unreachable end
    i32.const 832 i32.const 6 i32.const 928 i32.const 7 i32.const 896 call $delete
    i32.const 896 i32.load8_u if unreachable end
    i32.const 25 call $later drop
    i32.const 736 i32.const 10 i32.const 0 i32.const 0 i32.const 0 i32.const 800 call $subscribe
    i32.const 800 i32.load8_u if unreachable end
    i32.const 64)
  (func (export "rift:plugin/handler@0.3.0#login") (param $ctx i32) (result i32)
    ;; Deny names with exactly seven bytes. A nine-byte name exercises traps.
    local.get $ctx i32.load offset=20 i32.const 9 i32.eq if unreachable end
    i32.const 320 i32.const 0 local.get $ctx i32.load offset=20 i32.const 7 i32.eq select)
  (func (export "rift:plugin/handler@0.3.0#join") (param $ctx i32)
    local.get $ctx i32.load offset=16 local.get $ctx i32.load offset=20 i32.const 1024 call $player
    i32.const 1024 i32.load8_u if unreachable end
    i32.const 1032 i32.load8_u i32.eqz if unreachable end
    i32.const 0 i32.const 0 i32.const 0 i32.const 1024 call $names
    i32.const 1028 i32.load i32.eqz if unreachable end
    local.get $ctx i32.load offset=16 local.get $ctx i32.load offset=20
    i32.const 0 i32.const 608 i32.const 12 i32.const 800 call $tell
    i32.const 1 i32.const 960 i32.const 29 i32.const 0 i32.const 0 i32.const 0 i32.const 800 call $plain
    i32.const 800 i32.load8_u if unreachable end
    local.get $ctx i32.load offset=16 local.get $ctx i32.load offset=20
    i32.const 0 i32.const 804 i32.load i32.const 808 i32.load i32.const 816 call $action)
  (func (export "rift:plugin/handler@0.3.0#command") (param $ctx i32) (result i32)
    ;; Aliases must be rewritten to the five-character canonical name.
    local.get $ctx i32.load offset=112 i32.const 5 i32.ne if unreachable end
    local.get $ctx i32.load8_u offset=148 if
      ;; Console context has an authenticated name, no UUID or connection.
      local.get $ctx i64.load i64.eqz i32.eqz if unreachable end
      local.get $ctx i32.load offset=12 if unreachable end
      local.get $ctx i32.load offset=20 i32.eqz if unreachable end
      local.get $ctx i32.load offset=120 i32.eqz if i32.const 352 return end
      i32.const 2500 i32.const 3 i32.store
      i32.const 2508 local.get $ctx i32.load offset=116 i32.store
      i32.const 2512 local.get $ctx i32.load offset=120 i32.store
      i32.const 2500 return
    end
    local.get $ctx i32.load offset=8 local.get $ctx i32.load offset=12
    i32.const 784 i32.const 9 call $has i32.eqz if unreachable end
    local.get $ctx i32.load offset=120 i32.const 4 i32.eq if
      local.get $ctx i32.load offset=16 local.get $ctx i32.load offset=20
      i32.const 1800 i32.const 170 i32.const 896 call $show-menu
      call $shown i32.const 0 return
    end
    local.get $ctx i32.load offset=120 i32.const 6 i32.eq if
      local.get $ctx i32.load offset=16 local.get $ctx i32.load offset=20
      i32.const 2100 i32.const 206 i32.const 896 call $show-dialog
      call $shown i32.const 0 return
    end
    i32.const 352)
  (func (export "rift:plugin/handler@0.3.0#timer") (param i64)
    i32.const 2 i32.const 640 i32.const 10 call $log)
  (func (export "rift:plugin/handler@0.3.0#message") (param i64 i32 i32 i32 i32 i32 i32 i32)
    i32.const 2 i32.const 704 i32.const 13 call $log)
  (func (export "rift:plugin/handler@0.3.0#shutdown") (param i32 i32)
    i32.const 2 i32.const 672 i32.const 13 call $log)

  (func (export "rift:plugin/handler@0.3.0#reload") (param i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#route") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#initial-server") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#before-transfer") (param i32) (result i32) i32.const 0)
  ;; Two suggestion records, each with absent tooltip.
  (data (i32.const 1408) "guard")
  (data (i32.const 1424) "path")
  (func (export "rift:plugin/handler@0.3.0#suggest") (param $ctx i32) (result i32)
    local.get $ctx i32.load offset=112 i32.const 5 i32.ne if unreachable end
    local.get $ctx i32.load offset=128 i32.const 2 i32.gt_u if i32.const 0 return end
    local.get $ctx i32.load offset=132 i32.const 2 i32.ne if i32.const 0 return end
    i32.const 1280 i32.const 1320 i32.store
    i32.const 1284 i32.const 2 i32.store
    i32.const 1320 i32.const 1408 i32.store
    i32.const 1324 i32.const 5 i32.store
    i32.const 1344 i32.const 1424 i32.store
    i32.const 1348 i32.const 4 i32.store
    i32.const 1280)

  ;; A per-ping patch for ten-byte hostnames with a routed backend.
  (data (i32.const 1700) "Guard status")
  (data (i32.const 1720) "Guard version")
  (data (i32.const 1740) "Guard sample")
  (func (export "rift:plugin/handler@0.3.0#status") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i64 i64) (result i32)
    local.get 3 i32.const 10 i32.ne if i32.const 0 return end
    local.get 7 i32.eqz if unreachable end
    i32.const 1536 i32.const 1 i32.store8
    i32.const 1536 i32.const 1 i32.store8 offset=4
    i32.const 1536 i32.const 1700 i32.store offset=12
    i32.const 1536 i32.const 12 i32.store offset=16
    i32.const 1536 i32.const 1 i32.store8 offset=20
    i32.const 1536 i32.const 1720 i32.store offset=28
    i32.const 1536 i32.const 13 i32.store offset=32
    i32.const 1536 i32.const 1 i32.store8 offset=36
    i32.const 1536 local.get 4 i32.store offset=40
    i32.const 1536 i32.const 1 i32.store8 offset=44
    i32.const 1536 local.get 11 i32.wrap_i64 i32.const 10 i32.add i32.store offset=48
    i32.const 1536 i32.const 1 i32.store8 offset=52
    i32.const 1536 i32.const 200 i32.store offset=56
    i32.const 1536 i32.const 1 i32.store8 offset=60
    i32.const 1536 i32.const 1760 i32.store offset=64
    i32.const 1536 i32.const 1 i32.store offset=68
    i32.const 1764 i32.const 1740 i32.store
    i32.const 1768 i32.const 12 i32.store
    i32.const 1536)
  ;; Exercise both HTTP surfaces. Only /ext receives request headers.
  (data (i32.const 2656) "text/plain")
  (data (i32.const 2672) "application/json")
  (data (i32.const 2704) "text/html")
  (data (i32.const 3000) "{}")
  (global $event-size (mut i32) (i32.const 2))
  (func $reply (param $code i32) (param $type i32) (param $len i32) (param $body i32) (param $size i32) (result i32)
    i32.const 2600 i32.const 1 i32.store
    i32.const 2604 local.get $code i32.store
    i32.const 2608 local.get $type i32.store
    i32.const 2612 local.get $len i32.store
    i32.const 2616 local.get $body i32.store
    i32.const 2620 local.get $size i32.store
    i32.const 2600)
  ;; Copy the lowered list of header pairs to the last page as name:value lines.
  (func $headers (param $ptr i32) (param $count i32) (result i32) (local $out i32)
    i32.const 589824 local.set $out
    loop $next
      local.get $out local.get $ptr i32.load local.get $ptr i32.load offset=4 memory.copy
      local.get $out local.get $ptr i32.load offset=4 i32.add local.tee $out i32.const 58 i32.store8
      local.get $out i32.const 1 i32.add local.tee $out
      local.get $ptr i32.load offset=8 local.get $ptr i32.load offset=12 memory.copy
      local.get $out local.get $ptr i32.load offset=12 i32.add local.tee $out i32.const 10 i32.store8
      local.get $out i32.const 1 i32.add local.set $out
      local.get $ptr i32.const 16 i32.add local.set $ptr
      local.get $count i32.const 1 i32.sub local.tee $count br_if $next
    end
    i32.const 200 i32.const 2656 i32.const 10
    i32.const 589824 local.get $out i32.const 589824 i32.sub call $reply)
  (func (export "rift:plugin/handler@0.3.0#http") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32) (result i32)
    (local $action i32)
    i32.const 4096 global.set $next
    local.get 9 if
      ;; Trap if a named route unexpectedly carries headers. Decline all
      ;; web requests outside /ext/wasm/ so later plugins may handle them.
      local.get 3 i32.const 4 i32.lt_u if unreachable end
      local.get 2 i32.load i32.const 0x7478652f i32.ne if unreachable end
      local.get 3 i32.const 11 i32.lt_u if i32.const 0 return end
      local.get 2 i32.load offset=5 i32.const 0x6d736177 i32.ne if i32.const 0 return end
      local.get 2 i32.load8_u offset=10 local.set $action
      ;; context, method, path, query, headers, echo, oversize and bad-response.
      local.get $action i32.const 99 i32.eq if
        i32.const 200 i32.const 2672 i32.const 16 local.get 10 local.get 11 call $reply return
      end
      local.get $action i32.const 109 i32.eq if
        i32.const 200 i32.const 2656 i32.const 10 local.get 0 local.get 1 call $reply return
      end
      local.get $action i32.const 112 i32.eq if
        i32.const 200 i32.const 2656 i32.const 10 local.get 2 local.get 3 call $reply return
      end
      local.get $action i32.const 113 i32.eq if
        i32.const 200 i32.const 2656 i32.const 10 local.get 4 local.get 5 call $reply return
      end
      local.get $action i32.const 104 i32.eq if local.get 8 local.get 9 call $headers return end
      local.get $action i32.const 101 i32.eq if
        i32.const 202 i32.const 2704 i32.const 9 local.get 6 local.get 7 call $reply return
      end
      local.get $action i32.const 111 i32.eq if
        i32.const 65536 i32.const 120 i32.const 262145 memory.fill
        i32.const 200 i32.const 2656 i32.const 10 i32.const 65536 i32.const 262145 call $reply return
      end
      local.get $action i32.const 98 i32.eq if
        i32.const 204 i32.const 2656 i32.const 10 local.get 2 local.get 3 call $reply return
      end
      i32.const 0 return
    end
    ;; Named API GET selects a response by path length, POST echoes the body.
    local.get 1 i32.const 4 i32.eq if
      i32.const 201 i32.const 2656 i32.const 10 local.get 6 local.get 7 call $reply return
    end
    ;; /ctx -> context-json, /query -> raw query, /events -> last local event
    local.get 3 i32.const 4 i32.eq if
      i32.const 200 i32.const 2672 i32.const 16 local.get 10 local.get 11 call $reply return
    end
    local.get 3 i32.const 6 i32.eq if
      i32.const 200 i32.const 2656 i32.const 10 local.get 4 local.get 5 call $reply return
    end
    local.get 3 i32.const 7 i32.eq if
      i32.const 200 i32.const 2672 i32.const 16 i32.const 3000 global.get $event-size call $reply return
    end
    ;; /missing, /unsafe-type and /go exercise none and rejected replies.
    local.get 3 i32.const 8 i32.eq if i32.const 0 return end
    local.get 3 i32.const 12 i32.eq if
      i32.const 200 i32.const 2704 i32.const 9 local.get 2 local.get 3 call $reply return
    end
    local.get 3 i32.const 3 i32.eq if
      i32.const 302 i32.const 2656 i32.const 10 local.get 2 local.get 3 call $reply return
    end
    i32.const 200 i32.const 2656 i32.const 10 local.get 2 local.get 3 call $reply)
  (func (export "rift:plugin/handler@0.3.0#chat") (param $attempt i32) (result i32)
    ;; Deny a backend-bound command with a six-byte root and six-byte argument.
    local.get $attempt i32.load8_u offset=152 i32.eqz if i32.const 0 return end
    local.get $attempt i32.load offset=112 i32.const 6 i32.ne if i32.const 0 return end
    local.get $attempt i32.load offset=120 i32.const 6 i32.ne if i32.const 0 return end
    i32.const 320)
  (func (export "rift:plugin/handler@0.3.0#kick") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#after-transfer") (param i32))
  (func (export "rift:plugin/handler@0.3.0#disconnect") (param i32))
  (func (export "rift:plugin/handler@0.3.0#event") (param i32 i32 i32 i32)
    ;; Other local admin, cluster and lifecycle events can follow a player
    ;; notification. This endpoint keeps only rift.events.players.
    local.get 1 i32.const 19 i32.ne if return end
    local.get 0 i32.load offset=12 i32.const 0x79616c70 i32.ne if return end
    local.get 0 i32.load offset=15 i32.const 0x73726579 i32.ne if return end
    local.get 3 i32.const 512 i32.gt_u if unreachable end
    i32.const 3000 local.get 2 local.get 3 memory.copy
    local.get 3 global.set $event-size)
  (func (export "rift:plugin/handler@0.3.0#dialog") (param $reply i32)
    local.get $reply i64.load i64.eqz if unreachable end
    local.get $reply i32.load offset=156 i32.const 7 i32.ne if unreachable end
    local.get $reply i32.load offset=164 i32.const 14 i32.ne if unreachable end
    local.get $reply i32.load offset=176 i32.const 13 i32.ne if unreachable end
    local.get $reply i32.load offset=16 local.get $reply i32.load offset=20
    i32.const 0 i32.const 2440 i32.const 20 i32.const 800 call $tell)
  (func (export "rift:plugin/handler@0.3.0#menu") (param $event i32)
    local.get $event i64.load i64.eqz if unreachable end
    local.get $event i32.load offset=36 i32.const 9 i32.ne if unreachable end
    local.get $event i32.load offset=156 i32.const 5 i32.ne if unreachable end
    ;; Close events have no slot. The click must provide the clicked slot,
    ;; number key and private JSON action/state payloads.
    local.get $event i32.load8_u offset=180 i32.eqz if return end
    local.get $event i32.load offset=176 i32.const 5 i32.ne if unreachable end
    local.get $event i32.load offset=184 i32.const 2 i32.ne if unreachable end
    local.get $event i32.load offset=204 i32.const 7 i32.ne if unreachable end
    local.get $event i32.load offset=240 i32.const 13 i32.ne if unreachable end
    local.get $event i32.load offset=252 i32.const 9 i32.ne if unreachable end
    local.get $event i32.load offset=16 local.get $event i32.load offset=20
    i32.const 0 i32.const 2400 i32.const 18 i32.const 800 call $tell)
  (func (export "rift:plugin/handler@0.3.0#job-done") (param i64 i32 i32 i32))
  (func (export "rift:plugin/handler@0.3.0#work-init") (param i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#work") (param i32 i32) (result i32) i32.const 0))
