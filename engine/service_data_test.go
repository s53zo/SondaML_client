package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestLookupChecksCompleteResponseAndCachesMissing(t *testing.T) {
	var count atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		count.Add(1)
		var body struct{ Calls []string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if len(body.Calls) == 1 && body.Calls[0] == "BAD" {
			_, _ = w.Write([]byte(`{"rows":[]}`))
			return
		}
		if r.Method != "POST" || len(body.Calls) != 2 {
			t.Errorf("unexpected lookup %s %+v", r.Method, body)
		}
		_, _ = w.Write([]byte(`{"rows":[["N2WQ","FN21RE"]],"missing":["MISSING"]}`))
	}))
	defer server.Close()
	data := &serviceData{http: server.Client(), sh6URL: server.URL, grids: map[string]gridCacheEntry{}}
	for range 2 {
		got, err := data.Lookup(t.Context(), []string{"MISSING", "N2WQ", "N2WQ"})
		if err != nil || len(got) != 2 || got["N2WQ"] != "FN21RE" {
			t.Fatalf("lookup: %+v, %v", got, err)
		}
	}
	if count.Load() != 1 {
		t.Fatalf("lookup count %d", count.Load())
	}
	got, err := data.Lookup(t.Context(), []string{"BAD", "N2WQ", "MISSING"})
	if err == nil || len(got) != 2 || got["N2WQ"] != "FN21RE" {
		t.Fatalf("cached SH6 results lost on failure: %v / %v", got, err)
	}
	if g, ok := got["MISSING"]; !ok || g != "" {
		t.Fatalf("lost confirmed missing status: %v", got)
	}
	if _, err := data.Lookup(t.Context(), []string{"BAD"}); err == nil {
		t.Fatal("incomplete response treated as missing")
	}
	if _, err := data.Lookup(t.Context(), []string{"BAD"}); err == nil {
		t.Fatal("protocol error cached as missing")
	}
}

func testServiceData(load func(context.Context, time.Time) (*archiveDay, error)) *serviceData {
	return &serviceData{loadDay: load, days: map[time.Time]cachedArchive{}, fetching: map[time.Time]*dayFetch{}}
}

func TestHistoricalNonAdjacentDaysOrderedAndIsolated(t *testing.T) {
	day := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	laterDay := day.AddDate(2, 0, 0)
	var days []time.Time
	data := testServiceData(func(_ context.Context, d time.Time) (*archiveDay, error) {
		days = append(days, d)
		a, b := 1., 7.
		return &archiveDay{Observations: []observation{
			{Kind: "hp", Bin: d.Add(30 * time.Minute), Value: &b, Source: "test"},
			{Kind: "hp", Bin: d, Value: &a, Source: "test"},
		}}, nil
	})
	early, late := day.Add(30*time.Minute), day.Add(time.Hour)
	query := []time.Time{laterDay, late, early, late}
	for range 2 {
		r, err := data.Historical(t.Context(), query)
		if err != nil || len(r) != 3 || r[early].Snapshot.Features.Hp30Lag1 != 1 || r[late].Snapshot.Features.Hp30Lag1 != 7 || r[laterDay].Status != "quiet_defaults" {
			t.Fatalf("incorrect replay: %v %v", r, err)
		}
	}
	if len(days) != 2 || days[0] != day || days[1] != laterDay {
		t.Fatalf("unexpected archive acquisitions: %v", days)
	}
	if _, err := data.Historical(t.Context(), []time.Time{day, laterDay, laterDay.AddDate(0, 0, 1)}); err == nil || len(days) != 2 {
		t.Fatal("day cap not enforced before acquisition")
	}
}

func TestHistoricalWorkerFailureRetainsOtherDay(t *testing.T) {
	day := time.Date(2021, 12, 30, 0, 0, 0, 0, time.UTC)
	data := testServiceData(func(_ context.Context, d time.Time) (*archiveDay, error) {
		if day.Equal(d) {
			return nil, errors.New("worker crashed")
		}
		return &archiveDay{}, nil
	})
	day2 := day.AddDate(0, 0, 1)
	r, err := data.Historical(t.Context(), []time.Time{day, day2})
	if err == nil || r[day] != nil || r[day2] == nil || r[day2].Status != "quiet_defaults" {
		t.Fatalf("wrong failure handling, %v: %v", r, err)
	}
}

