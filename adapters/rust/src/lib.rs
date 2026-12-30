use anyhow::{bail, Context};
use serde::Serialize;
use std::env;
use std::io::{self, Write};
use std::path::PathBuf;
use tokio::io::AsyncReadExt;

#[derive(Serialize)]
pub struct ResultRow {
    pub elapsed_s: f64,
    pub message_id: i32,
    pub flood_waits: Option<u64>,
    pub media_dc: Option<i32>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Bot,
    Premium,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Direction {
    Upload,
    Download,
}

#[derive(Clone, Copy)]
pub enum BenchPeer {
    Basic { chat_id: i64 },
    Channel { channel_id: i64, access_hash: i64 },
}

pub struct BenchConfig {
    pub mode: Mode,
    pub direction: Direction,
    pub path: PathBuf,
    pub message_id: i32,
    pub api_id: i32,
    pub dc_id: i32,
    pub account_id: u64,
    pub peer: BenchPeer,
    /// Signed Bot API dialog identifier as passed in `TG_BENCH_CHAT_ID`.
    pub chat_id: i64,
}

fn usage() -> ! {
    eprintln!("usage: <bot|premium> <upload|download> <absolute-path> <message-id>");
    std::process::exit(2);
}

pub fn parse_config() -> anyhow::Result<BenchConfig> {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.len() != 4 {
        usage();
    }
    let mode = match args[0].as_str() {
        "bot" => Mode::Bot,
        "premium" => Mode::Premium,
        _ => usage(),
    };
    let direction = match args[1].as_str() {
        "upload" => Direction::Upload,
        "download" => Direction::Download,
        _ => usage(),
    };
    let path = PathBuf::from(&args[2]);
    if !path.is_absolute() {
        bail!("path must be absolute");
    }
    let message_id: i32 = args[3].parse().context("message id must be an integer")?;
    if direction == Direction::Upload && message_id != 0 {
        bail!("message id must be zero on upload");
    }
    let api_id: i32 = env::var("TG_API_ID")
        .context("missing TG_API_ID")?
        .parse()
        .context("TG_API_ID must be an integer")?;
    let dc_id: i32 = env::var("TG_DC_ID")
        .context("missing TG_DC_ID")?
        .parse()
        .context("TG_DC_ID must be an integer")?;
    if !(1..=5).contains(&dc_id) {
        bail!("TG_DC_ID out of range");
    }
    let account_id: u64 = env::var("TG_ACCOUNT_ID")
        .context("missing TG_ACCOUNT_ID")?
        .parse()
        .context("TG_ACCOUNT_ID must be an integer")?;
    let chat_id: i64 = env::var("TG_BENCH_CHAT_ID")
        .context("missing TG_BENCH_CHAT_ID")?
        .parse()
        .context("TG_BENCH_CHAT_ID must be an integer")?;
    let peer_hash: i64 = env::var("TG_PEER_HASH")
        .context("missing TG_PEER_HASH")?
        .parse()
        .context("TG_PEER_HASH must be an integer")?;
    let peer = if chat_id > -1_000_000_000_000 {
        BenchPeer::Basic { chat_id: -chat_id }
    } else {
        BenchPeer::Channel {
            channel_id: -chat_id - 1_000_000_000_000,
            access_hash: peer_hash,
        }
    };
    Ok(BenchConfig {
        mode,
        direction,
        path,
        message_id,
        api_id,
        dc_id,
        account_id,
        peer,
        chat_id,
    })
}

pub async fn phase(name: &str) -> anyhow::Result<()> {
    println!("TG_BENCH_PHASE\t{name}");
    io::stdout().flush()?;
    let mut ack = [0_u8; 1];
    tokio::io::stdin().read_exact(&mut ack).await?;
    if ack != [b'\n'] {
        bail!("benchmark phase not acknowledged");
    }
    Ok(())
}

pub fn identity_mismatch() -> ! {
    eprintln!("benchmark identity mismatch");
    std::process::exit(3);
}

pub fn print_result(row: &ResultRow) -> anyhow::Result<()> {
    println!("TG_BENCH_RESULT\t{}", serde_json::to_string(row)?);
    Ok(())
}
