package main

import (
	"log"
	"os"

	"indexer/conf"
	"indexer/domain"
)

func main() {
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatal(err)
	}
	path := os.Getenv("MEDIA_WESTERN_DESTINATION")
	if err := domain.ImportWesternSeason(cfg, path); err != nil {
		log.Fatal(err)
	}
	log.Printf("verified %s", path)
}
