//! The client socket belongs to a session. Backends are replaceable attachments,
//! with their own framing, compression and protocol phases.
use crate::protocol::{
    self, Codec, ConnectionState, Direction, Handshake, NextState, Packet, PacketKind,
    PlayerIdentity, ProtocolVersion, Reader, State, read_varint, write_varint,
};
use crate::{
    auth::{AuthenticatedProfile, Authenticator, CryptoStream},
    forwarding::{self, Forwarding, LoginPlugins},
};
use rift_translation::Translator;
use std::{
    collections::VecDeque,
    future::{Future, poll_fn},
    io,
    net::IpAddr,
    pin::Pin,
    sync::Arc,
    task::Poll,
};
use tokio::io::{AsyncRead, AsyncWrite, AsyncWriteExt};

mod menus;

pub struct Connection<S> {
    pub io: S,
    pub state: ConnectionState,
    pub codec: Codec,
    reader: Reader,
    received: VecDeque<Packet>,
    pending: Option<PendingWrite>,
    login_plugins: LoginPlugins,
    bungeecord_registered: bool,
    /// Converts between the client's protocol and a backend's own. With one,
    /// this connection looks like a backend that speaks the client's
    /// protocol: `state`, `received` and every packet the session reads or
    /// queues are in the client's protocol, and only `codec` and the socket
    /// carry the backend's.
    translation: Option<Translation>,
    /// The frame of the packet `next` last read, for passing it on unchanged.
    raw: Option<RawFrame>,
    /// Frames written between the session's own, whole: a translator's
    /// answers to the backend, and packets Rift sends on its own.
    replies: Vec<u8>,
    replies_offset: usize,
    /// Inventory requests to a backend up to 1.16.5 whose rejection may
    /// still come: each rejection is taken out of the stream, before any
    /// translator, and acknowledged here. A switch starts a new connection
    /// without any.
    awaiting_rejection: Option<Rejections>,
}

/// How long Rift looks for the rejection of its last inventory request: long
/// after the request counts as lost, a backend that never rejects costs no
/// more lookups. A rejection later than this reaches the client, which
/// acknowledges one for its own inventory by itself.
const REJECTION_WAIT: std::time::Duration = std::time::Duration::from_secs(30);

/// The inventory requests whose rejection may still come.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Rejections {
    /// The backend's protocol.
    protocol: i32,
    /// Requests sent and not yet rejected.
    outstanding: u32,
    /// When the last request went out, for [`REJECTION_WAIT`].
    last: std::time::Instant,
}

struct Translation {
    translator: Translator,
    /// The backend's own protocol.
    version: ProtocolVersion,
    /// Velocity forwarding is answered here, in the backend's protocol: the
    /// request is a login plugin message, which a client older than 1.13 has
    /// no packet for, and it is never the client's to answer anyway.
    forwarding: Option<Forwarding>,
    /// Translated backend packets not yet handed to the session. Frames the
    /// translator answers the backend with on its own, such as configuration
    /// acknowledgements an older client never sends, go to the connection's
    /// `replies`.
    translated: VecDeque<Packet>,
}

/// A frame as read, valid for any connection with the same compression threshold.
struct RawFrame {
    frame: Vec<u8>,
    threshold: Option<usize>,
}

struct PendingWrite {
    frame: Vec<u8>,
    offset: usize,
    kind: PacketKind,
}

enum ConnectionEvent {
    Read(Option<Packet>),
    Written(PacketKind),
}

impl<S> Connection<S> {
    fn new(io: S, state: State) -> Self {
        Self {
            io,
            state: ConnectionState::new(state),
            codec: Codec::default(),
            reader: Reader::default(),
            received: VecDeque::new(),
            pending: None,
            login_plugins: LoginPlugins::default(),
            bungeecord_registered: false,
            translation: None,
            raw: None,
            replies: Vec::new(),
            replies_offset: 0,
            awaiting_rejection: None,
        }
    }

    /// An inventory request in `protocol` went out: its rejection is
    /// expected, after those of earlier requests.
    fn expect_rejection(&mut self, protocol: i32) {
        let outstanding = self
            .awaiting_rejection
            .filter(|rejections| rejections.protocol == protocol)
            .map_or(0, |rejections| rejections.outstanding);
        self.awaiting_rejection = Some(Rejections {
            protocol,
            outstanding: outstanding.saturating_add(1),
            last: std::time::Instant::now(),
        });
    }

    /// Whether `packet` is the rejection of an outstanding inventory
    /// request, which it then consumes. Stops looking once none is
    /// outstanding or the last one was sent [`REJECTION_WAIT`] ago.
    fn take_rejection(&mut self, packet: &Packet) -> Option<i32> {
        let rejections = self.awaiting_rejection.as_mut()?;
        if rejections.last.elapsed() >= REJECTION_WAIT {
            self.awaiting_rejection = None;
            return None;
        }
        if !protocol::menu::is_rejection(rejections.protocol, packet) {
            return None;
        }
        let protocol = rejections.protocol;
        rejections.outstanding -= 1;
        if rejections.outstanding == 0 {
            self.awaiting_rejection = None;
        }
        Some(protocol)
    }

    /// The protocol the peer speaks: the backend's own when translated.
    fn protocol(&self, client: ProtocolVersion) -> i32 {
        self.translation
            .as_ref()
            .map_or(client, |translation| translation.version)
            .number()
    }

    /// Send `packet`, in the session's protocol, between the session's own
    /// frames; a translated backend gets it translated.
    fn inject(&mut self, packet: &Packet) -> io::Result<()> {
        let frames = self.encode(packet)?;
        self.replies.extend(frames);
        Ok(())
    }

    /// Send `packet`, already in the peer's own protocol, past any
    /// translator.
    fn inject_raw(&mut self, packet: &Packet) -> io::Result<()> {
        let frame = self.codec.encode(packet)?;
        self.replies.extend(frame);
        Ok(())
    }

    /// The frames that carry `packet` to this connection's peer. A translated
    /// backend may need several packets or none, and its answers for the
    /// client join the translated packets waiting to be read.
    fn encode(&mut self, packet: &Packet) -> io::Result<Vec<u8>> {
        let Some(translation) = &mut self.translation else {
            return self.codec.encode(packet);
        };
        let mut out = rift_translation::Output::default();
        translation
            .translator
            .serverbound(translated(packet.clone()), &mut out)?;
        translation
            .translated
            .extend(out.client.into_iter().map(|sent| untranslated(sent.packet)));
        let mut frames = Vec::new();
        for sent in out.backend {
            frames.extend(self.codec.encode(&untranslated(sent.packet))?);
        }
        Ok(frames)
    }

    /// Run a packet read from a translated backend through its translator.
    fn translate_received(&mut self, packet: Packet) -> io::Result<()> {
        let translation = self.translation.as_mut().unwrap();
        if translation.translator.backend_phase() == rift_translation::State::Login {
            match translation
                .version
                .kind(State::Login, Direction::Clientbound, packet.id)
            {
                // The backend compresses from its own Set Compression on,
                // whatever the session later does with the translated packet.
                PacketKind::SetCompression => self
                    .codec
                    .set_compression(read_varint(&mut packet.data.as_slice())?),
                PacketKind::LoginPluginRequest if forwarding::velocity_request(&packet) => {
                    let response = self
                        .login_plugins
                        .request(&packet, translation.forwarding.as_ref())?
                        .ok_or_else(|| protocol::invalid("unanswered Velocity forwarding"))?;
                    self.replies.extend(self.codec.encode(&response)?);
                    return Ok(());
                }
                _ => {}
            }
        }
        let mut out = rift_translation::Output::default();
        translation
            .translator
            .clientbound(translated(packet), &mut out)?;
        translation
            .translated
            .extend(out.client.into_iter().map(|sent| untranslated(sent.packet)));
        for sent in out.backend {
            self.replies
                .extend(self.codec.encode(&untranslated(sent.packet))?);
        }
        Ok(())
    }
}

fn translated(packet: Packet) -> rift_translation::Packet {
    rift_translation::Packet::new(packet.id, packet.data)
}

fn untranslated(packet: rift_translation::Packet) -> Packet {
    Packet::new(packet.id, packet.data)
}

impl<S: AsyncRead + AsyncWrite + Unpin> Connection<S> {
    fn queue(
        &mut self,
        version: ProtocolVersion,
        direction: Direction,
        packet: &Packet,
    ) -> io::Result<PacketKind> {
        self.queue_forwarded(version, direction, packet, None)
    }

    /// Queue `packet`, reusing `raw` when it is the unchanged frame `packet`
    /// was read from and this connection compresses with the same threshold.
    /// This skips recompression, which is the costliest step of forwarding.
    fn queue_forwarded(
        &mut self,
        version: ProtocolVersion,
        direction: Direction,
        packet: &Packet,
        raw: Option<RawFrame>,
    ) -> io::Result<PacketKind> {
        debug_assert!(self.pending.is_none());
        let mut state = self.state.clone();
        let kind = state.observe(version, direction, packet)?;
        let frame = match raw {
            Some(raw) if raw.threshold == self.codec.threshold() && self.translation.is_none() => {
                let mut frame = Vec::with_capacity(raw.frame.len() + 3);
                write_varint(raw.frame.len() as i32, &mut frame);
                frame.extend_from_slice(&raw.frame);
                frame
            }
            _ => self.encode(packet)?,
        };
        self.pending = Some(PendingWrite {
            frame,
            offset: 0,
            kind,
        });
        self.state = state;
        Ok(kind)
    }

    // Poll writes and reads on the same socket without holding one direction
    // hostage to the other's backpressure. Each endpoint buffers one write.
    async fn next(&mut self, read: bool) -> io::Result<ConnectionEvent> {
        poll_fn(|cx| {
            // The translator's own answers go out whole, between session
            // frames: never inside one that is partly written.
            let session_frame_started = self.pending.as_ref().is_some_and(|p| p.offset > 0);
            if !session_frame_started && let Poll::Ready(Err(error)) = self.poll_replies(cx) {
                return Poll::Ready(Err(error));
            }
            let replies_started = self.replies_offset > 0;
            if let Some(pending) = &mut self.pending
                && !replies_started
            {
                while pending.offset < pending.frame.len() {
                    match Pin::new(&mut self.io).poll_write(cx, &pending.frame[pending.offset..]) {
                        Poll::Ready(Ok(0)) => {
                            return Poll::Ready(Err(io::ErrorKind::WriteZero.into()));
                        }
                        Poll::Ready(Ok(size)) => pending.offset += size,
                        Poll::Ready(Err(error)) => return Poll::Ready(Err(error)),
                        Poll::Pending => break,
                    }
                }
                if pending.offset == pending.frame.len() {
                    let kind = self.pending.take().unwrap().kind;
                    return Poll::Ready(Ok(ConnectionEvent::Written(kind)));
                }
            }
            // Control changes become visible to incoming packets only after
            // their frame is delivered, including compression and phase changes.
            if read
                && self
                    .pending
                    .as_ref()
                    .is_none_or(|pending| pending.kind == PacketKind::Unknown)
            {
                if let Some(packet) = self.received.pop_front() {
                    self.raw = None;
                    return Poll::Ready(Ok(ConnectionEvent::Read(Some(packet))));
                }
                return self.poll_fresh(cx).map_ok(ConnectionEvent::Read);
            }
            Poll::Pending
        })
        .await
    }

