# TG-Bench

Live, serial Telegram MTProto file-transfer benchmarks for five client libraries.
The benchmark runs on one GitHub-hosted Ubuntu runner and uses the same Telegram
bot, Premium account, and private group for every client in a run.

<!-- benchmark:start -->
## Latest Benchmark

No live results yet. Run the **Telegram benchmark** workflow to generate the chart.
<!-- benchmark:end -->

## Setup

1. Create a **dedicated private group**. Add the test bot and the Telegram Premium
   user, and make sure both can send documents and read the group's messages.
   Do not use a production group. The benchmark posts up to ten random test
   documents, about 22.5 GB total; it leaves them in the group for manual cleanup.
2. Sign in once locally with PyroBlack or Auragram and export a session string
   for **each** account (`await app.export_session_string()` in PyroBlack, or
   `client.stored().export()` in Auragram). The bot can be authorized locally
   with its token, but the workflow needs the **bot session string**, not the
   token. Use dedicated sessions with matching Telegram application
   credentials, and close the exporting clients before running. Do not use the
   same sessions elsewhere while the workflow runs. The benchmark checks the
   underlying identity and Premium status before measuring.
3. Set these as GitHub Actions secrets on `TG-Bench`. Use the
   `telegram-benchmark` environment if you want approval before live access.
   Store the strings exactly as exported, without surrounding quotes.

| Secret | Value |
|---|---|
| `TG_API_ID` | Telegram application ID |
| `TG_API_HASH` | Telegram application hash |
| `TG_BOT_SESSION` | Production PyroBlack/Auragram string for the bot |
| `TG_PREMIUM_SESSION` | Production PyroBlack/Auragram string for the Premium user |
| `TG_BENCH_CHAT_ID` | Signed numeric chat ID as returned by PyroBlack (`chat.id`) |

TG-Bench resolves the chat separately for both sessions at startup. Basic
groups and private supergroups work with just the signed chat ID; no access
hash secrets are needed. The Premium account must see the group in its chats
(main or archived), and the bot must be a member. If setup fails, verify the
chat ID and membership before re-running.

4. On GitHub, open **Actions > Telegram benchmark > Run workflow** on `main`.
   There is no scheduled or pull-request trigger. If branch protection blocks
   the results commit, or `main` advances during the test, download the
   `telegram-benchmark` artifact from the run. The publish job uses the
   repository's `GITHUB_TOKEN`; do not add a personal access token.

Treat session strings as account credentials. Never paste them into a GitHub
issue, workflow input, or commit. Only the live measurement step receives
secrets. The publish job has no Telegram secrets, and artifacts contain only
the chart, README and sanitized measurements.

## Method

- **Pinned clients:** [Auragram](https://crates.io/crates/auragram/1.1.0) 1.1.0
  (the released crate, with its default bot upload pacing),
  [gogram](https://github.com/xAmarnath/gogram/tree/722233547718775a998fb98610fb8a6e5d4ae562)
  v2.0.0-beta1, [grammers](https://crates.io/crates/grammers-client/0.12.0) 0.12.0,
  [PyroBlack](https://github.com/eyMarv/pyroblack) 3.1.0 with TgCrypto, and
  [EDM115/miniproto](https://github.com/EDM115/miniproto) 0.3.0. These are fixed
  versions, not floating package installs. Libraries use their own default
  transfer concurrency and pacing.
- **Workload:** Each client uploads and downloads one 1,500,000,000-byte bot
  file and one 3,000,000,000-byte Premium file. One random payload per account
  mode is reused across clients for that run. Each upload posts a new document;
  the paired download fetches that specific message. All passes use the same
  runner. Library order reverses for Premium.
- **Cooldown:** No two transfers run at once. There are at least five minutes
  from the end of one attempted transfer to the start of the next, including
  between upload and download, and no wait after the final transfer. A full run spends
  at least **95 minutes** cooling down and transfers **45 GB** of payload
  before retries. A cooldown reduces overlap but does not guarantee avoiding
  Telegram flood waits. If a surfaced wait exceeds five minutes, the runner
  skips further transfers for that account rather than ignoring the wait.
- **Timing:** Upload time includes the final Telegram document send; download
  time ends when the client finishes writing the file. Connection/auth checks,
  the download's message lookup, and SHA-256 verification are outside the
  throughput timer. Download size and SHA-256 must both match before a speed
  is reported. Flood-wait counts are only shown where observable; `n/a` does
  not imply zero.
- **Resources:** Each adapter stays connected but idle for five seconds
  after authentication and any message lookup. Linux process counters
  measure user + system CPU time and RSS in that baseline and separately
  during the transfer. Mean CPU is relative to one logical core (100% =
  one full core); RSS is sampled every 200 ms and at phase boundaries, so
  very short spikes may be missed. Raw results also include CPU seconds for
  each phase. The transfer window includes any library pacing and retries,
  but not setup, cleanup, or verification.
- **Failures:** The per-operation process deadline is ten minutes plus the idle baseline. A failed
  upload skips its download; failed, limited, timed-out and corrupt transfers
  are not plotted as zero throughput. Smaller files are never substituted.
  A completed matrix with no verified downloads is available as an artifact
  but does not overwrite the README's last published results.

Treat single-pass results as a snapshot of that runner and Telegram route.
GitHub runner bandwidth, Telegram's rate limits, media datacenters, and
library-specific defaults can move the numbers between runs.

### Offline checks

Run `python -m unittest discover -s tests -v`. No Telegram account, session
or network access is required by these tests.
