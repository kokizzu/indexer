package main

import (
	"log"
	"os"
	"strconv"

	"indexer/conf"
	"indexer/domain"
)

func main() {
	if len(os.Args) > 1 {
		if len(os.Args) != 2 || (os.Args[1] != "plan" && os.Args[1] != "apply") {
			log.Fatal("expected plan or apply")
		}
		cfg, err := conf.LoadConfig(".env")
		if err != nil {
			log.Fatal(err)
		}
		src, dst := os.Getenv("MEDIA_OPS_SOURCE"), os.Getenv("MEDIA_OPS_NEW_PATH")
		if err := domain.IndexRenamedVideos(cfg, src, dst, os.Args[1] == "apply"); err != nil {
			log.Fatal(err)
		}
		log.Printf("%s verified %s -> %s", os.Args[1], src, dst)
		return
	}
	size, err := strconv.ParseInt(os.Getenv("MEDIA_VIDEO_SIZE"), 10, 64)
	if err != nil {
		log.Fatal(err)
	}
	cfg, err := conf.LoadConfig(".env")
	if err != nil {
		log.Fatal(err)
	}
	path := os.Getenv("MEDIA_VIDEO_PATH")
	if err := domain.ImportDirectVideo(cfg, path, size); err != nil {
		log.Fatal(err)
	}
	log.Printf("verified %s", path)
}