    /// Write the translator's own answers as far as the socket accepts them.
    fn poll_replies(&mut self, cx: &mut std::task::Context<'_>) -> Poll<io::Result<()>> {
        while self.replies_offset < self.replies.len() {
            let rest = &self.replies[self.replies_offset..];
            match Pin::new(&mut self.io).poll_write(cx, rest) {
                Poll::Ready(Ok(0)) => return Poll::Ready(Err(io::ErrorKind::WriteZero.into())),
                Poll::Ready(Ok(size)) => self.replies_offset += size,
                Poll::Ready(Err(error)) => return Poll::Ready(Err(error)),
                Poll::Pending => return Poll::Pending,
            }
        }
        self.replies.clear();
        self.replies_offset = 0;
        Poll::Ready(Ok(()))
    }

    /// The next packet from the socket, skipping `received`: translated when
    /// the backend speaks another protocol, which can take several frames or
    /// yield several packets from one.
    fn poll_fresh(&mut self, cx: &mut std::task::Context<'_>) -> Poll<io::Result<Option<Packet>>> {
        loop {
            if let Some(translation) = &mut self.translation
                && let Some(packet) = translation.translated.pop_front()
            {
                self.raw = None;
                return Poll::Ready(Ok(Some(packet)));
            }
            let read = self
                .reader
                .read_frame(&mut self.io, protocol::MAX_FRAME_SIZE);
            let frame = match std::pin::pin!(read).poll(cx) {
                Poll::Pending => return Poll::Pending,
                Poll::Ready(Err(error)) => return Poll::Ready(Err(error)),
                Poll::Ready(Ok(None)) => return Poll::Ready(Ok(None)),
                Poll::Ready(Ok(Some(frame))) => frame,
            };
            let packet = self.codec.decode(&frame)?;
            if let Some(protocol) = self.take_rejection(&packet) {
                let acknowledgement = protocol::menu::acknowledgement(protocol)?;
                self.inject_raw(&acknowledgement)?;
                // Until it is acknowledged the backend ignores every click.
                if self
                    .pending
                    .as_ref()
                    .is_none_or(|pending| pending.offset == 0)
                    && let Poll::Ready(Err(error)) = self.poll_replies(cx)
                {
                    return Poll::Ready(Err(error));
                }
                continue;
            }
            if self.translation.is_some() {
                self.translate_received(packet)?;
                // Answers leave promptly unless a session frame is under way.
                if self
                    .pending
                    .as_ref()
                    .is_none_or(|pending| pending.offset == 0)
                    && let Poll::Ready(Err(error)) = self.poll_replies(cx)
                {
                    return Poll::Ready(Err(error));
                }
                continue;
            }
            self.raw = Some(RawFrame {
                frame,
                threshold: self.codec.threshold(),
            });
            return Poll::Ready(Ok(Some(packet)));
        }
    }

    /// Read the next packet from the socket itself, leaving `received` alone.
    async fn read_fresh(&mut self) -> io::Result<Option<Packet>> {
        poll_fn(|cx| self.poll_fresh(cx)).await
    }

    /// Whether a packet is partly read or translated packets are waiting.
    fn has_unread(&self) -> bool {
        self.reader.has_partial_frame()
            || self
                .translation
                .as_ref()
                .is_some_and(|translation| !translation.translated.is_empty())
    }

    /// Write `packet` at once, with any answers the translator still owes.
    /// Not safe to cancel: for exchanges that close the connection on error.
    async fn write(&mut self, packet: &Packet) -> io::Result<()> {
        debug_assert!(self.pending.is_none());
        poll_fn(|cx| self.poll_replies(cx)).await?;
        let frames = self.encode(packet)?;
        self.io.write_all(&frames).await
    }

    async fn flush_pending(&mut self) -> io::Result<()> {
        if self.pending.is_some() {
            self.next(false).await?;
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SessionEvent {
    Packet,
    ClientClosed,
    BackendClosed,
    BackendFailed,
    /// The backend kicked a player in play on a network session. The client
    /// has not seen the kick yet: switch the player elsewhere, or
    /// [`Session::deliver_kick`]. The text is the backend's reason.
    BackendKicked(crate::text::Text),
    ProxyCommand(String),
    /// A Command Suggestions Request for a proxy command's arguments; answer
    /// it with [`Session::answer_suggestions`].
    Suggestions(SuggestionRequest),
    BungeeCord(crate::bungeecord::Request),
    /// A click on a plugin action of the dialog Rift showed.
    Dialog(DialogClick),
    /// A reported click on a menu Rift showed, for whoever showed it. The
    /// ends of menus wait in [`Session::take_menu_events`].
    Menu(crate::menu::Delivery),
    /// A chat message or backend command the session holds back for the
    /// `chat` hook. Answer with [`Session::release_chat`] or
    /// [`Session::drop_chat`] before forwarding again; a held packet nobody
    /// answered is dropped.
    Chat(HeldChat),
    Disconnected,
}

/// What a held chat packet says; the packet itself stays with the session.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HeldChat {
    pub kind: crate::extensions::ChatKind,
    /// The message, or the command line without the leading slash.
    pub text: String,
}

/// A serverbound chat packet waiting for the `chat` hook's answer.
struct HeldPacket {
    packet: Packet,
    raw: Option<RawFrame>,
    /// What the backend must still receive if the packet is dropped.
    acknowledgement: Option<Packet>,
    /// The backend verifies this packet and counts it in the player's
    /// signature chain: dropping it breaks the chain.
    chained: bool,
}

/// A click on a plugin action of a dialog Rift showed, for its owner.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DialogClick {
    pub owner: crate::dialog::Owner,
    pub response: crate::dialog::Response,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SuggestionRequest {
    pub id: i32,
    /// The client's full input, including any leading slash.
    pub text: String,
}

/// Characters vanilla allows in a Client Information locale.
const MAX_LOCALE: usize = 16;

/// Suggestion requests answered per session and second. Clients send one per
/// keystroke; extra requests get an empty answer without running Lua.
const SUGGESTIONS_PER_SECOND: u32 = 10;

/// Bytes of Rift's own packets (menus) that may wait for a client before
/// Rift stops reading it: each undone click queues slots for the client,
/// and one that does not read must not make them pile up.
const MAX_QUEUED_REPLIES: usize = 256 * 1024;

#[derive(Default)]
struct SuggestionBudget {
    window: Option<std::time::Instant>,
    used: u32,
}

impl SuggestionBudget {
    fn allow(&mut self) -> bool {
        let now = std::time::Instant::now();
        if self
            .window
            .is_none_or(|start| now.duration_since(start) >= std::time::Duration::from_secs(1))
        {
            self.window = Some(now);
            self.used = 0;
        }
        self.used += 1;
        self.used <= SUGGESTIONS_PER_SECOND
    }
}

pub struct Session<C, B> {
    pub client: Connection<CryptoStream<C>>,
    backend: Option<Connection<B>>,
    pub handshake: Handshake,
    pub extension: Option<crate::extensions::ExtensionSession>,
    /// The authority behind the proxy's own `/perms` and `/rp`, once enabled.
    permission_commands: Option<std::sync::Arc<crate::permissions::Authority>>,
    /// The authority whose `dimension` and `gamemode` contexts follow `world`.
    permission_contexts: Option<std::sync::Arc<crate::permissions::Authority>>,
    /// The dimension and game mode the backend last told the client.
    world: protocol::PlayerWorld,
    version: Option<ProtocolVersion>,
    login_start: Option<Packet>,
    identity: Option<PlayerIdentity>,
    authenticated_profile: Option<AuthenticatedProfile>,
    /// The chat key a 1.19–1.19.2 client logged in with.
    profile_key: Option<protocol::ProfileKey>,
    /// `authentication.signed_chat`: when false, no backend learns the
    /// player's chat key (1.19–1.19.2) or chat session (1.19.3+).
    signed_chat: bool,
    /// Whether a client that arrived with the transfer intent reaches its
    /// backends with the login intent: on a cluster peer, whose arrivals
    /// with the transfer intent may be players another peer handed over.
    transfers_as_logins: bool,
    forwarding: Option<Forwarding>,
    network: bool,
    bungeecord: bool,
    /// The player is in a world Rift can switch away from: its Join Game
    /// passed `validate_join`.
    joined: bool,
    /// The client got a Join Game and no reconfiguration since, whether or
    /// not Rift could switch away from that world: the player is playing,
    /// and screens such as menus and dialogs can be shown.
    in_world: bool,
    pending_join_valid: bool,
    switch_in_progress: bool,
    backend_error: Option<io::Error>,
    client_information: Option<Packet>,
    /// The language the client last reported in Client Information.
    locale: Option<String>,
    client_brand: Option<Packet>,
    bundle_open: bool,
    initial_retry_safe: bool,
    client_eof: bool,
    read_chunk_size: usize,
    legacy_state: protocol::LegacyState,
    tab_list: protocol::TabList,
    boss_bars: protocol::BossBars,
    /// The dialog Rift showed and who receives its clicks, while it may
    /// still be open: a backend dialog, a clear or a reconfiguration ends it.
    dialog: Option<(std::sync::Arc<crate::dialog::Dialog>, crate::dialog::Owner)>,
    /// The menu Rift shows, the backend's open container and the inventory
    /// request; see [`menus`].
    menus: menus::Menus,
    suggestions: SuggestionBudget,
    /// The chat packet reported as [`SessionEvent::Chat`], until its owner
    /// releases or drops it.
    held_chat: Option<HeldPacket>,
    /// A signed chat packet was withheld from a backend that verifies the
    /// player's chat: it rejects whatever the player signs next. Cleared by
    /// the next backend, which is attached without the signing material.
    chat_chain_broken: bool,
    /// The backend Disconnect reported as [`SessionEvent::BackendKicked`],
    /// with its reason, until it is delivered or the player moves on.
    held_kick: Option<(Packet, crate::text::Text)>,
}

impl<C: AsyncRead + AsyncWrite + Unpin, B: AsyncRead + AsyncWrite + Unpin> Session<C, B> {
    pub async fn accept(mut client: C) -> io::Result<Self> {
        let body = Reader::default()
            .read_frame(&mut client, 2048)
            .await?
            .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, "missing handshake"))?;
        let handshake = Handshake::decode(&Packet::from_body(&body)?)?;
        let mut client = Connection::new(CryptoStream::new(client), State::Handshake);
        client.state.accept_handshake(&handshake)?;
        Ok(Self {
            client,
            version: ProtocolVersion::new(handshake.protocol).ok(),
            backend: None,
            extension: None,
            permission_commands: None,
            permission_contexts: None,
            world: protocol::PlayerWorld::default(),
            handshake,
            login_start: None,
            identity: None,
            authenticated_profile: None,
            profile_key: None,
            signed_chat: true,
            transfers_as_logins: false,
            forwarding: None,
            network: false,
            bungeecord: false,
            joined: false,
            in_world: false,
            pending_join_valid: false,
            switch_in_progress: false,
            backend_error: None,
            client_information: None,
            locale: None,
            client_brand: None,
            bundle_open: false,
            initial_retry_safe: true,
            client_eof: false,
            read_chunk_size: 32 * 1024,
            legacy_state: protocol::LegacyState::default(),
            tab_list: protocol::TabList::default(),
            boss_bars: protocol::BossBars::default(),
            dialog: None,
            menus: menus::Menus::default(),
            suggestions: SuggestionBudget::default(),
            held_chat: None,
            chat_chain_broken: false,
            held_kick: None,
        })
    }

