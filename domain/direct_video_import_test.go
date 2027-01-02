package domain

import (
	"testing"

	"indexer/model"
)

func TestDirectVideoRename(t *testing.T) {
	old := []model.FileEntry{{Path: "/old", IsDir: 1}, {Path: "/old/8.mkv", Size: 10, Fingerprint: "a"}}
	fresh := []model.FileEntry{{Path: "/new", IsDir: 1}, {Path: "/new/8.mkv", Size: 10, Fingerprint: "a"}}
	if err := checkRenamedVideos("/old", "/new", old, fresh); err != nil {
		t.Fatal(err)
	}
	for _, bad := range [][]model.FileEntry{nil, old[:1], {old[0], old[0]}, {old[0], {Path: "/old/8.mkv", Size: 10, Fingerprint: "b"}}} {
		if checkRenamedVideos("/old", "/new", bad, fresh) == nil {
			t.Fatal("accepted mismatched old rows")
		}
	}
}

func TestDirectVideoFirstArrival(t *testing.T) {
	scope := "/library/_as-new/Ninja Kamui S01 2024 [2-3,5-7,9of13Ew0]"
	parent := model.FileEntry{Path: scope, IsDir: 1}
	video := model.FileEntry{Path: scope + "/[EMBER] Ninja Kamui - 09.mkv", Size: 384237973, Fingerprint: "abc"}
	scan := []model.FileEntry{parent, video}
	if !firstStagingArrival(scope, nil, scan, video) {
		t.Fatal("single reviewed arrival rejected")
	}
	if firstStagingArrival(scope, scan[1:], scan, video) {
		t.Fatal("orphaned index accepted")
	}
	for _, bad := range [][]model.FileEntry{nil, {video}, {parent, video, video}, {parent, parent}, {video, video}} {
		if firstStagingArrival(scope, nil, bad, video) {
			t.Fatal("ambiguous scan accepted")
		}
	}
}

func TestDirectVideoEasternMovieArrival(t *testing.T) {
	scope := "/library/_em/The 8-Year Engagement (2017) [BluRay] [1080p] [YTS.AM]"
	video := model.FileEntry{Path: scope + "/The.8-Year.Engagement.2017.1080p.BluRay.x264-[YTS.AM].mp4", Size: 2057448499, Fingerprint: "abc"}
	scan := []model.FileEntry{{Path: scope, IsDir: 1}, video}
	if !firstStagingArrival(scope, nil, scan, video) {
		t.Fatal("single eastern movie arrival rejected")
	}
	if firstStagingArrival(scope, scan[1:], scan, video) ||
		firstStagingArrival(scope, nil, append(scan, model.FileEntry{Path: scope + "/extra.mp4"}), video) ||
		firstStagingArrival(scope, nil, append(scan, model.FileEntry{Path: scope + "/extras", IsDir: 1}), video) {
		t.Fatal("partial index or unreviewed siblings accepted")
	}
}

func TestDirectVideoWesternArrival(t *testing.T) {
	for _, root := range []string{"_ws2sort", "_ws", "Downloads"} {
		scope := "/library/" + root + "/Head Girl S01 [5-5of_w0]"
		video := model.FileEntry{Path: scope + "/Head.Girl.S01E05.720p.HEVC.x265-MeGusta[EZTVx.to].mkv", Size: 135322594, Fingerprint: "abc"}
		scan := []model.FileEntry{{Path: scope, IsDir: 1}, video}
		if firstStagingArrival(scope, nil, scan, video) != (root == "_ws2sort") {
			t.Fatalf("unexpected first arrival decision for %s", scope)
		}
		if firstStagingArrival(scope, scan[1:], scan, video) || firstStagingArrival(scope, nil, append(scan, video), video) {
			t.Fatalf("accepted incomplete index or extra member for %s", scope)
		}
	}
}

func TestDirectVideoImport(t *testing.T) {
	video := model.FileEntry{Path: "/library/title/episode.mkv", Size: 100, Fingerprint: "abc"}
	parent := model.FileEntry{Path: "/library/title", IsDir: 1}
	if _, err := directVideoPresent(nil, video); err == nil {
		t.Fatal("unindexed parent accepted")
	}
	if exists, err := directVideoPresent([]model.FileEntry{parent}, video); err != nil || exists {
		t.Fatal("new episode rejected")
	}
	if exists, err := directVideoPresent([]model.FileEntry{parent, video}, video); err != nil || !exists {
		t.Fatal("verified episode not reused")
	}
	other := video
	other.Fingerprint = "different"
	for _, rows := range [][]model.FileEntry{{parent, other}, {parent, video, video}} {
		if _, err := directVideoPresent(rows, video); err == nil {
			t.Fatal("conflicting or duplicate inventory accepted")
		}
	}
}

func TestDirectVideoWesternMovieScope(t *testing.T) {
	root := RootInfo{Path: "/library/_w2008", Kind: "sorted"}
	scope := "/library/_w2008/Fool's Gold 2008 [w0]"
	videoPath := scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG).mp4"
	entries := []model.FileEntry{
		{Path: scope, Dir: root.Path, Base: "Fool's Gold 2008 [w0]", Root: root.Path, RootKind: root.Kind, IsDir: 1},
		{Path: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)", Dir: scope, Base: "Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)", Root: root.Path, RootKind: root.Kind, IsDir: 1},
		{Path: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)/Cover", Dir: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)", Base: "Cover", Root: root.Path, RootKind: root.Kind, IsDir: 1},
		{Path: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)/Sites, Info, Tracker", Dir: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)", Base: "Sites, Info, Tracker", Root: root.Path, RootKind: root.Kind, IsDir: 1},
		{Path: videoPath, Dir: scope + "/Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG)", Base: "Fools Gold 2008 720p H264 AAC-Rx(Phoenix-RG).mp4", Ext: ".mp4", Root: root.Path, RootKind: root.Kind, Size: 1_959_363_948, Fingerprint: "qf"},
	}
	if err := validateWesternMovieImport(scope, videoPath, 1_959_363_948, root, entries); err != nil {
		t.Fatalf("valid nested movie import rejected: %v", err)
	}
	for _, bad := range []struct {
		scope string
		path  string
		size  int64
		root  RootInfo
		rows  []model.FileEntry
	}{
		{scope: "/library/_w2008/Another/Too Deep", path: videoPath, size: 1_959_363_948, root: root, rows: entries},
		{scope: "/library/_wxx/Fool's Gold 2008 [w0]", path: videoPath, size: 1_959_363_948, root: root, rows: entries},
		{scope: scope, path: scope + "/elsewhere.mp4", size: 1_959_363_948, root: root, rows: entries},
		{scope: scope, path: videoPath, size: 10, root: root, rows: entries},
		{scope: scope, path: videoPath, size: 1_959_363_948, root: RootInfo{Path: root.Path, Kind: "unsorted"}, rows: entries},
		{scope: scope, path: videoPath, size: 1_959_363_948, root: root, rows: append(entries, entries[len(entries)-1])},
		{scope: scope, path: videoPath, size: 1_959_363_948, root: root, rows: append(entries, model.FileEntry{Path: scope + "/another.mkv", Dir: scope, Base: "another.mkv", Ext: ".mkv", Root: root.Path, RootKind: root.Kind, Size: 2, Fingerprint: "other"})},
	} {
		if err := validateWesternMovieImport(bad.scope, bad.path, bad.size, bad.root, bad.rows); err == nil {
			t.Fatalf("unsafe nested movie import accepted: scope=%s path=%s", bad.scope, bad.path)
		}
	}
}
