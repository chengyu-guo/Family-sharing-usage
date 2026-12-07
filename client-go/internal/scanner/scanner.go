package scanner

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"agy-helper/internal/proto"
)

type ModelUsage struct {
	Prompt  int64 `json:"prompt"`
	Output  int64 `json:"output"`
	Cached  int64 `json:"cached"`
	Thought int64 `json:"thought"`
	Steps   int64 `json:"steps"`
}

type DailyUsage struct {
	Date    string `json:"date"`
	Model   string `json:"model"`
	Prompt  int64  `json:"prompt"`
	Output  int64  `json:"output"`
	Cached  int64  `json:"cached"`
	Thought int64  `json:"thought"`
	Steps   int64  `json:"steps"`
}

// TimeBucket is one model's usage in one 5-min UTC bucket. Per model so the server can measure each
// model's real quota cost (servers before that ignore the field and sum by pool).
type TimeBucket struct {
	BucketTS  string `json:"bucket_ts"`
	PoolGroup string `json:"pool_group"`
	Model     string `json:"model,omitempty"`
	Prompt    int64  `json:"prompt"`
	Output    int64  `json:"output"`
	Cached    int64  `json:"cached"`
	Thought   int64  `json:"thought"`
	Steps     int64  `json:"steps"`
}

type SessionUsage struct {
	SessionID     string                `json:"session_id"`
	Source        string                `json:"source"`
	Models        map[string]ModelUsage `json:"models"`
	Daily         []DailyUsage          `json:"daily"`
	TimeBuckets   []TimeBucket          `json:"time_buckets"`
	PromptTokens  int64                 `json:"prompt_tokens"`
	OutputTokens  int64                 `json:"output_tokens"`
	CachedTokens  int64                 `json:"cached_tokens"`
	ThoughtTokens int64                 `json:"thought_tokens"`
	StepCount     int64                 `json:"step_count"`
	FirstTS       string                `json:"first_ts,omitempty"`
	LastTS        string                `json:"last_ts,omitempty"`
	// Internal fingerprint only (omitted from uploaded JSON!)
	FileFingerprint string `json:"-"`
	// Context size at each automatic compaction, by model (local only, not uploaded).
	CompactionInputs map[string][]int64 `json:"-"`
}

func (s *SessionUsage) TotalTokens() int64 {
	return s.PromptTokens + s.OutputTokens + s.CachedTokens + s.ThoughtTokens
}

type ScanSource struct {
	Name string
	Dir  string
}

// PoolUsage is this machine's cost-weighted usage of one quota pool (gemini / claude_gpt / other).
type PoolUsage struct {
	TodayEffective  float64 `json:"today_effective"`
	Last5hEffective float64 `json:"last_5h_effective"`
	WeekEffective   float64 `json:"week_effective"`
	TodayRaw        int64   `json:"today_raw"`
}

// accumulatePools adds cost-weighted (pricing.go) bucket usage into today (local midnight), last 5h and last 7d.
func accumulatePools(pools map[string]PoolUsage, buckets []TimeBucket, now time.Time) {
	y, mo, d := now.Date()
	midnight := time.Date(y, mo, d, 0, 0, 0, 0, now.Location())
	cut5h := now.Add(-5 * time.Hour)
	cut7d := now.Add(-7 * 24 * time.Hour)
	for _, b := range buckets {
		bt, err := time.Parse(time.RFC3339, b.BucketTS)
		if err != nil {
			continue
		}
		bt = bt.Add(150 * time.Second) // 5-min floored bucket -> midpoint
		if bt.Before(cut7d) || bt.After(now.Add(time.Hour)) {
			continue
		}
		eff := EffectiveFor(b.Model, b.PoolGroup, b.Prompt, b.Output, b.Cached, b.Thought, bt)
		pu := pools[b.PoolGroup]
		pu.WeekEffective += eff
		if !bt.Before(cut5h) {
			pu.Last5hEffective += eff
		}
		if !bt.Before(midnight) {
			pu.TodayEffective += eff
			pu.TodayRaw += b.Prompt + b.Output + b.Cached + b.Thought
		}
		pools[b.PoolGroup] = pu
	}
}

