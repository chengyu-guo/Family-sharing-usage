package scanner

import (
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

// Mirror of server/app/pricing.py: relative list prices per model, the starting point for turning tokens
// into quota cost. The server measures each model's real cost from `agy /usage` pool drops and sends the
// correction factors back (SetModelFactors), so this table only has to be roughly right.

// Price is USD per 1M tokens. Thinking tokens bill as output.
type Price struct{ Input, CacheRead, Output float64 }

type priceEntry struct {
	pattern string
	since   string // UTC date the price applies from
	price   Price
}

// Longest matching pattern wins; among its entries the latest one not after the usage time applies.
var priceTable = []priceEntry{
	{"opus", "2026-01-01", Price{4.00, 0.20, 20.00}},
	{"sonnet", "2026-01-01", Price{2.00, 0.10, 10.00}},
	{"haiku", "2026-01-01", Price{1.00, 0.10, 5.00}},
	{"gpt", "2026-01-01", Price{1.25, 0.125, 10.00}},
	{"neon", "2026-01-01", Price{3.00, 0.15, 15.00}},
	{"carbon", "2026-01-01", Price{2.00, 0.10, 10.00}},
	{"carbon", "2026-12-01", Price{4.00, 0.20, 20.00}},
	{"hydrogen", "2026-01-01", Price{1.50, 0.075, 7.50}},
	{"flash", "2026-01-01", Price{0.30, 0.03, 2.50}},
	{"gemini 3.1 pro", "2026-01-01", Price{2.00, 0.20, 12.00}},
}

// One effective token = one new input token of the pool's reference model (Neon / Sonnet).
var poolReference = map[string]Price{
	"gemini":     {3.00, 0.15, 15.00},
	"claude_gpt": {2.00, 0.10, 10.00},
	"other":      {1.00, 0.10, 5.00},
}

type compiledPrice struct {
	pattern string
	since   time.Time
	price   Price
}

var compiledPrices = func() []compiledPrice {
	out := make([]compiledPrice, 0, len(priceTable))
	for _, e := range priceTable {
		t, err := time.Parse("2006-01-02", e.since)
		if err != nil {
			panic("bad price date " + e.since)
		}
		out = append(out, compiledPrice{e.pattern, t, e.price})
	}
	sort.SliceStable(out, func(i, j int) bool {
		if len(out[i].pattern) != len(out[j].pattern) {
			return len(out[i].pattern) > len(out[j].pattern)
		}
		return out[i].since.Before(out[j].since)
	})
	return out
}()

var levelSuffix = regexp.MustCompile(`(?i)\s*\((?:minimal|low|medium|high|xhigh|max)\)\s*$`)

// PriceFamily drops the thinking-level suffix: "Gemini 4 Neon (High)" -> "Gemini 4 Neon".
// Same rule as the server's model_family, so factors from the server match by name.
func PriceFamily(model string) string {
	return levelSuffix.ReplaceAllString(strings.TrimSpace(model), "")
}

func normModel(model string) string {
	m := strings.ToLower(PriceFamily(model))
	return strings.Join(strings.FieldsFunc(m, func(r rune) bool { return r == '-' || r == '_' || r == ' ' }), " ")
}

func poolRef(pool string) Price {
	if p, ok := poolReference[pool]; ok {
		return p
	}
	return poolReference["other"]
}

// PriceFor returns the list price for a model at a time; unknown models get the pool reference.
func PriceFor(model, pool string, at time.Time) (Price, bool) {
	m := normModel(model)
	if m != "" {
		best := ""
		var chosen, first *Price
		for i := range compiledPrices {
			e := &compiledPrices[i]
			if best != "" && len(e.pattern) < len(best) {
				break
			}
			if !strings.Contains(m, e.pattern) {
				continue
			}
			best = e.pattern
			if first == nil {
				first = &e.price
			}
			if at.IsZero() || !e.since.After(at) {
				chosen = &e.price
			}
		}
		if best != "" {
			if chosen == nil {
				chosen = first
			}
			return *chosen, true
		}
	}
	return poolRef(pool), false
}

// ListEffective is cost-weighted tokens at list price, in the pool reference model's new-input tokens.
func ListEffective(model, pool string, prompt, output, cached, thought int64, at time.Time) float64 {
	p, _ := PriceFor(model, pool, at)
	cost := float64(prompt)*p.Input + float64(cached)*p.CacheRead + float64(output+thought)*p.Output
	return cost / poolRef(pool).Input
}

var (
	factorsMu    sync.RWMutex
	modelFactors map[string]map[string]float64 // pool -> model family -> measured factor
)

// SetModelFactors installs the server's measured per-model factors (pool -> family -> factor).
func SetModelFactors(f map[string]map[string]float64) {
	factorsMu.Lock()
	modelFactors = f
	factorsMu.Unlock()
}

// ModelFactor is the server-measured cost correction for a model (1 until the server has measured it).
func ModelFactor(pool, model string) float64 {
	factorsMu.RLock()
	defer factorsMu.RUnlock()
	if f, ok := modelFactors[pool][PriceFamily(model)]; ok && f > 0 {
		return f
	}
	return 1
}

// EffectiveFor is list-price effective tokens times the server's measured factor for the model.
func EffectiveFor(model, pool string, prompt, output, cached, thought int64, at time.Time) float64 {
	return ListEffective(model, pool, prompt, output, cached, thought, at) * ModelFactor(pool, model)
}
