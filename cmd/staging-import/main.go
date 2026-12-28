package main

import (
	"encoding/json"
	"log"
	"os"

	"indexer/conf"
	"indexer/domain"
)

func main() {
	if len(os.Args) != 2 {
		log.Fatal("expected plan or apply")
	}
	var digest string
	switch os.Args[1] {
	case "plan":
	case "apply":
		digest = os.Getenv("MEDIA_STAGING_DIGEST")
		if len(digest) != 64 {
			log.Fatal("expected reviewed MEDIA_STAGING_DIGEST")
		}
	default:
		log.Fatal("expected plan or apply")
	}
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatal(err)
	}
	p, err := domain.ImportStaging(cfg, os.Getenv("MEDIA_STAGING_ROOT"), digest)
	if err != nil {
		log.Fatal(err)
	}
	if err := json.NewEncoder(os.Stdout).Encode(p); err != nil {
		log.Fatal(err)
	}
}
