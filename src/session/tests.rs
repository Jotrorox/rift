use super::*;
use crate::config::ForwardingMode;
use crate::protocol::{read_string, write_string};
use tokio::{
    io::DuplexStream,
    time::{Duration, timeout},
};

#[path = "authenticated_tests.rs"]
mod authenticated_tests;

#[path = "bungeecord_tests.rs"]
mod bungeecord_tests;

#[path = "translation_tests.rs"]
mod translation_tests;

#[path = "menu_tests.rs"]
mod menu_tests;

fn login_start() -> Packet {
    let mut data = Vec::new();
    write_string("Player", &mut data);
    data.extend([7; 16]);
    Packet::new(0, data)
}
fn login_success() -> Packet {
    let mut data = vec![7; 16];
    write_string("Player", &mut data);
    data.push(0);
    Packet::new(2, data)
}
async fn receive(stream: &mut (impl AsyncRead + Unpin), codec: Codec) -> Packet {
    Reader::default()
        .read(stream, codec)
        .await
        .unwrap()
        .unwrap()
}
async fn session() -> (
    Session<DuplexStream, DuplexStream>,
    DuplexStream,
    DuplexStream,
) {
    session_with_backend(|stream| stream).await
}

async fn session_with_backend<B: AsyncRead + AsyncWrite + Unpin>(
    wrap: impl FnOnce(DuplexStream) -> B,
) -> (Session<DuplexStream, B>, DuplexStream, DuplexStream) {
    let (mut client, input) = tokio::io::duplex(65536);
    let handshake = Handshake {
        protocol: 774,
        address: "play.test".into(),
        port: 25565,
        next_state: NextState::Login,
    };
    Codec::default()
        .write(&mut client, &handshake.packet())
        .await
        .unwrap();
    let mut session = Session::accept(input).await.unwrap();
    let (server, mut backend) = tokio::io::duplex(65536);
    session.connect_backend(wrap(server)).await.unwrap();
    assert_eq!(
        receive(&mut backend, Codec::default()).await,
        handshake.packet()
    );
    Codec::default()
        .write(&mut client, &login_start())
        .await
        .unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(&mut backend, Codec::default()).await, login_start());
    (session, client, backend)
}
async fn play<B: AsyncRead + AsyncWrite + Unpin>(
    session: &mut Session<DuplexStream, B>,
    client: &mut DuplexStream,
    backend: &mut DuplexStream,
    codec: Codec,
) {
    codec.write(backend, &login_success()).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(client, codec).await, login_success());
    codec.write(client, &Packet::empty(3)).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(backend, codec).await, Packet::empty(3));
    codec.write(backend, &Packet::empty(3)).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(client, codec).await, Packet::empty(3));
    codec.write(client, &Packet::empty(3)).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(backend, codec).await, Packet::empty(3));
    assert!(session.client.state.settled(State::Play));
    let join = join_game(1);
    codec.write(backend, &join).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(client, codec).await, join);
}

fn join_game(entity: i32) -> Packet {
    let mut data = entity.to_be_bytes().to_vec();
    data.push(0); // hardcore
    data.push(1);
    write_string("minecraft:overworld", &mut data);
    data.extend([20, 8, 8, 0, 1, 0, 0]); // limits, flags, dimension type
    write_string("minecraft:overworld", &mut data);
    data.extend([0; 8]); // seed
    data.extend([0, 255, 0, 0, 0, 0, 63, 0]); // game modes, flags, death, cooldown, sea level, secure
    Packet::new(0x30, data)
}

fn secure_join_game(entity: i32) -> Packet {
    let mut packet = join_game(entity);
    *packet.data.last_mut().unwrap() = 1;
    packet
}

#[tokio::test]
async fn cancelled_forward_resumes_partial_writes_without_duplicating_bytes() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let packet = Packet::new(0x7f, vec![42; 262144]);
        let ((), stalled) = tokio::join!(
            async {
                Codec::default().write(&mut client, &packet).await.unwrap();
            },
            timeout(Duration::from_millis(20), session.forward()),
        );
        assert!(stalled.is_err());
        let pending = session.backend.as_ref().unwrap().pending.as_ref().unwrap();
        assert!(pending.offset > 0 && pending.offset < pending.frame.len());
        let (event, received) =
            tokio::join!(session.forward(), receive(&mut backend, Codec::default()),);
        assert_eq!(event.unwrap(), SessionEvent::Packet);
        assert_eq!(received, packet);
        // Verify the following frame still starts at the correct byte.
        Codec::default()
            .write(&mut client, &Packet::empty(0x7e))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut backend, Codec::default()).await,
            Packet::empty(0x7e)
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn echo_backpressure_does_not_block_the_opposite_direction() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let packet = Packet::new(0x7f, vec![17; 262144]);
        let relay = async {
            for _ in 0..64 {
                assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
            }
        };
        let (mut read, mut write) = tokio::io::split(&mut client);
        let send = async {
            for _ in 0..32 {
                Codec::default().write(&mut write, &packet).await.unwrap();
            }
        };
        let receive = async {
            let mut reader = Reader::default();
            for _ in 0..32 {
                assert_eq!(
                    reader.read(&mut read, Codec::default()).await.unwrap(),
                    Some(packet.clone())
                );
            }
        };
        let backend_peer = async {
            let mut reader = Reader::default();
            for _ in 0..32 {
                let echo = reader
                    .read(&mut backend, Codec::default())
                    .await
                    .unwrap()
                    .unwrap();
                Codec::default().write(&mut backend, &echo).await.unwrap();
            }
        };
        tokio::join!(relay, send, receive, backend_peer);
    })
    .await
    .unwrap();
}

/// A compressed frame using one stored zlib block, which Rift's own encoder
/// never produces for compressible data.
fn stored_frame(packet: &Packet) -> Vec<u8> {
    let body = packet.body().unwrap();
    let (mut a, mut b) = (1u32, 0u32);
    for &byte in &body {
        a = (a + u32::from(byte)) % 65521;
        b = (b + a) % 65521;
    }
    let mut frame = Vec::new();
    write_varint(body.len() as i32, &mut frame);
    frame.extend([0x78, 0x01, 1]);
    frame.extend((body.len() as u16).to_le_bytes());
    frame.extend((!(body.len() as u16)).to_le_bytes());
    frame.extend(&body);
    frame.extend((b << 16 | a).to_be_bytes());
    let mut framed = Vec::new();
    write_varint(frame.len() as i32, &mut framed);
    framed.extend(frame);
    framed
}

async fn read_exact_frame(stream: &mut DuplexStream, length: usize) -> Vec<u8> {
    use tokio::io::AsyncReadExt;
    let mut bytes = vec![0; length];
    stream.read_exact(&mut bytes).await.unwrap();
    bytes
}

#[tokio::test]
async fn unchanged_packets_keep_their_compressed_frames_in_both_directions() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        let compression = Packet::new(3, vec![0]);
        Codec::default()
            .write(&mut backend, &compression)
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, compression);
        let mut codec = Codec::default();
        codec.set_compression(0);
        play(&mut session, &mut client, &mut backend, codec).await;

        let clientbound = stored_frame(&Packet::new(0x7f, vec![42; 2000]));
        backend.write_all(&clientbound).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            read_exact_frame(&mut client, clientbound.len()).await,
            clientbound
        );
        let serverbound = stored_frame(&Packet::new(0x20, vec![7; 300]));
        client.write_all(&serverbound).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            read_exact_frame(&mut backend, serverbound.len()).await,
            serverbound
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn compressed_login_configuration_play_and_backend_loss_keep_client_owned() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        let compression = Packet::new(3, vec![0]);
        Codec::default()
            .write(&mut backend, &compression)
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, compression);
        let mut codec = Codec::default();
        codec.set_compression(0);
        play(&mut session, &mut client, &mut backend, codec).await;
        let packet = Packet::new(0x7f, vec![42; 2000]);
        codec.write(&mut backend, &packet).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, codec).await, packet);
        drop(backend);
        assert_eq!(
            session.forward().await.unwrap(),
            SessionEvent::BackendClosed
        );
        assert!(session.backend().is_none());
        assert!(session.client.state.settled(State::Play));
        session.disconnect("Backend unavailable").await.unwrap();
        assert_eq!(
            receive(&mut client, codec).await,
            protocol::disconnect(session.version, State::Play, "Backend unavailable").unwrap()
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn backend_switch_relogs_backend_and_retains_client_socket_and_compression() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        Codec::default()
            .write(&mut backend, &Packet::new(3, vec![0]))
            .await
            .unwrap();
        session.forward().await.unwrap();
        receive(&mut client, Codec::default()).await;
        let mut client_codec = Codec::default();
        client_codec.set_compression(0);
        play(&mut session, &mut client, &mut backend, client_codec).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let switch = session.connect_backend(replacement);
        let peers = async {
            let handshake = receive(&mut second, Codec::default()).await;
            assert_eq!(
                Handshake::decode(&handshake).unwrap().next_state,
                NextState::Login
            );
            assert_eq!(receive(&mut second, Codec::default()).await, login_start());
            Codec::default()
                .write(&mut second, &login_success())
                .await
                .unwrap();
            assert_eq!(
                receive(&mut second, Codec::default()).await,
                Packet::empty(3)
            );
            assert_eq!(
                receive(&mut client, client_codec).await,
                Packet::empty(0x74)
            );
            client_codec
                .write(&mut client, &Packet::empty(0x0f))
                .await
                .unwrap();
            assert_eq!(
                receive(&mut client, client_codec).await,
                Packet::new(8, vec![0])
            );
        };
        let (result, ()) = tokio::join!(switch, peers);
        result.unwrap();
        assert_eq!(session.client.codec.threshold(), Some(0));
        assert_eq!(session.backend().unwrap().codec.threshold(), None);
        assert!(session.client.state.settled(State::Configuration));
        assert!(
            session
                .backend()
                .unwrap()
                .state
                .settled(State::Configuration)
        );
        // The client receives configuration, never a second login success.
        Codec::default()
            .write(&mut second, &Packet::new(7, vec![42; 100]))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut client, client_codec).await,
            Packet::new(7, vec![42; 100])
        );
        client_codec
            .write(&mut client, &Packet::new(2, vec![7; 100]))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut second, Codec::default()).await,
            Packet::new(2, vec![7; 100])
        );
        assert_eq!(
            Reader::default()
                .read(&mut backend, client_codec)
                .await
                .unwrap(),
            None
        );
    })
    .await
    .unwrap();
}

/// Client Information with `locale` first, as every protocol has it.
fn client_information(id: i32, locale: &str) -> Packet {
    let mut data = Vec::new();
    write_string(locale, &mut data);
    // View distance, chat mode and colours, skin parts, main hand, text
    // filtering, server listing, particles.
    data.extend([8, 0, 1, 0x7f, 1, 0, 1, 0]);
    Packet::new(id, data)
}

