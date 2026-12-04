// Command sondaml-engine serves local, line-delimited prediction requests for the
// Python callsign app. Live outlooks hold one weather snapshot; historical outlooks replay each hour.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"sync"
	"time"

	"dxcluster/internal/propprior"
	"dxcluster/internal/propprior/feed"
)

// Injected by the installer after it verifies the upstream commit.
var upstreamRevision = "development"

type band struct {
	Name string
	MHz  float64
}

func shippedBands() []band {
	// Keep the standalone executable independent of the cluster's storage and
	// H3 libraries. The adapter tests verify the center frequencies against upstream.
	return []band{
		{"80m", 3.75}, {"60m", 5.37}, {"40m", 7.15}, {"30m", 10.13},
		{"20m", 14.18}, {"17m", 18.12}, {"15m", 21.23}, {"12m", 24.94}, {"10m", 28.85},
	}
}

type request struct {
	TXLat        *float64          `json:"tx_lat"`
	TXLon        *float64          `json:"tx_lon"`
	RXLat        *float64          `json:"rx_lat"`
	RXLon        *float64          `json:"rx_lon"`
	Hours        int               `json:"hours"`
	At           *time.Time        `json:"at"`
	Observations []observation     `json:"observations"`
	Sources      map[string]string `json:"sources"`
}

type weatherRecord struct {
	ArchiveCoverage map[string]windowCoverage      `json:"archive_coverage,omitempty"`
	Mode            string                         `json:"mode"`
	FallbackInputs  []string                       `json:"fallback_inputs"`
	MissingBins     map[string]int                 `json:"missing_bins,omitempty"`
	Sources         map[string]string              `json:"sources,omitempty"`
	Status          string                         `json:"status"`
	Snapshot        propprior.SpaceWeatherSnapshot `json:"snapshot"`
}

type record struct {
	UpstreamRevision string         `json:"upstream_revision"`
	Band             string         `json:"band"`
	FrequencyMHz     float64        `json:"freq_mhz"`
	TimeUTC          time.Time      `json:"time_utc"`
	Model            string         `json:"model"`
	Weather          *weatherRecord `json:"weather"`
	LPEvaluated      bool           `json:"lp_evaluated"`
	SnrSP            float64        `json:"snr_sp_db"`
	SigmaSP          float64        `json:"sigma_sp_db"`
	SnrLP            float64        `json:"snr_lp_db"`
	SigmaLP          float64        `json:"sigma_lp_db"`
	SnrTotal         float64        `json:"snr_total_db"`
	SigmaTotal       float64        `json:"sigma_total_db"`
	WeightLP         float64        `json:"weight_lp"`
}

type response struct {
	Records []record `json:"records,omitempty"`
	Error   string   `json:"error,omitempty"`
}

// Missing or older observations are filled by SpaceWeatherStore.Evaluate using
// the same defaults and decay as the cluster. Retain the five source timestamps
// and actual feature values so exported predictions can be interpreted later.
func weatherFor(mode string, s propprior.SpaceWeatherSnapshot, missing map[string]int, sources map[string]string) *weatherRecord {
	w := &weatherRecord{Mode: mode, Status: "observations", Snapshot: s, FallbackInputs: []string{}, Sources: sources, MissingBins: missing}
	valid := 0
	for _, item := range []struct {
		name string
		diag propprior.FeedDiagnostics
	}{
		{"SFI", s.SFI}, {"Hp30", s.Hp30}, {"Bz", s.Bz}, {"Vsw", s.Vsw}, {"Dst", s.Dst},
	} {
		if item.diag.HasValid {
			valid++
		}
		if !item.diag.HasValid || item.diag.GapHours > 0 || missing[item.name] > 0 {
			w.FallbackInputs = append(w.FallbackInputs, item.name)
		}
	}
	switch {
	case valid == 0:
		w.Status = "quiet_defaults"
	case valid < 5:
		w.Status = "partial_observations"
	case len(w.FallbackInputs) > 0:
		w.Status = "observations_with_gaps"
	}
	return w
}

