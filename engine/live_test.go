package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"dxcluster/internal/propprior/feed"
)

func loopbackFeeds(base string) feed.Config {
	c := feed.DefaultConfig()
	c.Enabled = true
	c.Hp30PrimaryURL = base + "/hp"
	c.SFIPrimaryURL = base + "/sfi"
	c.RTSWMagURL = base + "/bz"
	c.RTSWWindURL = base + "/speed"
	c.DstPrimaryURL = base + "/dst"
	c.Hp30FallbackURL, c.SFIFallbackURL, c.DstFallbackURL = base+"/fallback", base+"/fallback", base+"/fallback"
	return c
}

const liveRequest = `{"tx_lat":46,"tx_lon":15,"rx_lat":38,"rx_lon":-97,"hours":1}` + "\n"

// Hit local HTTP endpoints through the upstream feed parsers, preserving the
// lazy-start behavior used when someone submits a live pair after a historic one.
func TestObservedLiveAfterHistorical(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Include overlapping adjacent bins so the test is stable across UTC boundaries.
		base := time.Now().UTC()
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/hp":
			var stamps []string
			for j := 3; j >= 0; j-- {
				stamps = append(stamps, base.Truncate(30*time.Minute).Add(-time.Duration(j)*30*time.Minute).Format(time.RFC3339))
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"datetime": stamps, "Hp30": []float64{6, 6, 6, 6}})
		case "/sfi", "/dst", "/speed", "/bz":
			var rows []map[string]any
			for j := 4; j >= 0; j-- {
				stamp := base.Truncate(time.Hour).Add(-time.Duration(j) * time.Hour)
				row := map[string]any{}
				switch r.URL.Path {
				case "/sfi":
					stamp = base.Truncate(24 * time.Hour).Add(-time.Duration(j) * 24 * time.Hour)
					row["flux"] = 171.
					row["reporting_schedule"] = "Noon"
				case "/dst":
					row["dst"] = -27.
				case "/speed":
					row["proton_speed"] = 511.
					row["active"] = true
				case "/bz":
					row["bz_gsm"] = -7.
					row["active"] = true
				}
				row["time_tag"] = stamp.Format(time.RFC3339)
				rows = append(rows, row)
			}
			_ = json.NewEncoder(w).Encode(rows)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	history := strings.Replace(liveRequest, `"hours":1`, `"hours":1,"at":"2020-05-01T22:17:00Z"`, 1)
	var out bytes.Buffer
	if err := run(strings.NewReader(history+liveRequest+liveRequest), &out, loopbackFeeds(server.URL), true, 4*time.Second); err != nil {
		t.Fatal(err)
	}
	var historyReply, live1, live2 response
	dec := json.NewDecoder(&out)
	for _, r := range []*response{&historyReply, &live1, &live2} {
		if err := dec.Decode(r); err != nil || len(r.Records) != 9 {
			t.Fatalf("invalid reply: %s (%v)", r.Error, err)
		}
	}
	if historyReply.Records[0].Weather.Status != "quiet_defaults" {
		t.Fatal("historical prediction used live weather")
	}
	w := live1.Records[0].Weather
	f := w.Snapshot.Features
	if w.Mode != "live" || w.Status != "observations" || len(w.FallbackInputs) != 0 || f.SFINow != 171 || f.Hp30Lag1 != 6 || f.BzSouth3h != 7 || f.Vsw3h != 511 || f.DstNow != -27 {
		t.Fatalf("live feeds failed: %+v", w)
	}
	if live2.Records[0].Weather.Snapshot != w.Snapshot {
		t.Fatal("live batch snapshot changed between consecutive requests")
	}
}

// Before any socket returns data, a cold startup must use the model defaults
// when its wait expires, then close outstanding HTTP requests on exit.
func TestColdHTTPStartupDeadline(t *testing.T) {
	began := make(chan struct{}, 8)
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, req *http.Request) { began <- struct{}{}; <-req.Context().Done() }))
	defer srv.Close()
	var out bytes.Buffer
	done := make(chan error, 1)
	wait := 150 * time.Millisecond
	start := time.Now()
	go func() { done <- run(strings.NewReader(liveRequest), &out, loopbackFeeds(srv.URL), true, wait) }()
	select {
	case <-began:
	case <-time.After(2 * time.Second):
		t.Fatal("no live HTTP request began")
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		srv.CloseClientConnections()
		t.Fatal("blocked HTTP request prevented bounded startup or shutdown")
	}
	var r response
	if err := json.Unmarshal(out.Bytes(), &r); err != nil || len(r.Records) != 9 {
		t.Fatalf("state after deadline: %v / %s", err, r.Error)
	}
	w := r.Records[0].Weather
	if time.Since(start) < wait || w.Status != "quiet_defaults" || len(w.FallbackInputs) != 5 {
		t.Fatalf("early or unmarked fallback: %+v", w)
	}
}