func TestConcurrentArchiveCoalescesAndWaiterCanCancel(t *testing.T) {
	start, release := make(chan struct{}), make(chan struct{})
	var calls atomic.Int32
	data := testServiceData(func(_ context.Context, d time.Time) (*archiveDay, error) {
		if calls.Add(1) == 1 {
			close(start)
		}
		<-release
		return &archiveDay{}, nil
	})
	day := time.Now().UTC().Truncate(24 * time.Hour)
	done := make(chan error, 2)
	go func() { _, err := data.archive(t.Context(), day); done <- err }()
	<-start
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := data.archive(canceled, day); !errors.Is(err, context.Canceled) {
		t.Fatalf("expected cancellation: %v", err)
	}
	go func() { _, err := data.archive(t.Context(), day); done <- err }()
	close(release)
	for range 2 {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	if calls.Load() != 1 {
		t.Fatalf("duplicate worker: %d", calls.Load())
	}
	for i := 1; i < 12; i++ {
		if _, err := data.archive(t.Context(), day.AddDate(0, 0, i)); err != nil {
			t.Fatal(err)
		}
	}
	if len(data.days) != 8 {
		t.Fatalf("cache size %d", len(data.days))
	}
}

func TestArchiveWorkerProtocolAndCancellation(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		python, err = exec.LookPath("python")
		if err != nil {
			t.Skip("no python executable")
		}
	}
	const empty = `{"sources":{"hp":"GFZ","sfi":"GFZ","bz":"OMNI","speed":"OMNI","dst":"Kyoto"},"observations":[]}`
	day := time.Now().UTC()
	for _, tc := range []struct {
		name, script string
		ok           bool
	}{
		{"clean archive outage", "print('" + empty + "')", true},
		{"truncated payload", "print('{}')", false},
		{"failed worker", "import sys; sys.exit(1)", false},
		{"bounded response", "print('A' * 600000)", false},
		{"cancellation", "import time; time.sleep(20)", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "worker.py")
			if err := os.WriteFile(path, []byte(tc.script), 0600); err != nil {
				t.Fatal(err)
			}
			ctx := t.Context()
			if strings.Contains(tc.name, "cancellation") {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, 150*time.Millisecond)
				defer cancel()
			}
			a, err := readArchiveDay(ctx, python, path, day)
			if (err == nil) != tc.ok || tc.ok && len(a.Sources) != 5 {
				t.Fatalf("archive result %+v, %v", a, err)
			}
		})
	}
}

func TestArchiveWaiterRetriesCanceledOwner(t *testing.T) {
	var count atomic.Int32
	began := make(chan struct{})
	data := testServiceData(func(ctx context.Context, _ time.Time) (*archiveDay, error) {
		if count.Add(1) == 1 {
			close(began)
			<-ctx.Done()
			return nil, ctx.Err()
		}
		return &archiveDay{}, nil
	})
	at := time.Now().UTC().Truncate(24 * time.Hour)
	ctx, cancel := context.WithCancel(t.Context())
	owner := make(chan error, 1)
	go func() { _, err := data.archive(ctx, at); owner <- err }()
	<-began
	waiter := make(chan error, 1)
	go func() { _, err := data.archive(t.Context(), at); waiter <- err }()
	cancel()
	if err := <-owner; !errors.Is(err, context.Canceled) {
		t.Fatalf("owner error %v", err)
	}
	if err := <-waiter; err != nil || count.Load() != 2 {
		t.Fatalf("waiter did not recover: %d / %v", count.Load(), err)
	}
}

func TestSH6LoopbackOnly(t *testing.T) {
	for _, value := range []string{"http://127.0.0.1:8096/sh6/lookup", "http://[::1]:8096/sh6/lookup"} {
		if !validSH6URL(value) {
			t.Fatal(value)
		}
	}
	for _, value := range []string{"https://example.org/sh6", "http://example.org/sh6", "http://127.0.0.1@example.org/", "http://localhost:8096/sh6", "file:///tmp/grids"} {
		if validSH6URL(value) {
			t.Fatal(value)
		}
	}
}

func TestSH6ThousandPairsColdAndCached(t *testing.T) {
	calls := make([]string, 2000)
	for i := range calls {
		calls[i] = fmt.Sprintf("A%031d", i)
	}
	var count atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		count.Add(1)
		var body struct{ Calls []string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			return
		}
		if len(body.Calls) == 1 && body.Calls[0] == "NEW" {
			// Complete, otherwise valid reply, with one byte past the cap.
			payload := `{"rows":[["NEW","FN21RE"]],"missing":[]}`
			_, _ = w.Write([]byte(payload + strings.Repeat(" ", (256<<10)+1-len(payload))))
			return
		}
		if !slices.Equal(body.Calls, calls) || r.Method != "POST" || r.URL.Path != "/sh6/lookup" {
			t.Errorf("wrong cold lookup: %s %s, %d calls", r.Method, r.URL.Path, len(body.Calls))
			return
		}
		rows := make([][2]string, len(calls))
		for i, call := range calls {
			rows[i] = [2]string{call, "JN86CQ"}
		}
		payload, err := json.Marshal(map[string]any{"count": len(calls), "found": len(calls), "rows": rows, "missing": []string{}, "elapsed_ms": 1.1})
		if err != nil {
			t.Error(err)
			return
		}
		// Whitespace makes the valid all-hit response exactly the limit.
		_, _ = w.Write(append(payload, []byte(strings.Repeat(" ", (256<<10)-len(payload)))...))
	}))
	defer server.Close()
	data := &serviceData{http: server.Client(), sh6URL: server.URL + "/sh6/lookup", grids: map[string]gridCacheEntry{}}
	for range 2 {
		got, err := data.Lookup(t.Context(), calls)
		if err != nil || len(got) != len(calls) {
			t.Fatalf("expected %d grids, got %d; err=%v", len(calls), len(got), err)
		}
		for _, call := range calls {
			if got[call] != "JN86CQ" {
				t.Fatalf("unexpected grid for %s: %q", call, got[call])
			}
		}
	}
	if count.Load() != 1 {
		t.Fatalf("expected one cold lookup and one cache hit; backend received %d requests", count.Load())
	}
	got, err := data.Lookup(t.Context(), []string{calls[0], "NEW"})
	if err == nil || len(got) != 1 || got[calls[0]] != "JN86CQ" || count.Load() != 2 {
		t.Fatalf("oversized SH6 reply failed to preserve cached location: %v, %v", got, err)
	}
}