    /// Tune socket read granularity without changing the packet size limits.
    pub fn set_read_chunk_size(&mut self, size: usize) {
        self.read_chunk_size = size;
        self.client.reader.set_read_chunk_size(size);
        if let Some(backend) = &mut self.backend {
            backend.reader.set_read_chunk_size(size);
        }
    }

    pub fn set_extension(&mut self, extension: crate::extensions::ExtensionSession) {
        self.extension = Some(extension);
    }

    /// Answer `/perms` and `/rp` on the proxy (network sessions only). An
    /// extension or plugin command of the same name takes precedence.
    pub fn enable_permission_commands(
        &mut self,
        authority: std::sync::Arc<crate::permissions::Authority>,
    ) {
        self.permission_commands = Some(authority);
    }

    /// Keep `authority`'s `dimension` and `gamemode` contexts for this player
    /// in step with the Join Game, Respawn and Game Event packets the backend
    /// sends. Only packets with those IDs are read; one that does not parse
    /// leaves the contexts as they were and is still relayed unchanged.
    pub fn track_permission_contexts(
        &mut self,
        authority: std::sync::Arc<crate::permissions::Authority>,
    ) {
        self.permission_contexts = Some(authority);
    }

    /// The dimension and game mode the backend last told the client.
    pub fn world(&self) -> &protocol::PlayerWorld {
        &self.world
    }

    /// Push the dimension and game mode last seen to the authority. Changes
    /// are pushed as they are seen; call this as well after the player is
    /// registered or moved to another server, which restart the proxy
    /// contexts from `server` alone after the new world's Join Game.
    pub fn sync_permission_contexts(&self) {
        sync_world(
            self.permission_contexts.as_deref(),
            self.identity.as_ref(),
            &self.world,
        );
    }

    fn observe_world(&mut self, version: ProtocolVersion, packet: &Packet) {
        observe_world(
            &mut self.world,
            self.permission_contexts.as_deref(),
            self.identity.as_ref(),
            version,
            packet,
        );
    }

    /// The proxy's `/perms` names this player sees in the command tree.
    fn visible_permission_commands(&self) -> Vec<(String, bool)> {
        let (Some(authority), Some(uuid)) = (
            &self.permission_commands,
            self.identity.as_ref().and_then(|identity| identity.uuid),
        ) else {
            return Vec::new();
        };
        let uuid = rift_permissions::Uuid::from_bytes(uuid);
        if !crate::permissions::command::may_use(authority, uuid) {
            return Vec::new();
        }
        let extension = self
            .extension
            .as_ref()
            .map(|e| e.commands())
            .unwrap_or_default();
        crate::permissions::command::COMMAND_NAMES
            .iter()
            .filter(|name| !extension.iter().any(|command| command == *name))
            .map(|name| ((*name).to_owned(), false))
            .collect()
    }

    pub fn version(&self) -> io::Result<ProtocolVersion> {
        let version = ProtocolVersion::new(self.handshake.protocol)?;
        if self.handshake.next_state == NextState::Transfer && !version.has_transfer() {
            return Err(crate::text::notice_error(
                io::ErrorKind::Unsupported,
                crate::text::catalog::Notice::LoginTransferVersion,
            ));
        }
        Ok(version)
    }

    pub fn backend(&self) -> Option<&Connection<B>> {
        self.backend.as_ref()
    }

    /// The client's language as its last Client Information packet spelled
    /// it (`en_us`; old clients send `en_US`), or `None` until one arrives:
    /// during configuration from 1.20.2, after Join Game before. It survives
    /// backend switches.
    pub fn locale(&self) -> Option<&str> {
        self.locale.as_deref()
    }

    /// Mojang's account name after authentication, otherwise the client claim.
    pub fn player_name(&self) -> Option<&str> {
        if let Some(profile) = &self.authenticated_profile {
            return Some(&profile.name);
        }
        self.login_start
            .as_ref()
            .and_then(|packet| protocol::read_string(&mut packet.data.as_slice(), 16).ok())
    }

    pub fn switch_supported(&self) -> bool {
        self.version()
            .is_ok_and(ProtocolVersion::supports_switching)
    }

