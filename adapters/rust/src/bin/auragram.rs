use anyhow::{bail, Context};
use std::env;
use std::sync::Arc;
use std::time::Instant;
use tgbench_adapters::{
    identity_mismatch, parse_config, phase, print_result, BenchConfig, BenchPeer, Direction, Mode,
    ResultRow,
};

use auragram::messages::get_messages_for_peer;
use auragram::methods::users::contacts::get_me;
use auragram::storage::Storage;
use auragram::tl::generated::types::{self, ctor};
use auragram::transfers::{
    document_from_message, download_file_with_refresh, send_uploaded_document_to, upload_file,
    DocumentRefresh, TransferOptions,
};
use auragram::{Client, ClientParams, StoredSession};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let config = parse_config()?;
    run(config).await
}

async fn run(config: BenchConfig) -> anyhow::Result<()> {
    let stored = StoredSession::parse(&env::var("TG_SESSION").context("missing TG_SESSION")?)
        .context("invalid session string")?;
    let client = Client::connect(
        Arc::new(Storage::in_memory().context("storage")?),
        stored,
        ClientParams::default(),
    )
    .await
    .context("connect")?;

    let me_raw = get_me(client.clone()).await.context("get_me")?;
    let types::User::User(me) = me_raw else {
        identity_mismatch();
    };
    let expect_bot = config.mode == Mode::Bot;
    if me.id as u64 != config.account_id || me.bot != expect_bot {
        identity_mismatch();
    }
    if config.mode == Mode::Premium && !me.premium {
        identity_mismatch();
    }

    let peer = match config.peer {
        BenchPeer::Basic { chat_id } => {
            types::InputPeer::InputPeerChat(ctor::InputPeerChat { chat_id })
        }
        BenchPeer::Channel {
            channel_id,
            access_hash,
        } => types::InputPeer::InputPeerChannel(ctor::InputPeerChannel {
            channel_id,
            access_hash,
        }),
    };

    let row = match config.direction {
        Direction::Upload => upload(&config, client.clone(), peer).await?,
        Direction::Download => download(&config, client.clone(), peer).await?,
    };
    client.close().await;
    print_result(&row)
}

async fn upload(
    config: &BenchConfig,
    client: Arc<Client>,
    peer: types::InputPeer,
) -> anyhow::Result<ResultRow> {
    let name = config
        .path
        .file_name()
        .context("path has no file name")?
        .to_string_lossy()
        .into_owned();
    phase("ready").await?;
    let start = Instant::now();
    let uploaded = upload_file(
        client.clone(),
        &config.path,
        name.clone(),
        TransferOptions::default(),
    )
    .await?;
    let document = send_uploaded_document_to(
        client.clone(),
        uploaded,
        peer,
        name,
        "application/octet-stream".into(),
    )
    .await?;
    let elapsed_s = start.elapsed().as_secs_f64();
    phase("done").await?;
    let message_id = document
        .message_id
        .ok_or_else(|| anyhow::anyhow!("missing message id"))?;
    if message_id <= 0 {
        bail!("nonpositive message id");
    }
    Ok(ResultRow {
        elapsed_s,
        message_id,
        flood_waits: None,
        media_dc: Some(document.dc_id),
    })
}

async fn download(
    config: &BenchConfig,
    client: Arc<Client>,
    peer: types::InputPeer,
) -> anyhow::Result<ResultRow> {
    let id = config.message_id;
    let messages = get_messages_for_peer(client.clone(), peer.clone(), vec![id]).await?;
    let message = messages
        .into_iter()
        .find(|message| matches!(message, types::Message::Message(value) if value.id == id))
        .context("message not found")?;
    if let types::Message::Message(value) = &message {
        if let BenchPeer::Basic { chat_id } = config.peer {
            let matches_chat = matches!(
                value.peer_id.as_ref(),
                types::Peer::PeerChat(peer_chat) if peer_chat.chat_id == chat_id
            );
            if !matches_chat {
                bail!("message peer mismatch");
            }
        }
    }
    let document = document_from_message(&message).context("message has no document")?;
    if document.photo_thumb_size.is_some() {
        bail!("message media is not a document");
    }
    let refresh = match config.peer {
        BenchPeer::Basic { .. } => None,
        BenchPeer::Channel {
            channel_id,
            access_hash,
        } => Some(DocumentRefresh {
            channel: types::InputChannel::InputChannel(ctor::InputChannel {
                channel_id,
                access_hash,
            }),
            message_id: id,
        }),
    };
    let media_dc = document.dc_id;
    phase("ready").await?;
    let start = Instant::now();
    download_file_with_refresh(
        client.clone(),
        document.dc_id,
        document.location(),
        document.size,
        &config.path,
        TransferOptions::default(),
        refresh,
    )
    .await?;
    let elapsed_s = start.elapsed().as_secs_f64();
    phase("done").await?;
    Ok(ResultRow {
        elapsed_s,
        message_id: id,
        flood_waits: None,
        media_dc: Some(media_dc),
    })
}
