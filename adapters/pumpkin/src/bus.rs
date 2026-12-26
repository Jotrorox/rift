//! The adapter only uses AUTH and REQUEST on rift-messaging/1.
//! Each request owns a fresh stream and has a single end-to-end deadline.
use std::{env, io, net::SocketAddr, sync::Arc, time::Duration};

use quinn::{Connection, Endpoint, crypto::rustls::QuicClientConfig};
use rustls::{
    RootCertStore,
    pki_types::{CertificateDer, pem::PemObject},
};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::Value;
use tokio::{net::lookup_host, time::timeout};

use crate::Config;

pub(crate) struct Connector {
    tls: quinn::ClientConfig,
    token: String,
}

pub(crate) struct Session {
    _endpoint: Endpoint,
    pub connection: Connection,
}

pub(crate) fn invalid(message: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.to_string())
}

impl Connector {
    pub fn new(cfg: &Config) -> io::Result<Self> {
        let token =
            env::var(&cfg.token_env).map_err(|_| invalid(format!("Missing {}", cfg.token_env)))?;
        if !(32..=1024).contains(&token.len()) || token.bytes().any(|b| b.is_ascii_control()) {
            return Err(invalid(
                "Expected a 32 to 1024 byte Rift bus token without control characters",
            ));
        }
        let mut roots = RootCertStore::empty();
        for cert in CertificateDer::pem_file_iter(&cfg.ca).map_err(invalid)? {
            roots.add(cert.map_err(invalid)?).map_err(invalid)?;
        }
        if roots.is_empty() {
            return Err(invalid("Expected at least one trusted CA certificate"));
        }
        let mut crypto = rustls::ClientConfig::builder_with_provider(Arc::new(
            rustls::crypto::ring::default_provider(),
        ))
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(invalid)?
        .with_root_certificates(roots)
        .with_no_client_auth();
        crypto.alpn_protocols = vec![b"rift-messaging/1".to_vec()];
        let mut tls = quinn::ClientConfig::new(Arc::new(
            QuicClientConfig::try_from(crypto).map_err(invalid)?,
        ));
        let mut transport = quinn::TransportConfig::default();
        transport.max_concurrent_uni_streams(0u32.into());
        transport.max_concurrent_bidi_streams(0u32.into());
        transport.datagram_receive_buffer_size(None);
        transport.max_idle_timeout(Some(Duration::from_secs(15).try_into().map_err(invalid)?));
        tls.transport_config(Arc::new(transport));
        Ok(Self { tls, token })
    }

    async fn handshake(&self, addr: SocketAddr, name: &str) -> io::Result<Session> {
        let bind = if addr.is_ipv4() {
            "0.0.0.0:0"
        } else {
            "[::]:0"
        };
        let mut endpoint = Endpoint::client(bind.parse().expect("local bind address"))?;
        endpoint.set_default_client_config(self.tls.clone());
        let connection = endpoint
            .connect(addr, name)
            .map_err(io::Error::other)?
            .await
            .map_err(io::Error::other)?;
        let mut body = vec![1];
        put(&mut body, &self.token)?;
        if exchange(&connection, &body).await? != [2] {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Rift broker refused authentication",
            ));
        }
        Ok(Session {
            _endpoint: endpoint,
            connection,
        })
    }

    pub async fn open(&self, cfg: &Config) -> io::Result<Session> {
        let addresses = timeout(cfg.request_timeout, lookup_host(&cfg.address)).await??;
        let mut last = invalid("No addresses found");
        for addr in addresses {
            match timeout(cfg.request_timeout, self.handshake(addr, &cfg.server_name)).await {
                Ok(Ok(session)) => return Ok(session),
                Ok(Err(err)) => last = err,
                Err(elapsed) => last = elapsed.into(),
            }
        }
        Err(last)
    }
}

fn put(out: &mut Vec<u8>, value: &str) -> io::Result<()> {
    out.extend_from_slice(&u16::try_from(value.len()).map_err(invalid)?.to_be_bytes());
    out.extend_from_slice(value.as_bytes());
    Ok(())
}

fn string<'a>(input: &mut &'a [u8]) -> io::Result<&'a str> {
    let (len, rest) = input
        .split_first_chunk::<2>()
        .ok_or_else(|| invalid("Missing string length"))?;
    *input = rest;
    let data = input
        .split_off(..usize::from(u16::from_be_bytes(*len)))
        .ok_or_else(|| invalid("Truncated string"))?;
    std::str::from_utf8(data).map_err(invalid)
}

async fn exchange(connection: &Connection, payload: &[u8]) -> io::Result<Vec<u8>> {
    let (mut send, mut receive) = connection.open_bi().await.map_err(io::Error::other)?;
    let len = u32::try_from(payload.len()).map_err(invalid)?;
    send.write_all(&len.to_be_bytes())
        .await
        .map_err(io::Error::other)?;
    send.write_all(payload).await.map_err(io::Error::other)?;
    send.finish().map_err(io::Error::other)?;
    let mut buffer = receive
        .read_to_end(1_114_112 + 4)
        .await
        .map_err(io::Error::other)?;
    if buffer.len() < 5 || buffer[..4] != ((buffer.len() - 4) as u32).to_be_bytes() {
        return Err(invalid("Invalid broker frame length"));
    }
    buffer.drain(..4);
    if buffer[0] == 3 {
        let code = buffer
            .get(1..3)
            .ok_or_else(|| invalid("Missing broker error code"))?;
        let kind = if code == [0, 1] {
            io::ErrorKind::PermissionDenied
        } else {
            io::ErrorKind::Other
        };
        return Err(io::Error::new(kind, string(&mut &buffer[3..])?.to_owned()));
    }
    Ok(buffer)
}

#[derive(Deserialize)]
struct Reply<T> {
    ok: bool,
    data: Option<T>,
    error: Option<String>,
}

fn message<T: DeserializeOwned>(body: &[u8]) -> io::Result<T> {
    let mut input = body
        .strip_prefix(&[7])
        .ok_or_else(|| invalid("Expected MESSAGE"))?;
    if !string(&mut input)?.starts_with("_INBOX.") || !string(&mut input)?.is_empty() {
        return Err(invalid("Expected a broker reply"));
    }
    let reply: Reply<T> = serde_json::from_slice(input)?;
    if !reply.ok {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            reply.error.unwrap_or_else(|| "Request refused".into()),
        ));
    }
    reply.data.ok_or_else(|| invalid("Missing broker result"))
}

pub(crate) async fn request<T: DeserializeOwned>(
    connection: &Connection,
    subject: &str,
    data: Value,
    wait: Duration,
) -> io::Result<T> {
    let mut out = vec![9];
    out.extend_from_slice(
        &u32::try_from(wait.as_millis())
            .map_err(invalid)?
            .to_be_bytes(),
    );
    put(&mut out, subject)?;
    let body = serde_json::to_vec(&data)?;
    if body.len() > 16384 {
        return Err(invalid("Request exceeds 16 KiB"));
    }
    out.extend_from_slice(&body);
    message(&timeout(wait, exchange(connection, &out)).await??)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn replies_must_be_complete() {
        for data in [&b""[..], &[7], &[7, 0, 10, 0], &[2, 0, 0]] {
            assert!(message::<Value>(data).is_err());
        }
        let mut body = vec![7];
        put(&mut body, "_INBOX.123").unwrap();
        put(&mut body, "").unwrap();
        body.extend_from_slice(br#"{"ok":true,"data":41}"#);
        assert_eq!(message::<u64>(&body).unwrap(), 41);
    }
}
