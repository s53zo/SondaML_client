// The hosted API keeps a single immutable model in memory. All per-request
// locations, weather references and model evaluations are bounded before I/O.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"mime"
	"net"
	"net/http"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"dxcluster/internal/propprior"
)

const (
	maxPairs          = 1000
	maxEvaluations    = 1152
	maxInputBytes     = 256 << 10
	maxSampleDates    = 2
	maxActiveRequests = 2
	requestTimeout    = 90 * time.Second
)

type apiBackend interface {
	Lookup(context.Context, []string) (map[string]string, error)
	Live(context.Context) (*weatherRecord, error)
	Historical(context.Context, []time.Time) (map[time.Time]*weatherRecord, error)
}
type apiPair struct {
	ID     string   `json:"id"`
	TX     string   `json:"tx"`
	RX     string   `json:"rx"`
	TXGrid *string  `json:"tx_grid"`
	RXGrid *string  `json:"rx_grid"`
	Band   *string  `json:"band"`
	KHz    *float64 `json:"frequency_khz"`
	Mode   string   `json:"mode"`
	At     *string  `json:"at"`
	Hours  *int     `json:"hours"`
}
type apiStation struct {
	Callsign string  `json:"callsign"`
	Grid     string  `json:"grid"`
	Lat      float64 `json:"lat"`
	Lon      float64 `json:"lon"`
	Source   string  `json:"source"`
}
type apiPrediction struct {
	Time         time.Time       `json:"time_utc"`
	Band         string          `json:"band"`
	FrequencyKHz float64         `json:"frequency_khz"`
	FrequencyMHz float64         `json:"freq_mhz"`
	WeatherID    string          `json:"weather_id"`
	LPEvaluated  bool            `json:"lp_evaluated"`
	SnrSP        float64         `json:"snr_sp_db"`
	SigmaSP      float64         `json:"sigma_sp_db"`
	SnrLP        float64         `json:"snr_lp_db"`
	SigmaLP      float64         `json:"sigma_lp_db"`
	SnrTotal     float64         `json:"snr_total_db"`
	SigmaTotal   float64         `json:"sigma_total_db"`
	WeightLP     float64         `json:"weight_lp"`
	Mode         *modeAssessment `json:"mode_assessment,omitempty"`
}
type apiResult struct {
	ID          string          `json:"id,omitempty"`
	Error       string          `json:"error,omitempty"`
	TX          *apiStation     `json:"tx,omitempty"`
	RX          *apiStation     `json:"rx,omitempty"`
	Predictions []apiPrediction `json:"predictions,omitempty"`
}
type apiOutput struct {
	Revision string                    `json:"upstream_revision"`
	Model    string                    `json:"model"`
	Weather  map[string]*weatherRecord `json:"weather"`
	Results  []apiResult               `json:"results"`
}
type workPair struct {
	apiPair
	bands []band
	hours int
	start time.Time
}

var callPattern = regexp.MustCompile(`^[A-Z0-9]+(/[A-Z0-9]+)*$`)
var gridPattern = regexp.MustCompile(`^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$`)

func station(call, grid, source string) (*apiStation, error) {
	g := strings.ToUpper(strings.TrimSpace(grid))
	if !gridPattern.MatchString(g) {
		return nil, fmt.Errorf("%s: invalid Maidenhead grid", call)
	}
	lon := float64(g[0]-'A')*20 - 180 + float64(g[2]-'0')*2
	lat := float64(g[1]-'A')*10 - 90 + float64(g[3]-'0')
	width, height := 2., 1.
	if len(g) >= 6 {
		width /= 24
		height /= 24
		lon += float64(g[4]-'A') * width
		lat += float64(g[5]-'A') * height
	}
	if len(g) == 8 {
		width /= 10
		height /= 10
		lon += float64(g[6]-'0') * width
		lat += float64(g[7]-'0') * height
	}
	return &apiStation{call, g, lat + height/2, lon + width/2, source}, nil
}

func decodeStrict(r io.Reader, dst any) error {
	dec := json.NewDecoder(r)
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	var trailing json.RawMessage
	if err := dec.Decode(&trailing); err != io.EOF {
		if err != nil {
			return err
		}
		return errors.New("expected a single JSON value")
	}
	return nil
}

