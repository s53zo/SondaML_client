package main

import (
	"math"
	"testing"

	"dxcluster/internal/propprior"
)

func TestModeAssessmentUsesQuietFloorAndPreservesRawPrediction(t *testing.T) {
	// Centre this case at the configured floor; one sigma on either side has
	// a known standard normal probability independent of the pinned offsets.
	c := modeCalibrations["CW"]
	for _, tc := range []struct{ delta, probability float64 }{
		{0, 0.5}, {-4, 0.15865525393145707}, {4, 0.8413447460685429},
	} {
		raw := c.thresholdDB - c.offsetDB + tc.delta
		p := propprior.Prediction{SnrTotal: raw, SigmaTotal: 4}
		a, err := modeAssessmentFor(" cw ", p)
		if err != nil || a.Mode != "CW" || a.OffsetDB != c.offsetDB || a.AdjustedSNRDB != raw+c.offsetDB ||
			a.ThresholdDB != c.thresholdDB || math.Abs(a.Probability-tc.probability) > 1e-14 || p.SnrTotal != raw {
			t.Fatalf("raw %g: result %+v, error %v", raw, a, err)
		}
	}
	for _, name := range []string{" cw ", "FT4", "FT8", "RTTY", "PSK", "USB", "LSB"} {
		if got, err := normalizedMode(name); got == "" || err != nil {
			t.Fatalf("unexpected unsupported upstream mode %q, err=%v", name, err)
		}
	}
	if a, err := modeAssessmentFor("unknown", propprior.Prediction{}); a != nil || err == nil {
		t.Fatalf("expected error for unsupported mode, got %+v, %v", a, err)
	}
	if a, err := modeAssessmentFor("", propprior.Prediction{}); a != nil || err != nil {
		t.Fatalf("expected no assessment for omitted mode, got %+v, %v", a, err)
	}
}

func TestExactFrequencyBoundaries(t *testing.T) {
	for _, tc := range []struct {
		khz  float64
		band string
	}{
		{1800, ""}, {3499.999, ""}, {3500, "80m"}, {4000, "80m"}, {4000.001, ""},
		{5260, "60m"}, {5405, "60m"}, {7055.125, "40m"}, {10100, "30m"}, {14175, "20m"},
		{18100, "17m"}, {21200, "15m"}, {24910, "12m"}, {28000, "10m"},
		{29700, "10m"}, {29700.1, ""}, {50000, ""}, {math.NaN(), ""}, {math.Inf(1), ""},
	} {
		if got, ok := bandForFrequencyKHz(tc.khz); got != tc.band || ok != (tc.band != "") {
			t.Fatalf("frequency %g kHz: got %q, %v; want %q", tc.khz, got, ok, tc.band)
		}
	}
}