#[tokio::test]
async fn client_locale_is_read_updated_and_kept_across_a_backend_switch() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        let codec = Codec::default();
        let caps = session.version().unwrap().switching().unwrap();
        codec.write(&mut backend, &login_success()).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, codec).await, login_success());
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, Packet::empty(3));
        // Nothing is known through login.
        assert_eq!(session.locale(), None);

        // 1.20.2+ clients send it during configuration.
        let configured = client_information(caps.config_information, "de_de");
        codec.write(&mut client, &configured).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, configured);
        assert_eq!(session.locale(), Some("de_de"));

        codec.write(&mut backend, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, codec).await, Packet::empty(3));
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, Packet::empty(3));
        let join = join_game(1);
        codec.write(&mut backend, &join).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, codec).await, join);
        assert_eq!(session.locale(), Some("de_de"));

        // Changing the language in the options sends it again, in play.
        let changed = client_information(caps.play_information, "fr_fr");
        codec.write(&mut client, &changed).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, changed);
        assert_eq!(session.locale(), Some("fr_fr"));

        // A locale longer than vanilla allows is the backend's to judge and
        // leaves the known one alone.
        let overlong = client_information(caps.play_information, "x".repeat(17).as_str());
        codec.write(&mut client, &overlong).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, overlong);
        assert_eq!(session.locale(), Some("fr_fr"));
        codec.write(&mut client, &changed).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut backend, codec).await, changed);

        // A switch replays the options to the new backend and keeps the locale.
        let (replacement, mut second) = tokio::io::duplex(65536);
        let switch = session.connect_backend(replacement);
        let peers = async {
            receive(&mut second, codec).await;
            assert_eq!(receive(&mut second, codec).await, login_start());
            codec.write(&mut second, &login_success()).await.unwrap();
            assert_eq!(receive(&mut second, codec).await, Packet::empty(3));
            assert_eq!(receive(&mut client, codec).await, Packet::empty(0x74));
            codec
                .write(&mut client, &Packet::empty(0x0f))
                .await
                .unwrap();
            assert_eq!(
                receive(&mut second, codec).await,
                Packet::new(caps.config_information, changed.data.clone())
            );
            assert_eq!(receive(&mut client, codec).await, Packet::new(8, vec![0]));
        };
        let (result, ()) = tokio::join!(switch, peers);
        result.unwrap();
        assert_eq!(session.locale(), Some("fr_fr"));

        // The new configuration may bring a new answer.
        let reconfigured = client_information(caps.config_information, "en_us");
        codec.write(&mut client, &reconfigured).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut second, codec).await, reconfigured);
        assert_eq!(session.locale(), Some("en_us"));
    })
    .await
    .unwrap();
}

/// Clients before 1.20.2 have no configuration: the locale comes in play,
/// after Join Game, and old clients spell it `en_US`.
#[tokio::test]
async fn legacy_client_locale_arrives_in_play() {
    for (number, locale) in [(47, "en_US"), (340, "de_DE"), (763, "en_us")] {
        let (mut client, input) = tokio::io::duplex(65536);
        let handshake = Handshake {
            protocol: number,
            address: "play.test".into(),
            port: 25565,
            next_state: NextState::Login,
        };
        let codec = Codec::default();
        codec.write(&mut client, &handshake.packet()).await.unwrap();
        let mut session: Session<DuplexStream, DuplexStream> =
            Session::accept(input).await.unwrap();
        let caps = session.version().unwrap().switching().unwrap();
        assert_eq!(caps.config_information, -1);
        assert_eq!(session.locale(), None);
        session
            .remember_client_packet(
                State::Play,
                &client_information(caps.play_information, locale),
            )
            .unwrap();
        assert_eq!(session.locale(), Some(locale), "protocol {number}");
        // Another packet with the same shape is not Client Information.
        session
            .remember_client_packet(
                State::Play,
                &client_information(caps.play_information + 1, "zz_zz"),
            )
            .unwrap();
        assert_eq!(session.locale(), Some(locale), "protocol {number}");
    }
}

#[tokio::test]
async fn encrypted_backend_is_rejected_before_the_client_enters_encryption() {
    let (mut session, mut client, mut backend) = session().await;
    Codec::default()
        .write(&mut backend, &Packet::empty(1))
        .await
        .unwrap();
    let error = session.forward().await.unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::Unsupported);
    session.disconnect(&error.to_string()).await.unwrap();
    let packet = receive(&mut client, Codec::default()).await;
    assert_eq!(packet.id, 0);
    assert!(
        read_string(&mut packet.data.as_slice(), 32767)
            .unwrap()
            .contains("offline-mode")
    );
}

#[tokio::test]
async fn pipelined_compression_and_login_success_use_the_new_codec() {
    let (mut session, mut client, mut backend) = session().await;
    let compression = Packet::new(3, vec![0]);
    let mut codec = Codec::default();
    codec.set_compression(0);
    let mut frames = Codec::default().encode(&compression).unwrap();
    frames.extend(codec.encode(&login_success()).unwrap());
    backend.write_all(&frames).await.unwrap();
    session.forward().await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(&mut client, Codec::default()).await, compression);
    assert_eq!(receive(&mut client, codec).await, login_success());
}

#[tokio::test]
async fn replacement_preflight_failure_preserves_the_old_backend_and_world() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let operation = session.connect_backend(replacement);
        let peers = async {
            receive(&mut second, Codec::default()).await;
            receive(&mut second, Codec::default()).await;
            Codec::default()
                .write(&mut second, &Packet::empty(1))
                .await
                .unwrap();
        };
        let (result, ()) = tokio::join!(operation, peers);
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Unsupported);
        assert!(session.client.state.settled(State::Play));
        assert!(session.backend().unwrap().state.settled(State::Play));
        assert!(!session.switch_in_progress());
        Codec::default()
            .write(&mut backend, &Packet::new(0x7e, vec![42]))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut client, Codec::default()).await,
            Packet::new(0x7e, vec![42])
        );
        session
            .disconnect("Unable to join replacement")
            .await
            .unwrap();
        assert_eq!(
            receive(&mut client, Codec::default()).await,
            protocol::disconnect(session.version, State::Play, "Unable to join replacement")
                .unwrap()
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn simultaneous_large_packets_and_slow_reads_preserve_both_directions() {
    timeout(Duration::from_secs(10), async {
        let (mut session, mut client, mut backend) = session().await;
        session.set_read_chunk_size(997);
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let proxy = tokio::spawn(async move {
            loop {
                match session.forward().await.unwrap() {
                    SessionEvent::Packet | SessionEvent::ClientClosed => {}
                    SessionEvent::BackendClosed => break,
                    other => panic!("unexpected session event: {other:?}"),
                }
            }
        });
        let (mut cr, mut cw) = tokio::io::split(client);
        let (mut br, mut bw) = tokio::io::split(backend);
        let upload = Packet::new(0x7f, (0..131077).map(|n| (n % 251) as u8).collect());
        let download = Packet::new(0x7e, (0..131083).map(|n| (n % 239) as u8).collect());
        tokio::join!(
            async {
                for _ in 0..20 {
                    Codec::default().write(&mut cw, &upload).await.unwrap();
                }
                cw.shutdown().await.unwrap();
            },
            async {
                for _ in 0..20 {
                    Codec::default().write(&mut bw, &download).await.unwrap();
                }
            },
            async {
                let mut reader = Reader::new(509);
                for _ in 0..20 {
                    assert_eq!(
                        reader
                            .read(&mut br, Codec::default())
                            .await
                            .unwrap()
                            .unwrap(),
                        upload
                    );
                    tokio::task::yield_now().await;
                }
            },
            async {
                let mut reader = Reader::new(503);
                for _ in 0..20 {
                    assert_eq!(
                        reader
                            .read(&mut cr, Codec::default())
                            .await
                            .unwrap()
                            .unwrap(),
                        download
                    );
                    tokio::task::yield_now().await;
                }
            },
        );
        bw.shutdown().await.unwrap();
        proxy.await.unwrap();
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn replacement_login_ban_does_not_transition_or_detach_player() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        session.enable_network().unwrap();
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
            receive(&mut second, Codec::default()).await;
            receive(&mut second, Codec::default()).await;
            let rejection = protocol::disconnect(
                Some(ProtocolVersion::new(774).unwrap()),
                State::Login,
                "Banned from survival",
            )
            .unwrap();
            Codec::default()
                .write(&mut second, &rejection)
                .await
                .unwrap();
        });
        let error = result.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        assert!(error.to_string().contains("Banned from survival"));
        assert!(session.can_switch());
        assert!(!session.switch_in_progress());
        assert!(
            timeout(
                Duration::from_millis(10),
                receive(&mut client, Codec::default())
            )
            .await
            .is_err()
        );
        Codec::default()
            .write(&mut backend, &Packet::new(0x7f, vec![42]))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut client, Codec::default()).await,
            Packet::new(0x7f, vec![42])
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn replacement_timeout_keeps_forwarding_old_backend_and_can_resume() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let (result, ()) = tokio::join!(
            timeout(
                Duration::from_millis(40),
                session.connect_backend(replacement)
            ),
            async {
                receive(&mut second, Codec::default()).await;
                receive(&mut second, Codec::default()).await;
                let keepalive = Packet::new(0x2b, 123_i64.to_be_bytes().to_vec());
                Codec::default()
                    .write(&mut backend, &keepalive)
                    .await
                    .unwrap();
                assert_eq!(receive(&mut client, Codec::default()).await, keepalive);
            }
        );
        assert!(result.is_err());
        assert!(session.can_switch());
        assert!(session.backend().is_some());
        assert!(!session.switch_in_progress());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn current_backend_ban_during_preflight_is_terminal() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let banned = protocol::disconnect(session.version, State::Play, "Banned").unwrap();
        let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
            receive(&mut second, Codec::default()).await;
            receive(&mut second, Codec::default()).await;
            Codec::default().write(&mut backend, &banned).await.unwrap();
            assert_eq!(receive(&mut client, Codec::default()).await, banned);
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert!(session.client.state.settled(State::Closed));
        assert!(!session.can_switch());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn network_kick_in_play_is_held_until_delivered() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        session.enable_network().unwrap();
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let kick = protocol::disconnect_component(
            session.version,
            State::Play,
            &serde_json::json!({"text": "Round over", "color": "gold"}),
        )
        .unwrap();
        Codec::default().write(&mut backend, &kick).await.unwrap();
        assert_eq!(
            session.forward().await.unwrap(),
            SessionEvent::BackendKicked(crate::text::Text::Component(
                serde_json::json!({"text": "Round over", "color": "gold"})
            ))
        );
        // The player can still be moved; the client has seen nothing.
        assert!(session.backend().is_none());
        assert!(session.can_switch());
        assert!(
            timeout(
                Duration::from_millis(10),
                receive(&mut client, Codec::default())
            )
            .await
            .is_err()
        );
        session.deliver_kick().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, kick);
        assert!(session.client.state.settled(State::Closed));
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn plain_relay_kicks_reach_the_client_unheld() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let kick = protocol::disconnect(session.version, State::Play, "Round over").unwrap();
        Codec::default().write(&mut backend, &kick).await.unwrap();
        assert_eq!(session.run().await.unwrap(), SessionEvent::Disconnected);
        assert_eq!(receive(&mut client, Codec::default()).await, kick);
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn network_kick_during_preflight_stays_terminal() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        session.enable_network().unwrap();
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let banned = protocol::disconnect(session.version, State::Play, "Banned").unwrap();
        let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
            receive(&mut second, Codec::default()).await;
            receive(&mut second, Codec::default()).await;
            Codec::default().write(&mut backend, &banned).await.unwrap();
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        // Closing flushes the queued kick before anything else.
        session
            .disconnect_text(&crate::text::Text::Plain("Switch failed".into()))
            .await
            .unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, banned);
        assert!(session.client.state.settled(State::Closed));
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn commands_are_intercepted_only_in_network_mode_without_signed_arguments() {
    let (mut session, mut client, mut backend) = session().await;
    session.enable_network().unwrap();
    play(&mut session, &mut client, &mut backend, Codec::default()).await;
    let mut command = Vec::new();
    write_string("server survival", &mut command);
    Codec::default()
        .write(&mut client, &Packet::new(6, command.clone()))
        .await
        .unwrap();
    assert_eq!(
        session.forward().await.unwrap(),
        SessionEvent::ProxyCommand("server survival".into())
    );
    assert!(
        timeout(
            Duration::from_millis(10),
            receive(&mut backend, Codec::default())
        )
        .await
        .is_err()
    );
    command.extend([0; 16]);
    command.push(1);
    write_string("message", &mut command);
    command.extend([42; 256]);
    command.extend([0; 5]);
    let signed = Packet::new(7, command);
    Codec::default().write(&mut client, &signed).await.unwrap();
    assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
    assert_eq!(receive(&mut backend, Codec::default()).await, signed);
}

