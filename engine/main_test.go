package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"dxcluster/internal/propprior"
)

func testModel(t *testing.T) *propprior.Model {
	t.Helper()
	model, err := propprior.LoadEmbedded()
	if err != nil {
		t.Fatal(err)
	}
	return model
}

// Exercise the same JSON transport as the public client. The first request
// fails and the next succeeds despite having no network data available.
func TestHistoricalProtocolAfterBadPair(t *testing.T) {
	var buf bytes.Buffer
	src := `{"hours":1}
{"tx_lat":46,"tx_lon":16,"rx_lat":41,"rx_lon":-74,"hours":24,"at":"2020-05-01T22:17:00Z","sources":{"sfi":"offline"}}
`
	if err := serve(strings.NewReader(src), &buf, testModel(t), shippedBands(), func() propprior.SpaceWeatherSnapshot {
		t.Fatal("historical query used live feeds")
		return propprior.SpaceWeatherSnapshot{}
	}); err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(&buf)
	var invalid, ok response
	if err := dec.Decode(&invalid); err != nil || invalid.Error == "" {
		t.Fatalf("invalid pair accepted: %+v, %v", invalid, err)
	}
	if err := dec.Decode(&ok); err != nil {
		t.Fatal(err)
	}
	if ok.Error != "" || len(ok.Records) != 216 {
		t.Fatalf("rows %d error %s", len(ok.Records), ok.Error)
	}
	names := []string{"SFI", "Hp30", "Bz", "Vsw", "Dst"}
	at := time.Date(2020, 5, 1, 22, 17, 0, 0, time.UTC)
	for i, r := range ok.Records {
		if !r.TimeUTC.Equal(at.Add(time.Duration(i/9)*time.Hour)) || r.Weather.Snapshot.EvaluatedAtUTC != r.TimeUTC || r.Weather.Status != "quiet_defaults" || r.Weather.Mode != "historical" || r.Weather.Sources["sfi"] != "offline" || !slices.Equal(names, r.Weather.FallbackInputs) || r.Weather.Snapshot.Features.SFINow != propprior.DefaultSFIQuiet || r.UpstreamRevision != upstreamRevision || r.SigmaTotal <= 0 {
			t.Fatalf("unexpected row %d: %+v / %+v", i, r, r.Weather)
		}
	}
}

func TestCausalArchiveWindows(t *testing.T) {
	at := time.Date(2020, 6, 6, 11, 17, 0, 0, time.UTC)
	var obs []observation
	values := map[string]float64{"sfi": 157, "hp": 5, "bz": -6, "speed": 500, "dst": -25}
	for k, stream := range streams {
		for i := 1; i <= stream.window; i++ {
			if k == "dst" && i == 4 {
				continue
			} // interior gap despite fresh latest observation
			val := values[k]
			obs = append(obs, observation{k, at.Truncate(stream.step).Add(-time.Duration(i) * stream.step), &val, "fixture", 0})
		}
	}
	for k, v := range map[string]float64{"hp": 9, "bz": -24, "speed": 800, "dst": -95, "sfi": 300} {
		// Half-hour and hourly measurements cannot enter before their bins finish.
		obs = append(obs, observation{k, at.Truncate(streams[k].step), &v, "later", 0})
	}
	replay, err := newArchiveReplay(obs, nil)
	if err != nil {
		t.Fatal(err)
	}
	a := replay.evaluate(at)
	b := replay.evaluate(at.Add(time.Hour))
	want := propprior.SpaceWeatherFeatures{SFINow: 157, SFI72hMean: 157, Hp30Lag1: 5, Hp3012hMax: 5, Hp3024hMean: 5, BzSouth3h: 6, Vsw3h: 500, DstNow: -25, Dst24hMin: -25}
	if a.Snapshot.Features != want || a.Status != "observations_with_gaps" || !slices.Equal(a.FallbackInputs, []string{"Dst"}) || a.MissingBins["Dst"] != 1 {
		t.Fatalf("first hour: %+v", a)
	}
	f := b.Snapshot.Features
	if f.SFINow != 157 || f.BzSouth3h != 12 || f.Vsw3h != 600 || f.DstNow != -95 || !slices.Contains(b.FallbackInputs, "Hp30") {
		t.Fatalf("next hour %+v, %+v", f, b.FallbackInputs)
	}
}

