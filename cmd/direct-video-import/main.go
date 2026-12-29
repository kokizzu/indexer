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
		if len(os.Args) != 2 || (os.Args[1] != "plan" && os.Args[1] != "apply" && os.Args[1] != "review-plan" && os.Args[1] != "review-apply") {
			log.Fatal("expected plan, apply, review-plan or review-apply")
		}
		cfg, err := conf.LoadConfig(".env")
		if err != nil {
			log.Fatal(err)
		}
		src, dst := os.Getenv("MEDIA_OPS_SOURCE"), os.Getenv("MEDIA_OPS_NEW_PATH")
		if os.Args[1] == "review-plan" || os.Args[1] == "review-apply" {
			err = domain.ReconcileMovedReviews(cfg, src, dst, os.Getenv("MEDIA_MANAGE_IDS"), os.Args[1] == "review-apply")
		} else {
			err = domain.IndexRenamedVideos(cfg, src, dst, os.Args[1] == "apply")
		}
		if err != nil {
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