type ScanResult struct {
	Sessions      []SessionUsage
	TotalSessions int
	TotalTokens   int64
	TodayTokens   int64
	WeekTokens    int64
	PromptTokens  int64
	CachedTokens  int64
	OutputTokens  int64
	ThoughtTokens int64
	ModelTotals   map[string]ModelUsage
	// ModelEffective is cost-weighted usage per model over the last 7 days.
	ModelEffective map[string]float64 `json:"model_effective"`
	Pools          map[string]PoolUsage
	// CompactAt is the observed automatic-compaction point per model family (see ObservedCompactAt).
	CompactAt map[string]CompactObservation `json:"compact_at"`
}

func DefaultScanSources() []ScanSource {
	home, err := os.UserHomeDir()
	if err != nil {
		return nil
	}
	return []ScanSource{
		{Name: "cli", Dir: filepath.Join(home, ".gemini", "antigravity", "conversations")},
		{Name: "ide", Dir: filepath.Join(home, ".gemini", "antigravity-ide", "conversations")},
		{Name: "cli-alt", Dir: filepath.Join(home, ".gemini", "antigravity-cli", "conversations")},
	}
}

// ComputeFileFingerprint includes BOTH .db and .db-wal mtime/size so active WAL sessions are never missed.
func ComputeFileFingerprint(dbPath string) string {
	var dbMtime, dbSize, walMtime, walSize int64
	if st, err := os.Stat(dbPath); err == nil {
		dbMtime = st.ModTime().UnixNano()
		dbSize = st.Size()
	}
	if st, err := os.Stat(dbPath + "-wal"); err == nil {
		walMtime = st.ModTime().UnixNano()
		walSize = st.Size()
	}
	return fmt.Sprintf("%d:%d:%d:%d", dbMtime, dbSize, walMtime, walSize)
}

func ScanAll(sources []ScanSource, cachedByKey map[string]SessionUsage) ScanResult {
	if len(sources) == 0 {
		sources = DefaultScanSources()
	}
	res := ScanResult{
		ModelTotals:    make(map[string]ModelUsage),
		ModelEffective: make(map[string]float64),
		Pools:          make(map[string]PoolUsage),
	}
	now := time.Now()
	todayStr := now.Format("2006-01-02")
	weekCutoff := now.AddDate(0, 0, -6).Format("2006-01-02")
	seen := make(map[string]bool)

	for _, src := range sources {
		entries, err := os.ReadDir(src.Dir)
		if err != nil {
			continue
		}
		for _, ent := range entries {
			if ent.IsDir() || !strings.HasSuffix(strings.ToLower(ent.Name()), ".db") {
				continue
			}
			sessionID := strings.TrimSuffix(ent.Name(), filepath.Ext(ent.Name()))
			key := src.Name + ":" + sessionID
			if seen[key] {
				continue
			}
			seen[key] = true

			fullPath := filepath.Join(src.Dir, ent.Name())
			fp := ComputeFileFingerprint(fullPath)

			var sess SessionUsage
			var useCached bool
			if cachedByKey != nil {
				if prev, ok := cachedByKey[key]; ok && prev.FileFingerprint == fp {
					sess = prev
					useCached = true
				}
			}
			if !useCached {
				parsed, err := ParseConversationDB(fullPath, src.Name, sessionID)
				if err != nil {
					continue
				}
				parsed.FileFingerprint = fp
				sess = parsed
			}

			if sess.StepCount == 0 && sess.TotalTokens() == 0 {
				continue
			}
			res.Sessions = append(res.Sessions, sess)
			res.TotalSessions++
			res.TotalTokens += sess.TotalTokens()
			res.PromptTokens += sess.PromptTokens
			res.CachedTokens += sess.CachedTokens
			res.OutputTokens += sess.OutputTokens
			res.ThoughtTokens += sess.ThoughtTokens

			for m, u := range sess.Models {
				cur := res.ModelTotals[m]
				cur.Prompt += u.Prompt
				cur.Output += u.Output
				cur.Cached += u.Cached
				cur.Thought += u.Thought
				cur.Steps += u.Steps
				res.ModelTotals[m] = cur
			}
			accumulatePools(res.Pools, sess.TimeBuckets, now)
			for _, d := range sess.Daily {
				dtot := d.Prompt + d.Output + d.Cached + d.Thought
				if d.Date == todayStr {
					res.TodayTokens += dtot
				}
				if d.Date >= weekCutoff {
					res.WeekTokens += dtot
					at, _ := time.ParseInLocation("2006-01-02", d.Date, time.Local)
					res.ModelEffective[d.Model] += EffectiveFor(d.Model, ClassifyPoolGroup(d.Model), d.Prompt, d.Output, d.Cached, d.Thought, at)
				}
			}
		}
	}

	sort.Slice(res.Sessions, func(i, j int) bool {
		return res.Sessions[i].LastTS > res.Sessions[j].LastTS
	})
	res.CompactAt = ObservedCompactAt(res.Sessions)
	return res
}

