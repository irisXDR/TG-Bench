package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"github.com/xAmarnath/gogram/telegram"
)

type resultRow struct {
	ElapsedS   float64 `json:"elapsed_s"`
	MessageID  int32   `json:"message_id"`
	FloodWaits *int64  `json:"flood_waits"`
	MediaDC    *int32  `json:"media_dc"`
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: <bot|premium> <upload|download> <absolute-path> <message-id>")
	os.Exit(2)
}

func identityMismatch() {
	fmt.Fprintln(os.Stderr, "benchmark identity mismatch")
	os.Exit(3)
}

func phase(name string) error {
	if _, err := fmt.Printf("TG_BENCH_PHASE\t%s\n", name); err != nil {
		return err
	}
	var ack [1]byte
	if _, err := io.ReadFull(os.Stdin, ack[:]); err != nil {
		return err
	}
	if ack[0] != '\n' {
		return fmt.Errorf("benchmark phase not acknowledged")
	}
	return nil
}

func envInt(name string) (int64, error) {
	raw, ok := os.LookupEnv(name)
	if !ok {
		return 0, fmt.Errorf("missing %s", name)
	}
	value, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("%s must be an integer", name)
	}
	return value, nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run() error {
	args := os.Args[1:]
	if len(args) != 4 {
		usage()
	}
	mode := args[0]
	if mode != "bot" && mode != "premium" {
		usage()
	}
	direction := args[1]
	if direction != "upload" && direction != "download" {
		usage()
	}
	path := args[2]
	if !filepath.IsAbs(path) {
		return fmt.Errorf("path must be absolute")
	}
	messageID64, err := strconv.ParseInt(args[3], 10, 32)
	if err != nil {
		return fmt.Errorf("message id must be an integer")
	}
	messageID := int32(messageID64)
	if direction == "upload" && messageID != 0 {
		return fmt.Errorf("message id must be zero on upload")
	}

	apiID, err := envInt("TG_API_ID")
	if err != nil {
		return err
	}
	dcID, err := envInt("TG_DC_ID")
	if err != nil {
		return err
	}
	if dcID < 1 || dcID > 5 {
		return fmt.Errorf("TG_DC_ID out of range")
	}
	accountID, err := envInt("TG_ACCOUNT_ID")
	if err != nil {
		return err
	}
	chatID, err := envInt("TG_BENCH_CHAT_ID")
	if err != nil {
		return err
	}
	peerHash, err := envInt("TG_PEER_HASH")
	if err != nil {
		return err
	}

	basic := chatID > -1000000000000
	bare := -chatID
	if !basic {
		bare = -chatID - 1000000000000
	}

	client, err := telegram.NewClient(telegram.ClientConfig{
		AppID:         int32(apiID),
		AppHash:       os.Getenv("TG_API_HASH"),
		StringSession: os.Getenv("TG_GOGRAM_SESSION"),
		MemorySession: true,
		NoUpdates:     true,
		DisableCache:  true,
		DataCenter:    int(dcID),
	})
	if err != nil {
		return err
	}
	defer client.Stop()
	if err := client.Connect(); err != nil {
		return err
	}

	me, err := client.GetMe()
	if err != nil {
		return err
	}
	expectBot := mode == "bot"
	if me.ID != accountID || me.Bot != expectBot {
		identityMismatch()
	}
	if mode == "premium" && !me.Premium {
		identityMismatch()
	}

	var peer telegram.InputPeer
	if basic {
		peer = &telegram.InputPeerChat{ChatID: bare}
	} else {
		peer = &telegram.InputPeerChannel{ChannelID: bare, AccessHash: peerHash}
	}

	ctx := context.Background()
	var row resultRow
	if direction == "upload" {
		row, err = upload(client, peer, path, ctx)
	} else {
		row, err = download(client, peer, path, messageID, basic, bare, ctx)
	}
	if err != nil {
		return err
	}

	var floods int64
	for _, stats := range client.GetTransferStats() {
		if stats.Upload == (direction == "upload") {
			floods += stats.FloodWaits
		}
	}
	row.FloodWaits = &floods

	encoded, err := json.Marshal(row)
	if err != nil {
		return err
	}
	fmt.Printf("TG_BENCH_RESULT\t%s\n", encoded)
	return nil
}

func upload(client *telegram.Client, peer telegram.InputPeer, path string, ctx context.Context) (resultRow, error) {
	if err := phase("ready"); err != nil {
		return resultRow{}, err
	}
	start := time.Now()
	uploaded, err := client.UploadFile(path, &telegram.UploadOptions{Ctx: ctx, ChunkSize: 512 * 1024})
	if err != nil {
		return resultRow{}, err
	}
	msg, err := client.SendMedia(peer, uploaded, &telegram.MediaOptions{
		ForceDocument: true,
		FileName:      filepath.Base(path),
		MimeType:      "application/octet-stream",
	})
	if err != nil {
		return resultRow{}, err
	}
	elapsed := time.Since(start).Seconds()
	if err := phase("done"); err != nil {
		return resultRow{}, err
	}
	if msg == nil || msg.ID <= 0 {
		return resultRow{}, fmt.Errorf("missing or nonpositive message id")
	}
	return resultRow{
		ElapsedS:  elapsed,
		MessageID: msg.ID,
		MediaDC:   mediaDC(msg),
	}, nil
}

func mediaDC(msg *telegram.NewMessage) *int32 {
	media, ok := msg.Media().(*telegram.MessageMediaDocument)
	if !ok {
		return nil
	}
	document, ok := media.Document.(*telegram.DocumentObj)
	if !ok {
		return nil
	}
	dc := document.DcID
	return &dc
}

func download(client *telegram.Client, peer telegram.InputPeer, path string, id int32, basic bool, bare int64, ctx context.Context) (resultRow, error) {
	messages, err := client.GetMessages(peer, &telegram.SearchOption{IDs: []int32{id}, Context: ctx})
	if err != nil {
		return resultRow{}, err
	}
	var msg *telegram.NewMessage
	for i := range messages {
		if messages[i].ID == id {
			msg = &messages[i]
			break
		}
	}
	if msg == nil {
		return resultRow{}, fmt.Errorf("message not found")
	}
	if basic {
		if msg.Message == nil || msg.Message.PeerID == nil {
			return resultRow{}, fmt.Errorf("message peer mismatch")
		}
		peerChat, ok := msg.Message.PeerID.(*telegram.PeerChat)
		if !ok || peerChat.ChatID != bare {
			return resultRow{}, fmt.Errorf("message peer mismatch")
		}
	}
	media, ok := msg.Media().(*telegram.MessageMediaDocument)
	if !ok || media.Document == nil {
		return resultRow{}, fmt.Errorf("message media is not a document")
	}
	dc := mediaDC(msg)
	if err := phase("ready"); err != nil {
		return resultRow{}, err
	}
	start := time.Now()
	if _, err := client.DownloadMedia(msg.Media(), &telegram.DownloadOptions{FileName: path, Ctx: ctx}); err != nil {
		return resultRow{}, err
	}
	elapsed := time.Since(start).Seconds()
	if err := phase("done"); err != nil {
		return resultRow{}, err
	}
	return resultRow{
		ElapsedS:  elapsed,
		MessageID: id,
		MediaDC:   dc,
	}, nil
}
