use super::*;
use crate::messaging::{BrokerConfig, stream::StreamConfig};
use bytes::Bytes;
use rustls::pki_types::PrivateKeyDer;

fn identity() -> Identity {
    Identity {
        name: "plugin".into(),
        token: "test-only-long-random-token".into(),
        publish: vec!["game.>".into(), "_INBOX.>".into()],
        subscribe: vec!["game.>".into(), "_INBOX.>".into()],
        control: false,
        players: false,
    }
}
fn configs() -> (quinn::ServerConfig, quinn::ClientConfig) {
    let cert = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let server = server_config_from_der(
        vec![cert.cert.der().clone()],
        PrivateKeyDer::Pkcs8(cert.signing_key.serialize_der().into()),
    )
    .unwrap();
    let client = client_config_from_der(vec![cert.cert.der().clone()]).unwrap();
    (server, client)
}
async fn fixture(streams: HashMap<String, Stream>) -> (Server, Client, Broker) {
    let (server_tls, client_tls) = configs();
    let broker = Broker::new(BrokerConfig::default()).unwrap();
    let auth = AuthConfig {
        identities: vec![identity()],
        ..Default::default()
    };
    let server = Server::bind_with_streams(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        broker.clone(),
        auth,
        streams,
    )
    .unwrap();
    let client = Client::connect(
        server.local_addr().unwrap(),
        "localhost",
        client_tls,
        &identity().token,
    )
    .await
    .unwrap();
    (server, client, broker)
}

#[test]
fn wildcard_permissions_require_containment_not_overlap() {
    assert!(covers("game.>", "game.region.*"));
    assert!(!covers("game.region.*", "game.>"));
    assert!(!covers("game.*", "game.>"));
    assert!(!covers("game.>", "game"));
    assert!(covers(">", "game.>"));
    assert!(!covers("game.private", "game.*"));
    assert!(overlaps("*.control.>", "rift.control.>"));
    let mut peer = identity();
    peer.publish = vec![">".into()];
    peer.subscribe = vec![">".into()];
    assert!(peer.can_subscribe(">").is_err());
    assert!(peer.can_subscribe("rift.*").is_err());
    assert!(peer.can_subscribe("rift.control").is_err());
    assert!(peer.can_subscribe("game.>").is_ok());
    assert!(peer.can_subscribe("rift.server.*").is_err());
    assert!(peer.can_subscribe("rift.server.state").is_err());
    assert!(peer.can_publish("rift.server.state", None).is_ok());
    assert!(peer.can_publish("rift.control", None).is_err());
    assert!(peer.can_publish("rift.control.reload", None).is_err());
    assert!(peer.can_publish("rift.events.player", None).is_err());
    assert!(
        peer.can_publish("game.request", Some("rift.control.reload"))
            .is_err()
    );
    peer.control = true;
    assert!(peer.can_subscribe(">").is_ok());
    assert!(peer.can_publish("rift.control.reload", None).is_ok());
    assert!(peer.can_publish("rift.events.player", None).is_err());
}

#[test]
fn the_network_api_needs_only_a_grant_and_only_control_may_answer_it() {
    let mut peer = identity();
    peer.publish = vec!["rift.network.*".into()];
    peer.subscribe = vec![">".into()];
    // No flag: `connect` scopes itself to the caller's own players.
    assert!(peer.can_publish("rift.network.connect", None).is_ok());
    assert!(peer.can_publish("rift.players.transfer", None).is_err());
    for pattern in [
        "rift.network.connect",
        "rift.network.*",
        "rift.network.>",
        "rift.*.connect",
        "rift.network",
    ] {
        assert!(peer.can_subscribe(pattern).is_err(), "{pattern}");
    }
    peer.control = true;
    assert!(peer.can_subscribe("rift.network.*").is_ok());
}

#[test]
fn the_player_api_needs_its_own_grant_and_only_control_may_answer_it() {
    let mut peer = identity();
    peer.publish = vec![
        "rift.players.*".into(),
        "rift.control.*".into(),
        "_INBOX.>".into(),
    ];
    peer.subscribe = vec![">".into()];
    // A publish grant alone is not enough, as for `rift.control`.
    assert!(peer.can_publish("rift.players.kick", None).is_err());
    peer.players = true;
    assert!(
        peer.can_publish("rift.players.kick", Some("_INBOX.a"))
            .is_ok()
    );
    assert!(
        peer.can_publish("rift.players.kick", Some("game.x"))
            .is_err()
    );
    // `players` is not `control`.
    assert!(peer.can_publish("rift.control.stop", None).is_err());
    // Receiving player requests would expose every caller's actions and
    // let the subscriber answer in Rift's place.
    for pattern in [
        "rift.players.kick",
        "rift.players.*",
        "rift.players.>",
        "rift.*.kick",
        "rift.players",
    ] {
        assert!(peer.can_subscribe(pattern).is_err(), "{pattern}");
    }
    peer.control = true;
    assert!(peer.can_subscribe("rift.players.*").is_ok());
    peer.players = false;
    assert!(peer.can_publish("rift.players.kick", None).is_err());
}

