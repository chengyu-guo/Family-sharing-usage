package scanner

import (
	"sort"
	"strings"
)

// CompactObservation is where agy automatically compacted conversations of one model family.
type CompactObservation struct {
	Tokens int64 `json:"tokens"` // median context size that triggered compaction
	Count  int   `json:"count"`
}

// minCompactObservations is how many automatic compactions must be seen before trusting the point.
const minCompactObservations = 3

// ModelFamily drops the effort suffix so High/XHigh variants share one compaction point.
func ModelFamily(model string) string {
	if i := strings.Index(model, " ("); i > 0 {
		return model[:i]
	}
	return model
}

// ObservedCompactAt estimates each family's automatic-compaction point from local history.
// Manual /compact runs happen at arbitrary sizes, so only the upper cluster (>= 70% of the
// largest trigger seen) counts; its median is the threshold.
func ObservedCompactAt(sessions []SessionUsage) map[string]CompactObservation {
	byFamily := map[string][]int64{}
	for _, s := range sessions {
		for model, ins := range s.CompactionInputs {
			f := ModelFamily(model)
			byFamily[f] = append(byFamily[f], ins...)
		}
	}
	out := map[string]CompactObservation{}
	for f, ins := range byFamily {
		sort.Slice(ins, func(i, j int) bool { return ins[i] < ins[j] })
		cut := ins[len(ins)-1] * 7 / 10
		var upper []int64
		for _, v := range ins {
			if v >= cut {
				upper = append(upper, v)
			}
		}
		if len(upper) < minCompactObservations {
			continue
		}
		out[f] = CompactObservation{Tokens: upper[len(upper)/2], Count: len(upper)}
	}
	return out
}
