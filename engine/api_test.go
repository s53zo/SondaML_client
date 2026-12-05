package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"dxcluster/internal/propprior"
)

type fakeAPIData struct {
	calls     []string
	times     []time.Time
	liveCalls int
	block     chan struct{}
	started   chan struct{}
}

func (d *fakeAPIData) Lookup(_ context.Context, c []string) (map[string]string, error) {
	d.calls = c
	return map[string]string{"S53ZO": "JN86CQ", "N2WQ": "FN21RE"}, nil
}
func (d *fakeAPIData) Live(ctx context.Context) (*weatherRecord, error) {
	d.liveCalls++
	if d.block != nil {
		d.started <- struct{}{}
		select {
		case <-d.block:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	now := time.Date(2024, 11, 30, 7, 18, 4, 0, time.UTC)
	return weatherFor("live", propprior.NewSpaceWeatherStore().Evaluate(now), nil, nil), nil
}
func (d *fakeAPIData) Historical(_ context.Context, ts []time.Time) (map[time.Time]*weatherRecord, error) {
	d.times = ts
	res := map[time.Time]*weatherRecord{}
	for _, at := range ts {
		if at.Day() == 1 {
			return res, errors.New("simulated source infrastructure failure")
		}
		res[at] = weatherFor("historical", propprior.NewSpaceWeatherStore().Evaluate(at), nil, nil)
	}
	return res, nil
}
func apiPost(s *apiServer, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest("POST", "/sondaml/v1/predict", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	s.ServeHTTP(w, req)
	return w
}
func TestAPIPredictionsAndWeatherReferences(t *testing.T) {
	data := &fakeAPIData{}
	s := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 2)}
	w := apiPost(s, `{"pairs":[
 {"id":"a","tx":"s53zo","rx":"n2wq","at":"29/11/2024 03:19","frequency_khz":7055.2,"mode":"cw"},
 {"id":"b","tx":"U1","rx":"U2","tx_grid":"JN86CQ","rx_grid":"FN21RE","at":"29/11/2024 02:50","band":"40m","hours":2},
 {"id":"c","tx":"U1","rx":"N2WQ","band":"20m"},
 {"id":"d","tx":"S53ZO","rx":"N2WQ","at":"29/11/2024 03:08","band":"40m"},
 {"id":"e","tx":"S53ZO","rx":"N2WQ","hours":2},
 {"id":"f","tx":"S53ZO","rx":"N2WQ","band":"20m"}
 ]}`)
	var out apiOutput
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &out) != nil {
		t.Fatal(w.Code, w.Body.String())
	}
	if w.Result().Header.Get("X-SH6-Items") != "23" {
		t.Fatalf("wrong evaluation header: %v", w.Header())
	}
	if len(out.Results) != 6 || len(out.Weather) != 4 || data.liveCalls != 1 || len(data.times) != 3 || !slices.IsSortedFunc(data.times, func(a, b time.Time) int { return a.Compare(b) }) || !slices.Equal(data.calls, []string{"N2WQ", "S53ZO", "U1"}) {
		t.Fatalf("shape %d/%d calls=%v live=%d times=%v", len(out.Results), len(out.Weather), data.calls, data.liveCalls, data.times)
	}
	a, b, c, d, e, f := out.Results[0], out.Results[1], out.Results[2], out.Results[3], out.Results[4], out.Results[5]
	if c.Error == "" || len(c.Predictions) != 0 || len(a.Predictions) != 1 || len(b.Predictions) != 2 || len(e.Predictions) != 18 || len(f.Predictions) != 1 {
		t.Fatal("missing error isolation or wrong band/hour cardinality")
	}
	if a.TX.Source != "sh6" || b.TX.Source != "override" || a.TX.Lat != 46.6875 || math.Abs(a.RX.Lon-(-74.54166666666667)) > 1e-10 {
		t.Fatal(a.TX, a.RX, b.TX)
	}
	p := a.Predictions[0]
	sw := out.Weather[p.WeatherID]
	if p.Time.Minute() != 19 || p.FrequencyKHz != 7055.2 || p.WeatherID != d.Predictions[0].WeatherID || sw.Snapshot.EvaluatedAtUTC.Minute() != 0 || len(sw.FallbackInputs) != 5 {
		t.Fatal(p, sw)
	}
	ref, err := s.model.Predict(propprior.PathRequest{TXLat: 46.6875, TXLon: 16.208333333333332, RXLat: 41.1875, RXLon: -74.54166666666667, FreqMHz: 7.0552, Time: p.Time, SpaceWeatherFeatures: sw.Snapshot.Features})
	if err != nil || math.Abs(p.SnrTotal-ref.SnrTotal) > 1e-4 || math.Abs(p.WeightLP-ref.WeightLP) > 1e-5 {
		t.Fatal(p, ref)
	}
	wire, _ := json.Marshal(p.Mode)
	var m map[string]any
	_ = json.Unmarshal(wire, &m)
	expected := .5 * math.Erfc((-14-(p.SnrTotal+8))/(p.SigmaTotal*math.Sqrt2))
	prob, ok := m["probability"].(float64)
	if !ok || math.Abs(prob-expected) > 1e-12 || m["offset_db"] != 8. || m["threshold_db"] != (-14.) {
		t.Fatal(m)
	}
	if e.Predictions[0].WeatherID != f.Predictions[0].WeatherID || e.Predictions[0].Time.Minute() != 0 || f.Predictions[0].Time.Minute() != 18 {
		t.Fatal("live snapshots not shared / incorrect timing")
	}
}
func TestAPIAdmissionLimits(t *testing.T) {
	data := &fakeAPIData{}
	s := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 2)}
	one := `{"tx":"A","rx":"B","hours":24}`
	for _, tt := range []struct {
		body   string
		status int
	}{
		{"{}", 400}, {`{"pairs":[]}{}`, 400}, {`{"typo":[]}`, 400},
		{`{"pairs":[` + strings.Repeat(one+",", 5) + one + "]}", 413},
		{`{"pairs":[` + strings.Repeat("{},", 1000) + "{}]}", 413},
		{`{"pairs":[{"tx":"` + strings.Repeat("x", maxInputBytes) + `"}]}`, 413},
		{`{"pairs":[{"tx":"A","rx":"B","at":"29/11/2024 23:59","hours":2},{"tx":"A","rx":"B","at":"01/12/2024 00:01"}]}`, 413},
	} {
		w := apiPost(s, tt.body)
		if w.Code != tt.status {
			t.Fatalf("got %d want %d %s", w.Code, tt.status, w.Body.String())
		}
	}
	if len(data.calls) > 0 || data.liveCalls > 0 || len(data.times) > 0 {
		t.Fatal("admission touched providers")
	}
}
func TestAPIErrorCases(t *testing.T) {
	data := &fakeAPIData{}
	s := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 2)}
	w := apiPost(s, `{"pairs":[{"tx":"S53ZO","rx":"N2WQ","band":"40m","frequency_khz":7055},
 {"tx":"S53ZO","rx":"N2WQ","at":"01/01/0001 00:00"},
 {"id":"twice","tx":"S53ZO","rx":"N2WQ"},{"id":"twice","tx":"S53ZO","rx":"N2WQ"},
 {"tx":"S53ZO","rx":"N2WQ","tx_grid":"ZZ23"},
 {"tx":"S53ZO","rx":"N2WQ","at":"01/11/2024 00:01"},{"id":"valid","tx":"A","rx":"B","tx_grid":"JN86CQ22","rx_grid":"FN21","band":"20m"}
 ]}`)
	var out apiOutput
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || len(out.Results) != 7 {
		t.Fatal(w.Body.String())
	}
	for i, r := range out.Results {
		if i != 6 && r.Error == "" || i == 6 && (r.Error != "" || r.TX.Grid != "JN86CQ22") {
			t.Fatal(i, r)
		}
	}
}
func TestAPIBusy(t *testing.T) {
	data := &fakeAPIData{block: make(chan struct{}), started: make(chan struct{})}
	s := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 1)}
	body := `{"pairs":[{"tx":"A1","rx":"B2","tx_grid":"JJ00","rx_grid":"FN21","band":"20m"}]}`
	finished := make(chan int, 1)
	go func() { finished <- apiPost(s, body).Code }()
	select {
	case <-data.started:
	case <-time.After(2 * time.Second):
		t.Fatal("request did not start")
	}
	w := apiPost(s, body)
	close(data.block)
	if n := <-finished; n != 200 || w.Code != 429 || w.Result().Header.Get("X-SH6-Items") != "0" || w.Header().Get("Retry-After") == "" {
		t.Fatal(fmt.Sprint(n, w.Code))
	}
}

