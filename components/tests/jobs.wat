;; A standalone Component Model fixture. Its primary handles HTTP and
;; logins. Its worker echoes binary jobs and exercises error paths.
(module
  (import "wasi:http/types@0.2.12" "[constructor]fields" (func $fields (result i32)))
  (import "wasi:http/types@0.2.12" "[constructor]outgoing-request" (func $request (param i32) (result i32)))
  (import "wasi:http/types@0.2.12" "[method]outgoing-request.set-authority" (func $auth (param i32 i32 i32 i32) (result i32)))
  (import "wasi:http/types@0.2.12" "[method]outgoing-request.set-scheme" (func $scheme (param i32 i32 i32 i32 i32) (result i32)))
  (import "wasi:http/outgoing-handler@0.2.12" "handle" (func $handle (param i32 i32 i32 i32)))
  (import "wasi:http/types@0.2.12" "[method]future-incoming-response.get" (func $get (param i32 i32)))
  (import "wasi:http/types@0.2.12" "[method]incoming-response.status" (func $code (param i32) (result i32)))
  (import "wasi:http/types@0.2.12" "[resource-drop]future-incoming-response" (func $drop-future (param i32)))
  (import "wasi:http/types@0.2.12" "[resource-drop]incoming-response" (func $drop-response (param i32)))
  (import "rift:plugin/background@0.3.0" "run" (func $run (param i32 i32 i32)))
  (import "rift:plugin/background@0.3.0" "is-worker" (func $worker (result i32)))
  (import "rift:plugin/players@0.3.0" "message" (func $message (param i32 i32 i32 i32 i32 i32)))
  (memory (export "memory") 68)
  (global $next (mut i32) (i32.const 32768))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (local $p i32)
    global.get $next i32.const 65536 i32.gt_u
    if i32.const 32768 global.set $next end
    global.get $next local.tee $p local.get 3 i32.add i32.const 7 i32.add i32.const -8 i32.and global.set $next
    local.get $p)

  ;; result<registration, string> with login and HTTP enabled.
  (data (i32.const 76) "\80\00\00\00\02\00\00\00")
  (data (i32.const 128) "\01\07")
  (data (i32.const 132) "\01\00\00\00\20\02\00\00\11\00\00\00")
  (data (i32.const 512) "text/plain")
  (data (i32.const 544) "work-init refused")
  (data (i32.const 576) "guest failure")
  (data (i32.const 608) "responsive")
  (data (i32.const 640) "\00\ff\80")
  (data (i32.const 672) "binary")
  (data (i32.const 688) "full payload")
  (global $last (mut i64) (i64.const 0))
  (global $count (mut i64) (i64.const 0))
  (global $size (mut i32) (i32.const 0))
  (global $status (mut i32) (i32.const 200))

  (func (export "rift:plugin/handler@0.3.0#init") (param i32 i32) (result i32)
    call $worker if unreachable end
    i32.const 64)
  (func (export "rift:plugin/handler@0.3.0#work-init") (param i32 i32) (result i32)
    call $worker i32.eqz if unreachable end
    ;; The five-byte JSON value false rejects the background configuration.
    i32.const 132 i32.const 0 local.get 1 i32.const 5 i32.eq select)
  (func (export "rift:plugin/handler@0.3.0#work") (param $ptr i32) (param $n i32) (result i32) (local $op i32)
    call $worker i32.eqz if unreachable end
    i32.const 256 i32.const 0 i32.store
    i32.const 260 local.get $ptr i32.store
    i32.const 264 local.get $n i32.store
    local.get $n i32.eqz if i32.const 256 return end
    local.get $ptr i32.load8_u local.set $op
    ;; # returns an application error. ! traps. + produces an oversized result.
    local.get $op i32.const 35 i32.eq if
      i32.const 256 i32.const 1 i32.store
      i32.const 260 i32.const 576 i32.store
      i32.const 264 i32.const 13 i32.store
    end
    local.get $op i32.const 33 i32.eq if unreachable end
    local.get $op i32.const 43 i32.eq if
      i32.const 260 i32.const 32768 i32.store
      i32.const 264 i32.const 4194305 i32.store
    end
    ;; $ attempts a player operation, forbidden in a background instance.
    local.get $op i32.const 36 i32.eq if
      i32.const 608 i32.const 5 i32.const 0 i32.const 608 i32.const 10 i32.const 800 call $message
    end
    i32.const 256)

  (func (export "rift:plugin/handler@0.3.0#job-done") (param $id i64) (param $tag i32) (param $ptr i32) (param $len i32)
    call $worker if unreachable end
    local.get $id global.get $last i64.le_u if unreachable end
    local.get $id global.set $last
    global.get $count i64.const 1 i64.add global.set $count
    i32.const 409 i32.const 200 local.get $tag select global.set $status
    local.get $len i32.const 4194304 i32.eq if
      local.get $ptr i32.load8_u i32.const 238 i32.ne if unreachable end
      local.get $ptr i32.load8_u offset=2097152 i32.const 255 i32.ne if unreachable end
      local.get $ptr i32.load8_u offset=4194303 i32.const 241 i32.ne if unreachable end
      i32.const 688 local.set $ptr
      i32.const 12 local.set $len
    end
    local.get $len i32.const 28000 i32.gt_u if unreachable end
    local.get $len i32.const 3 i32.eq if
      local.get $ptr i32.load i32.const 0xffffff i32.and i32.const 0x80ff00 i32.eq if
        i32.const 672 local.set $ptr
        i32.const 6 local.set $len
      end
    end
    local.get $len global.set $size
    i32.const 2048 local.get $ptr local.get $len memory.copy)

  (func $reply (param $code i32) (param $body i32) (param $size i32) (result i32)
    i32.const 320 i32.const 1 i32.store
    i32.const 324 local.get $code i32.store
    i32.const 328 i32.const 512 i32.store
    i32.const 332 i32.const 10 i32.store
    i32.const 336 local.get $body i32.store
    i32.const 340 local.get $size i32.store
    i32.const 320)
  (func $number (param $status i32) (param $n i64) (result i32) (local $at i32)
    i32.const 1024 local.set $at
    loop $digits
      local.get $at i32.const 1 i32.sub local.tee $at
      local.get $n i64.const 10 i64.rem_u i32.wrap_i64 i32.const 48 i32.add i32.store8
      local.get $n i64.const 10 i64.div_u local.tee $n i64.const 0 i64.ne br_if $digits
    end
    local.get $status local.get $at i32.const 1024 local.get $at i32.sub call $reply)

  ;; Return the status of GET http://AUTHORITY/ or zero on a WASI denial.
  ;; /begin and /reply retain a pending request across callbacks.
  ;; /saved and /check do the same for an incoming response.
  (global $pending (mut i32) (i32.const 0))
  (global $saved (mut i32) (i32.const 0))
  (func $finish (param $future i32) (result i32)
    local.get $future i32.const 1300 call $get
    local.get $future call $drop-future
    i32.const 1324 i32.load)
  (func $read (param $response i32) (result i32)
    local.get $response call $code
    local.get $response call $drop-response)
  (func $fetch (param $ptr i32) (param $len i32) (param $mode i32) (result i32) (local $req i32)
    local.get $mode i32.const 114 i32.eq if global.get $pending call $finish call $read return end
    local.get $mode i32.const 99 i32.eq if global.get $saved call $read return end
    call $fields call $request local.set $req
    local.get $req i32.const 1 local.get $ptr local.get $len call $auth if unreachable end
    local.get $req i32.const 1 i32.const 0 i32.const 0 i32.const 0 call $scheme if unreachable end
    local.get $req i32.const 0 i32.const 0 i32.const 1200 call $handle
    i32.const 1200 i32.load8_u if i32.const 0 return end
    local.get $mode i32.const 97 i32.eq if
      i32.const 1208 i32.load call $drop-future i32.const 1 return
    end
    local.get $mode i32.const 98 i32.eq if
      i32.const 1208 i32.load global.set $pending i32.const 1 return
    end
    local.get $mode i32.const 115 i32.eq if
      i32.const 1208 i32.load call $finish global.set $saved i32.const 1 return
    end
    i32.const 1208 i32.load call $finish call $read)
  (func (export "rift:plugin/handler@0.3.0#http") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32) (result i32)
    call $worker if unreachable end
    local.get 1 i32.const 4 i32.eq if
      ;; POST /fetch uses the request body as the authority.
      local.get 3 i32.const 6 i32.eq if
        i32.const 200 local.get 6 local.get 7 local.get 2 i32.load8_u offset=1 call $fetch i64.extend_i32_u call $number return
      end
      ;; POST /binary supplies non-UTF-8 data. Other POSTs echo the body.
      local.get 3 i32.const 7 i32.eq if i32.const 640 local.set 6 i32.const 3 local.set 7 end
      ;; Generate both sides of the 4 MiB boundary inside the component.
      ;; The operator HTTP route stays limited to ordinary request sizes.
      local.get 3 i32.const 10 i32.ge_u if
        i32.const 131072 local.set 6
        i32.const 4194304 i32.const 4194305 local.get 3 i32.const 10 i32.eq select local.set 7
        local.get 6 i32.const 238 i32.store8
        local.get 6 i32.const 255 i32.store8 offset=2097152
        local.get 6 i32.const 241 i32.store8 offset=4194303
      end
      local.get 6 local.get 7 i32.const 160 call $run
      i32.const 160 i32.load8_u if
        i32.const 503 i32.const 168 i32.load i32.const 172 i32.load call $reply return
      end
      i32.const 202 i32.const 168 i64.load call $number return
    end
    ;; GET /id, /count and /result expose the latest callback to tests.
    local.get 3 i32.const 3 i32.eq if i32.const 200 global.get $last call $number return end
    local.get 3 i32.const 6 i32.eq if i32.const 200 global.get $count call $number return end
    local.get 3 i32.const 7 i32.eq if
      global.get $status i32.const 2048 global.get $size call $reply return
    end
    i32.const 200 i32.const 608 i32.const 10 call $reply)
  (func (export "rift:plugin/handler@0.3.0#login") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#reload") (param i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#route") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#initial-server") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#before-transfer") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#command") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#suggest") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#status") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i64 i64) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#chat") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#kick") (param i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#join") (param i32))
  (func (export "rift:plugin/handler@0.3.0#after-transfer") (param i32))
  (func (export "rift:plugin/handler@0.3.0#disconnect") (param i32))
  (func (export "rift:plugin/handler@0.3.0#event") (param i32 i32 i32 i32))
  (func (export "rift:plugin/handler@0.3.0#dialog") (param i32))
  (func (export "rift:plugin/handler@0.3.0#menu") (param i32))
  (func (export "rift:plugin/handler@0.3.0#timer") (param i64))
  (func (export "rift:plugin/handler@0.3.0#message") (param i64 i32 i32 i32 i32 i32 i32 i32))
  (func (export "rift:plugin/handler@0.3.0#shutdown") (param i32 i32)))
