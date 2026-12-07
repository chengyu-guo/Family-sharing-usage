package scanner

import (
	"math"
	"testing"
)

func TestSummariseLiveContextSpeedTTFT(t *testing.T) {
	models := map[int]string{1525: "Gemini 4 Hydrogen (High)"}
	steps := []rawStepUsage{
		// no timing: counted for totals, ignored for speed
		{modelEnum: 1525, prompt: 1000, cached: 0, output: 100, tsUnix: 1796500000},
		{modelEnum: 1525, prompt: 200, cached: 9000, output: 300, tsUnix: 1796500010,
			startTS: 1796500010.0, firstTokTS: 1796500012.0, doneTS: 1796500013.0}, // 300 tok/s, ttft 2s
		{modelEnum: 1525, prompt: 100, cached: 9400, output: 100, tsUnix: 1796500020,
			startTS: 1796500020.0, firstTokTS: 1796500024.0, doneTS: 1796500025.0}, // 100 tok/s, ttft 4s
	}
	ls := summariseLive(steps, models, "cli", "s1")
	if ls.Model != "Gemini 4 Hydrogen (High)" || ls.PoolGroup != "gemini" {
		t.Fatalf("model/pool = %q/%q", ls.Model, ls.PoolGroup)
	}
	if ls.ContextTokens != 100+9400+100 {
		t.Fatalf("context = %d", ls.ContextTokens)
	}
	if ls.PeakContext != 9600 {
		t.Fatalf("peak = %d", ls.PeakContext)
	}
	if math.Abs(ls.OutputRate-200) > 0.01 { // (300+100)/(1+1)
		t.Fatalf("rate = %v", ls.OutputRate)
	}
	if ls.TTFTSec != 4 { // median of [2,4] picks upper middle
		t.Fatalf("ttft = %v", ls.TTFTSec)
	}
	if len(ls.RecentRates) != 2 || ls.RecentRates[0] != 300 {
		t.Fatalf("recent = %v", ls.RecentRates)
	}
	wantHit := float64(18400) / float64(18400+1300)
	if math.Abs(ls.SessionCacheHit-wantHit) > 1e-9 || ls.SessionSteps != 3 {
		t.Fatalf("hit = %v steps = %d", ls.SessionCacheHit, ls.SessionSteps)
	}
}

func TestContextLimitFor(t *testing.T) {
	if l, src, _ := ContextLimitFor("Gemini 4 Hydrogen (High)", nil, nil); l != 524_288 || src != LimitDefault {
		t.Fatalf("default gemini 4 = %d %s", l, src)
	}
	if l, _, _ := ContextLimitFor("Gemini 3.5 Flash (High)", nil, nil); l != 1_048_576 {
		t.Fatalf("default flash = %d", l)
	}
	obs := map[string]CompactObservation{"Gemini 4 Hydrogen": {Tokens: 516_000, Count: 7}}
	if l, src, n := ContextLimitFor("Gemini 4 Hydrogen (XHigh)", nil, obs); l != 516_000 || src != LimitObserved || n != 7 {
		t.Fatalf("observed = %d %s %d", l, src, n)
	}
	ov := map[string]int64{"gemini": 600_000, "Hydrogen": 512_000, "sonnet": 200_000}
	if l, src, _ := ContextLimitFor("Gemini 4 Hydrogen (High)", ov, obs); l != 512_000 || src != LimitConfig {
		t.Fatalf("longest config match should win, got %d %s", l, src)
	}
	if l, _, _ := ContextLimitFor("Claude Sonnet 5.5 (Medium)", ov, nil); l != 200_000 {
		t.Fatalf("sonnet = %d", l)
	}
	if l, src, _ := ContextLimitFor("Claude Opus 5.5 (High)", ov, nil); l != 1_000_000 || src != LimitDefault {
		t.Fatalf("opus default = %d %s", l, src)
	}
}