func TestAPIExplicitNullNeverSelectsDefaults(t *testing.T) {
	data := &fakeAPIData{}
	s := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 2)}
	for _, key := range []string{"at", "band", "frequency_khz", "mode", "tx_grid", "rx_grid", "hours"} {
		w := apiPost(s, fmt.Sprintf(`{"pairs":[{"id":"bad","tx":"S53ZO","rx":"N2WQ",%q:null}]}`, key))
		var out apiOutput
		if e := json.Unmarshal(w.Body.Bytes(), &out); e != nil || len(out.Results) != 1 || out.Results[0].Error == "" || out.Results[0].ID != "bad" || data.liveCalls != 0 {
			t.Fatal(key, w.Body.String())
		}
	}
}

type partialAPIData struct{ fakeAPIData }

func (d *partialAPIData) Lookup(context.Context, []string) (map[string]string, error) {
	return map[string]string{"S53ZO": "JN86CQ", "N2WQ": "FN21RE", "MISSING": ""}, errors.New("upstream offline")
}
func TestAPIPartialLookup(t *testing.T) {
	s := &apiServer{model: testModel(t), data: &partialAPIData{}, slots: make(chan struct{}, 2)}
	w := apiPost(s, `{"pairs":[{"tx":"S53ZO","rx":"N2WQ","band":"20m"},{"tx":"S53ZO","rx":"MISSING","band":"20m"},{"tx":"S53ZO","rx":"UNKNOWN","band":"20m"}]}`)
	var out apiOutput
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || len(out.Results) != 3 {
		t.Fatal(w.Body.String())
	}
	if len(out.Results[0].Predictions) != 1 || !strings.Contains(out.Results[1].Error, "no SH6") || !strings.Contains(out.Results[2].Error, "unavailable") {
		t.Fatal(out.Results)
	}
}