#[test]
fn only_the_proxy_publishes_permission_updates_or_reads_requests() {
    let mut peer = identity();
    peer.publish = vec!["rift.perms.>".into()];
    peer.subscribe = vec!["rift.perms.>".into()];
    for subject in [
        "rift.perms.update",
        "rift.perms.update.0123456789abcdef0123456789abcdef",
        "rift.perms.update.resync",
        "rift.perms.changes",
    ] {
        assert!(peer.can_publish(subject, None).is_err(), "{subject}");
    }
    assert!(peer.can_publish("rift.perms.hello", None).is_ok());
    assert!(peer.can_subscribe("rift.perms.update.>").is_ok());
    assert!(peer.can_subscribe("rift.perms.update").is_ok());
    for pattern in [
        "rift.perms.>",
        "rift.perms.*",
        "rift.perms.subject.*",
        "rift.perms.hello",
    ] {
        assert!(peer.can_subscribe(pattern).is_err(), "{pattern}");
    }
    peer.control = true;
    assert!(peer.can_subscribe("rift.perms.>").is_ok());
    assert!(peer.can_publish("rift.perms.update", None).is_err());
}

#[tokio::test]
async fn remote_messages_name_their_principal() {
    let (_server, client, broker) = fixture(HashMap::new()).await;
    let mut local = broker.subscribe("game.sender", None).unwrap();
    client
        .publish("game.sender", Bytes::from_static(b"remote"))
        .await
        .unwrap();
    let message = timeout(Duration::from_secs(2), local.recv())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(message.sender.as_deref(), Some("plugin"));
    broker
        .publish("game.sender", Bytes::from_static(b"local"))
        .unwrap();
    let message = local.recv().await.unwrap();
    assert_eq!(message.sender, None);
}

#[tokio::test]
async fn real_quic_pubsub_pipeline_and_cancellation() {
    let (server, client, _broker) = fixture(HashMap::new()).await;
    let mut sub = client.subscribe("game.position.*", None).await.unwrap();
    // Cancelling a read while no frame is present does not corrupt framing.
    assert!(timeout(Duration::from_millis(5), sub.recv()).await.is_err());
    let mut publisher = client.publisher().await.unwrap();
    for index in 0..200u32 {
        publisher
            .publish(
                "game.position.42",
                None,
                Bytes::copy_from_slice(&index.to_be_bytes()),
            )
            .await
            .unwrap();
    }
    publisher.flush().await.unwrap();
    for index in 0..200u32 {
        let message = timeout(Duration::from_secs(2), sub.recv())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(&*message.subject, "game.position.42");
        assert_eq!(message.payload, index.to_be_bytes().as_slice());
    }
    client.close();
    server.shutdown().await;
}

#[tokio::test]
async fn real_quic_request_reply_and_queue_groups() {
    let (server, client, _broker) = fixture(HashMap::new()).await;
    let mut worker = client
        .subscribe("game.echo", Some("workers"))
        .await
        .unwrap();
    let response_client = client.clone();
    let task = tokio::spawn(async move {
        let request = worker.recv().await.unwrap();
        response_client
            .publish(request.reply.as_deref().unwrap(), request.payload)
            .await
            .unwrap();
    });
    let reply = client
        .request(
            "game.echo",
            Bytes::from_static(b"hello"),
            Duration::from_secs(2),
        )
        .await
        .unwrap();
    assert_eq!(reply.payload, b"hello".as_slice());
    task.await.unwrap();
    server.shutdown().await;
}

#[tokio::test]
async fn authentication_and_server_certificate_are_verified() {
    let (server_tls, client_tls) = configs();
    let broker = Broker::new(BrokerConfig::default()).unwrap();
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        broker,
        AuthConfig {
            identities: vec![identity()],
            ..Default::default()
        },
    )
    .unwrap();
    let addr = server.local_addr().unwrap();
    assert!(
        Client::connect(addr, "localhost", client_tls.clone(), "incorrect-token")
            .await
            .is_err()
    );
    assert!(
        Client::connect(
            addr,
            "wrong-host.example",
            client_tls.clone(),
            &identity().token
        )
        .await
        .is_err()
    );
    let (_, untrusted_tls) = configs();
    assert!(
        Client::connect(addr, "localhost", untrusted_tls, &identity().token)
            .await
            .is_err()
    );
    let client = Client::connect(addr, "localhost", client_tls, &identity().token)
        .await
        .unwrap();
    assert!(client.subscribe(">", None).await.is_err());
    assert!(client.subscribe("game.*.>", None).await.is_ok());
    assert!(
        client
            .publish("rift.control.reload", Bytes::new())
            .await
            .is_err()
    );
    server.shutdown().await;
}