    pub fn enable_network(&mut self) -> io::Result<()> {
        if !self.switch_supported() {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Network switching is unavailable for this Minecraft version.",
            ));
        }
        self.network = true;
        Ok(())
    }

    /// `authentication.signed_chat`. With `false`, backends receive neither a
    /// 1.19–1.19.2 login chat key nor a 1.19.3+ chat session, so they treat
    /// the player's chat as unsigned. Set before the first backend login.
    pub fn set_signed_chat(&mut self, signed_chat: bool) {
        self.signed_chat = signed_chat;
    }

    /// Send backends the login intent although the client arrived with the
    /// transfer intent; a cluster peer turns this on, since a player handed
    /// over by another peer is no transfer from the backend's point of view
    /// and backends without `accepts-transfers=true` refuse that intent. Set
    /// before the first backend login.
    pub fn set_transfers_as_logins(&mut self, transfers_as_logins: bool) {
        self.transfers_as_logins = transfers_as_logins;
    }

    /// Whether backends learn this player's chat signing material. A reload
    /// of the setting reaches new sessions only; a session whose signed chat
    /// packet was dropped turns it off for itself (see [`Self::drop_chat`]).
    pub fn signed_chat(&self) -> bool {
        self.signed_chat
    }

    /// Whether the backend still verifies this player's chat although a
    /// signed packet was withheld from it. The owner must attach a backend
    /// again, the same one included ([`Self::detach_backend`]), before the
    /// player's next signed packet can be let through.
    pub fn chat_chain_broken(&self) -> bool {
        self.chat_chain_broken
    }

    /// Close the backend connection of a joined player so that the owner can
    /// attach one again, as after a backend outage.
    pub fn detach_backend(&mut self) {
        self.backend = None;
    }

    /// Forward the chat packet held for [`SessionEvent::Chat`] to the backend
    /// exactly as an unheld packet goes: the client's frame where nothing is
    /// translated, in its place before every later client packet. A no-op
    /// when nothing is held or the backend is gone.
    pub async fn release_chat(&mut self) -> io::Result<()> {
        if self.held_chat.is_none() {
            return Ok(());
        }
        if self.chat_chain_broken && self.held_chat.as_ref().is_some_and(|held| held.chained) {
            // The backend would reject it and disconnect the player.
            return self.drop_chat().await;
        }
        let version = self.version()?;
        // Cancel-safe: the packet stays held until it can be queued.
        if let Some(backend) = self.backend.as_mut() {
            backend.flush_pending().await?;
        }
        if let (Some(held), Some(backend)) = (self.held_chat.take(), self.backend.as_mut()) {
            backend.queue_forwarded(version, Direction::Serverbound, &held.packet, held.raw)?;
        }
        Ok(())
    }

    /// Drop the chat packet held for [`SessionEvent::Chat`]. The backend
    /// still receives the acknowledgement the packet carried, so its count of
    /// the messages the client has seen stays right.
    pub async fn drop_chat(&mut self) -> io::Result<()> {
        if self.held_chat.is_none() {
            return Ok(());
        }
        let version = self.version()?;
        if let Some(backend) = self.backend.as_mut() {
            backend.flush_pending().await?;
        }
        let Some(held) = self.held_chat.take() else {
            return Ok(());
        };
        if held.chained {
            // The chain is broken for good. Later backends get no signing
            // material, and this one must be attached again without it.
            self.signed_chat = false;
            self.chat_chain_broken = true;
            if let Some(forwarding) = &self.forwarding {
                self.forwarding = Some(forwarding.for_backend(version));
            }
        }
        if let (Some(acknowledgement), Some(backend)) =
            (held.acknowledgement, self.backend.as_mut())
        {
            backend.queue(version, Direction::Serverbound, &acknowledgement)?;
        }
        Ok(())
    }

    /// Settle a held chat packet where nobody can ask the `chat` hook: a
    /// packet the backend verifies goes through, so that its chain stays
    /// whole; any other is dropped.
    async fn pass_chat(&mut self) -> io::Result<()> {
        if self.held_chat.as_ref().is_some_and(|held| held.chained) {
            self.release_chat().await
        } else {
            self.drop_chat().await
        }
    }

    /// Send the kick held for [`SessionEvent::BackendKicked`] and close the
    /// connection: the backend's own packet while the client is still in
    /// play, otherwise the same reason in the client's current state. A
    /// no-op when nothing is held.
    pub async fn deliver_kick(&mut self) -> io::Result<()> {
        let Some((packet, reason)) = self.held_kick.take() else {
            return Ok(());
        };
        if !self.client.state.settled(State::Play) {
            return self.disconnect_text(&reason).await;
        }
        self.client.flush_pending().await?;
        self.send_client(&packet).await?;
        self.backend = None;
        self.client.io.shutdown().await
    }

    /// Queue the held kick for the client as an unheld one goes, for an
    /// owner that cannot move the player now. Closing flushes it.
    pub fn queue_kick(&mut self) -> io::Result<()> {
        if let Some((packet, _)) = self.held_kick.take() {
            let version = self.version()?;
            self.client
                .queue(version, Direction::Clientbound, &packet)?;
        }
        Ok(())
    }

    /// Reserve the BungeeCord compatibility channel for trusted backend requests.
    pub fn enable_bungeecord(&mut self) {
        self.bungeecord = true;
    }

    pub fn identity(&self) -> Option<PlayerIdentity> {
        self.identity.clone()
    }

    pub fn authenticated_profile(&self) -> Option<&AuthenticatedProfile> {
        self.authenticated_profile.as_ref()
    }

    /// Authenticate before opening any backend. The caller bounds the entire
    /// exchange with a deadline and disconnects on error or cancellation.
    pub async fn authenticate(&mut self, authenticator: &Authenticator) -> io::Result<()> {
        if self.backend.is_some()
            || self.authenticated_profile.is_some()
            || self.identity.is_some()
            || !self.client.state.settled(State::Login)
        {
            return Err(protocol::invalid(
                "authentication must precede backend login",
            ));
        }
        let requested = self.read_login_start().await?;
        let version = self.version()?;
        let key = protocol::start_profile_key(version, self.login_start.as_ref().unwrap())?;
        let profile = authenticator
            .authenticate(
                &mut self.client.io,
                version,
                &requested.name,
                key.as_ref().map(|key| key.public_key.as_slice()),
            )
            .await?;
        self.login_start = Some(forwarding::login_start(&profile, version, key.as_ref()));
        self.profile_key = key;
        self.authenticated_profile = Some(profile);
        Ok(())
    }

    /// Forward the authenticated player to every backend this session joins.
    pub fn set_forwarding(
        &mut self,
        mode: crate::config::ForwardingMode,
        secret: Option<Arc<[u8]>>,
        address: IpAddr,
    ) -> io::Result<()> {
        use crate::config::ForwardingMode;
        if self.backend.is_some() || self.identity.is_some() {
            return Err(protocol::invalid(
                "forwarding must be configured before backend login",
            ));
        }
        let version = self.version()?;
        let profile = self.authenticated_profile.clone().ok_or_else(|| {
            protocol::invalid("player forwarding requires an authenticated profile")
        })?;
        let missing = || protocol::invalid("player forwarding requires a secret");
        let method = match mode {
            ForwardingMode::Velocity => forwarding::Method::Velocity {
                secret: secret.ok_or_else(missing)?,
            },
            ForwardingMode::BungeeCord => forwarding::Method::BungeeCord,
            ForwardingMode::BungeeGuard => forwarding::Method::BungeeGuard {
                token: std::str::from_utf8(&secret.ok_or_else(missing)?)
                    .map_err(|_| protocol::invalid("BungeeGuard token must be UTF-8"))?
                    .into(),
            },
        };
        let forwarding =
            Forwarding::new(method, address, profile, self.profile_key.clone(), version)?;
        self.forwarding = Some(if self.signed_chat {
            forwarding
        } else {
            // The same path that keeps the key from translated backends.
            forwarding.for_backend(version)
        });
        Ok(())
    }

    pub fn can_switch(&self) -> bool {
        self.switch_supported()
            && self.joined
            && !self.switch_in_progress
            && !self.client_eof
            && self.client.state.settled(State::Play)
    }

    pub fn switch_in_progress(&self) -> bool {
        self.switch_in_progress
    }

    pub fn last_backend_error(&self) -> Option<&io::Error> {
        self.backend_error.as_ref()
    }

    /// Read Login Start before choosing a backend. The UUID is an untrusted
    /// client claim until authenticate() replaces it with Mojang's identity.
    pub async fn read_login_start(&mut self) -> io::Result<PlayerIdentity> {
        let version = self.version()?;
        if let Some(packet) = &self.login_start {
            return protocol::start_identity(version, packet);
        }
        if !self.client.state.settled(State::Login) {
            return Err(protocol::invalid("not in login"));
        }
        let packet = self
            .client
            .reader
            .read(&mut self.client.io, self.client.codec)
            .await?
            .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, "missing login start"))?;
        if self
            .client
            .state
            .observe(version, Direction::Serverbound, &packet)?
            != PacketKind::LoginStart
        {
            return Err(protocol::invalid("expected Login Start"));
        }
        let identity = protocol::start_identity(version, &packet)?;
        self.login_start = Some(packet);
        Ok(identity)
    }

    /// Only a transport failure before Login Success can retry initial login.
    /// A backend's explicit Disconnect closes client state and is never retried.
    pub fn reset_initial_backend(&mut self) -> bool {
        if self.identity.is_none()
            && !self.client_eof
            && self.initial_retry_safe
            && self.client.state.settled(State::Login)
            && !self.switch_in_progress
        {
            self.backend = None;
            true
        } else {
            false
        }
    }

    /// Preflight replacement login while preserving the current backend. A
    /// timeout before switch_in_progress() becomes true can safely resume play.
    /// Once the transition starts the owner must disconnect on cancellation:
    /// direct transition writes may be partial. Callers must supply a deadline.
    pub async fn connect_backend(&mut self, stream: B) -> io::Result<()> {
        self.connect_backend_as(stream, None).await
    }

    /// Attach a backend that speaks `protocol`, or the client's own protocol
    /// when `None`. A different protocol is translated in both directions.
    pub async fn connect_backend_as(
        &mut self,
        stream: B,
        protocol: Option<ProtocolVersion>,
    ) -> io::Result<()> {
        let version = self.version()?;
        let backend_version = protocol.unwrap_or(version);
        let translator = Translator::new(version.number(), backend_version.number())?;
        if self.authenticated_profile.is_some() && self.forwarding.is_none() {
            return Err(protocol::invalid(
                "Authenticated backend login requires player forwarding.",
            ));
        }
        if self
            .forwarding
            .as_ref()
            .is_some_and(|forwarding| backend_version.number() < forwarding.minimum_protocol())
        {
            return Err(velocity_needs_1_13());
        }
        if self.handshake.next_state == NextState::Status {
            return Err(protocol::invalid(
                "status sessions do not attach gameplay backends",
            ));
        }
        let replacing = self.identity.is_some();
        if replacing && !self.can_switch() {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Backend switching requires a joined player on a switchable Minecraft version.",
            ));
        }
        if !replacing && (self.backend.is_some() || !self.client.state.settled(State::Login)) {
            return Err(protocol::invalid("backend login is already in progress"));
        }
        let mut backend = Connection::new(stream, State::Login);
        backend.reader.set_read_chunk_size(self.read_chunk_size);
        backend.translation = translator.map(|translator| Translation {
            translator,
            version: backend_version,
            forwarding: self
                .forwarding
                .as_ref()
                .map(|forwarding| forwarding.for_backend(backend_version)),
            translated: VecDeque::new(),
        });
        let mut handshake = self.handshake.clone();
        handshake.protocol = backend_version.number();
        // A switch, an online-mode login and a cluster peer's arrival with
        // the transfer intent (possibly a player another peer handed over)
        // reach the backend as a login; otherwise the client's intent passes.
        if replacing || self.authenticated_profile.is_some() || self.transfers_as_logins {
            handshake.next_state = NextState::Login;
        }
        if let Some(forwarding) = &self.forwarding
            && let Some(address) = forwarding.handshake_address(&self.handshake.address)?
        {
            handshake.address = address;
        }
        backend
            .codec
            .write(&mut backend.io, &handshake.packet())
            .await?;
        if let Some(mut start) = self.login_start.clone() {
            if !self.signed_chat
                && let Some(keyless) = protocol::without_profile_key(version, &start)?
            {
                start = keyless;
            }
            backend
                .state
                .observe(version, Direction::Serverbound, &start)?;
            backend.write(&start).await?;
        }
        if replacing {
            let expected = self.identity.clone().unwrap();
            let forwarding = self.forwarding.clone();
            let legacy_join = {
                let login = Self::login_replacement(
                    &mut backend,
                    version,
                    &expected,
                    forwarding.as_ref(),
                    self.bungeecord,
                );
                tokio::pin!(login);
                loop {
                    tokio::select! {
                        result = &mut login => { break result?; }
                        event = self.forward(), if self.backend.is_some() => match event? {
                            // Dropped: the client asks again for its next keystroke.
                            // Dialog clicks are dropped like commands: the old world is going away.
                            // So are menu clicks; their menu ends before the switch starts.
                            SessionEvent::Packet | SessionEvent::ProxyCommand(_) | SessionEvent::Suggestions(_) | SessionEvent::BungeeCord(_) | SessionEvent::Dialog(_) | SessionEvent::Menu(_) => {}
                            // Nobody can ask the hook here, so chat is not let through.
                            SessionEvent::Chat(_) => self.pass_chat().await?,
                            SessionEvent::BackendClosed | SessionEvent::BackendFailed => {}
                            // Mid-switch a kick stays authoritative, as unheld.
                            SessionEvent::BackendKicked(_) => {
                                self.queue_kick()?;
                                return Err(crate::text::notice_error(io::ErrorKind::PermissionDenied, crate::text::catalog::Notice::ConnectionBackendClosed));
                            }
                            SessionEvent::ClientClosed => return Err(io::Error::new(
                                io::ErrorKind::UnexpectedEof, "client closed during replacement login")),
                            SessionEvent::Disconnected => return Err(crate::text::notice_error(io::ErrorKind::PermissionDenied, crate::text::catalog::Notice::ConnectionBackendClosed)),
                        }
                    }
                }
            };
            // A ready Login Success must not win the select and discard an
            // already queued kick on the old connection. Establish a bounded
            // quiescent cutover before changing the client's protocol state.
            self.drain_before_switch().await?;
            // The old server can initiate its own configuration while login is
            // in flight; never splice a second transition into that exchange.
            if !self.can_switch() {
                return Err(protocol::invalid(
                    "client state changed during replacement login",
                ));
            }
            // All errors above leave the old attachment and client world intact.
            self.switch_in_progress = true;
            self.client.flush_pending().await?;
            self.end_menu_for_switch().await?;
            // A failed backend may have left an unfinished bundle on the wire.
            // Close it before the unbundled configuration transition.
            let closed_bundle = self.bundle_open;
            if closed_bundle {
                self.send_client(&Packet::empty(
                    version.switching().unwrap().bundle_delimiter,
                ))
                .await?;
                self.bundle_open = false;
            }
            if let Some(join) = legacy_join {
                let caps = version.switching().unwrap();
                // A proxy-owned keepalive fences packets sent for the old world.
                let (request_id, reply_id) = caps.legacy_keepalive().unwrap();
                let mut random = [0; 8];
                aws_lc_rs::rand::fill(&mut random)
                    .map_err(|_| protocol::invalid("could not create transition barrier"))?;
                let challenge = if version.number() >= 340 {
                    random.to_vec()
                } else {
                    let mut data = Vec::new();
                    write_varint(
                        i32::from_be_bytes(random[..4].try_into().unwrap()),
                        &mut data,
                    );
                    data
                };
                self.send_client(&Packet::new(request_id, challenge.clone()))
                    .await?;
                loop {
                    let packet = self
                        .client
                        .reader
                        .read(&mut self.client.io, self.client.codec)
                        .await?
                        .ok_or_else(|| protocol::invalid("client closed during legacy switch"))?;
                    if packet.id == reply_id && packet.data == challenge {
                        break;
                    }
                    self.remember_client_packet(State::Play, &packet)?;
                    // A later busy-source rollback must not strand the old
                    // server's keepalive and disconnect an otherwise live player.
                    if packet.id == reply_id
                        && let Some(old) = self.backend.as_mut()
                    {
                        let result = async {
                            old.flush_pending().await?;
                            old.queue(version, Direction::Serverbound, &packet)?;
                            old.flush_pending().await
                        }
                        .await;
                        if let Err(error) = result {
                            self.backend_error = Some(error);
                            self.backend = None;
                        }
                    }
                }
                if let Err(error) = self.check_legacy_cutover().await {
                    // The keepalive did not change client state. A busy source
                    // can safely resume, including any cancel-safe queued frame.
                    if error.kind() == io::ErrorKind::WouldBlock && !closed_bundle {
                        self.switch_in_progress = false;
                    }
                    return Err(error);
                }
                // Rift's entries name players elsewhere relative to the old
                // server; the new server's players may be among them.
                for packet in self.tab_list.remove_remote(version)? {
                    self.send_client(&packet).await?;
                }
                for packet in self.legacy_state.reset(version)? {
                    self.send_client(&packet).await?;
                }
                self.tab_list.reset();
                self.observe_world(version, &join);
                let (join, respawn) = caps.legacy_world(&join)?;
                self.send_client(&join).await?;
                self.send_client(&respawn).await?;
                self.replay_client_options(&mut backend, State::Play)
                    .await?;
                self.backend = Some(backend);
                self.chat_chain_broken = false;
                self.backend_error = None;
                self.joined = true;
                self.in_world = true;
                self.switch_in_progress = false;
                return Ok(());
            }
            self.send_client(&Packet::empty(version.start_configuration().unwrap()))
                .await?;
            loop {
                let packet = self
                    .client
                    .reader
                    .read(&mut self.client.io, self.client.codec)
                    .await?
                    .ok_or_else(|| {
                        io::Error::new(
                            io::ErrorKind::UnexpectedEof,
                            "client closed during backend switch",
                        )
                    })?;
                let kind = self
                    .client
                    .state
                    .observe(version, Direction::Serverbound, &packet)?;
                if kind == PacketKind::ConfigurationAcknowledged {
                    break;
                }
                // All old-world packets, including chat/session updates and
                // acknowledgements, belong to the retired backend. Never replay
                // them to a new chat chain. Cache only persistent client options.
                self.remember_client_packet(State::Play, &packet)?;
            }
            // New play listener + Join Game reset entities, chunks, scoreboard,
            // tab list, bossbars, signed-message encoder and last-seen tracker.
            // Supported clients: ClientPacketListener.handleConfigurationStart /
            // handleLogin; ClientConfigurationPacketListenerImpl.finish.
            self.joined = false;
            self.in_world = false;
            self.tab_list.reset();
            self.boss_bars.reset();
            // Configuration closes every screen, dialogs included.
            self.dialog = None;
            self.replay_client_options(&mut backend, State::Configuration)
                .await?;
            // Resource packs are common-listener state and survive a fresh play
            // listener. Pop the old server's stack before new configuration.
            let pop = version.switching().unwrap().config_pack_pop;
            if pop >= 0 {
                self.send_client(&Packet::new(pop, vec![0])).await?;
            }
        }
        self.backend = Some(backend);
        self.chat_chain_broken = false;
        self.backend_error = None;
        // The player is on another backend; the kick is history.
        self.held_kick = None;
        Ok(())
    }

    async fn check_legacy_cutover(&mut self) -> io::Result<()> {
        let version = self.version()?;
        let Some(old) = self.backend.as_mut() else {
            return Ok(());
        };
        // Inspect late traffic without delivering it past the client barrier.
        // Keep packets unobserved for rollback; a successful cutover drops them
        // with the old attachment. Bound work, time and retained packet bytes.
        let started = std::time::Instant::now();
        let mut bytes = old
            .received
            .iter()
            .map(|packet| packet.data.len())
            .sum::<usize>();
        while old.received.len() < 128
            && bytes < protocol::MAX_PACKET_SIZE
            && started.elapsed() < std::time::Duration::from_millis(20)
        {
            let ready = {
                let read = tokio::task::unconstrained(old.read_fresh());
                tokio::pin!(read);
                poll_fn(|cx| Poll::Ready(read.as_mut().poll(cx))).await
            };
            match ready {
                Poll::Ready(Ok(Some(packet))) => {
                    let kind = version.kind(State::Play, Direction::Clientbound, packet.id);
                    if kind == PacketKind::Disconnect {
                        old.state
                            .observe(version, Direction::Clientbound, &packet)?;
                        self.client
                            .queue(version, Direction::Clientbound, &packet)?;
                        return Err(crate::text::notice_error(
                            io::ErrorKind::PermissionDenied,
                            crate::text::catalog::Notice::ConnectionBackendClosed,
                        ));
                    }
                    bytes += packet.data.len();
                    old.received.push_back(packet);
                    // 1.8 allows changing compression in play. Roll back before
                    // decoding another frame with a codec that is now stale.
                    if kind == PacketKind::SetCompression {
                        break;
                    }
                }
                Poll::Ready(result) => {
                    self.backend_error = result.err();
                    self.backend = None;
                    return Ok(());
                }
                Poll::Pending if !old.has_unread() => return Ok(()),
                Poll::Pending => break,
            }
        }
        Err(crate::text::notice_error(
            io::ErrorKind::WouldBlock,
            crate::text::catalog::Notice::SwitchBusy,
        ))
    }

    async fn drain_before_switch(&mut self) -> io::Result<()> {
        // Bound both work and CPU time. A continuously busy source keeps its
        // attachment instead of starving preflight or hiding a queued ban.
        const MAX_EVENTS: usize = 128;
        let started = std::time::Instant::now();
        for _ in 0..MAX_EVENTS {
            if self.backend.is_none() {
                return Ok(());
            }
            if started.elapsed() >= std::time::Duration::from_millis(20) {
                break;
            }
            let ready = {
                // Tokio's cooperative budget can return Pending with socket
                // data still ready. It is not evidence of quiescence. This
                // single bounded poll supplies its own work/time budget.
                let forward = tokio::task::unconstrained(self.forward());
                tokio::pin!(forward);
                poll_fn(|cx| Poll::Ready(forward.as_mut().poll(cx))).await
            };
            match ready {
                Poll::Ready(Ok(
                    SessionEvent::Packet
                    | SessionEvent::ProxyCommand(_)
                    | SessionEvent::Suggestions(_)
                    | SessionEvent::BungeeCord(_)
                    | SessionEvent::Dialog(_)
                    | SessionEvent::Menu(_),
                )) => {}
                // Nobody can ask the hook here, so chat is not let through.
                Poll::Ready(Ok(SessionEvent::Chat(_))) => self.pass_chat().await?,
                Poll::Ready(Ok(SessionEvent::BackendClosed | SessionEvent::BackendFailed)) => {
                    return Ok(());
                }
                Poll::Ready(Ok(SessionEvent::BackendKicked(_))) => {
                    self.queue_kick()?;
                    return Err(crate::text::notice_error(
                        io::ErrorKind::PermissionDenied,
                        crate::text::catalog::Notice::ConnectionBackendClosed,
                    ));
                }
                Poll::Ready(Ok(SessionEvent::Disconnected)) => {
                    return Err(crate::text::notice_error(
                        io::ErrorKind::PermissionDenied,
                        crate::text::catalog::Notice::ConnectionBackendClosed,
                    ));
                }
                Poll::Ready(Ok(SessionEvent::ClientClosed)) => {
                    return Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "client closed during replacement login",
                    ));
                }
                Poll::Ready(Err(error)) => return Err(error),
                Poll::Pending => {
                    if self
                        .client
                        .pending
                        .as_ref()
                        .is_some_and(|pending| pending.kind == PacketKind::Disconnect)
                    {
                        // The decoded ban is authoritative even if delivering
                        // it is backpressured. The owner will flush it on close.
                        return Err(crate::text::notice_error(
                            io::ErrorKind::PermissionDenied,
                            crate::text::catalog::Notice::ConnectionBackendClosed,
                        ));
                    }
                    if self.client.pending.is_some() {
                        // Backpressure disables backend reads while this frame
                        // is pending. Flush it, then inspect the backend again;
                        // the caller's deadline bounds this cancel-safe write.
                        self.client.flush_pending().await?;
                        continue;
                    }
                    if self
                        .backend
                        .as_ref()
                        .is_some_and(|backend| backend.has_unread())
                    {
                        // A partially received packet can itself be a ban. Leave
                        // it with the old attachment until the next attempt.
                        break;
                    }
                    return Ok(());
                }
            }
        }
        Err(crate::text::notice_error(
            io::ErrorKind::WouldBlock,
            crate::text::catalog::Notice::SwitchBusy,
        ))
    }

    async fn login_replacement(
        backend: &mut Connection<B>,
        version: ProtocolVersion,
        expected: &PlayerIdentity,
        forwarding: Option<&Forwarding>,
        bungeecord: bool,
    ) -> io::Result<Option<Packet>> {
        loop {
            let packet = backend.read_fresh().await?.ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "replacement backend closed during login",
                )
            })?;
            let phase = backend.state.phase(Direction::Clientbound);
            let kind = backend
                .state
                .observe(version, Direction::Clientbound, &packet)?;
            if bungeecord
                && crate::bungeecord::payload(version, phase, Direction::Clientbound, &packet)
                    .is_some()
            {
                continue;
            }
            match kind {
                PacketKind::SetCompression => backend
                    .codec
                    .set_compression(read_varint(&mut packet.data.as_slice())?),
                PacketKind::LoginSuccess => {
                    backend.login_plugins.require_forwarded(forwarding)?;
                    if protocol::success_identity(version, &packet)? != *expected {
                        return Err(protocol::invalid(
                            "replacement backend changed the player identity",
                        ));
                    }
                    if !version.has_configuration() {
                        continue;
                    }
                    let acknowledged = Packet::empty(3);
                    backend
                        .state
                        .observe(version, Direction::Serverbound, &acknowledged)?;
                    backend.write(&acknowledged).await?;
                    return Ok(None);
                }
                PacketKind::JoinGame if !version.has_configuration() => {
                    version
                        .switching()
                        .unwrap()
                        .validate_join(&packet, forwarding.is_some())?;
                    return Ok(Some(packet));
                }
                PacketKind::Disconnect => {
                    // A ban/whitelist rejection is authoritative. Preserve its
                    // text for the requesting player and do not try another hub.
                    // Login disconnects carry a JSON text component; keep its
                    // formatting instead of showing the JSON.
                    let reason = match protocol::read_string(&mut packet.data.as_slice(), 32767) {
                        Ok(raw) => crate::text::Text::from_backend_json(raw),
                        Err(_) => crate::text::catalog::notice(
                            crate::text::catalog::Notice::ConnectionDenied,
                        ),
                    };
                    return Err(crate::text::error(io::ErrorKind::PermissionDenied, reason));
                }
                PacketKind::LoginPluginRequest => {
                    let response = if let Some(response) =
                        backend.login_plugins.request(&packet, forwarding)?
                    {
                        response
                    } else {
                        let id = read_varint(&mut packet.data.as_slice())?;
                        let mut data = Vec::new();
                        write_varint(id, &mut data);
                        data.push(0);
                        Packet::new(2, data)
                    };
                    backend.write(&response).await?;
                }
                PacketKind::EncryptionRequest => return Err(encryption_unsupported()),
                _ => return Err(protocol::invalid("unsupported replacement login exchange")),
            }
        }
    }

    /// Replay persistent client options and brand to a new backend, in its protocol.
    async fn replay_client_options(
        &self,
        backend: &mut Connection<B>,
        state: State,
    ) -> io::Result<()> {
        for packet in [&self.client_information, &self.client_brand]
            .into_iter()
            .flatten()
        {
            let _ = state;
            backend.write(packet).await?;
        }
        Ok(())
    }

    fn remember_client_packet(&mut self, state: State, packet: &Packet) -> io::Result<()> {
        // Administrator transfers also need client options, even when player
        // commands are disabled by omitting the network configuration.
        let Some(caps) = self.version()?.switching() else {
            return Ok(());
        };
        if (state == State::Configuration && packet.id == caps.config_information)
            || (state == State::Play && packet.id == caps.play_information)
        {
            self.client_information = Some(Packet::new(
                if self.version()?.has_configuration() {
                    caps.config_information
                } else {
                    caps.play_information
                },
                packet.data.clone(),
            ));
            // The locale leads the packet in every protocol; vanilla allows
            // 16 characters (7 before 1.12). A value Rift cannot read stays
            // the backend's to judge and leaves the known locale alone.
            let mut bytes = packet.data.as_slice();
            if let Ok(locale) = protocol::read_string(&mut bytes, MAX_LOCALE)
                && !locale.is_empty()
            {
                self.locale = Some(locale.to_owned());
            }
        }
        if (state == State::Configuration && packet.id == caps.config_payload)
            || (state == State::Play && packet.id == caps.play_payload)
        {
            let mut bytes = packet.data.as_slice();
            if matches!(
                protocol::read_string(&mut bytes, 32767)?,
                "minecraft:brand" | "MC|Brand"
            ) {
                // Avoid retaining arbitrary large mod payloads across backends.
                protocol::read_string(&mut bytes, 32767)?;
                if !bytes.is_empty() {
                    return Err(protocol::invalid("invalid client brand"));
                }
                self.client_brand = Some(Packet::new(
                    if self.version()?.has_configuration() {
                        caps.config_payload
                    } else {
                        caps.play_payload
                    },
                    packet.data.clone(),
                ));
            }
        }
        Ok(())
    }

    pub async fn send_system_message(&mut self, message: &str) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("system messages require play state"));
        }
        self.send_client(&protocol::system_message(self.version()?, message)?)
            .await
    }

    /// Send a JSON text component checked by `protocol::validate_component`.
    pub async fn send_system_component(&mut self, message: &serde_json::Value) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("system messages require play state"));
        }
        self.send_client(&protocol::system_component(self.version()?, message)?)
            .await
    }

    /// A chat message from plain text or a validated JSON text component.
    pub async fn send_text(&mut self, message: &crate::text::Text) -> io::Result<()> {
        match message {
            crate::text::Text::Plain(text) => self.send_system_message(text).await,
            crate::text::Text::Component(component) => self.send_system_component(component).await,
        }
    }

    /// An action bar from plain text or a validated JSON text component.
    pub async fn send_action_bar_text(&mut self, message: &crate::text::Text) -> io::Result<()> {
        let crate::text::Text::Component(component) = message else {
            return self.send_action_bar(&message.to_string()).await;
        };
        self.client.flush_pending().await?;
        if !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("action bar messages require play state"));
        }
        self.send_client(&protocol::action_bar_component(self.version()?, component)?)
            .await
    }

    pub async fn send_action_bar(&mut self, message: &str) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("action bar messages require play state"));
        }
        self.send_client(&protocol::action_bar(self.version()?, message)?)
            .await
    }

    /// `times` are fade-in, stay and fade-out ticks.
    pub async fn send_title(
        &mut self,
        title: Option<&crate::text::Text>,
        subtitle: Option<&crate::text::Text>,
        times: [i32; 3],
    ) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("titles require play state"));
        }
        for packet in protocol::title(self.version()?, title, subtitle, times)? {
            self.send_client(&packet).await?;
        }
        Ok(())
    }

    /// Bring the client's tab list header, footer and extra entries to `view`.
    /// Entries the backend lists itself, and the player's own, are left alone.
    pub async fn sync_tab_list(&mut self, view: &protocol::TabView) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.joined || !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("tab lists require a joined player"));
        }
        let own = self.identity.as_ref().and_then(|identity| identity.uuid);
        for packet in self.tab_list.sync(self.version()?, own, view)? {
            self.send_client(&packet).await?;
        }
        Ok(())
    }

    /// Whether `sync_tab_list` can write to the client now.
    pub fn tab_list_ready(&self) -> bool {
        self.joined && self.client.state.settled(State::Play)
    }

    /// Changes whenever the client's tab list changed outside `sync_tab_list`.
    pub fn tab_list_revision(&self) -> u64 {
        self.tab_list.revision()
    }

    /// Whether Rift currently shows a header, footer or entries of its own.
    pub fn tab_list_modified(&self) -> bool {
        self.tab_list.modified()
    }

    /// Bring the client's Rift boss bars to `wanted`. Backend bars are untouched.
    pub async fn sync_boss_bars(
        &mut self,
        wanted: &std::collections::BTreeMap<String, protocol::BossBar>,
    ) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.joined || !self.client.state.settled(State::Play) {
            return Err(protocol::invalid("boss bars require a joined player"));
        }
        for packet in self.boss_bars.sync(self.version()?, wanted)? {
            self.send_client(&packet).await?;
        }
        Ok(())
    }

    /// Changes whenever the client discarded Rift's boss bars.
    pub fn boss_bar_revision(&self) -> u64 {
        self.boss_bars.revision()
    }

    /// Show a dialog (1.21.6+), replacing whatever dialog is open. Clicks on
    /// its plugin actions are reported to `owner` as [`SessionEvent::Dialog`].
    /// A player who is not in a world (between servers) does not get it.
    pub async fn show_dialog(
        &mut self,
        dialog: std::sync::Arc<crate::dialog::Dialog>,
        owner: crate::dialog::Owner,
    ) -> io::Result<()> {
        self.client.flush_pending().await?;
        if !self.in_world() {
            return Ok(());
        }
        let packet = protocol::dialog::show(self.version()?, dialog.wire())?;
        if self.menu_open() {
            // A dialog replaces a menu. Closed first, the menu cannot come
            // back when the dialog closes.
            self.end_menu(crate::menu::CloseReason::Replaced, true)?;
            poll_fn(|cx| self.client.poll_replies(cx)).await?;
        }
        self.send_client(&packet).await?;
        self.dialog = Some((dialog, owner));
        Ok(())
    }

    /// Close the dialog Rift showed, if it is still open. A dialog the
    /// backend showed since is left alone.
    pub async fn clear_dialog(&mut self) -> io::Result<()> {
        if self.dialog.take().is_none() {
            return Ok(());
        }
        self.client.flush_pending().await?;
        if !self.in_world() {
            return Ok(());
        }
        let packet = protocol::dialog::clear(self.version()?)?;
        self.send_client(&packet).await
    }

    /// Match a `rift:` click against the open dialog.
    fn dialog_click(&mut self, id: &str, payload: Option<serde_json::Value>) -> SessionEvent {
        let Some((dialog, owner)) = &self.dialog else {
            return SessionEvent::Packet;
        };
        let Some((response, closes)) = dialog.resolve(id, payload) else {
            return SessionEvent::Packet;
        };
        let owner = owner.clone();
        if closes {
            self.dialog = None;
        }
        SessionEvent::Dialog(DialogClick { owner, response })
    }

    /// Whether the player is playing in a world and not between servers, so
    /// a screen Rift shows reaches them.
    fn in_world(&self) -> bool {
        self.in_world && !self.switch_in_progress && self.client.state.settled(State::Play)
    }

    /// Whether `send_bungeecord` can currently reach a playing backend.
    pub fn bungeecord_ready(&self) -> bool {
        self.bungeecord
            && self.can_switch()
            && self
                .backend
                .as_ref()
                .is_some_and(|backend| backend.state.settled(State::Play))
    }

    /// Return a compatibility response to the current backend. Queue the write
    /// through its connection so cancellation cannot truncate or duplicate it.
    pub async fn send_bungeecord(&mut self, payload: &[u8]) -> io::Result<()> {
        if !self.bungeecord_ready() {
            return Err(protocol::invalid(
                "BungeeCord responses require joined play state",
            ));
        }
        if payload.len() > crate::bungeecord::MAX_PAYLOAD_SIZE {
            return Err(protocol::invalid("BungeeCord payload exceeds size limit"));
        }
        let version = self.version()?;
        let backend = self
            .backend
            .as_mut()
            .filter(|backend| backend.state.settled(State::Play))
            .ok_or_else(|| protocol::invalid("BungeeCord responses require a playing backend"))?;
        backend.flush_pending().await?;
        let packet =
            crate::bungeecord::packet(version, crate::bungeecord::channel(version), payload);
        backend.queue(version, Direction::Serverbound, &packet)?;
        backend.flush_pending().await
    }

    /// Answer a [`SessionEvent::Suggestions`] request. `/server` completes
    /// from `servers`, the destinations this player may join; extension
    /// commands use their `suggest` definition. A request that is stale after
    /// a switch began is dropped; the client asks again as the player types.
    pub async fn answer_suggestions(
        &mut self,
        request: &SuggestionRequest,
        servers: impl FnOnce() -> Vec<String>,
    ) -> io::Result<()> {
        self.answer_suggestions_inner(request, servers, None::<fn() -> Vec<String>>, Vec::new)
            .await
    }

    /// [`Self::answer_suggestions`] with separate completions for `/server`'s
    /// destination and optional player argument.
    pub async fn answer_suggestions_with(
        &mut self,
        request: &SuggestionRequest,
        servers: impl FnOnce() -> Vec<String>,
        server_targets: impl FnOnce() -> Vec<String>,
        players: impl FnOnce() -> Vec<String>,
    ) -> io::Result<()> {
        self.answer_suggestions_inner(request, servers, Some(server_targets), players)
            .await
    }

    async fn answer_suggestions_inner(
        &mut self,
        request: &SuggestionRequest,
        servers: impl FnOnce() -> Vec<String>,
        server_targets: Option<impl FnOnce() -> Vec<String>>,
        players: impl FnOnce() -> Vec<String>,
    ) -> io::Result<()> {
        let text = request.text.as_str();
        let input = text.strip_prefix('/').unwrap_or(text);
        let (name, args) = input
            .split_once(' ')
            .ok_or_else(|| protocol::invalid("suggestion request without arguments"))?;
        let word = args.rsplit(' ').next().unwrap_or_default();
        let matches = match name {
            "server" if !args.contains(' ') => {
                let targets = match server_targets {
                    Some(targets) => targets(),
                    None => servers(),
                };
                crate::extensions::complete_names(targets, word)
            }
            "server"
                if args
                    .split_once(' ')
                    .is_some_and(|(first, rest)| !first.is_empty() && !rest.contains(' ')) =>
            {
                crate::extensions::complete_names(players(), word)
            }
            "server" | "hub" => Vec::new(),
            _ => match &self.extension {
                Some(extension) => {
                    extension
                        .suggest(name, args, servers)
                        .await
                        .unwrap_or_else(|error| {
                            log_error!("{error}");
                            Vec::new()
                        })
                }
                None => Vec::new(),
            },
        };
        self.client.flush_pending().await?;
        if !self.joined || !self.client.state.settled(State::Play) {
            return Ok(());
        }
        let version = self.version()?;
        let caps = version
            .switching()
            .ok_or_else(|| protocol::invalid("suggestions require a switchable version"))?;
        // Brigadier ranges count UTF-16 code units of the full input.
        let start = text.len() - word.len();
        let packet = caps.suggestions(
            version,
            request.id,
            text[..start].encode_utf16().count(),
            word.encode_utf16().count(),
            &matches,
        )?;
        self.send_client(&packet).await
    }

    async fn send_client(&mut self, packet: &Packet) -> io::Result<()> {
        let version = self.version()?;
        // Commit the state only after the complete packet has been written.
        let mut state = self.client.state.clone();
        state.observe(version, Direction::Clientbound, packet)?;
        self.client.codec.write(&mut self.client.io, packet).await?;
        self.client.state = state;
        Ok(())
    }

    /// Complete one forwarded packet. Partial reads and writes survive cancellation.
    /// A backend EOF returns to the owner to attach another backend or disconnect.
    pub async fn forward(&mut self) -> io::Result<SessionEvent> {
        let version = self.version()?;
        // An owner that did not answer a held chat packet has not allowed it.
        self.pass_chat().await?;
        loop {
            if self.client.replies.len() > MAX_QUEUED_REPLIES {
                // Cancel-safe: what is not written stays queued.
                self.flush_injected().await?;
            }
            let backend = self
                .backend
                .as_mut()
                .ok_or_else(|| protocol::invalid("no backend attached"))?;
            if self.bungeecord
                && !backend.bungeecord_registered
                && backend.pending.is_none()
                && backend.state.settled(State::Play)
            {
                backend.queue(
                    version,
                    Direction::Serverbound,
                    &crate::bungeecord::registration(version),
                )?;
                backend.bungeecord_registered = true;
            }
            enum Incoming {
                Client(io::Result<ConnectionEvent>),
                Backend(io::Result<ConnectionEvent>),
                /// Menus have something to do on their own.
                Timer,
            }
            let read_client = !self.client_eof && backend.pending.is_none();
            // Login plugin requests can queue proxy-owned backend writes. Do
            // not consume another request/success until that write completes.
            let read_backend = self.client.pending.is_none()
                && (backend.state.phase(Direction::Clientbound) != State::Login
                    || backend.pending.is_none());
            let deadline = self.menus.deadline();
            let incoming = tokio::select! {
                event = self.client.next(read_client) => Incoming::Client(event),
                event = backend.next(read_backend) => Incoming::Backend(event),
                () = sleep_until(deadline) => Incoming::Timer,
            };
            match incoming {
                Incoming::Timer => return self.menu_timer(version),
                Incoming::Client(Err(error)) => return Err(error),
                Incoming::Backend(Err(error)) => {
                    self.backend_error = Some(error);
                    self.backend = None;
                    return Ok(SessionEvent::BackendFailed);
                }
                Incoming::Client(Ok(ConnectionEvent::Written(PacketKind::Disconnect))) => {
                    self.backend = None;
                    return Ok(SessionEvent::Disconnected);
                }
                Incoming::Client(Ok(ConnectionEvent::Written(PacketKind::JoinGame))) => {
                    self.joined = self.pending_join_valid;
                    self.in_world = true;
                    self.switch_in_progress = false;
                    return Ok(SessionEvent::Packet);
                }
                Incoming::Client(Ok(ConnectionEvent::Written(_)))
                | Incoming::Backend(Ok(ConnectionEvent::Written(_))) => {
                    return Ok(SessionEvent::Packet);
                }
                Incoming::Client(Ok(ConnectionEvent::Read(None))) => {
                    self.client_eof = true;
                    let _ = backend.io.shutdown().await;
                    return Ok(SessionEvent::ClientClosed);
                }
                Incoming::Backend(Ok(ConnectionEvent::Read(None))) => {
                    self.backend = None;
                    return Ok(SessionEvent::BackendClosed);
                }
                Incoming::Client(Ok(ConnectionEvent::Read(Some(mut packet)))) => {
                    let mut raw = self.client.raw.take();
                    let phase = self.client.state.phase(Direction::Serverbound);
                    let kind =
                        self.client
                            .state
                            .observe(version, Direction::Serverbound, &packet)?;
                    if kind == PacketKind::LoginStart {
                        self.login_start = Some(packet.clone());
                        if !self.signed_chat
                            && let Some(keyless) = protocol::without_profile_key(version, &packet)?
                        {
                            packet = keyless;
                            raw = None;
                        }
                    }
                    if !self.signed_chat
                        && phase == State::Play
                        && version
                            .switching()
                            .is_some_and(|caps| caps.chat_session_update(&packet))
                    {
                        // Without a chat session the backend cannot verify
                        // signatures and takes the player's chat as unsigned.
                        return Ok(SessionEvent::Packet);
                    }
                    if crate::bungeecord::payload(version, phase, Direction::Serverbound, &packet)
                        .is_some()
                    {
                        // Never allow a client to impersonate this proxy to a
                        // backend, including during configuration or switching.
                        // The bridge being off changes nothing: a backend
                        // plugin still trusts this channel as coming from a proxy.
                        return Ok(SessionEvent::Packet);
                    }
                    if let Some(click) = protocol::dialog::click(version, phase, &packet)?
                        && click.id.starts_with("rift:")
                    {
                        // Rift's namespace never reaches a backend. A click on
                        // a dialog that is gone, or a made-up one, is dropped.
                        let payload = click.payload()?;
                        return Ok(self.dialog_click(&click.id, payload));
                    }
                    // Packets for Rift's menus never reach the backend.
                    if phase == State::Play
                        && let Some(event) = self.menu_client_packet(version, &packet)?
                    {
                        return Ok(event);
                    }
                    self.remember_client_packet(phase, &packet)?;
                    let backend = self.backend.as_mut().unwrap();
                    if kind == PacketKind::LoginPluginResponse {
                        backend.login_plugins.client_response(&packet)?;
                    }
                    if kind == PacketKind::EncryptionResponse {
                        return Err(protocol::invalid("unexpected client encryption response"));
                    }
                    if self.network
                        && phase == State::Play
                        && self.joined
                        && let Some(caps) = version.switching()
                        && let Some((id, text)) =
                            caps.proxy_suggestion_request(&packet, &|name| {
                                self.extension
                                    .as_ref()
                                    .is_some_and(|extension| extension.intercepts(name))
                                    || (self.permission_commands.is_some()
                                        && crate::permissions::command::COMMAND_NAMES
                                            .contains(&name))
                            })?
                    {
                        if self.suggestions.allow() {
                            return Ok(SessionEvent::Suggestions(SuggestionRequest { id, text }));
                        }
                        // The loop writes the queued answer and reports it.
                        let empty = caps.suggestions(version, id, 0, 0, &[])?;
                        self.client.queue(version, Direction::Clientbound, &empty)?;
                        continue;
                    }
                    if self.network
                        && phase == State::Play
                        && self.joined
                        && let Some(caps) = version.switching()
                        // Looked up now, not when the session began: plugins
                        // register commands when they (re)start.
                        && let Some((command, acknowledgement)) =
                            caps.proxy_command_with(&packet, &|name| {
                                self.extension
                                    .as_ref()
                                    .is_some_and(|extension| extension.intercepts(name))
                                    || (self.permission_commands.is_some()
                                        && crate::permissions::command::COMMAND_NAMES
                                            .contains(&name))
                            })?
                    {
                        if let Some(acknowledgement) = acknowledgement {
                            backend.queue(version, Direction::Serverbound, &acknowledgement)?;
                        }
                        return Ok(SessionEvent::ProxyCommand(command));
                    }
                    // What is left of chat is the backend's: messages, and
                    // commands neither Rift nor a plugin owns. A `chat` hook
                    // sees it first, on the client's own protocol. Dropping
                    // is harmless when this session's signing material was
                    // withheld or the packet carries no signature. Dropping
                    // a packet the backend verifies breaks the chain, which
                    // only attaching the backend again repairs, so the hook
                    // sees those only while the owner can switch backends.
                    let chained = self.signed_chat || self.chat_chain_broken;
                    // can_switch(), by field: `backend` is borrowed.
                    let switchable = self.network
                        && self.joined
                        && !self.switch_in_progress
                        && !self.client_eof
                        && self.client.state.settled(State::Play);
                    if phase == State::Play
                        && let Some(caps) = version.switching()
                        && caps.is_chat(&packet)
                        && self
                            .extension
                            .as_ref()
                            .is_some_and(|extension| extension.handles_chat())
                        && let Some(attempt) = caps.parse_chat(&packet)?
                        && (!chained || !attempt.signed || switchable)
                    {
                        self.held_chat = Some(HeldPacket {
                            packet,
                            raw,
                            acknowledgement: attempt.ack,
                            chained: chained && attempt.signed,
                        });
                        return Ok(SessionEvent::Chat(HeldChat {
                            kind: match attempt.kind {
                                protocol::ChatKind::Message => crate::extensions::ChatKind::Message,
                                protocol::ChatKind::Command => crate::extensions::ChatKind::Command,
                            },
                            text: attempt.text,
                        }));
                    }
                    // Untranslated packets reach the backend as the client framed them.
                    backend.queue_forwarded(version, Direction::Serverbound, &packet, raw)?;
                }
                Incoming::Backend(Ok(ConnectionEvent::Read(Some(packet)))) => {
                    // Packets Rift neither translates nor rewrites reach the
                    // client as the backend framed them.
                    let raw = backend.raw.take();
                    let phase = backend.state.phase(Direction::Clientbound);
                    let kind = backend
                        .state
                        .observe(version, Direction::Clientbound, &packet)?;
                    // A network session holds an in-play kick so its owner
                    // can move the player instead. A reason Rift cannot read
                    // reaches the client unheld.
                    if kind == PacketKind::Disconnect
                        && phase == State::Play
                        // can_switch(), by field: `backend` is borrowed.
                        // `network` implies a switchable version.
                        && self.network
                        && self.joined
                        && !self.switch_in_progress
                        && !self.client_eof
                        && self.client.state.settled(State::Play)
                        && let Ok(reason) = protocol::disconnect_reason(version, &packet)
                    {
                        self.held_kick = Some((packet, reason.clone()));
                        self.backend = None;
                        return Ok(SessionEvent::BackendKicked(reason));
                    }
                    if self.bungeecord
                        && let Some(payload) = crate::bungeecord::payload(
                            version,
                            phase,
                            Direction::Clientbound,
                            &packet,
                        )
                    {
                        let ready = backend.state.settled(State::Play) && self.can_switch();
                        // The channel belongs to the proxy. Unknown, malformed
                        // and premature requests must never leak to the client.
                        return Ok(
                            if ready && let Ok(Some(request)) = crate::bungeecord::decode(payload) {
                                SessionEvent::BungeeCord(request)
                            } else {
                                SessionEvent::Packet
                            },
                        );
                    }
                    if kind == PacketKind::CookieRequest {
                        self.initial_retry_safe = false;
                    }
                    // A backend dialog replaces Rift's; a backend clear closes it.
                    if self.dialog.is_some()
                        && protocol::dialog::backend(version, phase, &packet).is_some()
                    {
                        self.dialog = None;
                    }
                    if phase == State::Play {
                        self.menus
                            .backend_packet(version, &packet, &mut self.client, backend)?;
                        self.legacy_state.observe(version, &packet)?;
                        if !self.tab_list.observe(version, &packet)? {
                            // Rift owns the header and footer.
                            return Ok(SessionEvent::Packet);
                        }
                        observe_world(
                            &mut self.world,
                            self.permission_contexts.as_deref(),
                            self.identity.as_ref(),
                            version,
                            &packet,
                        );
                    }
                    match kind {
                        PacketKind::LoginPluginRequest => {
                            if let Some(response) = backend
                                .login_plugins
                                .request(&packet, self.forwarding.as_ref())?
                            {
                                backend.queue(version, Direction::Serverbound, &response)?;
                            } else {
                                self.initial_retry_safe = false;
                                self.client
                                    .queue(version, Direction::Clientbound, &packet)?;
                            }
                        }
                        PacketKind::SetCompression => {
                            let threshold = read_varint(&mut packet.data.as_slice())?;
                            backend.codec.set_compression(threshold);
                            // Initial retries may use another compression threshold.
                            // The client's negotiated codec belongs to the session.
                            if self.client.codec.threshold().is_none() {
                                self.client
                                    .queue(version, Direction::Clientbound, &packet)?;
                                self.client.codec.set_compression(threshold);
                            } else {
                                return Ok(SessionEvent::Packet);
                            }
                        }
                        PacketKind::EncryptionRequest => return Err(encryption_unsupported()),
                        PacketKind::LoginSuccess => {
                            backend
                                .login_plugins
                                .require_forwarded(self.forwarding.as_ref())?;
                            let identity = protocol::success_identity(version, &packet)?;
                            let requested = protocol::start_identity(
                                version,
                                self.login_start
                                    .as_ref()
                                    .ok_or_else(|| protocol::invalid("missing login start"))?,
                            )?;
                            if identity.name != requested.name {
                                return Err(protocol::invalid("backend changed the player name"));
                            }
                            let packet = if let Some(profile) = &self.authenticated_profile {
                                if identity.uuid != Some(profile.uuid)
                                    || identity.name != profile.name
                                {
                                    return Err(protocol::invalid(
                                        if self
                                            .forwarding
                                            .as_ref()
                                            .is_some_and(|forwarding| !forwarding.velocity())
                                        {
                                            "Backend ignored BungeeCord forwarding. Set settings.bungeecord: true in spigot.yml."
                                        } else {
                                            "backend changed the authenticated player identity"
                                        },
                                    ));
                                }
                                forwarding::login_success(profile, version, &packet)?
                            } else {
                                packet
                            };
                            self.identity = Some(identity);
                            self.client
                                .queue(version, Direction::Clientbound, &packet)?;
                        }
                        PacketKind::JoinGame => {
                            let validation = version
                                .switching()
                                .unwrap()
                                .validate_join(&packet, self.authenticated_profile.is_some());
                            self.pending_join_valid = validation.is_ok();
                            // Opaque ordinary relays keep forwarding, but only a
                            // valid supported world can become transfer-ready.
                            if self.network || self.switch_in_progress {
                                validation?;
                            }
                            self.client.queue_forwarded(
                                version,
                                Direction::Clientbound,
                                &packet,
                                raw,
                            )?;
                        }
                        PacketKind::StartConfiguration => {
                            self.joined = false;
                            self.in_world = false;
                            self.tab_list.reset();
                            self.boss_bars.reset();
                            self.dialog = None;
                            self.end_menu_for_configuration()?;
                            self.client
                                .queue(version, Direction::Clientbound, &packet)?;
                        }
                        _ => {
                            let mut raw = raw;
                            let packet = if self.network
                                && phase == State::Play
                                && let Some(caps) = version.switching()
                                && packet.id == caps.commands
                            {
                                raw = None;
                                // Rebuilt per tree, so permission changes
                                // show with the backend's next Commands packet.
                                let mut commands =
                                    self.extension.as_ref().map_or_else(Vec::new, |extension| {
                                        extension.visible_commands()
                                    });
                                commands.extend(self.visible_permission_commands());
                                caps.network_commands_with(&packet, &commands)?
                            } else {
                                packet
                            };
                            if phase == State::Play
                                && version
                                    .switching()
                                    .is_some_and(|caps| packet.id == caps.bundle_delimiter)
                            {
                                if !packet.data.is_empty() {
                                    return Err(protocol::invalid("invalid bundle delimiter"));
                                }
                                self.bundle_open = !self.bundle_open;
                            }
                            self.client.queue_forwarded(
                                version,
                                Direction::Clientbound,
                                &packet,
                                raw,
                            )?;
                        }
                    }
                }
            }
        }
    }

    pub async fn run(&mut self) -> io::Result<SessionEvent> {
        loop {
            match self.forward().await? {
                SessionEvent::Packet => {}
                event => return Ok(event),
            }
        }
    }

    pub async fn disconnect(&mut self, reason: &str) -> io::Result<()> {
        self.disconnect_with(|version, state| protocol::disconnect(version, state, reason))
            .await
    }

    /// Disconnect with a JSON text component checked by `protocol::validate_component`.
    pub async fn disconnect_component(&mut self, reason: &serde_json::Value) -> io::Result<()> {
        self.disconnect_with(|version, state| {
            protocol::disconnect_component(version, state, reason)
        })
        .await
    }

    /// Disconnect with plain text or a validated JSON text component.
    pub async fn disconnect_text(&mut self, reason: &crate::text::Text) -> io::Result<()> {
        match reason {
            crate::text::Text::Plain(text) => self.disconnect(text).await,
            crate::text::Text::Component(component) => self.disconnect_component(component).await,
        }
    }

    /// Send the client to `host:port` with the Transfer packet and close the
    /// connection, as a cluster peer does when it drains. `Ok(false)`, with
    /// nothing written, when this client cannot be transferred now: before
    /// 1.20.5, or outside configuration and play.
    pub async fn transfer_client(&mut self, host: &str, port: u16) -> io::Result<bool> {
        self.client.flush_pending().await?;
        let state = self.client.state.phase(Direction::Clientbound);
        let Some(version) = self.version else {
            return Ok(false);
        };
        let Ok(packet) = protocol::transfer(version, state, host, port) else {
            return Ok(false);
        };
        self.client
            .codec
            .write(&mut self.client.io, &packet)
            .await?;
        self.client.state.close();
        self.backend = None;
        self.client.io.shutdown().await?;
        Ok(true)
    }

    async fn disconnect_with(
        &mut self,
        packet: impl FnOnce(Option<ProtocolVersion>, State) -> io::Result<Packet>,
    ) -> io::Result<()> {
        self.client.flush_pending().await?;
        let state = self.client.state.phase(Direction::Clientbound);
        if state != State::Closed {
            let packet = packet(self.version, state)?;
            self.client
                .codec
                .write(&mut self.client.io, &packet)
                .await?;
            self.client.state.close();
        }
        self.backend = None;
        self.client.io.shutdown().await
    }

    pub async fn status_request(&mut self) -> io::Result<()> {
        if !self.client.state.settled(State::Status) {
            return Err(protocol::invalid("not a status session"));
        }
        let frame = self
            .client
            .reader
            .read_frame(&mut self.client.io, 5)
            .await?
            .ok_or_else(|| protocol::invalid("missing status request"))?;
        let packet = Packet::from_body(&frame)?;
        if packet.id != 0 || !packet.data.is_empty() {
            return Err(protocol::invalid("expected empty status request"));
        }
        Ok(())
    }

    /// Answer a server-list request locally. A ping is echoed on this connection,
    /// independently of any backend probe or cached status document.
    pub async fn respond_status(&mut self, response: &Packet) -> io::Result<()> {
        if !self.client.state.settled(State::Status) {
            return Err(protocol::invalid("not a status session"));
        }
        self.client
            .codec
            .write(&mut self.client.io, response)
            .await?;
        if let Some(frame) = self
            .client
            .reader
            .read_frame(&mut self.client.io, 13)
            .await?
        {
            let ping = Packet::from_body(&frame)?;
            if ping.id != 1 || ping.data.len() != 8 {
                return Err(protocol::invalid("expected status ping"));
            }
            self.client.codec.write(&mut self.client.io, &ping).await?;
        }
        self.client.state.close();
        self.client.io.shutdown().await
    }
}

