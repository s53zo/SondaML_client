package main

import (
	"fmt"
	"strings"

	"dxcluster/internal/propprior"
	bandcatalog "dxcluster/sondamlclient/bandcatalog"
)

// prepare_adapter compiles the upstream YAML offsets and unlikely floors into
// the same executable as the pinned weights. These are quiet-receiver scores.
type modeCalibration struct {
	offsetDB    float64
	thresholdDB float64
}

type modeAssessment struct {
	Mode          string  `json:"mode"`
	OffsetDB      float64 `json:"offset_db"`
	AdjustedSNRDB float64 `json:"adjusted_snr_db"`
	ThresholdDB   float64 `json:"threshold_db"`
	Probability   float64 `json:"probability"`
}

func normalizedMode(mode string) (string, error) {
	name := strings.ToUpper(strings.TrimSpace(mode))
	if name != "" {
		if _, ok := modeCalibrations[name]; !ok {
			return "", fmt.Errorf("unsupported mode %q", mode)
		}
	}
	return name, nil
}

func modeAssessmentFor(mode string, p propprior.Prediction) (*modeAssessment, error) {
	name, err := normalizedMode(mode)
	if err != nil || name == "" {
		return nil, err
	}
	c := modeCalibrations[name]
	p.SnrTotal += c.offsetDB
	return &modeAssessment{
		Mode: name, OffsetDB: c.offsetDB, AdjustedSNRDB: p.SnrTotal,
		ThresholdDB: c.thresholdDB, Probability: p.Rel(c.thresholdDB),
	}, nil
}

// The engine supports nine bands out of the larger upstream physical catalogue.
func bandForFrequencyKHz(khz float64) (string, bool) {
	for _, b := range shippedBands() {
		if bandcatalog.BandContainsFrequency(b.Name, khz) {
			return b.Name, true
		}
	}
	return "", false
}