#[tokio::test]
async fn malformed_frames_are_rejected_without_killing_other_streams() {
    let (server, client, _broker) = fixture(HashMap::new()).await;
    for malformed in [
        vec![0, 0, 0, 0],
        ((MAX_FRAME_BYTES + 1) as u32).to_be_bytes().to_vec(),
        vec![0, 0, 0, 1, 255],
        vec![0, 0, 0, 3, SUBSCRIBE, 0, 30],
        // An unknown subscription scope.
        vec![
            0, 0, 0, 12, SUBSCRIBE, 0, 6, b'g', b'a', b'm', b'e', b'.', b'x', 0, 0, 7,
        ],
    ] {
        let (mut send, mut recv) = client.connection().open_bi().await.unwrap();
        send.write_all(&malformed).await.unwrap();
        let mut frame = timeout(
            Duration::from_secs(2),
            FrameReader::default().read(&mut recv),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(take_u8(&mut frame).unwrap(), ERROR);
    }
    let mut sub = client.subscribe("game.health", None).await.unwrap();
    client
        .publish("game.health", Bytes::from_static(b"alive"))
        .await
        .unwrap();
    assert_eq!(sub.recv().await.unwrap().payload, b"alive".as_slice());
    server.shutdown().await;
}

#[tokio::test]
async fn retained_consumer_replays_and_acknowledges_over_quic() {
    let stream = Stream::memory(StreamConfig {
        subjects: vec!["game.>".into()],
        ..Default::default()
    })
    .unwrap();
    let (server, client, _) = fixture(HashMap::from([("events".into(), stream)])).await;
    let first = client
        .stream_publish("events", "game.score", None, Bytes::from_static(b"one"))
        .await
        .unwrap();
    let second = client
        .stream_publish("events", "game.score", None, Bytes::from_static(b"two"))
        .await
        .unwrap();
    assert_eq!(second.sequence, first.sequence + 1);
    client
        .consumer(
            "events",
            "scoreboard",
            ConsumerConfig {
                filter_subject: "game.score".into(),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    let records = client.fetch("events", "scoreboard", 10).await.unwrap();
    assert_eq!(records.len(), 2);
    assert_eq!(records[0].record.message.payload, b"one".as_slice());
    for record in records {
        client
            .ack("events", "scoreboard", record.record.sequence)
            .await
            .unwrap();
    }
    assert!(
        client
            .fetch("events", "scoreboard", 10)
            .await
            .unwrap()
            .is_empty()
    );
    assert!(
        client
            .consumer("events", "forbidden", ConsumerConfig::default())
            .await
            .is_err()
    );
    server.shutdown().await;
}

#[tokio::test]
async fn dropping_server_closes_existing_connections() {
    let (server, client, _) = fixture(HashMap::new()).await;
    drop(server);
    timeout(Duration::from_secs(2), client.connection().closed())
        .await
        .unwrap();
}

#[tokio::test]
async fn dropped_clients_do_not_leave_a_publisher_reference_cycle() {
    let (_server, client, _) = fixture(HashMap::new()).await;
    client.publish("game.cycle", Bytes::new()).await.unwrap();
    // The connection closes only when the last reference to the client drops.
    let connection = client.connection();
    drop(client);
    timeout(Duration::from_secs(2), connection.closed())
        .await
        .unwrap();
}

#[tokio::test]
async fn dropping_remote_subscription_unregisters_the_broker_subscription() {
    let (server, client, broker) = fixture(HashMap::new()).await;
    let baseline = broker.subscription_count();
    let sub = client.subscribe("game.lifecycle", None).await.unwrap();
    assert_eq!(broker.subscription_count(), baseline + 1);
    drop(sub);
    timeout(Duration::from_secs(2), async {
        while broker.subscription_count() != baseline {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    server.shutdown().await;
}

#[tokio::test]
async fn maximum_payload_round_trips_and_oversized_publish_fails_locally() {
    let (server, client, _) = fixture(HashMap::new()).await;
    let mut subscription = client.subscribe("game.large", None).await.unwrap();
    let payload = Bytes::from((0..MAX_PAYLOAD_BYTES).map(|i| i as u8).collect::<Vec<_>>());
    client.publish("game.large", payload.clone()).await.unwrap();
    let received = timeout(Duration::from_secs(5), subscription.recv())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(received.payload, payload);
    assert!(
        client
            .publish("game.large", Bytes::from(vec![0; MAX_PAYLOAD_BYTES + 1]))
            .await
            .is_err()
    );
    client
        .publish("game.large", Bytes::from_static(b"still usable"))
        .await
        .unwrap();
    assert_eq!(
        subscription.recv().await.unwrap().payload,
        b"still usable".as_slice()
    );
    server.shutdown().await;
}

#[tokio::test]
async fn remote_consumer_names_are_isolated_by_authenticated_identity() {
    let (server_tls, client_tls) = configs();
    let mut second_identity = identity();
    second_identity.name = "other_plugin".into();
    second_identity.token = "second-test-token".into();
    let stream = Stream::memory(StreamConfig {
        subjects: vec!["game.>".into()],
        ..Default::default()
    })
    .unwrap();
    let server = Server::bind_with_streams(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity(), second_identity.clone()],
            ..Default::default()
        },
        HashMap::from([("events".into(), stream)]),
    )
    .unwrap();
    let first = Client::connect(
        server.local_addr().unwrap(),
        "localhost",
        client_tls.clone(),
        &identity().token,
    )
    .await
    .unwrap();
    let second = Client::connect(
        server.local_addr().unwrap(),
        "localhost",
        client_tls,
        &second_identity.token,
    )
    .await
    .unwrap();
    let record = first
        .stream_publish("events", "game.score", None, Bytes::from_static(b"one"))
        .await
        .unwrap();
    let config = ConsumerConfig {
        filter_subject: "game.score".into(),
        ..Default::default()
    };
    first
        .consumer("events", "worker", config.clone())
        .await
        .unwrap();
    assert_eq!(first.fetch("events", "worker", 1).await.unwrap().len(), 1);
    assert!(second.fetch("events", "worker", 1).await.is_err());
    assert!(
        second
            .ack("events", "worker", record.sequence)
            .await
            .is_err()
    );
    first
        .ack("events", "worker", record.sequence)
        .await
        .unwrap();
    second.consumer("events", "worker", config).await.unwrap();
    assert_eq!(second.fetch("events", "worker", 1).await.unwrap().len(), 1);
    assert!(first.fetch("events", "worker", 1).await.unwrap().is_empty());
    server.shutdown().await;
}

#[tokio::test]
async fn one_identity_cannot_fill_a_stream_and_can_delete_its_own_consumers() {
    let (server_tls, client_tls) = configs();
    let mut second_identity = identity();
    second_identity.name = "other_plugin".into();
    second_identity.token = "second-test-token".into();
    let stream = Stream::memory(StreamConfig {
        subjects: vec!["game.>".into()],
        max_consumers: 8,
        ..Default::default()
    })
    .unwrap();
    // A consumer stored under the name used before scopes existed.
    let legacy = identity().legacy_consumer_name("old").unwrap();
    stream
        .consumer(
            &legacy,
            ConsumerConfig {
                filter_subject: "game.>".into(),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    let server = Server::bind_with_streams(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity(), second_identity.clone()],
            ..Default::default()
        },
        HashMap::from([("events".into(), stream.clone())]),
    )
    .unwrap();
    let address = server.local_addr().unwrap();
    let first = Client::connect(address, "localhost", client_tls.clone(), &identity().token)
        .await
        .unwrap();
    let second = Client::connect(address, "localhost", client_tls, &second_identity.token)
        .await
        .unwrap();
    let config = || ConsumerConfig {
        filter_subject: "game.>".into(),
        ..Default::default()
    };
    // A quarter of eight: two consumers each.
    first.consumer("events", "one", config()).await.unwrap();
    first.consumer("events", "two", config()).await.unwrap();
    assert!(first.consumer("events", "three", config()).await.is_err());
    first.consumer("events", "one", config()).await.unwrap();
    // The existing consumer keeps working without counting as a new one.
    first.consumer("events", "old", config()).await.unwrap();
    first.fetch("events", "old", 1).await.unwrap();
    // Another identity is unaffected and cannot delete the first's consumers.
    second.consumer("events", "one", config()).await.unwrap();
    assert!(second.delete_consumer("events", "two").await.is_err());
    first.delete_consumer("events", "two").await.unwrap();
    assert!(first.fetch("events", "two", 1).await.is_err());
    first.consumer("events", "three", config()).await.unwrap();
    first.delete_consumer("events", "old").await.unwrap();
    assert!(stream.get_consumer(&legacy).await.is_err());
    server.shutdown().await;
}

#[tokio::test]
async fn plugin_connections_are_capped_per_identity_and_never_crowd_out_nodes() {
    let (server_tls, client_tls) = configs();
    let other = Identity {
        name: "other".into(),
        token: "other-test-only-long-random-token".into(),
        ..identity()
    };
    let node = Identity {
        name: "node.node1".into(),
        token: "node-test-only-long-random-token".into(),
        publish: vec![],
        subscribe: vec![],
        control: false,
        players: false,
    };
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity(), other.clone(), node.clone()],
            max_connections: 2,
            max_connections_per_identity: 1,
            ..Default::default()
        },
    )
    .unwrap();
    let addr = server.local_addr().unwrap();
    let connect = |token: String| {
        let client_tls = client_tls.clone();
        async move { Client::connect(addr, "localhost", client_tls, &token).await }
    };
    let first = connect(identity().token).await.unwrap();
    let error = connect(identity().token).await.err().unwrap();
    assert!(
        error
            .to_string()
            .contains("too many connections for this identity"),
        "{error}"
    );
    let _other = connect(other.token.clone()).await.unwrap();
    // Both plugin slots are taken; a node agent still connects.
    let _node = connect(node.token.clone()).await.unwrap();
    drop(first);
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while connect(identity().token).await.is_err() {
        assert!(tokio::time::Instant::now() < deadline, "slot not released");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    server.shutdown().await;
}

#[tokio::test]
async fn connections_are_capped_per_address() {
    let (server_tls, client_tls) = configs();
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity()],
            max_connections_per_address: 2,
            ..Default::default()
        },
    )
    .unwrap();
    let addr = server.local_addr().unwrap();
    let token = identity().token;
    let connect = || Client::connect(addr, "localhost", client_tls.clone(), &token);
    let _first = connect().await.unwrap();
    let _second = connect().await.unwrap();
    assert!(connect().await.is_err());
    server.shutdown().await;
}

