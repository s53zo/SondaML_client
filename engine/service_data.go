package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"dxcluster/internal/propprior"
	"dxcluster/internal/propprior/feed"
)

type gridCacheEntry struct {
	grid  string
	until time.Time
}

type archiveDay struct {
	Observations []observation     `json:"observations"`
	Sources      map[string]string `json:"sources"`
}

type cachedArchive struct {
	day   *archiveDay
	until time.Time
}

type dayFetch struct {
	retry  bool // Owner canceled; another request can retry under its own deadline.
	done   chan struct{}
	result *archiveDay
	err    error
}

type serviceData struct {
	store    *propprior.SpaceWeatherStore
	ready    <-chan struct{}
	http     *http.Client
	sh6URL   string
	loadDay  func(context.Context, time.Time) (*archiveDay, error)
	mu       sync.Mutex
	grids    map[string]gridCacheEntry
	days     map[time.Time]cachedArchive
	fetching map[time.Time]*dayFetch
}

func newAPIBackend(ctx context.Context) (apiBackend, func(), error) {
	sh6 := os.Getenv("SONDAML_SH6_URL")
	if sh6 == "" {
		sh6 = "http://127.0.0.1:8096/sh6/lookup"
	}
	if !validSH6URL(sh6) {
		return nil, nil, errors.New("SONDAML_SH6_URL must use HTTP on a numeric loopback address")
	}
	script := os.Getenv("SONDAML_ARCHIVE_SCRIPT")
	if script == "" {
		script = filepath.Join("client", "api_archive.py")
	}
	script, err := filepath.Abs(script)
	if err != nil {
		return nil, nil, err
	}
	if st, err := os.Stat(script); err != nil || !st.Mode().IsRegular() {
		return nil, nil, fmt.Errorf("archive script must be a readable regular file: %s", script)
	}
	python := os.Getenv("SONDAML_PYTHON")
	if python == "" {
		python = "python3"
	}
	python, err = exec.LookPath(python)
	if err != nil {
		return nil, nil, err
	}
	store := propprior.NewSpaceWeatherStore()
	cfg := feed.DefaultConfig()
	cfg.Enabled = true
	poll, err := feed.NewPoller(cfg, store, nil)
	if err != nil {
		return nil, nil, err
	}
	life, cancel := context.WithCancel(ctx)
	ready := make(chan struct{})
	poll.Start(life)
	go func() {
		defer close(ready)
		wait, stop := context.WithTimeout(life, 8*time.Second)
		defer stop()
		waitForFirstFetch(wait, poll.Health)
	}()
	client := &http.Client{Timeout: 5 * time.Second,
		Transport:     &http.Transport{MaxIdleConnsPerHost: 2, IdleConnTimeout: 90 * time.Second},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	data := &serviceData{http: client, sh6URL: sh6, store: store, ready: ready,
		grids: make(map[string]gridCacheEntry), days: make(map[time.Time]cachedArchive), fetching: make(map[time.Time]*dayFetch),
		loadDay: func(ctx context.Context, d time.Time) (*archiveDay, error) {
			return readArchiveDay(ctx, python, script, d)
		}}
	return data, func() { cancel(); poll.Stop(); <-ready; client.CloseIdleConnections() }, nil
}

func validSH6URL(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "http" || u.User != nil || u.Fragment != "" || u.RawQuery != "" {
		return false
	}
	ip, err := netip.ParseAddr(u.Hostname())
	return err == nil && ip.IsLoopback()
}

func (d *serviceData) Live(ctx context.Context) (*weatherRecord, error) {
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-d.ready:
	}
	return weatherFor("live", d.store.Evaluate(time.Now().UTC()), nil, nil), nil
}

func (d *serviceData) Lookup(ctx context.Context, calls []string) (map[string]string, error) {
	if len(calls) > 2*maxPairs {
		return nil, errors.New("too many station lookups")
	}
	result := make(map[string]string, len(calls))
	wanted := make(map[string]bool, len(calls))
	now := time.Now()
	d.mu.Lock()
	for _, call := range calls {
		if entry, ok := d.grids[call]; ok && now.Before(entry.until) {
			result[call] = entry.grid
		} else {
			wanted[call] = true
		}
	}
	d.mu.Unlock()
	if len(wanted) == 0 {
		return result, nil
	}
	batch := make([]string, 0, len(wanted))
	for call := range wanted {
		batch = append(batch, call)
	}
	sort.Strings(batch)
	body, err := json.Marshal(map[string][]string{"calls": batch})
	if err != nil {
		return result, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, d.sh6URL, bytes.NewReader(body))
	if err != nil {
		return result, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := d.http.Do(req)
	if err != nil {
		return result, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return result, fmt.Errorf("SH6 HTTP %d", resp.StatusCode)
	}
	const maxBytes = 256 << 10 // Allow an all-hit SH6 reply for both endpoints of 1,000 pairs.
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		return result, err
	}
	var reply struct {
		Rows    [][]string `json:"rows"`
		Missing []string   `json:"missing"`
	}
	if len(raw) > maxBytes || json.Unmarshal(raw, &reply) != nil {
		return result, errors.New("invalid SH6 reply")
	}
	answers := make(map[string]string, len(wanted))
	for _, row := range reply.Rows {
		if len(row) != 2 || !wanted[row[0]] || row[1] == "" || len(row[1]) > 32 {
			return result, errors.New("unexpected SH6 result")
		}
		answers[row[0]] = strings.ToUpper(row[1])
		delete(wanted, row[0])
	}
	for _, call := range reply.Missing {
		if !wanted[call] {
			return result, errors.New("unexpected SH6 missing call")
		}
		answers[call] = ""
		delete(wanted, call)
	}
	if len(wanted) != 0 {
		return result, errors.New("SH6 omitted station results")
	}
	d.mu.Lock()
	// Emptying the bounded short-lived cache releases superseded lookups. A
	// concurrent or expired miss can always be resolved from the SH6 service.
	if len(d.grids)+len(answers) > 8192 {
		clear(d.grids)
	}
	for call, g := range answers {
		d.grids[call] = gridCacheEntry{g, now.Add(5 * time.Minute)}
		result[call] = g
	}
	d.mu.Unlock()
	return result, nil
}

