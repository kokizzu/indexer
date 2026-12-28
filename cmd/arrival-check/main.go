package main

import (
	"encoding/json"
	"log"
	"os"
	"os/exec"
	"regexp"

	"indexer/conf"
	"indexer/domain"
)

func main() {
	if len(os.Args) != 2 {
		log.Fatal("expected plan, start, resume or worker")
	}
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatal(err)
	}
	id := os.Getenv("MEDIA_ARRIVAL_RUN")
	switch os.Args[1] {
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
		if !regexp.MustCompile("^arrival-check-[0-9a-f]{64}$").MatchString(id) {
			log.Fatal("invalid arrival run")
		}
	default:
		log.Fatal("unknown action")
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
	cmd := exec.Command("systemd-run", "--user", "--collect", "--unit=indexer-arrival-check", "--working-directory="+dir,
		"--property=Requisite=indexer.service", "--property=After=indexer.service", "--property=PartOf=indexer.service",
		"--setenv=MEDIA_ARRIVAL_RUN="+id, "/usr/bin/make", "-s", "media-ops-arrivals-worker")
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err := cmd.Run(); err != nil {
		log.Fatalf("could not launch worker for %s: %v", id, err)
	}
}