type rawStepUsage struct {
	idx       int
	modelEnum int
	prompt    int64
	output    int64
	cached    int64
	thought   int64
	tsUnix    int64
	// Request timing (Unix seconds with fraction), 0 when absent. Verified on agy 1.5.15:
	// field 1 = step created (request sent), field 6 = first streamed token, field 7 = completed.
	startTS    float64
	firstTokTS float64
	doneTS     float64
	stepType   int
}

// StepTypeAuxGeneration marks agy's side generations: the conversation title at the start
// (a small Flash call) and context-compaction summaries (whole history in, ~5K summary out).
// Verified on agy 1.5.15: every input drop from ~500K to ~20K is preceded by one of these.
const StepTypeAuxGeneration = 23

// minCompactionInput separates compaction summaries from title generation (~16K input).
const minCompactionInput = 50_000

func (st rawStepUsage) isAux() bool { return st.stepType == StepTypeAuxGeneration }

func (st rawStepUsage) isCompaction() bool {
	return st.isAux() && st.prompt+st.cached >= minCompactionInput
}

// loadSteps reads every usage-bearing step (metadata only) plus the model enum -> name map,
// with missing step timestamps filled from neighbouring steps and finally the file mtime.
func loadSteps(dbPath string) ([]rawStepUsage, map[int]string, error) {
	db, cleanup, err := OpenReadOnlySQLite(dbPath)
	if err != nil {
		return nil, nil, err
	}
	defer cleanup()

	var fallbackMtime int64
	if st, err := os.Stat(dbPath); err == nil {
		fallbackMtime = st.ModTime().Unix()
	} else {
		fallbackMtime = time.Now().Unix()
	}

	dynamicModels := loadGenMetadataModels(db)

	// HARD PRIVACY CONSTRAINT (§2.3): Strictly query ONLY idx, step_type & metadata, NEVER step_payload!
	rows, err := db.Query("SELECT idx, step_type, metadata FROM steps ORDER BY idx ASC")
	hasType := err == nil
	if err != nil {
		rows, err = db.Query("SELECT idx, metadata FROM steps ORDER BY idx ASC")
		if err != nil {
			return nil, nil, err
		}
	}
	defer rows.Close()

	var steps []rawStepUsage
	for rows.Next() {
		var idx, stepType int
		var meta []byte
		var scanErr error
		if hasType {
			scanErr = rows.Scan(&idx, &stepType, &meta)
		} else {
			scanErr = rows.Scan(&idx, &meta)
		}
		if scanErr != nil || len(meta) == 0 {
			continue
		}
		su, ok := extractStepUsage(idx, meta)
		if ok {
			su.stepType = stepType
			steps = append(steps, su)
		}
	}

	// Fill missing step timestamps from adjacent steps, then file mtime
	var lastKnown int64
	for i := range steps {
		if steps[i].tsUnix > 0 {
			lastKnown = steps[i].tsUnix
		} else if lastKnown > 0 {
			steps[i].tsUnix = lastKnown
		}
	}
	var nextKnown int64
	for i := len(steps) - 1; i >= 0; i-- {
		if steps[i].tsUnix > 0 {
			nextKnown = steps[i].tsUnix
		} else if nextKnown > 0 {
			steps[i].tsUnix = nextKnown
		} else {
			steps[i].tsUnix = fallbackMtime
		}
	}
	return steps, dynamicModels, nil
}