func TestHistoricalInputBounds(t *testing.T) {
	model := testModel(t)
	for _, extra := range []string{
		`"at":"9999-12-29T11:00:00Z"`,
		`"at":"2000-01-02T00:00:00Z","observations":[{"bin":"2000-01-01T02:03:00Z","kind":"dst","value":-4}]`,
		`"at":"2000-01-02T00:00:00Z","observations":[{"bin":"2000-01-01T00:00:00Z","kind":"unknown","value":4}]`,
	} {
		_, err := predict([]byte(`{"tx_lat":1,"tx_lon":2,"rx_lat":3,"rx_lon":4,"hours":24,`+extra+"}"), model, shippedBands(), nil)
		if err == nil {
			t.Fatal("expected invalid request for", extra)
		}
	}
}

func upstreamPath(t *testing.T, parts ...string) string {
	t.Helper()
	root := os.Getenv("SONDAML_UPSTREAM_DIR")
	if root == "" {
		t.Fatal("set SONDAML_UPSTREAM_DIR to the checked-out upstream revision")
	}
	return filepath.Join(append([]string{root}, parts...)...)
}

func TestModelBandContract(t *testing.T) {
	// Only inspect the literal public config sequence needed by this adapter.
	// Keep the installed program and test suite free of external dependencies.
	b, e := os.ReadFile(upstreamPath(t, "data", "config", "path_reliability.yaml"))
	if e != nil {
		t.Fatal(e)
	}
	_, section, ok := strings.Cut(strings.ReplaceAll(string(b), "\r\n", "\n"), "\nprop_prior_fallback:\n")
	if !ok {
		t.Fatal("missing upstream section")
	}
	_, centers, ok := strings.Cut(section, "\n  center_frequencies_mhz:\n")
	if !ok {
		t.Fatal("missing upstream center frequencies")
	}
	var values []float64
	for _, line := range strings.Split(centers, "\n") {
		s, ok := strings.CutPrefix(line, "    - ")
		if !ok {
			break
		}
		v, e := strconv.ParseFloat(strings.TrimSpace(s), 64)
		if e != nil {
			t.Fatal(e)
		}
		values = append(values, v)
	}
	var actual []float64
	for _, b := range shippedBands() {
		actual = append(actual, b.MHz)
	}
	if !slices.Equal(values, actual) {
		t.Fatal("upstream and adapter center frequencies differ", values, actual)
	}
}