func predict(input []byte, model *propprior.Model, bands []band, snapshot func() propprior.SpaceWeatherSnapshot) ([]record, error) {
	var req request
	if err := json.Unmarshal(input, &req); err != nil {
		return nil, fmt.Errorf("invalid prediction request: %w", err)
	}
	if req.TXLat == nil || req.TXLon == nil || req.RXLat == nil || req.RXLon == nil {
		return nil, errors.New("both endpoints require latitude and longitude")
	}
	if req.Hours < 1 || req.Hours > 24 {
		return nil, errors.New("hours must be between 1 and 24")
	}
	var start time.Time
	var liveWeather *weatherRecord
	var replay *archiveReplay
	if req.At != nil {
		start = req.At.UTC()
		if start.IsZero() || start.Add(time.Duration(req.Hours-1)*time.Hour).After(time.Now()) {
			return nil, errors.New("historical prediction window must be in the past")
		}
		var err error
		replay, err = newArchiveReplay(req.Observations, req.Sources)
		if err != nil {
			return nil, err
		}
	} else {
		liveWeather = weatherFor("live", snapshot(), nil, nil)
		start = liveWeather.Snapshot.EvaluatedAtUTC.UTC()
		if req.Hours > 1 {
			start = start.Truncate(time.Hour)
		}
	}
	modelID := fmt.Sprintf("SondaML (format %d, weights %08x, ocean mask %08x)", model.FormatVersion(), propprior.EmbeddedWeightsCRC32, propprior.EmbeddedOceanMaskCRC32)
	rows := make([]record, 0, req.Hours*len(bands))
	for h := range req.Hours {
		at := start.Add(time.Duration(h) * time.Hour)
		weather := liveWeather
		if replay != nil {
			weather = replay.evaluate(at)
		}
		for _, b := range bands {
			p, err := model.Predict(propprior.PathRequest{
				TXLat: *req.TXLat, TXLon: *req.TXLon, RXLat: *req.RXLat, RXLon: *req.RXLon,
				Time: at, FreqMHz: b.MHz, SpaceWeatherFeatures: weather.Snapshot.Features,
			})
			if err != nil {
				return nil, err
			}
			rows = append(rows, record{
				TimeUTC: at, Band: b.Name, FrequencyMHz: b.MHz, Weather: weather, Model: modelID, UpstreamRevision: upstreamRevision,
				LPEvaluated: p.LPEvaluated, SnrSP: p.SnrSP, SigmaSP: p.SigmaSP,
				SnrLP: p.SnrLP, SigmaLP: p.SigmaLP, WeightLP: p.WeightLP,
				SnrTotal: p.SnrTotal, SigmaTotal: p.SigmaTotal,
			})
		}
	}
	return rows, nil
}

func serve(in io.Reader, out io.Writer, model *propprior.Model, bands []band, snapshot func() propprior.SpaceWeatherSnapshot) error {
	scanner := bufio.NewScanner(in)
	scanner.Buffer(make([]byte, 4096), 2<<20)
	encoder := json.NewEncoder(out)
	for scanner.Scan() {
		rows, err := predict(scanner.Bytes(), model, bands, snapshot)
		reply := response{Records: rows}
		if err != nil {
			reply.Error = err.Error()
		}
		if err := encoder.Encode(reply); err != nil {
			return err
		}
	}
	return scanner.Err()
}

func waitForFirstFetch(ctx context.Context, health func() feed.HealthSnapshot) {
	tick := time.NewTicker(50 * time.Millisecond)
	defer tick.Stop()
	for {
		h := health()
		if h.Hp30.State != feed.StateCold && h.SFI.State != feed.StateCold &&
			h.RTSWMag.State != feed.StateCold && h.RTSWWind.State != feed.StateCold && h.Dst.State != feed.StateCold {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

func run(in io.Reader, out io.Writer, cfg feed.Config, batch bool, startupWait time.Duration) error {
	model, err := propprior.LoadEmbedded()
	if err != nil {
		return err
	}
	store := propprior.NewSpaceWeatherStore()
	poller, err := feed.NewPoller(cfg, store, nil)
	if err != nil {
		return err
	}
	defer poller.Stop()
	firstFetch := sync.OnceFunc(func() {
		poller.Start(context.Background())
		ctx, cancel := context.WithTimeout(context.Background(), startupWait)
		defer cancel()
		waitForFirstFetch(ctx, poller.Health)
	})
	snapshot := func() propprior.SpaceWeatherSnapshot {
		firstFetch()
		return store.Evaluate(time.Now().UTC())
	}
	if batch {
		// A batch compares paths against exactly the same observations and UTC.
		current := snapshot
		snapshot = sync.OnceValue(func() propprior.SpaceWeatherSnapshot {
			s := current()
			poller.Stop()
			return s
		})
	}
	return serve(in, out, model, shippedBands(), snapshot)
}

func main() {
	api := flag.Bool("api", false, "serve the SondaML HTTP API on loopback")
	batch := flag.Bool("batch", false, "freeze the first weather snapshot and UTC time for this batch")
	revision := flag.Bool("revision", false, "print upstream commit and exit")
	flag.Parse()
	if *revision {
		fmt.Println(upstreamRevision)
		return
	}
	if *api {
		if err := runAPI(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	cfg := feed.DefaultConfig()
	cfg.Enabled = true
	if err := run(os.Stdin, os.Stdout, cfg, *batch, 8*time.Second); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