func TestHalfHourSnapshotMatchesEveryMinute(t *testing.T) {
	// Evaluation uses completed 30-minute, hourly and daily bins. Confirm the
	// shared snapshot also matches exact-minute replay across a UTC day boundary.
	day := time.Date(2024, 11, 30, 0, 0, 0, 0, time.UTC)
	var obs []observation
	for kind, v := range map[string]float64{"hp": 4, "dst": -37, "speed": 500, "bz": -6, "sfi": 131} {
		stream := streams[kind]
		for j := -stream.window - 3; j < 3; j++ {
			if j == -2 {
				continue
			} // Exercise fill/decay, not just completely observed windows.
			val := v + float64(j%3)
			obs = append(obs, observation{Kind: kind, Bin: day.Add(time.Duration(j) * stream.step), Value: &val, Source: "test"})
		}
	}
	exact, _ := newArchiveReplay(slices.Clone(obs), nil)
	binned, _ := newArchiveReplay(slices.Clone(obs), nil)
	for minute := -57; minute < 65; minute++ {
		t0 := day.Add(time.Duration(minute) * time.Minute)
		a := exact.evaluate(t0)
		b := binned.evaluate(t0.Truncate(30 * time.Minute))
		a.Snapshot.EvaluatedAtUTC = b.Snapshot.EvaluatedAtUTC
		if !reflect.DeepEqual(a, b) {
			t.Fatalf("shared weather differs at %v", t0)
		}
	}
}