#[tokio::test]
async fn proxy_suggestions_are_answered_rate_limited_and_permission_filtered() {
    let (mut session, mut client, mut backend) = session().await;
    session.enable_network().unwrap();
    let config = crate::config::Config::from_lua(r#"return {
        listeners={public='127.0.0.1:0'}, backends={lobby='127.0.0.1:1'}, routes={public='lobby'},
        authentication={online_mode=true}, forwarding={mode='velocity', secret_env='TEST_SECRET'},
        extensions={api_version=1, commands={
            ban={permission='mod.ban', run=function() end, suggest=function() return {'Alice', 'Bob'} end},
            staff={permission='staff.only', run=function() end, suggest='players'},
        }}
    }"#, "wire.lua").unwrap();
    let runtime = crate::extensions::Extensions::new(
        &config,
        crate::messaging::Broker::new(Default::default()).unwrap(),
        None,
    )
    .unwrap();
    let grant = rift_permissions::Change::SetNode {
        subject: rift_permissions::SubjectRef::Group("default".into()),
        node: rift_permissions::Node::permission("mod.ban", true).unwrap(),
    };
    runtime
        .permissions()
        .apply(rift_permissions::Actor::Cli, grant)
        .unwrap();
    session.set_extension(
        runtime
            .session(crate::extensions::Context::authenticated(
                1,
                &AuthenticatedProfile {
                    uuid: [7; 16],
                    name: "Player".into(),
                    properties: vec![],
                },
            ))
            .unwrap(),
    );
    play(&mut session, &mut client, &mut backend, Codec::default()).await;
    let codec = Codec::default();
    // 1.21.11: Commands 0x10, suggestion request 0x0e and response 0x0f.
    codec
        .write(&mut backend, &Packet::new(0x10, vec![1, 0, 0, 0]))
        .await
        .unwrap();
    assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
    let tree = receive(&mut client, codec).await;
    let has = |needle: &[u8]| tree.data.windows(needle.len()).any(|w| w == needle);
    assert!(has(b"\x03ban") && has(b"\x06server") && !has(b"staff"));

    let request = |id: i32, text: &str| {
        let mut data = Vec::new();
        write_varint(id, &mut data);
        write_string(text, &mut data);
        Packet::new(0x0e, data)
    };
    let response = |id: i32, start: u8, length: u8, matches: &[&str]| {
        let mut data = Vec::new();
        write_varint(id, &mut data);
        data.extend([start, length, matches.len() as u8]);
        for text in matches {
            write_string(text, &mut data);
            data.push(0);
        }
        Packet::new(0x0f, data)
    };
    // Backend commands keep their own suggestions.
    let give = request(1, "/give Al");
    codec.write(&mut client, &give).await.unwrap();
    assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
    assert_eq!(receive(&mut backend, codec).await, give);

    // Ranges count UTF-16 code units: "ä" is two bytes but one unit.
    codec
        .write(&mut client, &request(2, "/ban ä A"))
        .await
        .unwrap();
    let SessionEvent::Suggestions(ban) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    assert_eq!(
        ban,
        SuggestionRequest {
            id: 2,
            text: "/ban ä A".into()
        }
    );
    session.answer_suggestions(&ban, Vec::new).await.unwrap();
    assert_eq!(
        receive(&mut client, codec).await,
        response(2, 7, 1, &["Alice"])
    );

    codec
        .write(&mut client, &request(3, "/server l"))
        .await
        .unwrap();
    let SessionEvent::Suggestions(server) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    session
        .answer_suggestions(&server, || vec!["lobby".into(), "game".into()])
        .await
        .unwrap();
    assert_eq!(
        receive(&mut client, codec).await,
        response(3, 8, 1, &["lobby"])
    );

    // The registered but forbidden command is still Rift's: an empty answer.
    codec
        .write(&mut client, &request(4, "/staff "))
        .await
        .unwrap();
    let SessionEvent::Suggestions(staff) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    session.answer_suggestions(&staff, Vec::new).await.unwrap();
    assert_eq!(receive(&mut client, codec).await, response(4, 7, 0, &[]));

    // Ten requests per second reach the owner; the rest are answered empty.
    for id in 5..=11 {
        codec
            .write(&mut client, &request(id, "/server "))
            .await
            .unwrap();
        assert!(matches!(
            session.forward().await.unwrap(),
            SessionEvent::Suggestions(_)
        ));
    }
    codec
        .write(&mut client, &request(12, "/ban "))
        .await
        .unwrap();
    assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
    assert_eq!(receive(&mut client, codec).await, response(12, 0, 0, &[]));
    assert!(
        timeout(Duration::from_millis(10), receive(&mut backend, codec))
            .await
            .is_err()
    );
}

#[tokio::test]
async fn server_command_completes_destination_and_optional_player_argument() {
    let (mut session, mut client, mut backend) = session().await;
    session.enable_network().unwrap();
    let codec = Codec::default();
    play(&mut session, &mut client, &mut backend, codec).await;

    let request = |id: i32, text: &str| {
        let mut data = Vec::new();
        write_varint(id, &mut data);
        write_string(text, &mut data);
        Packet::new(0x0e, data)
    };
    let response = |id: i32, start: i32, length: i32, matches: &[&str]| {
        let mut data = Vec::new();
        write_varint(id, &mut data);
        write_varint(start, &mut data);
        write_varint(length, &mut data);
        write_varint(matches.len() as i32, &mut data);
        for text in matches {
            write_string(text, &mut data);
            data.push(0);
        }
        Packet::new(0x0f, data)
    };

    // First argument uses server_targets (including current server for admins).
    codec
        .write(&mut client, &request(1, "/server "))
        .await
        .unwrap();
    let SessionEvent::Suggestions(first) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    session
        .answer_suggestions_with(
            &first,
            || vec!["survival".into()],
            || vec!["lobby".into(), "survival".into()],
            || vec!["Alice".into(), "Bob".into()],
        )
        .await
        .unwrap();
    assert_eq!(
        receive(&mut client, codec).await,
        response(1, 8, 0, &["lobby", "survival"])
    );

    // Second argument completes player names with the right UTF-16 range.
    codec
        .write(&mut client, &request(2, "/server survival b"))
        .await
        .unwrap();
    let SessionEvent::Suggestions(second) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    session
        .answer_suggestions_with(&second, Vec::new, Vec::new, || {
            vec!["Alice".into(), "Bob".into()]
        })
        .await
        .unwrap();
    assert_eq!(
        receive(&mut client, codec).await,
        response(2, 17, 1, &["Bob"])
    );

    // Third argument yields no suggestions.
    codec
        .write(&mut client, &request(3, "/server survival Bob "))
        .await
        .unwrap();
    let SessionEvent::Suggestions(third) = session.forward().await.unwrap() else {
        panic!("suggestion request reached the backend");
    };
    session
        .answer_suggestions_with(
            &third,
            || vec!["survival".into()],
            || vec!["lobby".into()],
            || vec!["Alice".into(), "Bob".into()],
        )
        .await
        .unwrap();
    assert_eq!(receive(&mut client, codec).await, response(3, 21, 0, &[]));
}

#[tokio::test]
async fn initial_retry_is_disabled_after_backend_login_plugin_exchange() {
    let (mut session, mut client, mut backend) = session().await;
    let request = Packet::new(4, vec![1, 0]);
    Codec::default()
        .write(&mut backend, &request)
        .await
        .unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(&mut client, Codec::default()).await, request);
    drop(backend);
    assert_eq!(
        session.forward().await.unwrap(),
        SessionEvent::BackendClosed
    );
    assert!(!session.reset_initial_backend());
}

// Make the old backend's queued packet readable precisely when replacement
// Login Acknowledged is written. Whichever select branch is polled first, login
// completes before the old packet can be observed in that select. This makes
// the cutover race deterministic instead of depending on Tokio's random order.
struct CutoverStream {
    io: DuplexStream,
    read_gate: Option<std::sync::Arc<std::sync::atomic::AtomicBool>>,
    open_gate_on_login_ack: Option<std::sync::Arc<std::sync::atomic::AtomicBool>>,
}
impl AsyncRead for CutoverStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        buf: &mut tokio::io::ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if self
            .read_gate
            .as_ref()
            .is_some_and(|gate| !gate.load(std::sync::atomic::Ordering::SeqCst))
        {
            return Poll::Pending;
        }
        Pin::new(&mut self.io).poll_read(cx, buf)
    }
}
impl AsyncWrite for CutoverStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        let result = Pin::new(&mut self.io).poll_write(cx, buf);
        if buf == [1, 3]
            && matches!(result, Poll::Ready(Ok(2)))
            && let Some(gate) = &self.open_gate_on_login_ack
        {
            gate.store(true, std::sync::atomic::Ordering::SeqCst);
        }
        result
    }
    fn poll_flush(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.io).poll_flush(cx)
    }
    fn poll_shutdown(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.io).poll_shutdown(cx)
    }
}

