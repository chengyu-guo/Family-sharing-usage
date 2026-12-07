package scanner

import (
	"math"
	"testing"
	"time"
)

func TestPriceForLongestMatchAndDates(t *testing.T) {
	now := time.Date(2026, 12, 6, 12, 0, 0, 0, time.UTC)
	if got := PriceFamily("Gemini 4 Neon (XHigh)"); got != "Gemini 4 Neon" {
		t.Fatalf("family = %q", got)
	}
	if got := PriceFamily("Gemini Pro Orchestrator (Neon)"); got != "Gemini Pro Orchestrator (Neon)" {
		t.Fatalf("non-level suffix stripped: %q", got)
	}
	if p, ok := PriceFor("gemini-4-hydrogen", "gemini", now); !ok || p.Input != 1.5 {
		t.Fatalf("hydrogen = %+v %v", p, ok)
	}
	if p, _ := PriceFor("Gemini 4 Carbon (High)", "gemini", now.AddDate(0, 0, -10)); p.Input != 2 {
		t.Fatalf("carbon before change = %+v", p)
	}
	if p, _ := PriceFor("Gemini 4 Carbon (High)", "gemini", now); p.Input != 4 {
		t.Fatalf("carbon after change = %+v", p)
	}
	if p, ok := PriceFor("Mystery 9", "claude_gpt", now); ok || p.Input != 2 {
		t.Fatalf("unknown = %+v %v", p, ok)
	}
	if e := ListEffective("Claude Opus 5.5 (High)", "claude_gpt", 1000, 0, 0, 0, now); e != 2000 {
		t.Fatalf("opus effective = %v", e)
	}
}

func TestModelFactorsApply(t *testing.T) {
	defer SetModelFactors(nil)
	now := time.Now()
	base := EffectiveFor("Gemini 4 Hydrogen (High)", "gemini", 1000, 0, 0, 0, now)
	if math.Abs(base-500) > 1e-9 {
		t.Fatalf("hydrogen list effective = %v", base)
	}
	SetModelFactors(map[string]map[string]float64{"gemini": {"Gemini 4 Hydrogen": 2}})
	if got := EffectiveFor("Gemini 4 Hydrogen (XHigh)", "gemini", 1000, 0, 0, 0, now); math.Abs(got-1000) > 1e-9 {
		t.Fatalf("with factor = %v", got)
	}
	if got := ModelFactor("claude_gpt", "Gemini 4 Hydrogen"); got != 1 {
		t.Fatalf("factor leaked across pools: %v", got)
	}
}
