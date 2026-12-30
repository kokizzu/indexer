package domain

import (
	"fmt"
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

func TestArrivalFlatAnimeBatch(t *testing.T) {
	scope := "/library/_as-new/Garo - Vanishing Line S01"
	rows := []model.FileEntry{{Path: scope, IsDir: 1}}
	var paths []string
	for ep := 1; ep <= 24; ep++ {
		path := fmt.Sprintf("%s/S01E%02d.mkv", scope, ep)
		paths = append(paths, path)
		rows = append(rows, model.FileEntry{Path: path, Size: 100, ModifiedAt: time.Unix(123, 0), Fingerprint: path})
	}
	if err := checkArrivalInventory(scope, scope, paths, rows); err != nil {
		t.Fatal(err)
	}
	for _, bad := range [][]model.FileEntry{
		rows[1:], rows[:24], append(rows, model.FileEntry{Path: scope + "/extra.mkv"}),
		append(rows[:24:24], rows[1]), append(rows[:24:24], model.FileEntry{Path: paths[23], Size: 100, ModifiedAt: time.Unix(123, 0)}),
	} {
		if checkArrivalInventory(scope, scope, paths, bad) == nil {
			t.Fatal("accepted incomplete or ambiguous batch")
		}
	}
	if checkArrivalInventory(scope, scope, paths[:23], rows) == nil {
		t.Fatal("accepted partial selection")
	}
}

func TestArrivalNestedAnimeBatch(t *testing.T) {
	root := RootInfo{Path: "/library/_as-new", Kind: "unsorted"}
	title := root.Path + "/Wataten S01 [0of12Ew0]"
	scope := title + "/[Judas] Wataten (Season 1 + OVA)"
	for _, bad := range []string{title, scope + "/Extras", "/library/_as/Title/Release"} {
		if nestedAnimeScope(bad, root) {
			t.Fatalf("accepted %s", bad)
		}
	}
	if !nestedAnimeScope(scope, root) {
		t.Fatal("nested staging release rejected")
	}
	rows := []model.FileEntry{{Path: title, IsDir: 1}, {Path: scope, IsDir: 1}}
	var paths []string
	for _, ep := range []string{"01", "02"} {
		p := scope + "/Wataten - S01E" + ep + ".mkv"
		paths = append(paths, p)
		rows = append(rows, model.FileEntry{Path: p, Size: 123, ModifiedAt: time.Unix(123, 0), Fingerprint: ep})
	}
	if err := checkArrivalInventory(title, scope, paths, rows); err != nil {
		t.Fatal(err)
	}
	for _, bad := range [][]model.FileEntry{rows[1:], append(rows, model.FileEntry{Path: title + "/extra.mkv"}), {rows[0], rows[1], rows[2], rows[2]}} {
		if checkArrivalInventory(title, scope, paths, bad) == nil {
			t.Fatalf("accepted unreviewed layout: %v", bad)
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

func TestArrivalLaneHandoff(t *testing.T) {
	lane := arrivalLane(t.TempDir())
	first, err := lockArrivalLane("", lane)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		next, err := waitArrivalLane("", lane, time.Millisecond)
		if err == nil {
			err = next.Close()
		}
		done <- err
	}()
	select {
	case err := <-done:
		first.Close()
		t.Fatalf("second worker did not wait: %v", err)
	case <-time.After(30 * time.Millisecond):
	}
	first.Close()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("second worker did not acquire the released lane")
	}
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