func TestSummariseLiveSkipsAuxAndCountsCompaction(t *testing.T) {
	models := map[int]string{1535: "Gemini 4 Neon (XHigh)", 1132: "Gemini 3.5 Flash (High)"}
	steps := []rawStepUsage{
		{modelEnum: 1132, prompt: 16000, output: 200, stepType: StepTypeAuxGeneration, tsUnix: 100}, // title
		{modelEnum: 1535, prompt: 1000, cached: 480000, output: 2000, stepType: 15, tsUnix: 200},
		{modelEnum: 1535, prompt: 3000, cached: 510000, output: 6000, stepType: StepTypeAuxGeneration, tsUnix: 300}, // compaction
	}
	ls := summariseLive(steps, models, "cli", "s")
	if ls.Model != "Gemini 4 Neon (XHigh)" {
		t.Fatalf("model should come from the conversation request, got %q", ls.Model)
	}
	if ls.Compactions != 1 || ls.CompactedFrom != 513000 || !ls.PendingCompact {
		t.Fatalf("compaction = %d from %d pending %v", ls.Compactions, ls.CompactedFrom, ls.PendingCompact)
	}
	if ls.ContextTokens != 6000 {
		t.Fatalf("pending compaction should show the summary size, got %d", ls.ContextTokens)
	}
	if ls.PeakContext != 483000 {
		t.Fatalf("peak should ignore side calls, got %d", ls.PeakContext)
	}
	steps = append(steps, rawStepUsage{modelEnum: 1535, prompt: 15000, cached: 5000, output: 500, stepType: 15, tsUnix: 400})
	ls = summariseLive(steps, models, "cli", "s")
	if ls.PendingCompact || ls.ContextTokens != 20500 {
		t.Fatalf("after next answer: pending %v ctx %d", ls.PendingCompact, ls.ContextTokens)
	}
}

func TestObservedCompactAt(t *testing.T) {
	sess := []SessionUsage{
		{CompactionInputs: map[string][]int64{"Gemini 4 Neon (XHigh)": {513000, 515000, 190000}}},
		{CompactionInputs: map[string][]int64{"Gemini 4 Neon (High)": {520000, 548000}, "Gemini 4 Hydrogen (High)": {510000}}},
	}
	got := ObservedCompactAt(sess)
	neon := got["Gemini 4 Neon"]
	if neon.Count != 4 || neon.Tokens != 520000 { // 190K manual compaction excluded; median of 4 picks upper middle
		t.Fatalf("neon = %+v", neon)
	}
	if _, ok := got["Gemini 4 Hydrogen"]; ok {
		t.Fatal("one observation is not enough")
	}
}

func TestParseTSFloat(t *testing.T) {
	// seconds=1796503231 nanos=741412700
	b := []byte{0x08}
	b = appendVarint(b, 1796503231)
	b = append(b, 0x10)
	b = appendVarint(b, 741412700)
	if got := parseTSFloat(b); math.Abs(got-1796503231.7414127) > 1e-6 {
		t.Fatalf("got %v", got)
	}
}

func appendVarint(b []byte, v uint64) []byte {
	for v >= 0x80 {
		b = append(b, byte(v)|0x80)
		v >>= 7
	}
	return append(b, byte(v))
}

func TestWorkspaceNameAndTitle(t *testing.T) {
	if got := workspaceName(`["file:///d%3A/Aproject/%E4%B8%93%E5%88%A9"]`); got != "专利" {
		t.Fatalf("ws = %q", got)
	}
	if got := workspaceName(`["file:///C:/WINDOWS/system32"]`); got != "system32" {
		t.Fatalf("ws = %q", got)
	}
	if got := workspaceName(""); got != "" {
		t.Fatalf("empty ws = %q", got)
	}
	if got := sessionTitle("", "请单独审核论文图 fig1\nsecond line"); got != "请单独审核论文图 fig1" {
		t.Fatalf("title = %q", got)
	}
	if got := sessionTitle("  ", ""); got != "未命名会话" {
		t.Fatalf("title = %q", got)
	}
	if ts := parseAgyTime("2026-12-05 20:40:34.8898889+00:00"); ts.IsZero() || ts.Hour() != 20 {
		t.Fatalf("time = %v", ts)
	}
}
