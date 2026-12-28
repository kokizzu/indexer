package main

import (
	"encoding/json"
	"log"
	"os"
	"path/filepath"
	"time"

	"indexer/conf"
	"indexer/domain"
	"indexer/presentation"
)

func main() {
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatalf("load config: %v", err)
	}
	mode := "web"
	if len(os.Args) > 1 {
		mode = os.Args[1]
	}
	if mode == "backup-scheduler-status" {
		status := "disabled"
		if cfg.BackupSchedulerEnabled {
			status = "enabled"
		}
		log.Printf("automatic backup schedule: %s", status)
		return
	}

	dom := domain.New(cfg)
	if err := dom.EnsureProjectDirs(); err != nil {
		log.Fatalf("prepare project dirs: %v", err)
	}

	switch mode {
	case "config":
		raw, _ := json.MarshalIndent(cfg, "", "  ")
		log.Print(string(raw))
	case "migrate":
		if err := dom.StartClickHouse(); err != nil {
			log.Printf("clickhouse bootstrap warning: %v", err)
		}
		if err := dom.WaitClickHouse(45 * time.Second); err != nil {
			log.Fatalf("wait clickhouse: %v", err)
		}
		if err := dom.ApplyMigrations(); err != nil {
			log.Fatalf("apply migrations: %v", err)
		}
		log.Print("migrations applied")
	case "backup":
		if err := dom.StartClickHouse(); err != nil {
			log.Printf("clickhouse bootstrap warning: %v", err)
		}
		if err := dom.WaitClickHouse(45 * time.Second); err != nil {
			log.Fatalf("wait clickhouse: %v", err)
		}
		if err := dom.ApplyMigrations(); err != nil {
			log.Fatalf("apply migrations: %v", err)
		}
		path := filepath.Join("backup", "entries_"+time.Now().Format("20060102_150405")+".jsonl")
		if err := dom.Store.BackupEntries(path); err != nil {
			log.Fatalf("backup entries: %v", err)
		}
		log.Print("backup written to ", path)
	case "restore":
		if len(os.Args) < 3 {
			log.Fatal("usage: go run main.go restore <backup-file>")
		}
		if err := dom.StartClickHouse(); err != nil {
			log.Printf("clickhouse bootstrap warning: %v", err)
		}
		if err := dom.WaitClickHouse(45 * time.Second); err != nil {
			log.Fatalf("wait clickhouse: %v", err)
		}
		if err := dom.ApplyMigrations(); err != nil {
			log.Fatalf("apply migrations: %v", err)
		}
		if err := dom.Store.RestoreEntries(os.Args[2]); err != nil {
			log.Fatalf("restore entries: %v", err)
		}
		log.Print("restore completed from ", os.Args[2])
	case "web":
		if err := dom.StartClickHouse(); err != nil {
			log.Printf("clickhouse bootstrap warning: %v", err)
		}
		if err := dom.WaitClickHouse(45 * time.Second); err != nil {
			log.Printf("clickhouse availability warning: %v", err)
		}
		if err := dom.ApplyMigrations(); err != nil {
			log.Printf("schema warning: %v", err)
		}

		ws := &presentation.WebServer{Domain: dom}
		dom.StartBackupScheduler()
		log.Printf("indexer listening on %s", cfg.Addr)
		ws.Start(nil)
	case "cli":
		if err := dom.StartClickHouse(); err != nil {
			log.Printf("clickhouse bootstrap warning: %v", err)
		}
		if err := dom.WaitClickHouse(45 * time.Second); err != nil {
			log.Fatalf("wait clickhouse: %v", err)
		}
		if err := dom.ApplyMigrations(); err != nil {
			log.Fatalf("apply migrations: %v", err)
		}
		cli := &presentation.CLI{Domain: dom}
		os.Exit(cli.Run(os.Args[2:]))
	case "backup-helper":
		if len(os.Args) < 3 {
			log.Fatal("usage: indexer-backup-helper backup-helper <backup/estimate|backup/run|backup/archive-sources|backup/archive-stream> [json-payload]")
		}
		action := os.Args[2]
		if action == domain.BackupArchiveSourcesAction || action == domain.BackupArchiveStreamAction {
			selection, err := domain.LoadBackupSQLiteSources("backup-sqlite.local.json")
			if err != nil {
				log.Fatal("invalid local SQLite backup configuration")
			}
			dom.Cfg.BackupSQLiteSources = selection
		}
		switch action {
		case domain.BackupArchiveSourcesAction:
			manifest, rc := dom.BackupArchiveManifestResult()
			if rc.HasError() {
				log.Fatal("backup archive sources are unavailable")
			}
			if err := json.NewEncoder(os.Stdout).Encode(manifest); err != nil {
				log.Fatal("backup archive manifest output failed")
			}
			return
		case domain.BackupArchiveStreamAction:
			if len(os.Args) != 4 {
				log.Fatal("backup archive stream request is invalid")
			}
			var input domain.BackupArchiveStreamIn
			if err := json.Unmarshal([]byte(os.Args[3]), &input); err != nil || len(input.SourceID) != 24 {
				log.Fatal("backup archive stream request is invalid")
			}
			if err := dom.BackupArchiveStreamResult(input.SourceID, os.Stdout); err != nil {
				log.Fatal("backup archive stream failed")
			}
			return
		}
		if action != domain.BackupEstimateAction && action != domain.BackupRunAction {
			log.Fatalf("unsupported backup helper action %q", action)
		}
		args := []string{"action", action}
		if len(os.Args) > 3 {
			args = append(args, os.Args[3])
		}
		cli := &presentation.CLI{Domain: dom}
		os.Exit(cli.Run(args))
	default:
		log.Fatalf("unsupported mode %q, use web|migrate|config|backup|restore|cli|backup-helper|backup-scheduler-status", mode)
	}
}
