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
			history := os.Getenv("MEDIA_MANAGE_IDS")
			apply := os.Args[1] == "review-apply"
			sub, coverage := os.Getenv("MEDIA_SUPERSEDE_SUBTITLES"), os.Getenv("MEDIA_SUPERSEDE_COVERAGE")
			switch {
			case coverage == "1" && sub == "":
				var token string
				token, err = domain.SupersedeMovedCoverageReview(cfg, src, dst, history, os.Getenv("MEDIA_REVIEW_TOKEN"), apply)
				if err == nil && !apply {
					log.Printf("supersede only source episode-coverage review: MEDIA_REVIEW_TOKEN=%s", token)
				}
			case sub == "1" && coverage == "":
				var token string
				token, err = domain.SupersedeMovedSubtitleReview(cfg, src, dst, history, os.Getenv("MEDIA_REVIEW_TOKEN"), apply)
				if err == nil && !apply {
					log.Printf("supersede only source english-subtitles review: MEDIA_REVIEW_TOKEN=%s", token)
				}
			case sub == "" && coverage == "":
				if os.Getenv("MEDIA_REVIEW_TOKEN") != "" {
					log.Fatal("review token requires an explicit supersession mode")
				}
				err = domain.ReconcileMovedReviews(cfg, src, dst, history, apply)
			default:
				log.Fatal("select only one of MEDIA_SUPERSEDE_SUBTITLES=1 or MEDIA_SUPERSEDE_COVERAGE=1")
			}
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
