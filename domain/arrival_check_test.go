package domain

import (
	"strings"
	"testing"
	"time"

	"indexer/conf"
	"indexer/model"
)

func TestArrivalLooseAnimeScope(t *testing.T) {
	const root = "/library/_as-new"
	for _, tc := range []struct {
		scope, kind string
		want        bool
	}{
		{root, "unsorted", true},
		{root, "sorted", false},
		{root + "/Kiff", "unsorted", false},
		{"/library/_as", "unsorted", false},
	} {
		if looseAnimeScope(tc.scope, RootInfo{Path: root, Kind: tc.kind}) != tc.want {
			t.Fatalf("wrong loose arrival decision for %+v", tc)
		}
	}
}

func TestArrivalVolumeLanes(t *testing.T) {
	legacy := "arrival-check-" + strings.Repeat("a", 64)
	if lane, err := ArrivalLane(legacy); err != nil || lane != arrivalQueue {
		t.Fatalf("legacy lane %q %v", lane, err)
	}
	a, b := arrivalLane("/mnt/a"), arrivalLane("/mnt/b")
	if a == b {
		t.Fatal("unrelated volumes sharing one lane")
	}
	if lane, err := ArrivalLane(a + "-" + strings.Repeat("b", 64)); err != nil || lane != a {
		t.Fatalf("volume lane %q %v", lane, err)
	}
	if _, err := ArrivalLane(legacy + "-extra"); err == nil {
		t.Fatal("invalid id accepted")
	}
	lock, err := lockArrivalLane("", a)
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	if duplicate, err := lockArrivalLane("", a); err == nil {
		duplicate.Close()
		t.Fatal("duplicate allowed")
	}
	other, err := lockArrivalLane("", b)
	if err != nil {
		t.Fatal(err)
	}
	other.Close()
}

func TestArrivalWorkerExclusive(t *testing.T) {
	db := t.TempDir() + "/progress.sqlite"
	first, err := lockArrivalWorker(db)
	if err != nil {
		t.Fatal(err)
	}
	defer first.Close()
	if second, err := lockArrivalWorker(db); err == nil {
		second.Close()
		t.Fatal("concurrent recovery allowed")
	}
}

func TestArrivalWorkerMountPins(t *testing.T) {
	d := arrivalDomain(conf.Config{})
	defer d.releaseMediaMountPins()
	if d.mediaMountPins == nil {
		t.Fatal("cannot retain verified mounts during decode")
	}
}

func TestArrivalItemsExactSelection(t *testing.T) {
	const scope = "/media/series"
	a, b := scope+"/S01E15.mkv", scope+"/S01E16.mkv"
	rows := []model.FileEntry{{Path: a, Size: 123, ModifiedAt: time.UnixMilli(45)}, {Path: b, Size: 234, ModifiedAt: time.UnixMilli(67)}}
	first, err := arrivalItems(scope, []string{b, a}, rows)
	if err != nil || len(first) != 2 || first[0].ID != mediaIntegrityItemID(a, 123, 45) {
		t.Fatalf("unexpected items: %+v %v", first, err)
	}
	next, err := arrivalItems(scope, []string{a, b}, rows)
	if err != nil || arrivalToken(first) != arrivalToken(next) {
		t.Fatal("unstable preview")
	}
	for _, paths := range [][]string{nil, {a, a}, {"/other/file.mkv"}, {scope + "/../series/S01E15.mkv"}, {scope + "/missing.mkv"}} {
		if _, err := arrivalItems(scope, paths, rows); err == nil {
			t.Fatalf("accepted %v", paths)
		}
	}
	if _, err := arrivalItems(scope, []string{a}, append(rows, rows[0])); err == nil {
		t.Fatal("ambiguous entry")
	}
	rows[0].ModifiedAt = rows[0].ModifiedAt.Add(time.Millisecond)
	changed, err := arrivalItems(scope, []string{a, b}, rows)
	if err != nil || arrivalToken(first) == arrivalToken(changed) {
		t.Fatal("reused stale preview")
	}
}
