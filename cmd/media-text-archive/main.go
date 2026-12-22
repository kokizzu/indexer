package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"time"

	"indexer/conf"
	"indexer/mediaarchive"
	"indexer/model"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) < 2 {
		return errors.New("usage: media-text-archive <plan|archive|verify|prepare-retire|cancel-retire|retire-preview|retire|status> <sqlite-state> [roots|retire-id]")
	}
	mode, statePath := args[0], args[1]
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		return fmt.Errorf("load Indexer config: %w", err)
	}
	store := model.NewStore(cfg, &http.Client{Timeout: 15 * time.Minute})
	if err := store.EnsureSchema(); err != nil {
		return fmt.Errorf("ensure ClickHouse schema: %w", err)
	}
	manager, err := mediaarchive.Open(statePath, store)
	if err != nil {
		return err
	}
	defer manager.Close()

	switch mode {
	case "plan":
		if len(args) < 3 {
			return errors.New("plan requires one or more source roots")
		}
		summary, err := manager.Plan(args[2:])
		if err != nil {
			return err
		}
		return printJSON(summary)
	case "archive":
		summary, err := manager.Archive()
		if err != nil {
			_ = printJSON(summary)
			return err
		}
		return printJSON(summary)
	case "verify":
		summary, codec, compressed, uncompressed, err := manager.Verify()
		if printErr := printJSON(map[string]any{
			"summary": summary, "codec": codec, "content_compressed_bytes": compressed,
			"content_uncompressed_bytes": uncompressed,
		}); printErr != nil {
			return printErr
		}
		return err
	case "prepare-retire":
		batchID, summary, err := manager.PrepareRetire()
		if err != nil {
			return err
		}
		return printJSON(map[string]any{"retire_batch_id": batchID, "summary": summary})
	case "cancel-retire":
		if len(args) != 3 {
			return errors.New("cancel-retire requires the exact retire_batch_id from prepare-retire")
		}
		summary, err := manager.CancelRetirementPreview(args[2])
		if err != nil {
			return err
		}
		return printJSON(summary)
	case "retire":
		if len(args) != 3 {
			return errors.New("retire requires the exact retire_batch_id from prepare-retire")
		}
		summary, err := manager.Retire(args[2])
		if printErr := printJSON(summary); printErr != nil {
			return printErr
		}
		return err
	case "retire-preview":
		if len(args) != 3 {
			return errors.New("retire-preview requires the exact retire_batch_id from prepare-retire")
		}
		items, err := manager.RetirementPreview(args[2])
		if err != nil {
			return err
		}
		return printJSON(map[string]any{"retire_batch_id": args[2], "count": len(items), "files": items})
	case "status":
		summary, err := manager.Status()
		if err != nil {
			return err
		}
		return printJSON(summary)
	default:
		return fmt.Errorf("unsupported archive mode %q", mode)
	}
}

func printJSON(value any) error {
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	return encoder.Encode(value)
}