func (p *workPair) prepare(now time.Time) error {
	p.TX = strings.ToUpper(strings.TrimSpace(p.TX))
	p.RX = strings.ToUpper(strings.TrimSpace(p.RX))
	for _, call := range []string{p.TX, p.RX} {
		if len(call) > 32 || !callPattern.MatchString(call) {
			return errors.New("tx and rx must each be a callsign of 1–32 characters")
		}
	}
	if len(p.ID) > 128 {
		return errors.New("id exceeds 128 bytes")
	}
	if p.TXGrid != nil {
		if _, err := station(p.TX, *p.TXGrid, "override"); err != nil {
			return err
		}
	}
	if p.RXGrid != nil {
		if _, err := station(p.RX, *p.RXGrid, "override"); err != nil {
			return err
		}
	}
	p.hours = 1
	if p.Hours != nil {
		p.hours = *p.Hours
	}
	if p.hours < 1 || p.hours > 24 {
		return errors.New("hours must be 1–24")
	}
	if p.At != nil {
		t, err := time.Parse("02/01/2006 15:04", *p.At)
		if err != nil || t.IsZero() || t.Year() < 1 || t.Format("02/01/2006 15:04") != *p.At {
			return errors.New("at must be DD/MM/YYYY HH:MM UTC")
		}
		if t.Add(time.Duration(p.hours-1) * time.Hour).After(now) {
			return errors.New("historical window must be in the past")
		}
		p.start = t
	}
	var err error
	if p.Mode, err = normalizedMode(p.Mode); err != nil {
		return err
	}
	if p.Band != nil && p.KHz != nil {
		return errors.New("choose band or frequency_khz")
	}
	if p.KHz != nil {
		name, ok := bandForFrequencyKHz(*p.KHz)
		if !ok {
			return errors.New("frequency_khz outside supported HF bands")
		}
		p.bands = []band{{name, *p.KHz / 1000}}
		return nil
	}
	p.bands = shippedBands()
	if p.Band != nil {
		name := strings.ToLower(strings.TrimSpace(*p.Band))
		for _, b := range p.bands {
			if name == b.Name {
				p.bands = []band{b}
				return nil
			}
		}
		return errors.New("unsupported band")
	}
	return nil
}

type apiServer struct {
	model       *propprior.Model
	data        apiBackend
	slots       chan struct{}
	completed   atomic.Uint64
	limited     atomic.Uint64
	evaluations atomic.Uint64
}

func apiJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(v); err != nil {
		log.Printf("api response write failed: %v", err)
	}
}

func apiFailure(w http.ResponseWriter, status int, msg string) {
	apiJSON(w, status, map[string]string{"error": msg})
}

func (s *apiServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/health" && r.Method == http.MethodGet {
		apiJSON(w, 200, map[string]any{"ok": true, "upstream_revision": upstreamRevision, "active": len(s.slots), "completed": s.completed.Load(), "limited": s.limited.Load(), "evaluations": s.evaluations.Load()})
		return
	}
	if r.URL.Path != "/sondaml/v1/predict" {
		apiFailure(w, 404, "unknown route")
		return
	}
	// nginx records this response header as items in its per-route usage metrics.
	w.Header().Set("X-SH6-Items", "0")
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", "POST")
		apiFailure(w, 405, "use POST")
		return
	}
	content, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || content != "application/json" {
		apiFailure(w, 415, "use application/json")
		return
	}
	select {
	case s.slots <- struct{}{}:
		defer func() { <-s.slots }()
	default:
		s.limited.Add(1)
		w.Header().Set("Retry-After", "1")
		apiFailure(w, 429, "service busy, retry later")
		return
	}
	start := time.Now()
	ctx, cancel := context.WithTimeout(r.Context(), requestTimeout)
	defer cancel()
	var req struct {
		Pairs []json.RawMessage `json:"pairs"`
	}
	if err := decodeStrict(http.MaxBytesReader(w, r.Body, maxInputBytes), &req); err != nil {
		var limit *http.MaxBytesError
		if errors.As(err, &limit) {
			apiFailure(w, 413, fmt.Sprintf("request exceeds %d KiB", maxInputBytes/1024))
		} else {
			apiFailure(w, 400, "invalid JSON request; expected an object with pairs")
		}
		return
	}
	if len(req.Pairs) == 0 {
		apiFailure(w, 400, "pairs must contain at least one pair")
		return
	}
	if len(req.Pairs) > maxPairs {
		apiFailure(w, 413, fmt.Sprintf("request exceeds %d pairs", maxPairs))
		return
	}
	out := apiOutput{Revision: upstreamRevision, Model: fmt.Sprintf("SondaML (format %d, weights %08x, ocean mask %08x)", s.model.FormatVersion(), propprior.EmbeddedWeightsCRC32, propprior.EmbeddedOceanMaskCRC32), Weather: make(map[string]*weatherRecord), Results: make([]apiResult, len(req.Pairs))}
	planned, calls, err := planPairs(req.Pairs, start.UTC(), &out)
	if err != nil {
		apiFailure(w, 413, err.Error())
		return
	}
	lookupStart := time.Now()
	needLive, hist := s.locate(ctx, calls, planned, &out)
	lookupTime := time.Since(lookupStart)
	weatherStart := time.Now()
	live, archived := s.weather(ctx, needLive, hist)
	weatherTime := time.Since(weatherStart)
	done := s.calculate(ctx, planned, &out, live, archived)
	w.Header().Set("X-SH6-Items", strconv.Itoa(done))
	s.evaluations.Add(uint64(done))
	if ctx.Err() != nil {
		apiFailure(w, 504, "request deadline or cancellation")
		return
	}
	s.completed.Add(1)
	apiJSON(w, 200, &out)
	log.Printf("api pairs=%d evaluations=%d calls=%d active=%d lookup_ms=%d weather_ms=%d total_ms=%d", len(planned), done, len(calls), len(s.slots), lookupTime.Milliseconds(), weatherTime.Milliseconds(), time.Since(start).Milliseconds())
}

