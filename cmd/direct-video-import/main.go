package main

import (
	"encoding/json"
	"log"
	"os"
	"strconv"

	"indexer/conf"
	"indexer/domain"
)

func main() {
	if len(os.Args) > 1 {
		repair := os.Args[1] == "integrity-repair-plan" || os.Args[1] == "integrity-repair-apply"
		westernImport := os.Args[1] == "western-movie-plan" || os.Args[1] == "western-movie-apply"
		if len(os.Args) != 2 || (!repair && !westernImport && os.Args[1] != "plan" && os.Args[1] != "apply" && os.Args[1] != "review-plan" && os.Args[1] != "review-apply") {
			log.Fatal("expected plan, apply, review-plan, review-apply, western-movie-plan, western-movie-apply, integrity-repair-plan or integrity-repair-apply")
		}
		cfg, err := conf.LoadConfig(".env")
		if err != nil {
			log.Fatal(err)
		}
		src, dst := os.Getenv("MEDIA_OPS_SOURCE"), os.Getenv("MEDIA_OPS_NEW_PATH")
		if westernImport {
			size, parseErr := strconv.ParseInt(os.Getenv("MEDIA_VIDEO_SIZE"), 10, 64)
			if parseErr != nil {
				log.Fatal("MEDIA_VIDEO_SIZE must be a positive byte count")
			}
			result, importErr := domain.ImportWesternMovieScope(cfg, os.Getenv("MEDIA_INDEX_SCOPE"), os.Getenv("MEDIA_VIDEO_PATH"), size, os.Args[1] == "western-movie-apply")
			if importErr != nil {
				log.Fatal(importErr)
			}
			log.Printf("%s: %s", os.Args[1], result)
			return
		} else if repair {
			var ids []string
			if err := json.Unmarshal([]byte(os.Getenv("MEDIA_INTEGRITY_IDS")), &ids); err != nil {
				log.Fatal(err)
			}
			err = domain.RepairMovedIntegrity(cfg, src, dst, os.Getenv("MEDIA_MANAGE_IDS"), os.Getenv("MEDIA_ARRIVAL_RUN"), ids, os.Args[1] == "integrity-repair-apply")
		} else if os.Args[1] == "review-plan" || os.Args[1] == "review-apply" {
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
