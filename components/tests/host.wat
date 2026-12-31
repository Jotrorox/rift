;; Component Model probes for live host preopens and WASI sockets.
(module
  (import "wasi:filesystem/preopens@0.2.0" "get-directories" (func $roots (param i32)))
  (import "wasi:filesystem/types@0.2.0" "[method]descriptor.open-at" (func $open (param i32 i32 i32 i32 i32 i32 i32)))
  (import "wasi:filesystem/types@0.2.0" "[method]descriptor.read" (func $read (param i32 i64 i64 i32)))
  (import "wasi:filesystem/types@0.2.0" "[method]descriptor.write" (func $write (param i32 i32 i32 i64 i32)))
  (import "wasi:filesystem/types@0.2.0" "[resource-drop]descriptor" (func $close (param i32)))
  (import "wasi:io/streams@0.2.0" "[method]output-stream.blocking-write-and-flush" (func $send (param i32 i32 i32 i32)))
  (import "wasi:io/streams@0.2.0" "[method]input-stream.blocking-read" (func $receive (param i32 i64 i32)))
  (import "wasi:io/streams@0.2.0" "[resource-drop]output-stream" (func $drop-write (param i32)))
  (import "wasi:io/streams@0.2.0" "[resource-drop]input-stream" (func $drop-read (param i32)))
  (import "wasi:io/poll@0.2.0" "[method]pollable.block" (func $block (param i32)))
  (import "wasi:io/poll@0.2.0" "[resource-drop]pollable" (func $drop-poll (param i32)))
  (import "wasi:sockets/instance-network@0.2.0" "instance-network" (func $network (result i32)))
  (import "wasi:sockets/ip-name-lookup@0.2.0" "resolve-addresses" (func $resolve (param i32 i32 i32 i32)))
  (import "wasi:sockets/ip-name-lookup@0.2.0" "[method]resolve-address-stream.resolve-next-address" (func $next-ip (param i32 i32)))
  (import "wasi:sockets/tcp-create-socket@0.2.0" "create-tcp-socket" (func $tcp (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.start-connect" (func $connect (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.finish-connect" (func $finish (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.start-bind" (func $tcp-bind (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.finish-bind" (func $tcp-bound (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.start-listen" (func $tcp-listen (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.finish-listen" (func $tcp-listening (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.local-address" (func $tcp-local (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.accept" (func $tcp-accept (param i32 i32)))
  (import "wasi:sockets/tcp@0.2.0" "[method]tcp-socket.subscribe" (func $subscribe (param i32) (result i32)))
  (import "wasi:sockets/tcp@0.2.0" "[resource-drop]tcp-socket" (func $drop-tcp (param i32)))
  (import "wasi:sockets/udp-create-socket@0.2.0" "create-udp-socket" (func $udp (param i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]udp-socket.start-bind" (func $bind (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]udp-socket.finish-bind" (func $bound (param i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]udp-socket.stream" (func $stream (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]outgoing-datagram-stream.check-send" (func $permit (param i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]outgoing-datagram-stream.send" (func $datagram (param i32 i32 i32 i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]incoming-datagram-stream.subscribe" (func $listen (param i32) (result i32)))
  (import "wasi:sockets/udp@0.2.0" "[method]incoming-datagram-stream.receive" (func $packet (param i32 i64 i32)))
  (memory (export "memory") 2)
  (global $next (mut i32) (i32.const 32768))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (local $p i32)
    global.get $next i32.const 65536 i32.gt_u
    if i32.const 32768 global.set $next end
    global.get $next local.tee $p local.get 3 i32.add i32.const 7 i32.add i32.const -8 i32.and global.set $next
    local.get $p)

  (data (i32.const 76) "\80\00\00\00\01\00\00\00")
  (data (i32.const 128) "\07")
  (data (i32.const 512) "text/plain")
  (data (i32.const 528) "probe.txt")
  (data (i32.const 544) "127.0.0.2")
  (data (i32.const 560) "ping")
  (data (i32.const 576) "ok")
  (data (i32.const 592) "denied")
  ;; Settings 'true' request implicit hooks for the offline registration test.
  (func (export "rift:plugin/handler@0.3.0#init") (param i32 i32) (result i32)
    i32.const 0 i32.const 64 local.get 1 i32.const 4 i32.eq select)
  (func (export "rift:plugin/handler@0.3.0#work-init") (param i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#work") (param i32 i32) (result i32) i32.const 0)
  (func (export "rift:plugin/handler@0.3.0#job-done") (param i64 i32 i32 i32))

  ;; A live read exceeds the 1 MiB snapshot limit. The second mount
  ;; receives a four-byte write if the caller supplied a safe path.
  (func $files (param $name i32) (param $len i32) (result i32)
    (local $ro i32) (local $rw i32) (local $fd i32)
    i32.const 1024 call $roots
    i32.const 1028 i32.load i32.const 2 i32.lt_u if i32.const 0 return end
    i32.const 1024 i32.load i32.load local.set $ro
    i32.const 1024 i32.load i32.load offset=12 local.set $rw
    local.get $ro i32.const 0 i32.const 528 i32.const 9 i32.const 0 i32.const 2 i32.const 1040 call $open
    i32.const 1040 i32.load8_u i32.eqz if unreachable end
    local.get $ro i32.const 0 i32.const 528 i32.const 9 i32.const 0 i32.const 1 i32.const 1040 call $open
    i32.const 1040 i32.load8_u if i32.const 0 return end
    i32.const 1044 i32.load local.tee $fd i64.const 1 i64.const 1048576 i32.const 1056 call $read
    local.get $fd call $close
    i32.const 1056 i32.load8_u if i32.const 0 return end
    i32.const 1064 i32.load i32.const 1 i32.ne if i32.const 0 return end
    i32.const 1060 i32.load i32.load8_u i32.const 88 i32.ne if i32.const 0 return end
    local.get $rw i32.const 0 local.get $name local.get $len i32.const 9 i32.const 2 i32.const 1040 call $open
    i32.const 1040 i32.load8_u if i32.const 0 return end
    i32.const 1044 i32.load local.tee $fd i32.const 560 i32.const 4 i64.const 0 i32.const 1056 call $write
    local.get $fd call $close
    i32.const 1056 i32.load8_u i32.eqz)

  (func $wait (param $h i32) local.get $h call $block local.get $h call $drop-poll)
  (func $socket (param $port i32) (param $udp i32) (result i32)
    (local $net i32) (local $s i32) (local $read i32) (local $write i32)
    call $network local.tee $net i32.const 544 i32.const 9 i32.const 1024 call $resolve
    i32.const 1024 i32.load8_u if i32.const 0 return end
    i32.const 1028 i32.load i32.const 1040 call $next-ip
    i32.const 1042 i32.load8_u i32.eqz if i32.const 0 return end
    i32.const 1049 i32.load8_u i32.const 2 i32.ne if i32.const 0 return end
    local.get $udp if
      i32.const 0 i32.const 1024 call $udp
      i32.const 1028 i32.load local.tee $s local.get $net
      i32.const 0 i32.const 0 i32.const 127 i32.const 0 i32.const 0 i32.const 1
      i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 1040 call $bind
      i32.const 1040 i32.load8_u if i32.const 0 return end
      local.get $s i32.const 1040 call $bound
      local.get $s i32.const 1
      i32.const 0 local.get $port i32.const 127 i32.const 0 i32.const 0 i32.const 1
      i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 1040 call $stream
      i32.const 1040 i32.load8_u if i32.const 0 return end
      i32.const 1044 i32.load local.set $read
      i32.const 1048 i32.load local.tee $write i32.const 1064 call $permit
      i32.const 1104 i32.const 560 i32.store
      i32.const 1108 i32.const 4 i32.store
      local.get $write i32.const 1104 i32.const 1 i32.const 1064 call $datagram
      i32.const 1072 i32.load i32.const 1 i32.ne if i32.const 0 return end
      local.get $read call $listen call $wait
      local.get $read i64.const 1 i32.const 1064 call $packet
      i32.const 1072 i32.load i32.const 1 i32.ne if i32.const 0 return end
      i32.const 1068 i32.load i32.load i32.load i32.const 0x676e6f70 i32.eq return
    end
    i32.const 0 i32.const 1024 call $tcp
    i32.const 1028 i32.load local.tee $s local.get $net
    i32.const 0 local.get $port i32.const 127 i32.const 0 i32.const 0 i32.const 1
    i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 1040 call $connect
    i32.const 1040 i32.load8_u if i32.const 0 return end
    local.get $s call $subscribe call $wait
    local.get $s i32.const 1040 call $finish
    i32.const 1040 i32.load8_u if i32.const 0 return end
    local.get $s i32.const 1044 i32.load i32.const 1048 i32.load call $ping)

  ;; Hold a real listener across HTTP callbacks. Ask the kernel for a free port.
  (global $listener (mut i32) (i32.const 0))
  (func $serve (result i32) (local $port i32) (local $digit i32)
    i32.const 0 i32.const 1024 call $tcp
    i32.const 1028 i32.load global.set $listener
    global.get $listener call $network
    i32.const 0 i32.const 0 i32.const 127 i32.const 0 i32.const 0 i32.const 1
    i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 0 i32.const 1040 call $tcp-bind
    i32.const 1040 i32.load8_u if i32.const 0 return end
    global.get $listener i32.const 1040 call $tcp-bound
    i32.const 1040 i32.load8_u if i32.const 0 return end
    global.get $listener i32.const 1040 call $tcp-listen
    i32.const 1040 i32.load8_u if i32.const 0 return end
    global.get $listener i32.const 1040 call $tcp-listening
    i32.const 1040 i32.load8_u if i32.const 0 return end
    global.get $listener i32.const 1040 call $tcp-local
    i32.const 1040 i32.load8_u if i32.const 0 return end
    i32.const 1048 i32.load16_u local.set $port
    i32.const 5 local.set $digit
    loop $next
      local.get $digit i32.const 1 i32.sub local.tee $digit
      local.get $port i32.const 10 i32.rem_u i32.const 48 i32.add i32.store8 offset=608
      local.get $port i32.const 10 i32.div_u local.set $port
      local.get $digit br_if $next
    end
    i32.const 1)

  (func $accept (result i32)
    global.get $listener call $subscribe call $wait
    global.get $listener i32.const 1040 call $tcp-accept
    i32.const 1040 i32.load8_u if i32.const 0 return end
    global.get $listener call $drop-tcp
    i32.const 1044 i32.load i32.const 1048 i32.load i32.const 1052 i32.load call $ping)

  (func $ping (param $s i32) (param $read i32) (param $write i32) (result i32)
    local.get $write i32.const 560 i32.const 4 i32.const 1064 call $send
    local.get $read i64.const 4 i32.const 1064 call $receive
    local.get $read call $drop-read
    local.get $write call $drop-write
    local.get $s call $drop-tcp
    i32.const 1072 i32.load i32.const 4 i32.ne if i32.const 0 return end
    i32.const 1068 i32.load i32.load i32.const 0x676e6f70 i32.eq)

  ;; POST /file, /tcp, /udp, /srv or /accept. Outbound probes take a decimal port.
  (func (export "rift:plugin/handler@0.3.0#http") (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32) (result i32)
    (local $ok i32) (local $port i32) (local $serve i32)
    block $done
      local.get 3 i32.const 5 i32.eq if
        local.get 6 local.get 7 call $files local.set $ok br $done
      end
      local.get 2 i32.load8_u offset=1 i32.const 115 i32.eq if
        call $serve local.tee $serve local.set $ok br $done
      end
      local.get 2 i32.load8_u offset=1 i32.const 97 i32.eq if
        call $accept local.set $ok br $done
      end
      local.get 7 i32.eqz br_if $done
      loop $digit
        local.get $port i32.const 10 i32.mul local.get 6 i32.load8_u i32.add i32.const 48 i32.sub local.set $port
        local.get 6 i32.const 1 i32.add local.set 6
        local.get 7 i32.const 1 i32.sub local.tee 7 br_if $digit
      end
      local.get $port local.get 2 i32.load8_u offset=1 i32.const 117 i32.eq call $socket local.set $ok
    end
    i32.const 320 i32.const 1 i32.store
    i32.const 324 i32.const 200 i32.store
    i32.const 328 i32.const 512 i32.store
    i32.const 332 i32.const 10 i32.store
    i32.const 336 i32.const 576 i32.const 592 local.get $ok select i32.store
    i32.const 340 i32.const 2 i32.const 6 local.get $ok select i32.store
    local.get $serve if
      i32.const 336 i32.const 608 i32.store
      i32.const 340 i32.const 5 i32.store
    end
    i32.const 320)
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