func planPairs(rawPairs []json.RawMessage, now time.Time, out *apiOutput) ([]workPair, []string, error) {
	planned := make([]workPair, len(rawPairs))
	ids := map[string]int{}
	for i, raw := range rawPairs {
		p := &planned[i]
		err := decodeStrict(bytes.NewReader(raw), &p.apiPair)
		out.Results[i].ID = p.ID
		if p.ID != "" {
			ids[p.ID]++
		}
		if err != nil {
			out.Results[i].Error = "invalid pair fields"
			continue
		}
		// json.Unmarshal otherwise treats explicit nulls like absent fields. In
		// particular a malformed historical request must never become live.
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
			out.Results[i].Error = "pair must be a JSON object"
			continue
		}
		for _, v := range fields {
			if bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
				out.Results[i].Error = "omit optional fields instead of sending null"
				break
			}
		}
		if out.Results[i].Error != "" {
			continue
		}
		if err := p.prepare(now); err != nil {
			out.Results[i].Error = err.Error()
		}
	}
	dates := map[time.Time]bool{}
	required := 0
	uniqueCalls := map[string]bool{}
	for i, p := range planned {
		if p.ID != "" && ids[p.ID] > 1 {
			out.Results[i].Error = "duplicate id"
		}
		if out.Results[i].Error != "" {
			continue
		}
		required += p.hours * len(p.bands)
		if p.TXGrid == nil {
			uniqueCalls[p.TX] = true
		}
		if p.RXGrid == nil {
			uniqueCalls[p.RX] = true
		}
		if p.At != nil {
			for h := range p.hours {
				dates[p.start.Add(time.Duration(h)*time.Hour).Truncate(24*time.Hour)] = true
			}
		}
	}
	if required > maxEvaluations || len(dates) > maxSampleDates {
		return nil, nil, errors.New("limit is 1152 band-hour predictions and two requested historical UTC dates")
	}
	calls := make([]string, 0, len(uniqueCalls))
	for c := range uniqueCalls {
		calls = append(calls, c)
	}
	slices.Sort(calls)
	return planned, calls, nil
}

func (s *apiServer) locate(ctx context.Context, calls []string, planned []workPair, out *apiOutput) (bool, map[time.Time]bool) {
	var locations map[string]string
	var lookupErr error
	if len(calls) > 0 {
		locations, lookupErr = s.data.Lookup(ctx, calls)
		if lookupErr != nil {
			log.Printf("api lookup failed: %v", lookupErr)
		}
	}
	needLive := false
	hist := map[time.Time]bool{}
	resolve := func(call string, override *string) (*apiStation, error) {
		if override != nil {
			return station(call, *override, "override")
		}
		grid, known := locations[call]
		if !known && lookupErr != nil {
			return nil, errors.New("SH6 lookup unavailable")
		}
		if grid == "" {
			return nil, fmt.Errorf("%s: no SH6 location", call)
		}
		return station(call, grid, "sh6")
	}
	for i, p := range planned {
		result := &out.Results[i]
		if result.Error != "" {
			continue
		}
		tx, err := resolve(p.TX, p.TXGrid)
		if err != nil {
			result.Error = err.Error()
			continue
		}
		rx, err := resolve(p.RX, p.RXGrid)
		if err != nil {
			result.Error = err.Error()
			continue
		}
		result.TX, result.RX = tx, rx
		if p.At == nil {
			needLive = true
		} else {
			for h := range p.hours {
				hist[p.start.Add(time.Duration(h)*time.Hour).Truncate(30*time.Minute)] = true
			}
		}
	}
	return needLive, hist
}

