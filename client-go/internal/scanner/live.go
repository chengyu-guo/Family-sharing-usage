package scanner

import (
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// LiveSession is a snapshot of the most recently active conversation on this machine:
// the context it is carrying right now and how fast the model is answering.
type LiveSession struct {
	SessionID string `json:"session_id"`
	Source    string `json:"source"`
	Model     string `json:"model"`
	PoolGroup string `json:"pool_group"`

	// From agy's conversation index; local display only, never uploaded.
	Title     string `json:"title"`
	Workspace string `json:"workspace"`
	Running   bool   `json:"running"`

	// ContextTokens is what the next request will carry: the last conversation request's input
	// (new + cache-read) plus the answer it produced. Title / compaction side calls are skipped,
	// so right after a compaction this already reflects the compacted context once agy answers again.
	ContextTokens int64 `json:"context_tokens"`
	PeakContext   int64 `json:"peak_context"`

	Compactions     int    `json:"compactions"`        // automatic compactions in this session
	LastCompactedAt string `json:"last_compacted_at"`  // RFC3339 UTC, "" if never
	CompactedFrom   int64  `json:"compacted_from"`     // context size at the last compaction
	PendingCompact  bool   `json:"pending_compaction"` // compaction ran, no answer since yet

	OutputRate  float64   `json:"output_rate"`  // output tok/s over the last few requests, 0 if unknown
	TTFTSec     float64   `json:"ttft_sec"`     // median request -> first token over the last few requests
	RecentRates []float64 `json:"recent_rates"` // per-request output tok/s, oldest first (<= 20)

	SessionSteps     int64   `json:"session_steps"`
	SessionCacheHit  float64 `json:"session_cache_hit"` // cache-read / all input for this session
	SessionEffective float64 `json:"session_effective"` // cost-weighted tokens for this session

	LastActive string `json:"last_active"` // RFC3339 UTC of the latest request
}

const (
	liveRateWindow   = 5
	liveSparkSamples = 20
	// Sub-quarter-second generations are dominated by stream buffering and give absurd rates.
	minGenSeconds = 0.25
	minRateOutput = 16
)

// ConversationFile is one conversation DB and the last time its content was written.
type ConversationFile struct {
	Path, Source, SessionID string
	Mtime                   time.Time
}

// RecentConversations returns up to n conversation DBs, most recently written first.
// Any reader (agy itself, this helper) touches -shm and empty -wal files, so only the .db
// and a non-empty -wal count as writes.
func RecentConversations(sources []ScanSource, n int) []ConversationFile {
	if len(sources) == 0 {
		sources = DefaultScanSources()
	}
	byPath := map[string]*ConversationFile{}
	for _, src := range sources {
		entries, err := os.ReadDir(src.Dir)
		if err != nil {
			continue
		}
		for _, ent := range entries {
			if ent.IsDir() {
				continue
			}
			name := ent.Name()
			lower := strings.ToLower(name)
			base := name
			isWal := false
			switch {
			case strings.HasSuffix(lower, ".db"):
			case strings.HasSuffix(lower, ".db-wal"):
				base, isWal = name[:len(name)-len("-wal")], true
			default:
				continue
			}
			info, err := ent.Info()
			if err != nil || (isWal && info.Size() == 0) {
				continue
			}
			full := filepath.Join(src.Dir, base)
			cf := byPath[full]
			if cf == nil {
				cf = &ConversationFile{Path: full, Source: src.Name, SessionID: strings.TrimSuffix(base, filepath.Ext(base))}
				byPath[full] = cf
			}
			if info.ModTime().After(cf.Mtime) {
				cf.Mtime = info.ModTime()
			}
		}
	}
	out := make([]ConversationFile, 0, len(byPath))
	for _, cf := range byPath {
		if _, err := os.Stat(cf.Path); err == nil {
			out = append(out, *cf)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Mtime.After(out[j].Mtime) })
	if n > 0 && len(out) > n {
		out = out[:n]
	}
	return out
}

// WriteTime is when a conversation's content was last written (.db or a non-empty -wal).
func WriteTime(dbPath string) time.Time {
	var t time.Time
	if st, err := os.Stat(dbPath); err == nil {
		t = st.ModTime()
	}
	if st, err := os.Stat(dbPath + "-wal"); err == nil && st.Size() > 0 && st.ModTime().After(t) {
		t = st.ModTime()
	}
	return t
}

// ParseLiveSession summarises one conversation DB for the live view.
func ParseLiveSession(dbPath, source, sessionID string) (LiveSession, error) {
	steps, dynamicModels, err := loadSteps(dbPath)
	if err != nil {
		return LiveSession{}, err
	}
	return summariseLive(steps, dynamicModels, source, sessionID), nil
}

func summariseLive(steps []rawStepUsage, dynamicModels map[int]string, source, sessionID string) LiveSession {
	ls := LiveSession{SessionID: sessionID, Source: source, RecentRates: []float64{}}
	if len(steps) == 0 {
		return ls
	}
	var prompt, cached int64
	var main []rawStepUsage
	lastMainIdx, lastCompactIdx := -1, -1
	for i, st := range steps {
		prompt += st.prompt
		cached += st.cached
		m := ResolveModelName(st.modelEnum, dynamicModels)
		ls.SessionEffective += EffectiveFor(m, ClassifyPoolGroup(m), st.prompt, st.output, st.cached, st.thought, time.Unix(st.tsUnix, 0))
		if st.isCompaction() {
			ls.Compactions++
			ls.CompactedFrom = st.prompt + st.cached
			ls.LastCompactedAt = time.Unix(st.tsUnix, 0).UTC().Format(time.RFC3339)
			lastCompactIdx = i
		}
		if st.isAux() {
			continue
		}
		main = append(main, st)
		lastMainIdx = i
		if c := st.prompt + st.cached + st.output; c > ls.PeakContext {
			ls.PeakContext = c
		}
	}
	ls.SessionSteps = int64(len(steps))
	if prompt+cached > 0 {
		ls.SessionCacheHit = float64(cached) / float64(prompt+cached)
	}
	if len(main) == 0 {
		main = steps // only side calls so far (e.g. title): better than nothing
		lastMainIdx = len(steps) - 1
	}
	ls.PendingCompact = lastCompactIdx > lastMainIdx

	last := main[len(main)-1]
	ls.Model = ResolveModelName(last.modelEnum, dynamicModels)
	ls.PoolGroup = ClassifyPoolGroup(ls.Model)
	ls.ContextTokens = last.prompt + last.cached + last.output
	if ls.PendingCompact {
		// The summary replaces the history; the next request starts from roughly its size.
		c := steps[lastCompactIdx]
		ls.ContextTokens = c.output
	}
	lastStep := steps[len(steps)-1]
	lastTS := lastStep.tsUnix
	if lastStep.doneTS > 0 {
		lastTS = int64(lastStep.doneTS)
	}
	ls.LastActive = time.Unix(lastTS, 0).UTC().Format(time.RFC3339)

	// Speed and first-token latency from requests that carry full timing.
	type timed struct{ rate, ttft, out, gen float64 }
	var ts []timed
	for _, st := range main {
		if st.startTS <= 0 || st.firstTokTS <= 0 || st.doneTS <= 0 || st.output <= 0 {
			continue
		}
		gen := st.doneTS - st.firstTokTS
		ttft := st.firstTokTS - st.startTS
		if gen < minGenSeconds || ttft < 0 || st.output < minRateOutput {
			continue
		}
		ts = append(ts, timed{rate: float64(st.output) / gen, ttft: ttft, out: float64(st.output), gen: gen})
	}
	if n := len(ts); n > 0 {
		from := n - liveSparkSamples
		if from < 0 {
			from = 0
		}
		for _, t := range ts[from:] {
			ls.RecentRates = append(ls.RecentRates, round1(t.rate))
		}
		from = n - liveRateWindow
		if from < 0 {
			from = 0
		}
		var out, gen float64
		var ttfts []float64
		for _, t := range ts[from:] {
			out += t.out
			gen += t.gen
			ttfts = append(ttfts, t.ttft)
		}
		if gen > 0 {
			ls.OutputRate = round1(out / gen)
		}
		sort.Float64s(ttfts)
		ls.TTFTSec = round2(ttfts[len(ttfts)/2])
	}
	return ls
}

// DefaultContextLimit is the assumed usable context when nothing better is known. agy does not
// store the window locally (gen_metadata only carries max output). For Gemini 4 models agy
// auto-compacts at ~500-520K here, matching the 512K Antigravity is reported to allow.
func DefaultContextLimit(model string) int64 {
	m := strings.ToLower(model)
	for _, fam := range []string{"gemini 4", "neon", "hydrogen", "carbon", "argon"} {
		if strings.Contains(m, fam) {
			return 524_288
		}
	}
	if ClassifyPoolGroup(model) == "gemini" {
		return 1_048_576
	}
	return 1_000_000
}

// Where a context limit came from.
const (
	LimitConfig   = "config"   // user's context_limits
	LimitObserved = "observed" // median automatic-compaction point seen on this machine
	LimitDefault  = "default"
)

// ContextLimitFor resolves the usable context: the user's override (longest matching
// case-insensitive substring) wins, then the locally observed compaction point, then the default.
func ContextLimitFor(model string, overrides map[string]int64, observed map[string]CompactObservation) (limit int64, source string, samples int) {
	m := strings.ToLower(model)
	best := ""
	for k, v := range overrides {
		lk := strings.ToLower(strings.TrimSpace(k))
		if lk == "" || v <= 0 || !strings.Contains(m, lk) {
			continue
		}
		if len(lk) > len(best) {
			best, limit = lk, v
		}
	}
	if best != "" {
		return limit, LimitConfig, 0
	}
	if o, ok := observed[ModelFamily(model)]; ok && o.Tokens > 0 {
		return o.Tokens, LimitObserved, o.Count
	}
	return DefaultContextLimit(model), LimitDefault, 0
}

func round1(v float64) float64 { return float64(int64(v*10+0.5)) / 10 }
func round2(v float64) float64 { return float64(int64(v*100+0.5)) / 100 }