func ParseConversationDB(dbPath, source, sessionID string) (SessionUsage, error) {
	steps, dynamicModels, err := loadSteps(dbPath)
	if err != nil {
		return SessionUsage{}, err
	}

	out := SessionUsage{
		SessionID: sessionID,
		Source:    source,
		Models:    make(map[string]ModelUsage),
	}

	type dailyKey struct {
		date  string
		model string
	}
	dailyMap := make(map[dailyKey]*DailyUsage)

	type bucketKey struct {
		ts    string
		model string
	}
	bucketMap := make(map[bucketKey]*TimeBucket)

	var firstUnix, lastUnix int64

	for _, st := range steps {
		modelName := ResolveModelName(st.modelEnum, dynamicModels)
		if st.isCompaction() {
			if out.CompactionInputs == nil {
				out.CompactionInputs = map[string][]int64{}
			}
			out.CompactionInputs[modelName] = append(out.CompactionInputs[modelName], st.prompt+st.cached)
		}
		mu := out.Models[modelName]
		mu.Prompt += st.prompt
		mu.Output += st.output
		mu.Cached += st.cached
		mu.Thought += st.thought
		mu.Steps++
		out.Models[modelName] = mu

		out.PromptTokens += st.prompt
		out.OutputTokens += st.output
		out.CachedTokens += st.cached
		out.ThoughtTokens += st.thought
		out.StepCount++

		if firstUnix == 0 || st.tsUnix < firstUnix {
			firstUnix = st.tsUnix
		}
		if st.tsUnix > lastUnix {
			lastUnix = st.tsUnix
		}

		// Local date for daily_usage
		t := time.Unix(st.tsUnix, 0)
		localDate := t.Local().Format("2006-01-02")
		dk := dailyKey{date: localDate, model: modelName}
		dItem, ok := dailyMap[dk]
		if !ok {
			dItem = &DailyUsage{Date: localDate, Model: modelName}
			dailyMap[dk] = dItem
		}
		dItem.Prompt += st.prompt
		dItem.Output += st.output
		dItem.Cached += st.cached
		dItem.Thought += st.thought
		dItem.Steps++

		// 5-min UTC bucket for server reconciliation
		tu := t.UTC()
		floored := time.Date(tu.Year(), tu.Month(), tu.Day(), tu.Hour(), (tu.Minute()/5)*5, 0, 0, time.UTC)
		bTs := floored.Format(time.RFC3339)
		pool := ClassifyPoolGroup(modelName)
		bk := bucketKey{ts: bTs, model: modelName}
		bItem, ok := bucketMap[bk]
		if !ok {
			bItem = &TimeBucket{BucketTS: bTs, PoolGroup: pool, Model: modelName}
			bucketMap[bk] = bItem
		}
		bItem.Prompt += st.prompt
		bItem.Output += st.output
		bItem.Cached += st.cached
		bItem.Thought += st.thought
		bItem.Steps++
	}

	if firstUnix > 0 {
		out.FirstTS = time.Unix(firstUnix, 0).UTC().Format(time.RFC3339)
	}
	if lastUnix > 0 {
		out.LastTS = time.Unix(lastUnix, 0).UTC().Format(time.RFC3339)
	}

	for _, d := range dailyMap {
		out.Daily = append(out.Daily, *d)
	}
	sort.Slice(out.Daily, func(i, j int) bool {
		if out.Daily[i].Date == out.Daily[j].Date {
			return out.Daily[i].Model < out.Daily[j].Model
		}
		return out.Daily[i].Date < out.Daily[j].Date
	})

	for _, b := range bucketMap {
		out.TimeBuckets = append(out.TimeBuckets, *b)
	}
	sort.Slice(out.TimeBuckets, func(i, j int) bool {
		a, b := out.TimeBuckets[i], out.TimeBuckets[j]
		if a.BucketTS != b.BucketTS {
			return a.BucketTS < b.BucketTS
		}
		if a.PoolGroup != b.PoolGroup {
			return a.PoolGroup < b.PoolGroup
		}
		return a.Model < b.Model
	})

	return out, nil
}