#[tokio::test]
async fn ready_replacement_cannot_win_over_a_buffered_current_backend_ban() {
    timeout(Duration::from_secs(3), async {
        let gate = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(true));
        let (mut session, mut client, mut old) = session_with_backend(|io| CutoverStream {
            io,
            read_gate: Some(gate.clone()),
            open_gate_on_login_ack: None,
        })
        .await;
        play(&mut session, &mut client, &mut old, Codec::default()).await;
        gate.store(false, std::sync::atomic::Ordering::SeqCst);
        let banned =
            protocol::disconnect(session.version, State::Play, "Banned before cutover").unwrap();
        Codec::default().write(&mut old, &banned).await.unwrap();
        let (replacement, mut second) = tokio::io::duplex(65536);
        Codec::default()
            .write(&mut second, &login_success())
            .await
            .unwrap();
        let replacement = CutoverStream {
            io: replacement,
            read_gate: None,
            open_gate_on_login_ack: Some(gate),
        };
        let (result, received) = tokio::join!(session.connect_backend(replacement), async {
            let first = receive(&mut client, Codec::default()).await;
            if first.id == 0x74 {
                // Let the broken implementation complete, so the assertion
                // identifies ban bypass rather than a generic test timeout.
                Codec::default()
                    .write(&mut client, &Packet::empty(0x0f))
                    .await
                    .unwrap();
                receive(&mut client, Codec::default()).await;
            }
            first
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(received, banned);
        assert!(!session.switch_in_progress());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn old_backend_eof_at_cutover_does_not_prevent_a_ready_replacement() {
    timeout(Duration::from_secs(3), async {
        let gate = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(true));
        let (mut session, mut client, mut old) = session_with_backend(|io| CutoverStream {
            io,
            read_gate: Some(gate.clone()),
            open_gate_on_login_ack: None,
        })
        .await;
        play(&mut session, &mut client, &mut old, Codec::default()).await;
        gate.store(false, std::sync::atomic::Ordering::SeqCst);
        drop(old);
        let (replacement, mut second) = tokio::io::duplex(65536);
        Codec::default()
            .write(&mut second, &login_success())
            .await
            .unwrap();
        let replacement = CutoverStream {
            io: replacement,
            read_gate: None,
            open_gate_on_login_ack: Some(gate),
        };
        let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
            assert_eq!(
                receive(&mut client, Codec::default()).await,
                Packet::empty(0x74)
            );
            Codec::default()
                .write(&mut client, &Packet::empty(0x0f))
                .await
                .unwrap();
            assert_eq!(
                receive(&mut client, Codec::default()).await,
                Packet::new(8, vec![0])
            );
        });
        result.unwrap();
        assert!(session.backend().is_some());
        assert!(session.client.state.settled(State::Configuration));
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn busy_old_backend_bounds_cutover_work_and_remains_attached() {
    let (mut session, mut client, mut old) = session().await;
    play(&mut session, &mut client, &mut old, Codec::default()).await;
    // More than one cooperative budget of packets must not be mistaken for
    // quiescence, nor drained forever. Every byte fits in the duplex buffers.
    for _ in 0..300 {
        Codec::default()
            .write(&mut old, &Packet::empty(0x7f))
            .await
            .unwrap();
    }
    let error = timeout(Duration::from_secs(1), session.drain_before_switch())
        .await
        .unwrap()
        .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
    assert!(session.can_switch());
    assert!(session.backend().is_some());
    assert!(!session.switch_in_progress());
    assert_eq!(
        receive(&mut client, Codec::default()).await,
        Packet::empty(0x7f)
    );
}

#[tokio::test]
async fn partial_backend_packet_is_not_a_quiescent_cutover() {
    let (mut session, mut client, mut old) = session().await;
    play(&mut session, &mut client, &mut old, Codec::default()).await;
    let banned = protocol::disconnect(session.version, State::Play, "Fragmented ban").unwrap();
    let frame = Codec::default().encode(&banned).unwrap();
    old.write_all(&frame[..2]).await.unwrap();
    assert_eq!(
        session.drain_before_switch().await.unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
    assert!(session.can_switch());
    old.write_all(&frame[2..]).await.unwrap();
    assert_eq!(session.forward().await.unwrap(), SessionEvent::Disconnected);
    assert_eq!(receive(&mut client, Codec::default()).await, banned);
}

#[tokio::test]
async fn backpressured_old_frame_does_not_hide_the_ban_behind_it() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut old) = session().await;
        play(&mut session, &mut client, &mut old, Codec::default()).await;
        let frame = Packet::new(0x7f, vec![42; 262144]);
        let banned = protocol::disconnect(
            session.version,
            State::Play,
            "Banned behind a pending frame",
        )
        .unwrap();
        let ((), blocked) = tokio::join!(
            async {
                Codec::default().write(&mut old, &frame).await.unwrap();
                Codec::default().write(&mut old, &banned).await.unwrap();
            },
            timeout(Duration::from_millis(10), session.forward())
        );
        assert!(blocked.is_err());
        assert!(
            session
                .client
                .pending
                .as_ref()
                .is_some_and(|write| write.offset < write.frame.len())
        );
        let (result, ()) = tokio::join!(session.drain_before_switch(), async {
            assert_eq!(receive(&mut client, Codec::default()).await, frame);
            assert_eq!(receive(&mut client, Codec::default()).await, banned);
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert!(!session.switch_in_progress());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn initial_backend_write_failure_retries_with_the_cached_login_start() {
    let (mut client, input) = tokio::io::duplex(65536);
    let handshake = Handshake {
        protocol: 774,
        address: "play.test".into(),
        port: 25565,
        next_state: NextState::Login,
    };
    Codec::default()
        .write(&mut client, &handshake.packet())
        .await
        .unwrap();
    Codec::default()
        .write(&mut client, &login_start())
        .await
        .unwrap();
    let mut session = Session::accept(input).await.unwrap();
    assert_eq!(session.read_login_start().await.unwrap().name, "Player");
    let (failed, closed) = tokio::io::duplex(65536);
    drop(closed);
    assert_eq!(
        session.connect_backend(failed).await.unwrap_err().kind(),
        io::ErrorKind::BrokenPipe
    );
    assert!(session.reset_initial_backend());
    assert!(session.client.state.settled(State::Login));
    assert!(session.identity().is_none());
    let (next, mut peer) = tokio::io::duplex(65536);
    session.connect_backend(next).await.unwrap();
    assert_eq!(
        receive(&mut peer, Codec::default()).await,
        handshake.packet()
    );
    assert_eq!(receive(&mut peer, Codec::default()).await, login_start());
    play(&mut session, &mut client, &mut peer, Codec::default()).await;
    assert!(session.can_switch());
}

/// The transfer intent reaches backends as it arrived on a single Rift, and
/// as a login on a cluster peer, where it may be a player another peer
/// handed over (`set_transfers_as_logins`).
#[tokio::test]
async fn the_transfer_intent_reaches_backends_unless_a_cluster_peer_rewrites_it() {
    for (peer, expected) in [(false, NextState::Transfer), (true, NextState::Login)] {
        let (mut client, input) = tokio::io::duplex(65536);
        let handshake = Handshake {
            protocol: 774,
            address: "play.test".into(),
            port: 25565,
            next_state: NextState::Transfer,
        };
        Codec::default()
            .write(&mut client, &handshake.packet())
            .await
            .unwrap();
        let mut session = Session::accept(input).await.unwrap();
        session.set_transfers_as_logins(peer);
        let (server, mut backend) = tokio::io::duplex(65536);
        session.connect_backend(server).await.unwrap();
        let sent = Handshake::decode(&receive(&mut backend, Codec::default()).await).unwrap();
        assert_eq!(sent.next_state, expected, "cluster peer: {peer}");
        assert_eq!(sent.address, "play.test");
    }
}

#[tokio::test]
async fn ordinary_relay_forwards_opaque_join_but_does_not_make_it_transfer_ready() {
    let (mut session, mut client, mut backend) = session().await;
    play(&mut session, &mut client, &mut backend, Codec::default()).await;
    assert!(session.can_switch());
    let mut secure_join = join_game(21);
    *secure_join.data.last_mut().unwrap() = 1;
    for opaque_join in [Packet::new(0x30, vec![42]), secure_join] {
        Codec::default()
            .write(&mut backend, &opaque_join)
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, opaque_join);
        assert!(!session.can_switch());
        let join = join_game(22);
        Codec::default().write(&mut backend, &join).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, join);
        assert!(session.can_switch());
    }
}

fn velocity_request(id: i32) -> Packet {
    let mut data = Vec::new();
    write_varint(id, &mut data);
    write_string(forwarding::CHANNEL, &mut data);
    data.push(4);
    Packet::new(4, data)
}

fn verified_profile() -> AuthenticatedProfile {
    AuthenticatedProfile {
        uuid: [7; 16],
        name: "Player".into(),
        properties: vec![crate::auth::ProfileProperty {
            name: "textures".into(),
            value: "authenticated-skin".into(),
            signature: Some("mojang-signature".into()),
        }],
    }
}

async fn authenticated_session() -> (
    Session<DuplexStream, DuplexStream>,
    CryptoStream<DuplexStream>,
    DuplexStream,
) {
    authenticated_session_for(774).await
}

/// Exercise RSA/AES and HTTP verification against a local session-server fixture.
/// This is deterministic wire coverage, not a real Mojang/Paper login.
async fn authenticated_session_for(
    number: i32,
) -> (
    Session<DuplexStream, DuplexStream>,
    CryptoStream<DuplexStream>,
    DuplexStream,
) {
    let (session, client, backend, _) =
        authenticated_session_with(number, ForwardingMode::Velocity, None).await;
    (session, client, backend)
}

/// A backend handshake, keeping a BungeeCord-forwarded hostname whole
/// (Spigot reads up to 32767 characters; a client's is cut at its first NUL).
fn forwarded_handshake(packet: &Packet) -> Handshake {
    assert_eq!(packet.id, 0);
    let mut bytes = packet.data.as_slice();
    let protocol = read_varint(&mut bytes).unwrap();
    let address = read_string(&mut bytes, 32767).unwrap().to_owned();
    let port = u16::from_be_bytes(bytes[..2].try_into().unwrap());
    assert_eq!(&bytes[2..], &[2]);
    Handshake {
        protocol,
        address,
        port,
        next_state: NextState::Login,
    }
}

/// A client's Login Start for `number`, claiming `uuid` where the version
/// carries one, with a 1.19–1.19.2 profile key if given.
fn client_login_start(number: i32, uuid: [u8; 16], key: Option<&protocol::ProfileKey>) -> Packet {
    let mut data = Vec::new();
    write_string("Player", &mut data);
    if matches!(number, 759..=760) {
        data.push(u8::from(key.is_some()));
        if let Some(key) = key {
            key.write(&mut data);
        }
    }
    if number >= 760 {
        if number < 764 {
            data.push(1); // optional UUID before 1.20.2
        }
        data.extend(uuid);
    }
    Packet::new(0, data)
}

/// A client logs in online on `number` and Rift attaches a backend with
/// `mode` forwarding. With `signer`, a 1.19–1.19.2 client sends its profile
/// key and signs the challenge. Returns the handshake the backend received.
async fn authenticated_session_with(
    number: i32,
    mode: ForwardingMode,
    signer: Option<&aws_lc_rs::rsa::KeyPair>,
) -> (
    Session<DuplexStream, DuplexStream>,
    CryptoStream<DuplexStream>,
    DuplexStream,
    Handshake,
) {
    let (mut session, client, handshake, key) = authenticated_client(number, mode, signer).await;
    session.enable_network().unwrap();
    let (server, mut backend) = tokio::io::duplex(65536);
    session.connect_backend(server).await.unwrap();
    let received = forwarded_handshake(&receive(&mut backend, Codec::default()).await);
    if mode == ForwardingMode::Velocity {
        assert_eq!(received, handshake);
    }
    // The backend learns the Mojang UUID, never the claimed one.
    assert_eq!(
        receive(&mut backend, Codec::default()).await,
        client_login_start(number, [7; 16], key.as_ref())
    );
    (session, client, backend, received)
}

/// An authenticated client with forwarding set and no backend yet.
async fn authenticated_client(
    number: i32,
    mode: ForwardingMode,
    signer: Option<&aws_lc_rs::rsa::KeyPair>,
) -> (
    Session<DuplexStream, DuplexStream>,
    CryptoStream<DuplexStream>,
    Handshake,
    Option<protocol::ProfileKey>,
) {
    authenticated_client_with(number, mode, signer, true).await
}

/// The same with `authentication.signed_chat` as given.
async fn authenticated_client_with(
    number: i32,
    mode: ForwardingMode,
    signer: Option<&aws_lc_rs::rsa::KeyPair>,
    signed_chat: bool,
) -> (
    Session<DuplexStream, DuplexStream>,
    CryptoStream<DuplexStream>,
    Handshake,
    Option<protocol::ProfileKey>,
) {
    let key = signer.map(|signer| {
        use aws_lc_rs::{
            encoding::{AsDer, PublicKeyX509Der},
            signature::KeyPair as _,
        };
        protocol::ProfileKey {
            expiry: 1_800_000_000_000,
            public_key: AsDer::<PublicKeyX509Der>::as_der(signer.public_key())
                .unwrap()
                .as_ref()
                .to_vec(),
            signature: vec![0x5a; 512],
        }
    });
    let (mut client, input) = tokio::io::duplex(65536);
    let handshake = Handshake {
        protocol: number,
        address: "play.test".into(),
        port: 25565,
        next_state: NextState::Login,
    };
    Codec::default()
        .write(&mut client, &handshake.packet())
        .await
        .unwrap();
    // This client-supplied UUID must never reach Paper.
    let claimed = client_login_start(number, [99; 16], key.as_ref());
    Codec::default().write(&mut client, &claimed).await.unwrap();
    let mut session = Session::accept(input).await.unwrap();
    session.set_signed_chat(signed_chat);
    assert_eq!(
        session.read_login_start().await.unwrap().uuid,
        (number >= 760).then_some([99; 16])
    );
    let mut client = CryptoStream::new(client);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let authenticator = Authenticator::for_test_session_server(
        format!(
            "http://{}/session/minecraft/hasJoined",
            listener.local_addr().unwrap()
        ),
        Duration::from_secs(2),
    );
    let verify = async {
        use tokio::io::AsyncReadExt;
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut request = Vec::new();
        loop {
            request.push(socket.read_u8().await.unwrap());
            if request.ends_with(b"\r\n\r\n") {
                break;
            }
            assert!(request.len() < 8192);
        }
        let request = String::from_utf8(request).unwrap();
        assert!(request.contains("username=Player"));
        assert!(request.contains("serverId="));
        let body = serde_json::json!({
            "id": "07070707070707070707070707070707", "name": "Player",
            "properties": [{"name": "textures", "value": "authenticated-skin", "signature": "mojang-signature"}],
        }).to_string();
        let response = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        socket.write_all(response.as_bytes()).await.unwrap();
    };
    let peer = async {
        use aws_lc_rs::rsa::{Pkcs1PublicEncryptingKey, PublicEncryptingKey};
        let request = receive(&mut client, Codec::default()).await;
        assert_eq!(request.id, 1);
        let mut data = request.data.as_slice();
        assert_eq!(read_string(&mut data, 20).unwrap(), "");
        let size = read_varint(&mut data).unwrap() as usize;
        let public =
            Pkcs1PublicEncryptingKey::new(PublicEncryptingKey::from_der(&data[..size]).unwrap())
                .unwrap();
        data = &data[size..];
        let size = read_varint(&mut data).unwrap() as usize;
        let token = &data[..size];
        assert_eq!(&data[size..], if number >= 766 { &[1][..] } else { &[] });
        let encrypt = |plaintext: &[u8], response: &mut Vec<u8>| {
            let mut encrypted = vec![0; public.ciphertext_size()];
            let encrypted = public.encrypt(plaintext, &mut encrypted).unwrap();
            write_varint(encrypted.len() as i32, response);
            response.extend_from_slice(encrypted);
        };
        let mut response = Vec::new();
        encrypt(&[42; 16], &mut response);
        if let Some(signer) = signer {
            response.push(0);
            let salt = 77_i64.to_be_bytes();
            response.extend(salt);
            let mut message = token.to_vec();
            message.extend(salt);
            let mut signature = vec![0; signer.public_modulus_len()];
            signer
                .sign(
                    &aws_lc_rs::signature::RSA_PKCS1_SHA256,
                    &aws_lc_rs::rand::SystemRandom::new(),
                    &message,
                    &mut signature,
                )
                .unwrap();
            write_varint(signature.len() as i32, &mut response);
            response.extend(signature);
        } else {
            if matches!(number, 759..=760) {
                response.push(1);
            }
            encrypt(token, &mut response);
        }
        Codec::default()
            .write(&mut client, &Packet::new(1, response))
            .await
            .unwrap();
        client.enable_encryption([42; 16]).unwrap();
    };
    let (result, (), ()) = tokio::join!(session.authenticate(&authenticator), peer, verify);
    result.unwrap();
    assert_eq!(session.authenticated_profile(), Some(&verified_profile()));
    let secret: &[u8] = if mode == ForwardingMode::BungeeGuard {
        b"guard-token"
    } else {
        b"shared-secret"
    };
    session
        .set_forwarding(
            mode,
            (mode != ForwardingMode::BungeeCord).then(|| Arc::from(secret)),
            "203.0.113.9".parse().unwrap(),
        )
        .unwrap();
    (session, client, handshake, key)
}

fn validate_velocity_response(packet: &Packet, id: i32, secret: &[u8]) -> bool {
    use hmac::{Hmac, KeyInit, Mac};
    use sha2::Sha256;
    assert_eq!(packet.id, 2);
    let mut data = packet.data.as_slice();
    assert_eq!(read_varint(&mut data).unwrap(), id);
    assert_eq!(data[0], 1);
    data = &data[1..];
    let mut mac = Hmac::<Sha256>::new_from_slice(secret).unwrap();
    mac.update(&data[32..]);
    let valid = mac.verify_slice(&data[..32]).is_ok();
    data = &data[32..];
    assert_eq!(read_varint(&mut data).unwrap(), 4);
    assert_eq!(read_string(&mut data, 255).unwrap(), "203.0.113.9");
    assert_eq!(&data[..16], &[7; 16]);
    data = &data[16..];
    assert_eq!(read_string(&mut data, 16).unwrap(), "Player");
    assert_eq!(read_varint(&mut data).unwrap(), 1);
    assert_eq!(read_string(&mut data, 32767).unwrap(), "textures");
    assert_eq!(read_string(&mut data, 32767).unwrap(), "authenticated-skin");
    assert_eq!(data[0], 1);
    data = &data[1..];
    assert_eq!(read_string(&mut data, 32767).unwrap(), "mojang-signature");
    assert!(data.is_empty());
    valid
}

fn verified_login_success(number: i32) -> Packet {
    let mut packet = login_success();
    if matches!(number, 766..=767) {
        packet.data.push(1); // strict error handling (1.20.5–1.21.1)
    } else if number >= 776 {
        packet.data.extend([19; 16]); // backend login session UUID
    }
    packet
}

fn assert_verified_login_success(number: i32, packet: &Packet) {
    assert_eq!(packet.id, 2);
    let mut bytes = packet.data.as_slice();
    assert_eq!(&bytes[..16], &[7; 16]);
    bytes = &bytes[16..];
    assert_eq!(read_string(&mut bytes, 16).unwrap(), "Player");
    assert_eq!(read_varint(&mut bytes).unwrap(), 1);
    assert_eq!(read_string(&mut bytes, 32767).unwrap(), "textures");
    assert_eq!(
        read_string(&mut bytes, 32767).unwrap(),
        "authenticated-skin"
    );
    assert_eq!(bytes[0], 1);
    bytes = &bytes[1..];
    assert_eq!(read_string(&mut bytes, 32767).unwrap(), "mojang-signature");
    assert_eq!(
        bytes,
        match number {
            766..=767 => &[1][..],
            776..=777 => &[19; 16][..],
            _ => &[],
        }
    );
}

fn verified_join_game(number: i32, entity: i32) -> Packet {
    let id = match number {
        761 => 0x24,
        762..=763 => 0x28,
        764..=765 => 0x29,
        766..=767 | 770..=772 => 0x2b,
        768..=769 => 0x2c,
        773..=774 => 0x30,
        775..=776 => 0x31,
        777 => 0x32,
        _ => panic!("unmapped authenticated fixture protocol"),
    };
    let mut data = entity.to_be_bytes().to_vec();
    data.push(0); // hardcore
    if number < 764 {
        data.extend([0, 255]); // current/previous game mode
    }
    data.push(1);
    write_string("minecraft:overworld", &mut data);
    if number < 764 {
        data.extend([10, 0, 0, 0]); // empty named compound registry fixture
    } else {
        data.extend([20, 8, 8, 0, 1, 0]); // limits and flags
    }
    if number < 766 {
        write_string("minecraft:overworld", &mut data); // dimension key
    } else {
        data.push(0); // dimension registry ID
    }
    write_string("minecraft:overworld", &mut data);
    data.extend([0; 8]); // seed
    if number < 764 {
        data.extend([20, 8, 8, 0, 1]); // limits and flags
    } else {
        data.extend([0, if number == 777 { 0 } else { 255 }]); // optional VarInt in 26.3
    }
    data.extend([0, 0, 0]); // debug, flat, last death absent
    if number >= 763 {
        data.push(0); // portal cooldown
    }
    if number >= 768 {
        data.push(63); // sea level
    }
    if number >= 776 {
        data.push(1); // online mode
    }
    if number >= 766 {
        data.push(1); // enforce secure chat
    }
    Packet::new(id, data)
}

async fn verified_play(
    session: &mut Session<DuplexStream, DuplexStream>,
    client: &mut CryptoStream<DuplexStream>,
    backend: &mut DuplexStream,
) {
    let codec = session.client.codec;
    let number = session.version().unwrap().number();
    let success = verified_login_success(number);
    let join = verified_join_game(number, 1);
    // Paper uses a random signed Java int for every forwarding transaction.
    let transaction_id = -1_204_442_331;
    codec
        .write(backend, &velocity_request(transaction_id))
        .await
        .unwrap();
    session.forward().await.unwrap();
    assert!(validate_velocity_response(
        &receive(backend, codec).await,
        transaction_id,
        b"shared-secret"
    ));
    codec.write(backend, &success).await.unwrap();
    session.forward().await.unwrap();
    assert_verified_login_success(number, &receive(client, codec).await);
    if number >= 764 {
        codec.write(client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(backend, codec).await, Packet::empty(3));
        let finish = Packet::empty(if number < 766 { 2 } else { 3 });
        codec.write(backend, &finish).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(client, codec).await, finish);
        codec.write(client, &finish).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(backend, codec).await, finish);
    }
    codec.write(backend, &join).await.unwrap();
    session.forward().await.unwrap();
    assert_eq!(receive(client, codec).await, join);
    assert!(session.can_switch());
}

#[tokio::test]
async fn encrypted_authenticated_profile_and_velocity_forwarding_survive_switch() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut first) = authenticated_session().await;
        let compression = Packet::new(3, vec![0]);
        Codec::default()
            .write(&mut first, &compression)
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await, compression);
        verified_play(&mut session, &mut client, &mut first).await;
        let (replacement, mut second) = tokio::io::duplex(65536);
        let codec = Codec::default();
        let client_codec = session.client.codec;
        let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
            receive(&mut second, codec).await;
            assert_eq!(receive(&mut second, codec).await, login_start());
            // A replacement still answers unrelated plugins as unsupported.
            let mut unknown = vec![17];
            write_string("mod:hello", &mut unknown);
            codec
                .write(&mut second, &Packet::new(4, unknown))
                .await
                .unwrap();
            assert_eq!(
                receive(&mut second, codec).await,
                Packet::new(2, vec![17, 0])
            );
            codec
                .write(&mut second, &velocity_request(i32::MIN))
                .await
                .unwrap();
            assert!(validate_velocity_response(
                &receive(&mut second, codec).await,
                i32::MIN,
                b"shared-secret"
            ));
            codec.write(&mut second, &login_success()).await.unwrap();
            assert_eq!(receive(&mut second, codec).await, Packet::empty(3));
            assert_eq!(
                receive(&mut client, client_codec).await,
                Packet::empty(0x74)
            );
            client_codec
                .write(&mut client, &Packet::empty(0x0f))
                .await
                .unwrap();
            assert_eq!(
                receive(&mut client, client_codec).await,
                Packet::new(8, vec![0])
            );
        });
        result.unwrap();
        assert_eq!(session.identity().unwrap().uuid, Some([7; 16]));
        assert_eq!(session.authenticated_profile(), Some(&verified_profile()));
        assert!(session.client.io.is_encrypted());
        assert_eq!(session.client.codec.threshold(), Some(0));
        assert_eq!(session.backend().unwrap().codec.threshold(), None);
        codec.write(&mut second, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut client, client_codec).await, Packet::empty(3));
        client_codec
            .write(&mut client, &Packet::empty(3))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(receive(&mut second, codec).await, Packet::empty(3));
        codec
            .write(&mut second, &secure_join_game(2))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_eq!(
            receive(&mut client, client_codec).await,
            secure_join_game(2)
        );
        assert!(session.can_switch());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn bad_secret_or_missing_forwarding_on_replacement_preserves_old_world() {
    timeout(Duration::from_secs(3), async {
        for missing in [false, true] {
            let (mut session, mut client, mut first) = authenticated_session().await;
            verified_play(&mut session, &mut client, &mut first).await;
            let (replacement, mut second) = tokio::io::duplex(65536);
            let codec = Codec::default();
            let (result, ()) = tokio::join!(session.connect_backend(replacement), async {
                receive(&mut second, codec).await;
                receive(&mut second, codec).await;
                if missing {
                    codec.write(&mut second, &login_success()).await.unwrap();
                } else {
                    codec
                        .write(&mut second, &velocity_request(8))
                        .await
                        .unwrap();
                    assert!(!validate_velocity_response(
                        &receive(&mut second, codec).await,
                        8,
                        b"incorrect-secret"
                    ));
                    codec
                        .write(
                            &mut second,
                            &protocol::disconnect(
                                Some(ProtocolVersion::new(774).unwrap()),
                                State::Login,
                                "Unable to verify player details",
                            )
                            .unwrap(),
                        )
                        .await
                        .unwrap();
                }
            });
            assert!(result.is_err());
            assert!(!session.switch_in_progress());
            assert!(session.can_switch());
            let packet = Packet::new(0x7f, vec![22; 100]);
            codec.write(&mut first, &packet).await.unwrap();
            session.forward().await.unwrap();
            assert_eq!(receive(&mut client, codec).await, packet);
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn initial_login_rejects_missing_forwarding_and_changed_authenticated_uuid() {
    for send_forwarding in [false, true] {
        let (mut session, _client, mut backend) = authenticated_session().await;
        if send_forwarding {
            Codec::default()
                .write(&mut backend, &velocity_request(1))
                .await
                .unwrap();
            session.forward().await.unwrap();
            receive(&mut backend, Codec::default()).await;
        }
        let mut success = login_success();
        if send_forwarding {
            success.data[0] ^= 1;
        }
        Codec::default()
            .write(&mut backend, &success)
            .await
            .unwrap();
        assert!(session.forward().await.is_err());
        assert!(session.identity().is_none());
        assert!(session.client.state.settled(State::Login));
    }
}

#[tokio::test]
async fn spoofed_client_forwarding_response_never_reaches_backend() {
    let (mut session, mut client, mut backend) = authenticated_session().await;
    Codec::default()
        .write(&mut backend, &velocity_request(1))
        .await
        .unwrap();
    session.forward().await.unwrap();
    receive(&mut backend, Codec::default()).await;
    Codec::default()
        .write(&mut client, &Packet::new(2, vec![1, 1, 99]))
        .await
        .unwrap();
    assert!(
        session
            .forward()
            .await
            .unwrap_err()
            .to_string()
            .contains("unsolicited")
    );
    assert!(
        timeout(
            Duration::from_millis(20),
            receive(&mut backend, Codec::default())
        )
        .await
        .is_err()
    );
}

#[tokio::test]
async fn initial_secret_rejection_is_encrypted_and_authoritative() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = authenticated_session().await;
        let codec = Codec::default();
        codec
            .write(&mut backend, &velocity_request(1))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert!(!validate_velocity_response(
            &receive(&mut backend, codec).await,
            1,
            b"incorrect-secret"
        ));
        let denied = protocol::disconnect(
            session.version,
            State::Login,
            "Unable to verify player details",
        )
        .unwrap();
        codec.write(&mut backend, &denied).await.unwrap();
        assert_eq!(session.forward().await.unwrap(), SessionEvent::Disconnected);
        assert_eq!(receive(&mut client, codec).await, denied);
        assert!(!session.reset_initial_backend());
        assert!(session.identity().is_none());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn proxy_owned_forwarding_allows_safe_initial_transport_retry() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = authenticated_session().await;
        Codec::default()
            .write(&mut backend, &velocity_request(23))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert!(validate_velocity_response(
            &receive(&mut backend, Codec::default()).await,
            23,
            b"shared-secret"
        ));
        drop(backend);
        assert_eq!(
            session.forward().await.unwrap(),
            SessionEvent::BackendClosed
        );
        assert!(session.reset_initial_backend());
        let (replacement, mut backend) = tokio::io::duplex(65536);
        session.connect_backend(replacement).await.unwrap();
        receive(&mut backend, Codec::default()).await;
        assert_eq!(receive(&mut backend, Codec::default()).await, login_start());
        verified_play(&mut session, &mut client, &mut backend).await;
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn registered_extension_commands_reach_the_proxy_and_never_the_backend() {
    let (mut session, mut client, mut backend) = session().await;
    session.enable_network().unwrap();
    let config = crate::config::Config::from_lua(r#"return {
        listeners={public='127.0.0.1:0'}, backends={lobby='127.0.0.1:1'}, routes={public='lobby'},
        authentication={online_mode=true}, forwarding={mode='velocity', secret_env='TEST_SECRET'},
        extensions={api_version=1, commands={staff={permission='staff.route',run=function() error('permission bypass') end}}}
    }"#, "wire.lua").unwrap();
    let runtime = crate::extensions::Extensions::new(
        &config,
        crate::messaging::Broker::new(Default::default()).unwrap(),
        None,
    )
    .unwrap();
    let grant = rift_permissions::Change::SetNode {
        subject: rift_permissions::SubjectRef::Group("default".into()),
        node: rift_permissions::Node::permission("mod.ban", true).unwrap(),
    };
    runtime
        .permissions()
        .apply(rift_permissions::Actor::Cli, grant)
        .unwrap();
    session.set_extension(
        runtime
            .session(crate::extensions::Context::authenticated(
                1,
                &AuthenticatedProfile {
                    uuid: [7; 16],
                    name: "Player".into(),
                    properties: vec![],
                },
            ))
            .unwrap(),
    );
    play(&mut session, &mut client, &mut backend, Codec::default()).await;
    let mut command = Vec::new();
    write_string("staff game", &mut command);
    Codec::default()
        .write(&mut client, &Packet::new(6, command))
        .await
        .unwrap();
    let SessionEvent::ProxyCommand(command) = session.forward().await.unwrap() else {
        panic!("command reached backend");
    };
    let action = session
        .extension
        .as_ref()
        .unwrap()
        .command(&command)
        .await
        .unwrap();
    assert!(matches!(action, crate::extensions::Action::Message(_)));
    assert!(
        timeout(
            Duration::from_millis(10),
            receive(&mut backend, Codec::default())
        )
        .await
        .is_err()
    );
}

#[tokio::test]
async fn legacy_barrier_drains_old_input_and_keeps_busy_or_banned_cutovers_safe() {
    timeout(Duration::from_secs(3), async {
        for outcome in ["switch", "busy", "ban", "late_keepalive", "partial"] {
            let codec = Codec::default();
            let (mut client, input) = tokio::io::duplex(65536);
            let handshake = Handshake {
                protocol: 47,
                address: "play.test".into(),
                port: 25565,
                next_state: NextState::Login,
            };
            codec.write(&mut client, &handshake.packet()).await.unwrap();
            let mut session = Session::accept(input).await.unwrap();
            let (server, mut old) = tokio::io::duplex(65536);
            session.connect_backend(server).await.unwrap();
            receive(&mut old, codec).await;
            let mut start = Vec::new();
            write_string("Player", &mut start);
            codec
                .write(&mut client, &Packet::new(0, start))
                .await
                .unwrap();
            session.forward().await.unwrap();
            receive(&mut old, codec).await;
            let mut profile = Vec::new();
            write_string("00000000-0000-0000-0000-000000000007", &mut profile);
            write_string("Player", &mut profile);
            let success = Packet::new(2, profile);
            let mut world = 1_i32.to_be_bytes().to_vec();
            world.extend([1, 0, 0, 20]);
            write_string("flat", &mut world);
            world.push(0);
            let join = Packet::new(1, world);
            for packet in [&success, &join] {
                codec.write(&mut old, packet).await.unwrap();
                session.forward().await.unwrap();
                assert_eq!(receive(&mut client, codec).await, *packet);
            }
            let settings = Packet::new(0x15, vec![1, 2, 3]);
            codec.write(&mut client, &settings).await.unwrap();
            session.forward().await.unwrap();
            assert_eq!(receive(&mut old, codec).await, settings);
            let (new_server, mut replacement) = tokio::io::duplex(65536);
            let login = async {
                receive(&mut replacement, codec).await;
                receive(&mut replacement, codec).await;
                codec.write(&mut replacement, &success).await.unwrap();
                codec.write(&mut replacement, &join).await.unwrap();
            };
            let frontend = async {
                let barrier = receive(&mut client, codec).await;
                assert_eq!(barrier.id, 0); // 1.8 keepalive, echoed verbatim.
                codec
                    .write(&mut client, &Packet::new(1, vec![3, b'o', b'l', b'd']))
                    .await
                    .unwrap();
                // A reply to the real old server must survive a busy rollback.
                codec
                    .write(&mut client, &Packet::new(0, vec![42]))
                    .await
                    .unwrap();
                match outcome {
                    "busy" => {
                        for _ in 0..300 {
                            codec.write(&mut old, &Packet::empty(0x7f)).await.unwrap();
                        }
                    }
                    "ban" => {
                        // A ban behind ordinary late traffic is still terminal.
                        codec
                            .write(&mut old, &Packet::new(0, vec![99]))
                            .await
                            .unwrap();
                        codec
                            .write(
                                &mut old,
                                &protocol::disconnect(
                                    Some(ProtocolVersion::new(47).unwrap()),
                                    State::Play,
                                    "banned",
                                )
                                .unwrap(),
                            )
                            .await
                            .unwrap();
                    }
                    "late_keepalive" => {
                        codec
                            .write(&mut old, &Packet::new(0, vec![99]))
                            .await
                            .unwrap();
                    }
                    "partial" => {
                        codec
                            .write(&mut old, &Packet::new(0, vec![98]))
                            .await
                            .unwrap();
                        let frame = codec.encode(&Packet::new(0, vec![99])).unwrap();
                        old.write_all(&frame[..1]).await.unwrap();
                    }
                    _ => {}
                }
                codec.write(&mut client, &barrier).await.unwrap();
            };
            let (result, (), ()) =
                tokio::join!(session.connect_backend(new_server), login, frontend);
            assert_eq!(receive(&mut old, codec).await, Packet::new(0, vec![42]));
            match outcome {
                "switch" | "late_keepalive" => {
                    result.unwrap();
                    assert!(!session.switch_in_progress());
                    assert!(session.can_switch());
                    assert_eq!(receive(&mut replacement, codec).await, settings);
                    // Header, title, then dimension-changing Join Game and Respawn.
                    assert_eq!(receive(&mut client, codec).await.id, 0x47);
                    assert_eq!(receive(&mut client, codec).await.id, 0x45);
                    let joined = receive(&mut client, codec).await;
                    assert_eq!(joined.id, 1);
                    assert_eq!(joined.data[5], 255);
                    assert_eq!(receive(&mut client, codec).await.id, 7);
                    assert!(
                        timeout(Duration::from_millis(1), receive(&mut replacement, codec))
                            .await
                            .is_err(),
                        "stale chat crossed the switch"
                    );
                }
                "busy" => {
                    assert_eq!(result.unwrap_err().kind(), io::ErrorKind::WouldBlock);
                    assert!(!session.switch_in_progress());
                    assert!(session.can_switch());
                    assert!(session.backend().is_some());
                }
                "partial" => {
                    assert_eq!(result.unwrap_err().kind(), io::ErrorKind::WouldBlock);
                    assert!(!session.switch_in_progress());
                    assert!(session.can_switch());
                    assert!(
                        timeout(Duration::from_millis(1), receive(&mut client, codec))
                            .await
                            .is_err(),
                        "old-server packet was forwarded after the barrier"
                    );
                    let frame = codec.encode(&Packet::new(0, vec![99])).unwrap();
                    old.write_all(&frame[1..]).await.unwrap();
                    for value in [98, 99] {
                        let keepalive = Packet::new(0, vec![value]);
                        session.forward().await.unwrap();
                        assert_eq!(receive(&mut client, codec).await, keepalive);
                    }
                    for value in [98, 99] {
                        let keepalive = Packet::new(0, vec![value]);
                        codec.write(&mut client, &keepalive).await.unwrap();
                        session.forward().await.unwrap();
                        assert_eq!(receive(&mut old, codec).await, keepalive);
                    }
                    // The cancelled replacement received neither persistent
                    // settings nor a reply belonging to the old server.
                    assert!(
                        Reader::default()
                            .read(&mut replacement, codec)
                            .await
                            .unwrap()
                            .is_none()
                    );
                }
                "ban" => assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied),
                _ => unreachable!(),
            }
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn legacy_barrier_discards_late_bundles_on_success() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut old) = session().await;
        let version = ProtocolVersion::new(763).unwrap();
        let caps = version.switching().unwrap();
        // Close an existing bundle, but never open the late old-server bundle.
        session.version = Some(version);
        session.handshake.protocol = 763;
        session.client.state = ConnectionState::new(State::Play);
        session.backend.as_mut().unwrap().state = ConnectionState::new(State::Play);
        session.identity = Some(PlayerIdentity {
            name: "Player".into(),
            uuid: Some([7; 16]),
        });
        session.joined = true;
        session.bundle_open = true;
        let mut start = Vec::new();
        write_string("Player", &mut start);
        start.push(1);
        start.extend([7; 16]);
        session.login_start = Some(Packet::new(0, start));
        let mut world = 2_i32.to_be_bytes().to_vec();
        world.extend([0, 1, 255, 1]);
        write_string("minecraft:overworld", &mut world);
        world.extend([10, 0, 0, 0]); // Registry NBT.
        write_string("minecraft:overworld", &mut world);
        write_string("minecraft:overworld", &mut world);
        world.extend([0; 8]);
        world.extend([20, 2, 2, 0, 1, 0, 1, 0, 0]);
        let join = Packet::new(caps.join_game, world);
        let (server, mut replacement) = tokio::io::duplex(65536);
        let codec = Codec::default();
        let peers = async {
            receive(&mut replacement, codec).await;
            receive(&mut replacement, codec).await;
            codec
                .write(&mut replacement, &login_success())
                .await
                .unwrap();
            codec.write(&mut replacement, &join).await.unwrap();
            assert_eq!(receive(&mut client, codec).await, Packet::empty(0));
            let barrier = receive(&mut client, codec).await;
            assert_eq!(barrier.id, 0x23);
            // This late delimiter must never reach the client.
            codec.write(&mut old, &Packet::empty(0)).await.unwrap();
            codec
                .write(&mut client, &Packet::new(0x12, barrier.data))
                .await
                .unwrap();
        };
        let (result, ()) = tokio::join!(session.connect_backend(server), peers);
        result.unwrap();
        assert!(!session.switch_in_progress());
        assert!(session.can_switch());
        assert!(!session.bundle_open);
        for id in [0x65, 0x0e, caps.join_game, 0x41] {
            assert_eq!(receive(&mut client, codec).await.id, id);
        }
    })
    .await
    .unwrap();
}

/// A 1.21.11 Respawn into `world` in game mode `mode`.
fn respawn(world: &str, mode: u8) -> Packet {
    let mut data = vec![2]; // Dimension type registry ID.
    write_string(world, &mut data);
    data.extend([0; 8]); // seed
    data.extend([mode, 255, 0, 0, 0, 0, 63, 1]); // game modes, flags, death, cooldown, sea level, data kept
    Packet::new(0x50, data)
}

#[tokio::test]
async fn relayed_play_packets_keep_the_proxy_dimension_and_game_mode_contexts() {
    timeout(Duration::from_secs(3), async {
        let authority = std::sync::Arc::new(crate::permissions::Authority::memory(
            &crate::config::PermissionsConfig::default(),
        ));
        let player = rift_permissions::Uuid::from_bytes([7; 16]);
        let (mut session, mut client, mut backend) = session().await;
        session.track_permission_contexts(authority.clone());
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        // Join Game arrives before the player is registered with the authority.
        assert_eq!(
            session.world(),
            &protocol::PlayerWorld {
                dimension: Some("minecraft:overworld".into()),
                gamemode: Some(protocol::GameMode::Survival),
            }
        );
        authority.join(player, "Player", "lobby", None);
        assert_eq!(authority.contexts(player).to_string(), "server=lobby");
        session.sync_permission_contexts();
        assert_eq!(
            authority.contexts(player).to_string(),
            "dimension=minecraft:overworld;gamemode=survival;server=lobby"
        );

        async fn relay(
            session: &mut Session<DuplexStream, DuplexStream>,
            client: &mut DuplexStream,
            backend: &mut DuplexStream,
            packet: Packet,
        ) {
            Codec::default().write(backend, &packet).await.unwrap();
            assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
            assert_eq!(receive(client, Codec::default()).await, packet);
        }
        relay(
            &mut session,
            &mut client,
            &mut backend,
            respawn("minecraft:the_nether", 1),
        )
        .await;
        assert_eq!(
            authority.contexts(player).to_string(),
            "dimension=minecraft:the_nether;gamemode=creative;server=lobby"
        );
        relay(
            &mut session,
            &mut client,
            &mut backend,
            Packet::new(0x26, vec![3, 0x40, 0x40, 0, 0]),
        )
        .await; // spectator
        assert_eq!(
            authority.contexts(player).to_string(),
            "dimension=minecraft:the_nether;gamemode=spectator;server=lobby"
        );
        // Unreadable packets with those IDs are relayed and change nothing.
        relay(
            &mut session,
            &mut client,
            &mut backend,
            Packet::new(0x50, vec![1, 2, 3]),
        )
        .await;
        relay(
            &mut session,
            &mut client,
            &mut backend,
            Packet::new(0x26, vec![3, 0x40]),
        )
        .await;
        assert_eq!(
            authority.contexts(player).to_string(),
            "dimension=minecraft:the_nether;gamemode=spectator;server=lobby"
        );
        // A switch restarts from the server; the runtime syncs again after it.
        authority.switch_server(player, "survival", None);
        assert_eq!(authority.contexts(player).to_string(), "server=survival");
        session.sync_permission_contexts();
        assert_eq!(
            authority.contexts(player).to_string(),
            "dimension=minecraft:the_nether;gamemode=spectator;server=survival"
        );
    })
    .await
    .unwrap();
}

/// A Custom Click Action (1.21.9–1.21.11) with an optional NBT payload.
fn custom_click(id: &str, payload: Option<&serde_json::Value>) -> Packet {
    let mut tag = Vec::new();
    match payload {
        Some(payload) => {
            // Reuse the dialog encoder's NBT form: skip its VarInt holder prefix.
            let show = protocol::dialog::show(ProtocolVersion::new(774).unwrap(), payload).unwrap();
            tag.extend_from_slice(&show.data[1..]);
        }
        None => tag.push(0),
    }
    let mut data = Vec::new();
    write_string(id, &mut data);
    protocol::write_varint(tag.len() as i32, &mut data);
    data.extend(tag);
    Packet::new(0x41, data)
}

#[tokio::test]
async fn rift_dialog_clicks_reach_the_owner_and_never_the_backend() {
    timeout(Duration::from_secs(3), async {
        let (mut session, mut client, mut backend) = session().await;
        play(&mut session, &mut client, &mut backend, Codec::default()).await;
        let dialog = std::sync::Arc::new(
            crate::dialog::Dialog::parse(&serde_json::json!({
                "type": "notice",
                "title": "Rules",
                "pause": false,
                "after_action": "none",
                "inputs": [{"type": "boolean", "key": "agree", "label": "I agree"}],
                "action": {"label": "OK", "action": {"type": "dynamic/custom", "id": "ok"}},
            }))
            .unwrap(),
        );
        let owner = crate::dialog::Owner::Plugin("rules".into());
        session
            .show_dialog(dialog.clone(), owner.clone())
            .await
            .unwrap();
        let shown = receive(&mut client, Codec::default()).await;
        assert_eq!(shown.id, 0x8a);
        let id = dialog.wire()["action"]["action"]["id"]
            .as_str()
            .unwrap()
            .to_owned();

        // A click on Rift's dialog becomes an event for its owner.
        let click = custom_click(&id, Some(&serde_json::json!({"agree": true})));
        Codec::default().write(&mut client, &click).await.unwrap();
        let SessionEvent::Dialog(event) = session.forward().await.unwrap() else {
            panic!("expected a dialog click");
        };
        assert_eq!(event.owner, owner);
        assert_eq!(event.response.action, "ok");
        assert_eq!(event.response.values["agree"], true);
        // after_action none keeps the dialog open for more clicks.
        Codec::default().write(&mut client, &click).await.unwrap();
        assert!(matches!(
            session.forward().await.unwrap(),
            SessionEvent::Dialog(_)
        ));

        // Made-up rift: clicks are dropped, never forwarded.
        let forged = custom_click("rift:dialog/999999/0", None);
        Codec::default().write(&mut client, &forged).await.unwrap();
        assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
        // Other namespaces belong to the backend.
        let theirs = custom_click("myserver:vote", None);
        Codec::default().write(&mut client, &theirs).await.unwrap();
        assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
        assert_eq!(receive(&mut backend, Codec::default()).await, theirs);

        // A backend dialog replaces Rift's: later clicks on it are dropped and
        // clearing leaves the backend's dialog alone.
        let backend_dialog = Packet::new(0x8a, vec![1]);
        Codec::default()
            .write(&mut backend, &backend_dialog)
            .await
            .unwrap();
        assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
        assert_eq!(receive(&mut client, Codec::default()).await, backend_dialog);
        Codec::default().write(&mut client, &click).await.unwrap();
        assert_eq!(session.forward().await.unwrap(), SessionEvent::Packet);
        session.clear_dialog().await.unwrap();
        assert!(
            timeout(
                Duration::from_millis(10),
                receive(&mut client, Codec::default())
            )
            .await
            .is_err()
        );

        // Clearing Rift's own dialog sends Clear Dialog once.
        session.show_dialog(dialog, owner).await.unwrap();
        assert_eq!(receive(&mut client, Codec::default()).await.id, 0x8a);
        session.clear_dialog().await.unwrap();
        assert_eq!(
            receive(&mut client, Codec::default()).await,
            Packet::empty(0x89)
        );
        session.clear_dialog().await.unwrap();
        // Nothing of Rift's namespace reached the backend.
        assert!(
            timeout(
                Duration::from_millis(10),
                receive(&mut backend, Codec::default())
            )
            .await
            .is_err()
        );
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn legacy_clients_receive_titles_rendered_for_them() {
    timeout(Duration::from_secs(3), async {
        let codec = Codec::default();
        let (mut client, input) = tokio::io::duplex(65536);
        let handshake = Handshake {
            protocol: 47,
            address: "play.test".into(),
            port: 25565,
            next_state: NextState::Login,
        };
        codec.write(&mut client, &handshake.packet()).await.unwrap();
        let mut session = Session::accept(input).await.unwrap();
        let (server, mut backend) = tokio::io::duplex(65536);
        session.connect_backend(server).await.unwrap();
        receive(&mut backend, codec).await;
        let mut start = Vec::new();
        write_string("Player", &mut start);
        codec
            .write(&mut client, &Packet::new(0, start))
            .await
            .unwrap();
        session.forward().await.unwrap();
        receive(&mut backend, codec).await;
        let mut profile = Vec::new();
        write_string("00000000-0000-0000-0000-000000000007", &mut profile);
        write_string("Player", &mut profile);
        let mut world = 1_i32.to_be_bytes().to_vec();
        world.extend([1, 0, 0, 20]);
        write_string("flat", &mut world);
        world.push(0);
        for packet in [Packet::new(2, profile), Packet::new(1, world)] {
            codec.write(&mut backend, &packet).await.unwrap();
            session.forward().await.unwrap();
            assert_eq!(receive(&mut client, codec).await, packet);
        }
        let title = crate::text::Text::Component(
            serde_json::json!({"text": "Hi", "color": "#ff8800", "shadow_color": 1}),
        );
        session
            .send_title(Some(&title), Some(&"sub".into()), [1, 2, 3])
            .await
            .unwrap();
        let mut times = vec![2];
        times.extend([0, 0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 3]);
        assert_eq!(receive(&mut client, codec).await, Packet::new(0x45, times));
        let mut subtitle = vec![1];
        write_string(r#"{"text":"sub"}"#, &mut subtitle);
        assert_eq!(
            receive(&mut client, codec).await,
            Packet::new(0x45, subtitle)
        );
        // Hex becomes the nearest named colour and the shadow is dropped.
        let mut heading = vec![0];
        write_string(r#"{"color":"gold","text":"Hi"}"#, &mut heading);
        assert_eq!(
            receive(&mut client, codec).await,
            Packet::new(0x45, heading)
        );
    })
    .await
    .unwrap();
}

/// Every protocol before 1.19.3, where online mode used to be refused.
const LEGACY_ONLINE: [i32; 33] = [
    47, 107, 108, 109, 110, 210, 315, 316, 335, 338, 340, 393, 401, 404, 477, 480, 485, 490, 498,
    573, 575, 578, 735, 736, 751, 753, 754, 755, 756, 757, 758, 759, 760,
];

fn velocity_request_for(id: i32, requested: u8) -> Packet {
    let mut data = Vec::new();
    write_varint(id, &mut data);
    write_string(forwarding::CHANNEL, &mut data);
    data.push(requested);
    Packet::new(4, data)
}

/// Check the HMAC and the verified profile; return the forwarding version
/// and whatever follows the profile properties (a 1.19 key).
fn velocity_payload(packet: &Packet, id: i32) -> (i32, Vec<u8>) {
    use hmac::{Hmac, KeyInit, Mac};
    use sha2::Sha256;
    assert_eq!(packet.id, 2);
    let mut data = packet.data.as_slice();
    assert_eq!(read_varint(&mut data).unwrap(), id);
    assert_eq!(data[0], 1);
    data = &data[1..];
    let mut mac = Hmac::<Sha256>::new_from_slice(b"shared-secret").unwrap();
    mac.update(&data[32..]);
    mac.verify_slice(&data[..32]).unwrap();
    data = &data[32..];
    let version = read_varint(&mut data).unwrap();
    assert_eq!(read_string(&mut data, 255).unwrap(), "203.0.113.9");
    assert_eq!(&data[..16], &[7; 16]);
    data = &data[16..];
    assert_eq!(read_string(&mut data, 16).unwrap(), "Player");
    assert_eq!(read_varint(&mut data).unwrap(), 1);
    assert_eq!(read_string(&mut data, 32767).unwrap(), "textures");
    assert_eq!(read_string(&mut data, 32767).unwrap(), "authenticated-skin");
    assert_eq!(data[0], 1);
    data = &data[1..];
    assert_eq!(read_string(&mut data, 32767).unwrap(), "mojang-signature");
    (version, data.to_vec())
}

/// A backend's Login Success for the verified player, as `number` encodes it.
fn backend_login_success(number: i32) -> Packet {
    if number >= 759 {
        return verified_login_success(number);
    }
    let mut data = Vec::new();
    if number < 735 {
        write_string("07070707-0707-0707-0707-070707070707", &mut data);
    } else {
        data.extend([7; 16]);
    }
    write_string("Player", &mut data);
    Packet::new(2, data)
}

fn assert_bungeecord_handshake(handshake: &Handshake, number: i32, mode: ForwardingMode) {
    assert_eq!(handshake.protocol, number);
    let parts: Vec<&str> = handshake.address.split('\0').collect();
    assert_eq!(
        parts[..3],
        [
            "play.test",
            "203.0.113.9",
            "07070707070707070707070707070707"
        ]
    );
    let mut expected = vec![serde_json::json!({
        "name": "textures", "value": "authenticated-skin", "signature": "mojang-signature",
    })];
    if mode == ForwardingMode::BungeeGuard {
        expected.push(serde_json::json!({
            "name": "bungeeguard-token", "value": "guard-token", "signature": "",
        }));
    }
    let properties: serde_json::Value = serde_json::from_str(parts[3]).unwrap();
    assert_eq!(properties, serde_json::Value::Array(expected));
}

#[tokio::test]
async fn online_login_below_1_19_3_with_every_forwarding_mode() {
    for number in LEGACY_ONLINE {
        for mode in [
            ForwardingMode::Velocity,
            ForwardingMode::BungeeCord,
            ForwardingMode::BungeeGuard,
        ] {
            if number < mode.minimum_protocol() {
                continue;
            }
            timeout(Duration::from_secs(5), async {
                let (mut session, mut client, mut backend, handshake) =
                    authenticated_session_with(number, mode, None).await;
                let codec = Codec::default();
                if mode == ForwardingMode::Velocity {
                    // Paper asks for the newest version it knows; before 1.19.3
                    // and without a chat key the answer is version 1.
                    codec
                        .write(&mut backend, &velocity_request_for(-5, 4))
                        .await
                        .unwrap();
                    session.forward().await.unwrap();
                    assert_eq!(
                        velocity_payload(&receive(&mut backend, codec).await, -5),
                        (1, Vec::new())
                    );
                } else {
                    assert_bungeecord_handshake(&handshake, number, mode);
                }
                codec
                    .write(&mut backend, &backend_login_success(number))
                    .await
                    .unwrap();
                session.forward().await.unwrap();
                let success = receive(&mut client, codec).await;
                if number >= 759 {
                    assert_verified_login_success(number, &success);
                } else {
                    assert_eq!(success, backend_login_success(number));
                }
                assert_eq!(session.identity().unwrap().uuid, Some([7; 16]));
                assert!(session.client.io.is_encrypted());
            })
            .await
            .unwrap_or_else(|_| panic!("online login {number} with {mode:?} timed out"));
        }
    }
}

#[tokio::test]
async fn signed_1_19_logins_forward_the_chat_key() {
    let signer = aws_lc_rs::rsa::KeyPair::generate(aws_lc_rs::rsa::KeySize::Rsa2048).unwrap();
    for number in [759, 760] {
        for mode in [ForwardingMode::Velocity, ForwardingMode::BungeeGuard] {
            timeout(Duration::from_secs(5), async {
                // The helper checks that Login Start carries the key (and on
                // 1.19.1+ the Mojang UUID) to the backend.
                let (mut session, mut client, mut backend, handshake) =
                    authenticated_session_with(number, mode, Some(&signer)).await;
                let codec = Codec::default();
                if mode == ForwardingMode::Velocity {
                    codec
                        .write(&mut backend, &velocity_request_for(9, 3))
                        .await
                        .unwrap();
                    session.forward().await.unwrap();
                    let (version, tail) = velocity_payload(&receive(&mut backend, codec).await, 9);
                    // The key exactly as the client sent it in Login Start.
                    let mut key = Vec::new();
                    session.profile_key.as_ref().unwrap().write(&mut key);
                    assert_eq!(&key[8..10], &[0xa6, 0x02]); // a 294-byte X.509 key
                    if number == 760 {
                        key.push(1);
                        key.extend([7; 16]);
                    }
                    assert_eq!((version, tail), (number - 757, key));
                } else {
                    assert_bungeecord_handshake(&handshake, number, mode);
                }
                codec
                    .write(&mut backend, &backend_login_success(number))
                    .await
                    .unwrap();
                session.forward().await.unwrap();
                assert_verified_login_success(number, &receive(&mut client, codec).await);
            })
            .await
            .unwrap_or_else(|_| panic!("signed login {number} with {mode:?} timed out"));
        }
    }
}

#[tokio::test]
async fn unsigned_chat_withholds_the_1_19_login_key_from_backends() {
    let signer = aws_lc_rs::rsa::KeyPair::generate(aws_lc_rs::rsa::KeySize::Rsa2048).unwrap();
    for number in [759, 760] {
        for mode in [ForwardingMode::Velocity, ForwardingMode::BungeeGuard] {
            timeout(Duration::from_secs(5), async {
                // The client logs in with its key, and Rift checks it as ever.
                let (mut session, mut client, handshake, key) =
                    authenticated_client_with(number, mode, Some(&signer), false).await;
                assert_eq!(session.profile_key, key);
                assert!(key.is_some());
                session.enable_network().unwrap();
                let (server, mut backend) = tokio::io::duplex(65536);
                session.connect_backend(server).await.unwrap();
                let codec = Codec::default();
                let received = forwarded_handshake(&receive(&mut backend, codec).await);
                // The backend's Login Start names the player and no key.
                assert_eq!(
                    receive(&mut backend, codec).await,
                    client_login_start(number, [7; 16], None)
                );
                if mode == ForwardingMode::Velocity {
                    assert_eq!(received, handshake);
                    // Paper asks for the keyed versions; without a key the
                    // answer is version 1, as for a player who has none.
                    codec
                        .write(&mut backend, &velocity_request_for(9, 3))
                        .await
                        .unwrap();
                    session.forward().await.unwrap();
                    assert_eq!(
                        velocity_payload(&receive(&mut backend, codec).await, 9),
                        (1, Vec::new())
                    );
                } else {
                    assert_bungeecord_handshake(&received, number, mode);
                }
                codec
                    .write(&mut backend, &backend_login_success(number))
                    .await
                    .unwrap();
                session.forward().await.unwrap();
                assert_verified_login_success(number, &receive(&mut client, codec).await);
            })
            .await
            .unwrap_or_else(|_| panic!("unsigned login {number} with {mode:?} timed out"));
        }
    }
}

#[tokio::test]
async fn unsigned_chat_strips_the_key_from_an_offline_1_19_login_start() {
    let key = protocol::ProfileKey {
        expiry: 1_800_000_000_000,
        public_key: vec![1, 2, 3],
        signature: vec![4, 5],
    };
    for number in [759, 760] {
        for signed_chat in [true, false] {
            // Login Start read before a backend is chosen, and after.
            for early in [true, false] {
                let (mut client, input) = tokio::io::duplex(65536);
                let handshake = Handshake {
                    protocol: number,
                    address: "play.test".into(),
                    port: 25565,
                    next_state: NextState::Login,
                };
                let codec = Codec::default();
                codec.write(&mut client, &handshake.packet()).await.unwrap();
                let start = client_login_start(number, [9; 16], Some(&key));
                codec.write(&mut client, &start).await.unwrap();
                let mut session = Session::accept(input).await.unwrap();
                session.set_signed_chat(signed_chat);
                if early {
                    session.read_login_start().await.unwrap();
                }
                let (server, mut backend) = tokio::io::duplex(65536);
                session.connect_backend(server).await.unwrap();
                assert_eq!(receive(&mut backend, codec).await, handshake.packet());
                if !early {
                    session.forward().await.unwrap();
                }
                assert_eq!(
                    receive(&mut backend, codec).await,
                    if signed_chat {
                        start
                    } else {
                        client_login_start(number, [9; 16], None)
                    },
                    "protocol {number} signed_chat {signed_chat} early {early}"
                );
            }
        }
    }
}

#[tokio::test]
async fn bungeecord_backend_that_ignores_forwarding_is_named() {
    timeout(Duration::from_secs(5), async {
        let (mut session, _client, mut backend, _) =
            authenticated_session_with(47, ForwardingMode::BungeeCord, None).await;
        // A backend without settings.bungeecord derives an offline UUID.
        let mut data = Vec::new();
        write_string("8c2b2a8e-4a0e-3d7c-9a59-0c3f3f6f3d43", &mut data);
        write_string("Player", &mut data);
        Codec::default()
            .write(&mut backend, &Packet::new(2, data))
            .await
            .unwrap();
        let error = session.forward().await.unwrap_err().to_string();
        assert!(error.contains("spigot.yml"), "{error}");
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn velocity_forwarding_refuses_backends_before_1_13() {
    // Login plugin messages arrived in 1.13. The backend's version decides:
    // an older client is fine when translation puts it on a newer backend.
    for number in [47, 340] {
        let (mut session, _client, _, _) =
            authenticated_client(number, ForwardingMode::Velocity, None).await;
        let (server, _backend) = tokio::io::duplex(4096);
        let error = session.connect_backend(server).await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Unsupported);
        assert!(error.to_string().contains("1.13"), "{error}");
    }
}

#[tokio::test]
async fn a_translated_backend_gets_velocity_forwarding_in_its_own_protocol() {
    timeout(Duration::from_secs(10), async {
        let (mut session, mut client, _, _) =
            authenticated_client(772, ForwardingMode::Velocity, None).await;
        let (server, mut backend) = tokio::io::duplex(65536);
        session
            .connect_backend_as(server, Some(ProtocolVersion::new(771).unwrap()))
            .await
            .unwrap();
        let codec = Codec::default();
        let handshake = Handshake::decode(&receive(&mut backend, codec).await).unwrap();
        assert_eq!(handshake.protocol, 771);
        assert_eq!(
            receive(&mut backend, codec).await,
            client_login_start(771, [7; 16], None)
        );
        codec
            .write(&mut backend, &velocity_request_for(-5, 4))
            .await
            .unwrap();
        // The answer comes from the connection itself: the session, and so
        // the client, never see the request.
        let answer = tokio::select! {
            answer = receive(&mut backend, codec) => answer,
            _ = async { loop { session.forward().await.unwrap(); } } => unreachable!(),
        };
        assert_eq!(velocity_payload(&answer, -5), (4, Vec::new()));
        codec
            .write(&mut backend, &backend_login_success(771))
            .await
            .unwrap();
        session.forward().await.unwrap();
        assert_verified_login_success(772, &receive(&mut client, codec).await);
        assert_eq!(session.identity().unwrap().uuid, Some([7; 16]));
    })
    .await
    .unwrap();
}