func (s *apiServer) weather(ctx context.Context, needLive bool, hist map[time.Time]bool) (*weatherRecord, map[time.Time]*weatherRecord) {
	var live *weatherRecord
	var archived map[time.Time]*weatherRecord
	if needLive {
		var e error
		live, e = s.data.Live(ctx)
		if e != nil {
			live = nil
			log.Printf("api live weather failed: %v", e)
		}
	}
	if len(hist) > 0 {
		times := make([]time.Time, 0, len(hist))
		for t := range hist {
			times = append(times, t)
		}
		slices.SortFunc(times, func(a, b time.Time) int { return a.Compare(b) })
		var e error
		archived, e = s.data.Historical(ctx, times)
		if e != nil {
			log.Printf("api archive worker failed: %v", e)
		}
	}
	return live, archived
}

func (s *apiServer) calculate(ctx context.Context, planned []workPair, out *apiOutput, live *weatherRecord, archived map[time.Time]*weatherRecord) int {
	refs := map[*weatherRecord]string{}
	done := 0
	for i, p := range planned {
		result := &out.Results[i]
		if result.Error != "" {
			continue
		}
		at := p.start
		if p.At == nil {
			if live == nil {
				result.Error = "live weather service unavailable"
				continue
			}
			at = live.Snapshot.EvaluatedAtUTC.UTC()
			if p.hours > 1 {
				at = at.Truncate(time.Hour)
			}
		}
		for h := range p.hours {
			if ctx.Err() != nil {
				result.Error = "request deadline or cancellation"
				break
			}
			t := at.Add(time.Duration(h) * time.Hour)
			weather := live
			if p.At != nil {
				weather = archived[t.Truncate(30*time.Minute)]
			}
			if weather == nil {
				result.Error = "historical weather service unavailable"
				break
			}
			id := refs[weather]
			if id == "" {
				id = "w" + strconv.Itoa(len(refs)+1)
				refs[weather] = id
				out.Weather[id] = weather
			}
			for _, b := range p.bands {
				pred, err := s.model.Predict(propprior.PathRequest{TXLat: result.TX.Lat, TXLon: result.TX.Lon, RXLat: result.RX.Lat, RXLon: result.RX.Lon, FreqMHz: b.MHz, Time: t, SpaceWeatherFeatures: weather.Snapshot.Features})
				if err != nil {
					result.Error = "model could not calculate this path"
					break
				}
				assessment, err := modeAssessmentFor(p.Mode, pred)
				if err != nil {
					result.Error = err.Error()
					break
				}
				khz := b.MHz * 1000
				if p.KHz != nil {
					khz = *p.KHz
				}
				result.Predictions = append(result.Predictions, apiPrediction{Time: t, Band: b.Name, FrequencyKHz: khz, FrequencyMHz: b.MHz, WeatherID: id, LPEvaluated: pred.LPEvaluated, SnrSP: pred.SnrSP, SigmaSP: pred.SigmaSP, SnrLP: pred.SnrLP, SigmaLP: pred.SigmaLP, SnrTotal: pred.SnrTotal, SigmaTotal: pred.SigmaTotal, WeightLP: pred.WeightLP, Mode: assessment})
				done++
			}
			if result.Error != "" {
				break
			}
		}
		if result.Error != "" {
			result.Predictions = nil
		}
	}
	return done
}

func runAPI() error {
	address := os.Getenv("SONDAML_LISTEN")
	if address == "" {
		address = "127.0.0.1:8098"
	}
	host, _, err := net.SplitHostPort(address)
	if err != nil || !net.ParseIP(host).IsLoopback() {
		return errors.New("SONDAML_LISTEN must be a loopback IP and port")
	}
	model, err := propprior.LoadEmbedded()
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	backend, closeData, err := newAPIBackend(ctx)
	if err != nil {
		return err
	}
	defer closeData()
	server := &http.Server{Addr: address, Handler: &apiServer{model: model, data: backend, slots: make(chan struct{}, maxActiveRequests)}, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: requestTimeout + 15*time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16 << 10, BaseContext: func(net.Listener) context.Context { return ctx }}
	ended := make(chan error, 1)
	go func() { ended <- server.ListenAndServe() }()
	select {
	case err := <-ended:
		return err
	case <-ctx.Done():
		shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := server.Shutdown(shutdown); err != nil {
			_ = server.Close()
			return err
		}
		return nil
	}
}