func extractStepUsage(idx int, meta []byte) (rawStepUsage, bool) {
	var su rawStepUsage
	su.idx = idx
	hasUsage := false

	for _, f := range proto.DecodeFields(meta) {
		switch f.Number {
		case 9:
			if f.Wire != proto.WireLengthDelimited {
				continue
			}
			var candTokens int64
			for _, uf := range proto.DecodeFields(f.Bytes) {
				if uf.Wire != proto.WireVarint {
					continue
				}
				switch uf.Number {
				case 1:
					su.modelEnum = int(uf.Varint)
				case 2:
					su.prompt = int64(uf.Varint)
					hasUsage = true
				case 3:
					su.output = int64(uf.Varint)
					hasUsage = true
				case 5:
					su.cached = int64(uf.Varint)
					hasUsage = true
				case 9:
					su.thought = int64(uf.Varint)
					hasUsage = true
				case 10:
					candTokens = int64(uf.Varint)
				}
			}
			if su.output == 0 && candTokens > 0 {
				su.output = candTokens
				hasUsage = true
			}
		case 1, 6, 7, 8, 32:
			if f.Wire == proto.WireLengthDelimited {
				switch f.Number {
				case 1:
					su.startTS = parseTSFloat(f.Bytes)
				case 6:
					su.firstTokTS = parseTSFloat(f.Bytes)
				case 7:
					su.doneTS = parseTSFloat(f.Bytes)
				}
			}
			if su.tsUnix == 0 && f.Wire == proto.WireLengthDelimited {
				if ts := proto.ParseTimestamp(f.Bytes); ts > 0 {
					su.tsUnix = ts
				}
			}
		}
	}

	if !hasUsage || (su.prompt == 0 && su.output == 0 && su.cached == 0 && su.thought == 0) {
		return su, false
	}
	return su, true
}

// loadGenMetadataModels reads gen_metadata(idx, data, size) to map model_enum -> model_name.
func loadGenMetadataModels(db *sql.DB) map[int]string {
	result := make(map[int]string)
	rows, err := db.Query("SELECT data FROM gen_metadata")
	if err != nil {
		return result
	}
	defer rows.Close()

	for rows.Next() {
		var raw []byte
		if err := rows.Scan(&raw); err != nil || len(raw) == 0 {
			continue
		}
		for _, f := range proto.DecodeFields(raw) {
			if f.Number != 1 || f.Wire != proto.WireLengthDelimited {
				continue
			}
			// Verified on agy 1.5.15 data (2026-12): field 3 = model enum (varint, e.g. 1532),
			// field 21 = display name (e.g. "Gemini 4 Neon (High)"). The "model_enum" entry in
			// field 20 holds a placeholder string like "MODEL_PLACEHOLDER_M532", not an integer.
			var modelName string
			var enumVal int
			for _, sf := range proto.DecodeFields(f.Bytes) {
				if sf.Number == 3 && sf.Wire == proto.WireVarint {
					enumVal = int(sf.Varint)
				} else if sf.Number == 21 && sf.Wire == proto.WireLengthDelimited {
					modelName = strings.TrimSpace(string(sf.Bytes))
				}
			}
			if modelName != "" && enumVal > 0 {
				result[enumVal] = modelName
			}
		}
	}
	return result
}

// parseTSFloat decodes a google.protobuf.Timestamp to Unix seconds with sub-second precision.
func parseTSFloat(b []byte) float64 {
	secs := proto.ParseTimestamp(b)
	if secs == 0 {
		return 0
	}
	var nanos uint64
	for _, f := range proto.DecodeFields(b) {
		if f.Number == 2 && f.Wire == proto.WireVarint {
			nanos = f.Varint
		}
	}
	return float64(secs) + float64(nanos)/1e9
}