#[test]
fn ipv6_hosts_are_counted_per_64() {
    let key = |ip: &str| address_key(ip.parse().unwrap());
    assert_eq!(key("2001:db8:1:2:aaaa::1"), key("2001:db8:1:2:bbbb::2"));
    assert_ne!(key("2001:db8:1:2::1"), key("2001:db8:1:3::1"));
    assert_eq!(key("::ffff:192.0.2.7"), key("192.0.2.7"));
    assert_ne!(key("192.0.2.7"), key("192.0.2.8"));
}

#[test]
fn pem_helpers_preserve_certificate_chains_and_report_file_errors() {
    struct Directory(std::path::PathBuf);
    impl Drop for Directory {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let mut random = [0u8; 8];
    aws_lc_rs::rand::fill(&mut random).unwrap();
    let directory = Directory(
        std::env::temp_dir().join(format!("rift-quic-pem-{:016x}", u64::from_be_bytes(random))),
    );
    std::fs::create_dir(&directory.0).unwrap();
    let certificate = directory.0.join("chain.pem");
    let private_key = directory.0.join("key.pem");
    let first = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let second = rcgen::generate_simple_self_signed(vec!["other.localhost".into()]).unwrap();
    std::fs::write(
        &certificate,
        format!("{}{}", first.cert.pem(), second.cert.pem()),
    )
    .unwrap();
    std::fs::write(&private_key, first.signing_key.serialize_pem()).unwrap();
    assert_eq!(
        read_certificates(&certificate).unwrap(),
        vec![first.cert.der().clone(), second.cert.der().clone()]
    );
    assert!(tls_server_config(&certificate, &private_key).is_ok());
    assert!(tls_client_config(&certificate).is_ok());
    assert_eq!(
        read_certificates(&directory.0.join("missing.pem"))
            .unwrap_err()
            .kind(),
        io::ErrorKind::NotFound
    );
    std::fs::write(&private_key, "").unwrap();
    let error = tls_server_config(&certificate, &private_key).err().unwrap();
    assert_eq!(error.kind(), io::ErrorKind::InvalidData);
    assert!(error.to_string().contains("private key PEM"));
    std::fs::write(
        &certificate,
        "-----BEGIN CERTIFICATE-----\n!!!\n-----END CERTIFICATE-----\n",
    )
    .unwrap();
    assert_eq!(
        read_certificates(&certificate).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    std::fs::write(&certificate, "").unwrap();
    assert_eq!(
        read_certificates(&certificate).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
}

/// The first datagram the server sends to a new peer is a stateless Retry,
/// so a spoofed Initial never reaches connection admission or holds a slot.
#[tokio::test]
async fn unvalidated_peers_get_a_retry_before_any_handshake() {
    use std::sync::Mutex;
    use tokio::net::UdpSocket;

    let (server_tls, client_tls) = configs();
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity()],
            ..Default::default()
        },
    )
    .unwrap();
    // Relay client <-> server and record the long-header packet type of every
    // server datagram (QUIC v1, RFC 9000 17.2: 0 Initial, 2 Handshake, 3 Retry).
    let relay = Arc::new(UdpSocket::bind("127.0.0.1:0").await.unwrap());
    let upstream = Arc::new(UdpSocket::bind("127.0.0.1:0").await.unwrap());
    upstream
        .connect(server.local_addr().unwrap())
        .await
        .unwrap();
    let peer = Arc::new(Mutex::new(None));
    let types = Arc::new(Mutex::new(Vec::new()));
    let forward = {
        let (relay, upstream, peer) = (relay.clone(), upstream.clone(), peer.clone());
        tokio::spawn(async move {
            let mut buffer = vec![0; 65536];
            loop {
                let (length, from) = relay.recv_from(&mut buffer).await.unwrap();
                *peer.lock().unwrap() = Some(from);
                let _ = upstream.send(&buffer[..length]).await;
            }
        })
    };
    let backward = {
        let (relay, upstream, peer, types) = (relay.clone(), upstream, peer, types.clone());
        tokio::spawn(async move {
            let mut buffer = vec![0; 65536];
            loop {
                let length = upstream.recv(&mut buffer).await.unwrap();
                if buffer[0] & 0x80 != 0 && buffer[1..5] == [0, 0, 0, 1] {
                    types.lock().unwrap().push((buffer[0] >> 4) & 0x03);
                }
                let to = peer.lock().unwrap().unwrap();
                let _ = relay.send_to(&buffer[..length], to).await;
            }
        })
    };
    let client = Client::connect(
        relay.local_addr().unwrap(),
        "localhost",
        client_tls,
        &identity().token,
    )
    .await
    .unwrap();
    let types = types.lock().unwrap().clone();
    assert_eq!(types.first(), Some(&3), "server packet types: {types:?}");
    // A client that resends its first Initial before the Retry arrives gets
    // one Retry per tokenless Initial; once it echoes the token, none.
    let handshake = types.iter().position(|&kind| kind == 0);
    assert!(
        handshake.is_some(),
        "the handshake continues after the Retry: {types:?}"
    );
    assert!(
        !types[handshake.unwrap()..].contains(&3),
        "no Retry after the handshake starts: {types:?}"
    );
    drop(client);
    forward.abort();
    backward.abort();
    server.shutdown().await;
}