// readArchiveDay's stdout is trusted local adapter data, still bounded before
// decoding. Its single process owns all networking threads and dies on cancel.
func readArchiveDay(ctx context.Context, python, script string, day time.Time) (*archiveDay, error) {
	run, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	cmd := exec.CommandContext(run, python, "-B", script, day.Format(time.DateOnly))
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err = cmd.Start(); err != nil {
		return nil, err
	}
	const maxBytes = 512 << 10
	raw, readErr := io.ReadAll(io.LimitReader(out, maxBytes+1))
	if readErr != nil || len(raw) > maxBytes {
		cancel()
	}
	err = cmd.Wait()
	if readErr != nil {
		return nil, readErr
	}
	if len(raw) > maxBytes {
		return nil, errors.New("archive worker exceeded output limit")
	}
	if err != nil {
		return nil, fmt.Errorf("archive worker failed: %w", err)
	}
	var a archiveDay
	if err = json.Unmarshal(raw, &a); err != nil {
		return nil, fmt.Errorf("archive worker response: %w", err)
	}
	if len(a.Sources) != len(streams) || a.Observations == nil || len(a.Observations) > 4096 {
		return nil, errors.New("invalid archive payload")
	}
	for k := range streams {
		if a.Sources[k] == "" {
			return nil, errors.New("missing archive provenance")
		}
	}
	if _, err := newArchiveReplay(a.Observations, a.Sources); err != nil {
		return nil, err
	}
	return &a, nil
}

func (d *serviceData) archive(ctx context.Context, day time.Time) (*archiveDay, error) {
	var pending *dayFetch
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		d.mu.Lock()
		if entry, ok := d.days[day]; ok && time.Now().Before(entry.until) {
			d.mu.Unlock()
			return entry.day, nil
		}
		if pending = d.fetching[day]; pending == nil {
			pending = &dayFetch{done: make(chan struct{})}
			d.fetching[day] = pending
			d.mu.Unlock()
			break
		}
		d.mu.Unlock()
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-pending.done:
			if !pending.retry {
				return pending.result, pending.err
			}
		}
	}
	a, err := d.loadDay(ctx, day)
	d.mu.Lock()
	defer d.mu.Unlock()
	pending.result, pending.err = a, err
	pending.retry = err != nil && ctx.Err() != nil
	delete(d.fetching, day)
	if err == nil {
		if len(d.days) >= 8 {
			var oldest time.Time
			for k, entry := range d.days {
				if oldest.IsZero() || entry.until.Before(d.days[oldest].until) {
					oldest = k
				}
			}
			delete(d.days, oldest)
		}
		d.days[day] = cachedArchive{a, time.Now().Add(5 * time.Minute)}
	}
	close(pending.done)
	return a, err
}

// Historical sorts before replay. Each distinct UTC day has its own small
// lookback neighborhood, even when the two requested days are years apart.
func (d *serviceData) Historical(ctx context.Context, times []time.Time) (map[time.Time]*weatherRecord, error) {
	out := make(map[time.Time]*weatherRecord, len(times))
	times = append([]time.Time(nil), times...)
	sort.Slice(times, func(i, j int) bool { return times[i].Before(times[j]) })
	var days []time.Time
	for _, at := range times {
		day := at.UTC().Truncate(24 * time.Hour)
		if len(days) == 0 || day != days[len(days)-1] {
			days = append(days, day)
		}
	}
	if len(days) > 2 {
		return nil, errors.New("too many archive dates")
	}
	var failures error
	for _, day := range days {
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		a, err := d.archive(ctx, day)
		if err != nil {
			failures = errors.Join(failures, fmt.Errorf("archive %s: %w", day.Format(time.DateOnly), err))
			continue
		}
		// newArchiveReplay sorts its input. Every request owns a private slice.
		replay, err := newArchiveReplay(append([]observation(nil), a.Observations...), a.Sources)
		if err != nil {
			failures = errors.Join(failures, err)
			continue
		}
		for _, at := range times {
			at = at.UTC()
			if at.Truncate(24*time.Hour) == day && out[at] == nil {
				out[at] = replay.evaluate(at)
			}
		}
	}
	return out, failures
}