// The pinned upstream archive owns the expected numbers; they do not ship with
// the client. Exercise reference cases through the production JSON adapter.
func TestAdapterGoldenReference(t *testing.T) {
	data, err := os.ReadFile(upstreamPath(t, "internal", "propprior", "testdata", "golden_test.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Rows []struct {
			Raw         map[string]float64
			LPEvaluated bool    `json:"lp_evaluated"`
			SnrSP       float64 `json:"snr_sp"`
			SigmaSP     float64 `json:"sigma_sp"`
			SnrLP       float64 `json:"snr_lp"`
			SigmaLP     float64 `json:"sigma_lp"`
			SnrTotal    float64 `json:"snr_total"`
			SigmaTotal  float64 `json:"sigma_total"`
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Rows) == 0 {
		t.Fatal("empty upstream reference fixture")
	}
	model := testModel(t)
	checked := map[bool]int{}
	for _, gold := range fixture.Rows {
		g := gold.Raw
		req := fmt.Sprintf(`{"hours":1,"tx_lat":%.17g,"tx_lon":%.17g,"rx_lat":%.17g,"rx_lon":%.17g}`, g["tx_lat"], g["tx_lon"], g["rx_lat"], g["rx_lon"])
		snap := propprior.SpaceWeatherSnapshot{EvaluatedAtUTC: time.Unix(int64(g["unix_sec"]), 0).UTC(), Features: propprior.SpaceWeatherFeatures{SFINow: g["sfi_now"], SFI72hMean: g["sfi_72h_mean"], Hp30Lag1: g["hp30_lag1"], Hp3012hMax: g["hp30_12h_max"], Hp3024hMean: g["hp30_24h_mean"], BzSouth3h: g["bz_south_3h"], Vsw3h: g["vsw_3h"], DstNow: g["dst_now"], Dst24hMin: g["dst_24h_min"]}}
		rows, e := predict([]byte(req), model, []band{{"ref", g["freq_mhz"]}}, func() propprior.SpaceWeatherSnapshot { return snap })
		if e != nil {
			t.Fatal(e)
		}
		r := rows[0]
		got := []float64{r.SnrSP, r.SigmaSP, r.SnrLP, r.SigmaLP, r.SnrTotal, r.SigmaTotal}
		want := []float64{gold.SnrSP, gold.SigmaSP, gold.SnrLP, gold.SigmaLP, gold.SnrTotal, gold.SigmaTotal}
		if r.LPEvaluated != gold.LPEvaluated || r.TimeUTC != snap.EvaluatedAtUTC || r.Weather.Snapshot != snap {
			t.Fatal("reference metadata mismatch")
		}
		for k := range got {
			if math.Abs(got[k]-want[k]) >= 1e-4 {
				t.Fatalf("reference value %d got %v want %v", k, got[k], want[k])
			}
		}
		weight := 0.0
		if gold.LPEvaluated {
			weight = 1 / (1 + math.Pow(10, (gold.SnrSP-gold.SnrLP)/10))
		}
		if math.Abs(r.WeightLP-weight) > 1e-5 {
			t.Fatalf("long-path fractional weight got %v want %v", r.WeightLP, weight)
		}
		checked[gold.LPEvaluated]++
	}
	if checked[true] == 0 || checked[false] == 0 {
		t.Fatal("fixture must cover long path evaluation and its absence")
	}
}

func FuzzArchiveRequest(f *testing.F) {
	f.Add([]byte(`{"tx_lat":46,"tx_lon":15,"rx_lat":38,"rx_lon":-97,"hours":1,"at":"2000-01-02T03:04:00Z"}`))
	f.Add([]byte(`{"tx_lat":0,"tx_lon":0,"rx_lat":0,"rx_lon":0,"hours":24,"at":"2000-01-02T03:04:00Z","observations":[{"kind":"sfi","bin":"2000-01-01T00:00:00Z","value":-1}]}`))
	f.Add([]byte(`{"hours":1}`))
	model, err := propprior.LoadEmbedded()
	if err != nil {
		f.Fatal(err)
	}
	store := propprior.NewSpaceWeatherStore()
	live := func() propprior.SpaceWeatherSnapshot { return store.Evaluate(time.Unix(1, 0).UTC()) }
	f.Fuzz(func(t *testing.T, b []byte) {
		if len(b) > 4096 {
			return
		}
		rows, err := predict(b, model, []band{{"80m", 3.75}}, live)
		if err != nil {
			if rows != nil {
				t.Fatal("failed request returned partial rows")
			}
			return
		}
		if len(rows) == 0 || len(rows) > 24 {
			t.Fatalf("invalid record count %d", len(rows))
		}
		if _, err := json.Marshal(rows); err != nil {
			t.Fatal(err)
		}
	})
}

func TestArchiveCoverageUsesActualProvidersAndSeparatesMinuteSampling(t *testing.T) {
	at := time.Date(2020, 2, 7, 10, 5, 0, 0, time.UTC)
	hour := at.Truncate(time.Hour)
	// The first row is a gap-fill seed, the next is a partial observed hour,
	// and the last usable row is a native aggregated measurement.
	mag := -3.
	obs := []observation{
		{"bz", hour.Add(-4 * time.Hour), &mag, "seed archive", 59},
		{"bz", hour.Add(-2 * time.Hour), &mag, "minute archive", 37},
		{"bz", hour.Add(-time.Hour), &mag, "hourly archive", 0},
		{"bz", hour, &mag, "new archive", 60},
	}
	replay, err := newArchiveReplay(obs, map[string]string{"bz": "advertised query provider"})
	if err != nil {
		t.Fatal(err)
	}
	first := replay.evaluate(at)
	a := first.ArchiveCoverage["Bz"]
	if a.ExpectedBins != 3 || a.ObservedBins != 2 || first.MissingBins["Bz"] != 1 || !slices.Equal(a.Providers, []string{"seed archive", "minute archive", "hourly archive"}) || !slices.Equal(a.PartialHours, []partialHour{{obs[0].Bin, 59}, {obs[1].Bin, 37}}) {
		t.Fatalf("unexpected first window: %+v", a)
	}
	second := replay.evaluate(at.Add(time.Hour))
	b := second.ArchiveCoverage["Bz"]
	if b.ObservedBins != 3 || slices.Contains(second.FallbackInputs, "Bz") || !slices.Equal(b.Providers, []string{"minute archive", "hourly archive", "new archive"}) || !slices.Equal(b.PartialHours, []partialHour{{obs[1].Bin, 37}}) || b.PartialHours[0].Minutes != 37 {
		t.Fatalf("complete model window, partial sampling: %+v, fallback %v", b, second.FallbackInputs)
	}
}
