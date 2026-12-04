// Feed GoCluster's own weather store in observation availability order. Separate
// requests own independent stores so a file can visit dates in any order.
package main

import (
	"errors"
	"fmt"
	"sort"
	"time"

	"dxcluster/internal/propprior"
)

type observation struct {
	Kind    string    `json:"kind"`
	Bin     time.Time `json:"bin"`
	Value   *float64  `json:"value"`
	Source  string    `json:"source"`
	Minutes int       `json:"minutes,omitempty"`
}

type archiveStream struct {
	name   string
	step   time.Duration
	window int
	record func(*propprior.SpaceWeatherStore, time.Time, float64, string) bool
}

// Windows match the upstream feature definitions. Comparing against actual
// observation bins also detects a hole in the middle of an apparently fresh feed.
var streams = map[string]archiveStream{
	"sfi":   {"SFI", 24 * time.Hour, 3, (*propprior.SpaceWeatherStore).RecordSFI},
	"hp":    {"Hp30", 30 * time.Minute, 48, (*propprior.SpaceWeatherStore).RecordHp30},
	"bz":    {"Bz", time.Hour, 3, (*propprior.SpaceWeatherStore).RecordBzGSM},
	"speed": {"Vsw", time.Hour, 3, (*propprior.SpaceWeatherStore).RecordVsw},
	"dst":   {"Dst", time.Hour, 24, (*propprior.SpaceWeatherStore).RecordDst},
}

func (o observation) eligibleAt() time.Time { return o.Bin.Add(streams[o.Kind].step) }

type archiveReplay struct {
	store    *propprior.SpaceWeatherStore
	pending  []observation
	observed map[string]map[int64]observation
	sources  map[string]string
}

func newArchiveReplay(obs []observation, sources map[string]string) (*archiveReplay, error) {
	if len(obs) > 4096 {
		return nil, errors.New("too many archive observations")
	}
	for _, o := range obs {
		stream, ok := streams[o.Kind]
		if o.Minutes < 0 || o.Minutes > 60 || (o.Minutes != 0 && o.Kind != "bz" && o.Kind != "speed") {
			return nil, fmt.Errorf("invalid minute coverage for %q", o.Kind)
		}
		if !ok || o.Bin.IsZero() || !o.Bin.Equal(o.Bin.Truncate(stream.step)) || o.Value == nil {
			return nil, fmt.Errorf("invalid archive observation for %q", o.Kind)
		}
	}
	sort.SliceStable(obs, func(i, j int) bool { return obs[i].eligibleAt().Before(obs[j].eligibleAt()) })
	seen := make(map[string]map[int64]observation, len(streams))
	for kind := range streams {
		seen[kind] = map[int64]observation{}
	}
	return &archiveReplay{store: propprior.NewSpaceWeatherStore(), pending: obs, observed: seen, sources: sources}, nil
}

// evaluate is called sequentially at the selected time and then once per hour.
func (r *archiveReplay) evaluate(at time.Time) *weatherRecord {
	for len(r.pending) > 0 && !r.pending[0].eligibleAt().After(at) {
		o := r.pending[0]
		if streams[o.Kind].record(r.store, o.Bin, *o.Value, o.Source) {
			r.observed[o.Kind][o.Bin.Unix()] = o
		}
		r.pending = r.pending[1:]
	}
	missing := map[string]int{}
	coverage := make(map[string]windowCoverage, len(streams))
	for kind, stream := range streams {
		w := coverageAt(r.observed[kind], stream, at)
		coverage[stream.name] = w
		if n := w.ExpectedBins - w.ObservedBins; n > 0 {
			missing[stream.name] = n
		}
	}
	weather := weatherFor("historical", r.store.Evaluate(at), missing, r.sources)
	weather.ArchiveCoverage = coverage
	return weather
}

type partialHour struct {
	Bin     time.Time `json:"bin_utc"`
	Minutes int       `json:"minutes"`
}

type windowCoverage struct {
	ExpectedBins int           `json:"expected_bins"`
	ObservedBins int           `json:"observed_bins"`
	Providers    []string      `json:"providers"`
	PartialHours []partialHour `json:"partial_hours,omitempty"`
}

func coverageAt(observations map[int64]observation, s archiveStream, at time.Time) windowCoverage {
	end := at.Truncate(s.step)
	first := end.Add(-time.Duration(s.window) * s.step)
	w := windowCoverage{ExpectedBins: s.window, Providers: []string{}}
	providers := map[string]bool{}
	addSource := func(o observation) {
		if o.Source != "" && !providers[o.Source] {
			providers[o.Source] = true
			w.Providers = append(w.Providers, o.Source)
		}
		if o.Minutes > 0 && o.Minutes < 60 {
			w.PartialHours = append(w.PartialHours, partialHour{o.Bin.UTC(), o.Minutes})
		}
	}
	// When the leading feature bin is absent, gap fill can use the nearest
	// preceding observation. Retain its origin even when no bin in the window
	// had a measurement from that source.
	if _, ok := observations[first.Unix()]; !ok {
		var seed observation
		for _, o := range observations {
			if o.Bin.Before(first) && (seed.Bin.IsZero() || o.Bin.After(seed.Bin)) {
				seed = o
			}
		}
		if !seed.Bin.IsZero() {
			addSource(seed)
		}
	}
	for bin := first; bin.Before(end); bin = bin.Add(s.step) {
		if o, ok := observations[bin.Unix()]; ok {
			w.ObservedBins++
			addSource(o)
		}
	}
	return w
}