func TestAPIReportsWorkBeforePartialItemFailure(t *testing.T) {
	server := &apiServer{model: testModel(t), data: &fakeAPIData{}, slots: make(chan struct{}, 2)}
	// The test archive supplies the first hour, then fails across midnight.
	w := apiPost(server, `{"pairs":[{"tx":"S53ZO","rx":"N2WQ","at":"30/11/2024 23:15","hours":2}]}`)
	var out apiOutput
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || len(out.Results) != 1 || out.Results[0].Error == "" || len(out.Results[0].Predictions) != 0 {
		t.Fatalf("expected a failed item: %v %v", out, err)
	}
	if got := w.Result().Header.Get("X-SH6-Items"); got != "9" || server.evaluations.Load() != 9 {
		t.Fatalf("expected nine completed evaluations, got header %q and counter %d", got, server.evaluations.Load())
	}
}

func TestAPIThousandPairsAndByteBoundary(t *testing.T) {
	data := &fakeAPIData{}
	server := &apiServer{model: testModel(t), data: data, slots: make(chan struct{}, 2)}
	pairs := make([]string, 1000)
	for i := range pairs {
		pairs[i] = fmt.Sprintf(`{"id":"q%d","tx":"S53ZO","rx":"N2WQ","frequency_khz":7055,"mode":"CW","at":"29/11/2024 03:13"}`, i)
	}
	body := `{"pairs":[` + strings.Join(pairs, ",") + `]}`
	// Pad valid JSON to the proposed byte boundary without changing the predictions.
	const byteLimit = 256 << 10
	body += strings.Repeat(" ", byteLimit-len(body))
	response := apiPost(server, body)
	var out apiOutput
	if response.Code != 200 || json.Unmarshal(response.Body.Bytes(), &out) != nil || len(out.Results) != len(pairs) {
		t.Fatalf("full batch status %d, received %d results", response.Code, len(out.Results))
	}
	for i, item := range out.Results {
		if item.ID != fmt.Sprintf("q%d", i) || item.Error != "" || len(item.Predictions) != 1 || item.Predictions[0].FrequencyKHz != 7055 {
			t.Fatalf("unexpected result at input index %d: %+v", i, item)
		}
	}
	if got := response.Header().Get("X-SH6-Items"); got != "1000" {
		t.Fatalf("expected 1000 completed evaluations, got %q", got)
	}
	if got := apiPost(server, body+" ").Code; got != 413 {
		t.Fatalf("body one byte above limit returned %d", got)
	}
}

func TestAPIEvaluationBoundary(t *testing.T) {
	s := &apiServer{model: testModel(t), data: &fakeAPIData{}, slots: make(chan struct{}, 2)}
	one := `{"tx":"S53ZO","rx":"N2WQ"}`
	pairs := strings.Repeat(one+",", 127) + one // 128 all-band pairs = 1152 evaluations.
	allowed := apiPost(s, `{"pairs":[`+pairs+`]}`)
	if allowed.Code != 200 || allowed.Header().Get("X-SH6-Items") != "1152" {
		t.Fatalf("1152 evaluations: status %d, header %q", allowed.Code, allowed.Header().Get("X-SH6-Items"))
	}
	over := apiPost(s, `{"pairs":[`+pairs+`,{"tx":"S53ZO","rx":"N2WQ","band":"20m"}]}`)
	if over.Code != 413 || over.Header().Get("X-SH6-Items") != "0" {
		t.Fatalf("1153 evaluations: status %d, header %q", over.Code, over.Header().Get("X-SH6-Items"))
	}
}
