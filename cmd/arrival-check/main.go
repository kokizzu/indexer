package main

import (
	"encoding/json"
	"log"
	"os"
	"os/exec"

	"indexer/conf"
	"indexer/domain"
	"indexer/mediaops"
)

func main() {
	if len(os.Args) != 2 {
		log.Fatal("expected plan, start, resume, worker, priority-plan or priority-apply")
	}
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatal(err)
	}
	id := os.Getenv("MEDIA_ARRIVAL_RUN")
	switch os.Args[1] {
	case "priority-plan", "priority-apply":
		var ids []string
		if err := json.Unmarshal([]byte(os.Getenv("MEDIA_INTEGRITY_IDS")), &ids); err != nil {
			log.Fatal(err)
		}
		store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
		if err != nil {
			log.Fatal(err)
		}
		defer store.Close()
		items, err := store.PrioritizeIntegrity(id, ids, os.Args[1] == "priority-apply")
		if err != nil {
			log.Fatal(err)
		}
		if err := json.NewEncoder(os.Stdout).Encode(items); err != nil {
			log.Fatal(err)
		}
		return
	case "plan", "start":
		var paths []string
		if err := json.Unmarshal([]byte(os.Getenv("MEDIA_ARRIVALS")), &paths); err != nil {
			log.Fatal(err)
		}
		token := ""
		if os.Args[1] == "start" {
			token = os.Getenv("MEDIA_ARRIVAL_TOKEN")
			if token == "" {
				log.Fatal("preview token required")
			}
		}
		key, items, err := domain.PlanArrivals(cfg, paths, token)
		if err != nil {
			log.Fatal(err)
		}
		if token == "" {
			if err := json.NewEncoder(os.Stdout).Encode(map[string]any{"token": key, "items": items}); err != nil {
				log.Fatal(err)
			}
			return
		}
		id = key
		log.Printf("queued %s (%d files)", id, len(items))
	case "resume", "worker":
	default:
		log.Fatal("unknown action")
	}
	if _, err := domain.ArrivalLane(id); err != nil {
		log.Fatal(err)
	}
	if os.Args[1] == "worker" {
		if err := domain.RunArrivals(cfg, id); err != nil {
			log.Fatal(err)
		}
		return
	}
	dir, err := os.Getwd()
	if err != nil {
		log.Fatal(err)
	}
	cmd := exec.Command("systemd-run", "--user", "--collect", "--unit=indexer-"+id, "--working-directory="+dir,
		"--property=Requisite=indexer.service", "--property=After=indexer.service", "--property=PartOf=indexer.service",
		"--setenv=MEDIA_ARRIVAL_RUN="+id, "/usr/bin/make", "-s", "media-ops-arrivals-worker")
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err := cmd.Run(); err != nil {
		log.Fatalf("could not launch worker for %s: %v", id, err)
	}
}