/// Follow a clientbound play packet's world, in the client's protocol, and
/// push a change to the authority.
fn observe_world(
    world: &mut protocol::PlayerWorld,
    authority: Option<&crate::permissions::Authority>,
    identity: Option<&PlayerIdentity>,
    version: ProtocolVersion,
    packet: &Packet,
) {
    if authority.is_none() {
        return;
    }
    if let Some(update) = version
        .switching()
        .and_then(|caps| caps.world_update(packet))
        && world.apply(update)
    {
        sync_world(authority, identity, world);
    }
}

fn sync_world(
    authority: Option<&crate::permissions::Authority>,
    identity: Option<&PlayerIdentity>,
    world: &protocol::PlayerWorld,
) {
    let (Some(authority), Some(uuid)) = (authority, identity.and_then(|identity| identity.uuid))
    else {
        return;
    };
    authority.set_session_contexts(
        rift_permissions::Uuid::from_bytes(uuid),
        world.dimension.as_deref(),
        world.gamemode.map(protocol::GameMode::name),
    );
}

/// Wait until `deadline`, or forever without one.
async fn sleep_until(deadline: Option<std::time::Instant>) {
    match deadline {
        Some(deadline) => tokio::time::sleep_until(deadline.into()).await,
        None => std::future::pending().await,
    }
}

fn velocity_needs_1_13() -> io::Error {
    io::Error::new(
        io::ErrorKind::Unsupported,
        "Velocity forwarding requires Minecraft 1.13 or newer. Use forwarding.mode = 'bungeeguard' for older versions.",
    )
}

fn encryption_unsupported() -> io::Error {
    io::Error::new(
        io::ErrorKind::Unsupported,
        "Backend encryption is unsupported. Rift requires an offline-mode backend.",
    )
}

#[cfg(test)]
mod tests;