/// An instance login authenticates by its token alone, with the grants of
/// its registration; removing the instance closes its open connection and
/// refuses the token from then on.
#[tokio::test]
async fn instance_logins_authenticate_and_revocation_closes_their_sessions() {
    use crate::{config::InstanceMessaging, instance_login::Logins};
    let (server_tls, client_tls) = configs();
    let broker = Broker::default();
    let logins = Arc::new(Logins::with_key([5; 32]));
    logins.register(
        "lobby-3",
        1,
        Some("lobby"),
        InstanceMessaging {
            publish: vec!["game.>".into(), "_INBOX.>".into()],
            subscribe: vec!["game.>".into(), "_INBOX.>".into()],
        },
    );
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        broker.clone(),
        AuthConfig {
            identities: vec![identity()],
            dynamic: Some(Dynamic(logins.clone())),
            ..Default::default()
        },
    )
    .unwrap();
    let address = server.local_addr().unwrap();
    let token = logins.token("lobby-3", 1);
    let client = Client::connect(address, "localhost", client_tls.clone(), &token)
        .await
        .unwrap();
    let mut local = broker.subscribe("game.hello", None).unwrap();
    client
        .publish("game.hello", Bytes::from_static(b"hi"))
        .await
        .unwrap();
    let message = local.recv().await.unwrap();
    assert_eq!(message.sender.as_deref(), Some("server.lobby-3"));
    // Grants are the registration's: control subjects stay refused.
    assert!(
        client
            .publish("rift.control.stop", Bytes::from_static(b"{}"))
            .await
            .is_err()
    );
    // A token for another generation is refused, as is a configured
    // principal's token being mistaken for one.
    assert!(
        Client::connect(
            address,
            "localhost",
            client_tls.clone(),
            &logins.token("lobby-3", 2)
        )
        .await
        .is_err()
    );
    logins.unregister("lobby-3");
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while client
        .publish("game.hello", Bytes::from_static(b"again"))
        .await
        .is_ok()
    {
        assert!(
            std::time::Instant::now() < deadline,
            "the session stayed open"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(
        Client::connect(address, "localhost", client_tls.clone(), &token)
            .await
            .is_err()
    );
    // Configured principals are unaffected.
    Client::connect(address, "localhost", client_tls, &identity().token)
        .await
        .unwrap();
    server.shutdown().await;
}

/// A reload swaps node logins while the server runs: an added node logs in,
/// an unchanged one keeps its session, and a removed node or one with a new
/// token loses its session at once.
#[tokio::test]
async fn node_logins_change_while_the_server_runs() {
    let (server_tls, client_tls) = configs();
    let node = |name: &str, token: &str| Identity {
        name: format!("node.{name}"),
        token: token.into(),
        publish: vec![format!("rift.node.{name}.state")],
        subscribe: vec![format!("rift.node.{name}.cmd")],
        control: false,
        players: false,
    };
    let logins = NodeLogins::default();
    logins
        .replace(vec![node("a", "node-a-test-only-long-random-token")])
        .unwrap();
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity()],
            nodes: logins.clone(),
            ..Default::default()
        },
    )
    .unwrap();
    let address = server.local_addr().unwrap();
    let connect = |token: &str| {
        let (client_tls, token) = (client_tls.clone(), token.to_owned());
        async move { Client::connect(address, "localhost", client_tls, &token).await }
    };
    let a = connect("node-a-test-only-long-random-token").await.unwrap();
    assert!(connect("node-b-test-only-long-random-token").await.is_err());

    // A node login may not repeat a configured principal's token or name
    // something other than a node.
    assert!(logins.check(&[node("b", &identity().token)]).is_err());
    let mut plugin = node("b", "node-b-test-only-long-random-token");
    plugin.name = "plugin2".into();
    assert!(logins.check(&[plugin]).is_err());

    // Adding b leaves a's session alone.
    let revoked = logins
        .replace(vec![
            node("a", "node-a-test-only-long-random-token"),
            node("b", "node-b-test-only-long-random-token"),
        ])
        .unwrap();
    assert!(revoked.is_empty());
    let b = connect("node-b-test-only-long-random-token").await.unwrap();
    let mut a_commands = a.subscribe("rift.node.a.cmd", None).await.unwrap();

    // Removing a and changing b's token closes both sessions.
    let revoked = logins
        .replace(vec![node("b", "node-b-second-test-only-long-token")])
        .unwrap();
    assert_eq!(revoked, ["node.a", "node.b"]);
    tokio::time::timeout(Duration::from_secs(5), a_commands.recv())
        .await
        .expect("a's session should close")
        .unwrap_err();
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while b.subscribe("rift.node.b.cmd", None).await.is_ok() {
        assert!(
            std::time::Instant::now() < deadline,
            "b's session stayed open"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(connect("node-a-test-only-long-random-token").await.is_err());
    assert!(connect("node-b-test-only-long-random-token").await.is_err());
    connect("node-b-second-test-only-long-token").await.unwrap();
    connect(&identity().token).await.unwrap();
    server.shutdown().await;
}

/// What a cluster sees of node sessions: every one that opens and closes,
/// and closing one that a newer session on another peer replaced.
#[tokio::test]
async fn node_sessions_are_observed_and_closed_when_replaced_elsewhere() {
    #[derive(Default)]
    struct Seen(std::sync::Mutex<Vec<(String, u64, bool)>>);
    impl NodeSessionObserver for Seen {
        fn opened(&self, name: &str, session: u64) {
            self.0
                .lock()
                .unwrap()
                .push((name.to_owned(), session, true));
        }
        fn closed(&self, name: &str, session: u64) {
            self.0
                .lock()
                .unwrap()
                .push((name.to_owned(), session, false));
        }
    }
    let (server_tls, client_tls) = configs();
    let logins = NodeLogins::default();
    logins
        .replace(vec![Identity {
            name: "node.a".into(),
            token: "node-a-test-only-long-random-token".into(),
            publish: vec!["rift.node.a.state".into()],
            subscribe: vec!["rift.node.a.cmd".into()],
            control: false,
            players: false,
        }])
        .unwrap();
    let seen = Arc::new(Seen::default());
    logins.set_observer(seen.clone());
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        Broker::default(),
        AuthConfig {
            identities: vec![identity()],
            nodes: logins.clone(),
            ..Default::default()
        },
    )
    .unwrap();
    let agent = Client::connect(
        server.local_addr().unwrap(),
        "localhost",
        client_tls,
        "node-a-test-only-long-random-token",
    )
    .await
    .unwrap();
    let session = {
        let seen = seen.0.lock().unwrap();
        assert_eq!(seen.len(), 1, "{:?}", *seen);
        assert_eq!((seen[0].0.as_str(), seen[0].2), ("node.a", true));
        seen[0].1
    };
    // Another session id is not this one: nothing happens.
    logins.close_replaced("node.a", session + 1000);
    agent.subscribe("rift.node.a.cmd", None).await.unwrap();
    logins.close_replaced("node.a", session);
    let closed = tokio::time::timeout(Duration::from_secs(5), agent.connection().closed())
        .await
        .expect("the replaced session should close");
    match closed {
        quinn::ConnectionError::ApplicationClosed(close) => {
            assert_eq!(
                &close.reason[..],
                b"replaced by a newer session of this node"
            );
        }
        other => panic!("unexpected close: {other}"),
    }
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while !seen
        .0
        .lock()
        .unwrap()
        .iter()
        .any(|(_, id, opened)| *id == session && !opened)
    {
        assert!(std::time::Instant::now() < deadline, "close not observed");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    server.shutdown().await;
}

#[tokio::test]
async fn failover_clients_move_to_the_next_address_and_subscribe_again() {
    let (server_tls, client_tls) = configs();
    let broker = Broker::new(BrokerConfig::default()).unwrap();
    let auth = || AuthConfig {
        identities: vec![identity()],
        ..Default::default()
    };
    let bind = |tls| Server::bind("127.0.0.1:0".parse().unwrap(), tls, broker.clone(), auth());
    let first = bind(server_tls.clone()).unwrap();
    let second = bind(server_tls).unwrap();
    let addresses = [
        ServerAddress::new(first.local_addr().unwrap(), "localhost"),
        ServerAddress::new(second.local_addr().unwrap(), "localhost"),
    ];
    let client = Client::connect_any(&addresses, client_tls, &identity().token)
        .await
        .unwrap();
    assert_eq!(client.remote_address(), addresses[0].address);
    // The scope byte travels; on one broker both scopes hear everything.
    let mut subscription = client
        .subscribe_scoped("game.failover", None, SubscriptionScope::Local)
        .await
        .unwrap();
    broker
        .publish("game.failover", Bytes::from_static(b"one"))
        .unwrap();
    let message = timeout(Duration::from_secs(5), subscription.recv())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(message.payload, "one");

    first.shutdown().await;
    let receiving =
        tokio::spawn(async move { subscription.recv().await.map(|message| message.payload) });
    let deadline = std::time::Instant::now() + Duration::from_secs(20);
    while !receiving.is_finished() {
        assert!(
            std::time::Instant::now() < deadline,
            "the subscription did not come back"
        );
        broker
            .publish("game.failover", Bytes::from_static(b"two"))
            .unwrap();
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert_eq!(receiving.await.unwrap().unwrap(), "two");
    assert_eq!(client.remote_address(), addresses[1].address);
    let mut local = broker.subscribe("game.after", None).unwrap();
    client.publish("game.after", Bytes::new()).await.unwrap();
    assert_eq!(
        local.recv().await.unwrap().sender.as_deref(),
        Some("plugin")
    );
    second.shutdown().await;
}

#[tokio::test]
async fn failover_clients_fail_only_when_no_address_accepts() {
    let (server_tls, client_tls) = configs();
    let broker = Broker::new(BrokerConfig::default()).unwrap();
    let server = Server::bind(
        "127.0.0.1:0".parse().unwrap(),
        server_tls,
        broker,
        AuthConfig {
            identities: vec![identity()],
            ..Default::default()
        },
    )
    .unwrap();
    // Nothing listens on the first address: a socket that is bound and dropped.
    let unused = std::net::UdpSocket::bind("127.0.0.1:0").unwrap();
    let dead = unused.local_addr().unwrap();
    drop(unused);
    let mut client_tls = client_tls;
    let mut transport = quinn::TransportConfig::default();
    transport.max_idle_timeout(Some(Duration::from_millis(500).try_into().unwrap()));
    transport.keep_alive_interval(Some(Duration::from_millis(100)));
    client_tls.transport_config(Arc::new(transport));
    let client = Client::connect_any(
        &[
            ServerAddress::new(dead, "localhost"),
            ServerAddress::new(server.local_addr().unwrap(), "localhost"),
        ],
        client_tls.clone(),
        &identity().token,
    )
    .await
    .unwrap();
    assert_eq!(client.remote_address(), server.local_addr().unwrap());
    assert!(
        Client::connect_any(&[], client_tls.clone(), &identity().token)
            .await
            .is_err()
    );
    assert!(
        Client::connect_any(
            &[ServerAddress::new(dead, "localhost")],
            client_tls,
            &identity().token
        )
        .await
        .is_err()
    );
    server.shutdown().await;
}
