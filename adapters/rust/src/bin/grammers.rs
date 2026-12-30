use anyhow::{bail, Context};
use std::env;
use std::sync::Arc;
use std::time::Instant;
use tgbench_adapters::{
    identity_mismatch, parse_config, phase, print_result, BenchConfig, BenchPeer, Direction, Mode,
    ResultRow,
};

use grammers_client::media::Media;
use grammers_client::message::InputMessage;
use grammers_client::session::storages::MemorySession;
use grammers_client::session::SessionData;
use grammers_client::Client;
use grammers_client::{tl, SenderPool};
use grammers_session::types::{PeerAuth, PeerId, PeerRef};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let config = parse_config()?;
    run(config).await
}

async fn run(config: BenchConfig) -> anyhow::Result<()> {
    let dc = config.dc_id;
    let mut session = SessionData::default();
    session.home_dc = dc;
    session
        .dc_options
        .get_mut(&dc)
        .context("unknown home DC")?
        .auth_key = Some(
        hex::decode(env::var("TG_AUTH_KEY_HEX").context("missing TG_AUTH_KEY_HEX")?)
            .context("invalid session key")?
            .try_into()
            .map_err(|_| anyhow::anyhow!("invalid session key length"))?,
    );
    let pool = SenderPool::new(Arc::new(MemorySession::from(session)), config.api_id);
    let client = Client::new(pool.handle);
    let runner = tokio::spawn(pool.runner.run());

    let result = bench(&config, &client).await;
    runner.abort();
    let row = result?;
    print_result(&row)
}

async fn bench(config: &BenchConfig, client: &Client) -> anyhow::Result<ResultRow> {
    let me = client.get_me().await.context("get_me")?;
    let grammers_tl_types::enums::User::User(me) = me.raw else {
        identity_mismatch();
    };
    let expect_bot = config.mode == Mode::Bot;
    if me.id as u64 != config.account_id || me.bot != expect_bot {
        identity_mismatch();
    }
    if config.mode == Mode::Premium && !me.premium {
        identity_mismatch();
    }

    let peer_hash = match config.peer {
        BenchPeer::Basic { .. } => 0,
        BenchPeer::Channel { access_hash, .. } => access_hash,
    };
    let peer = PeerRef {
        id: PeerId::from_bot_api_dialog_id(config.chat_id).context("invalid group id")?,
        auth: PeerAuth::from_hash(peer_hash),
    };

    match config.direction {
        Direction::Upload => upload(config, client, peer).await,
        Direction::Download => download(config, client, peer).await,
    }
}

async fn upload(config: &BenchConfig, client: &Client, peer: PeerRef) -> anyhow::Result<ResultRow> {
    phase("ready").await?;
    let start = Instant::now();
    let uploaded = client.upload_file(&config.path).await.context("upload")?;
    let message = client
        .send_message(peer, InputMessage::new().document(uploaded))
        .await
        .context("send")?;
    let elapsed_s = start.elapsed().as_secs_f64();
    phase("done").await?;
    let message_id = message.id();
    if message_id <= 0 {
        bail!("nonpositive message id");
    }
    let media_dc = message.media().and_then(document_dc);
    Ok(ResultRow {
        elapsed_s,
        message_id,
        flood_waits: None,
        media_dc,
    })
}

fn document_dc(media: Media) -> Option<i32> {
    if let Media::Document(document) = media {
        if let Some(tl::enums::Document::Document(raw)) = document.raw.document {
            return Some(raw.dc_id);
        }
    }
    None
}

async fn download(
    config: &BenchConfig,
    client: &Client,
    peer: PeerRef,
) -> anyhow::Result<ResultRow> {
    let id = config.message_id;
    let mut messages = client
        .get_messages_by_id(peer, &[id])
        .await
        .context("message lookup")?;
    let message = messages
        .pop()
        .flatten()
        .filter(|message| message.id() == id)
        .context("message not found")?;
    if let BenchPeer::Basic { chat_id } = config.peer {
        if let tl::enums::Message::Message(raw) = &message.raw {
            let matches_chat = matches!(
                &raw.peer_id,
                tl::enums::Peer::Chat(peer_chat) if peer_chat.chat_id == chat_id
            );
            if !matches_chat {
                bail!("message peer mismatch");
            }
        }
    }
    let media = message.media().context("message has no media")?;
    if !matches!(media, Media::Document(_)) {
        bail!("message media is not a document");
    }
    let media_dc = document_dc(media.clone());
    phase("ready").await?;
    let start = Instant::now();
    client
        .download_media(&media, &config.path)
        .await
        .context("download")?;
    let elapsed_s = start.elapsed().as_secs_f64();
    phase("done").await?;
    Ok(ResultRow {
        elapsed_s,
        message_id: id,
        flood_waits: None,
        media_dc,
    })
}
