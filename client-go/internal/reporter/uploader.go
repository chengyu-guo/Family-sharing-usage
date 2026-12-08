package reporter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"sync"
	"time"

	"agy-helper/internal/config"
	"agy-helper/internal/notify"
	"agy-helper/internal/scanner"
	"agy-helper/internal/usagecli"
)

const (
	sessionBatchSize = 40
	queueBatchSize   = 80
)

var ErrUnauthorized = errors.New("成员 Token 无效或已被车主重置，请向车主重新获取接入码")

type ServerSelfStatus struct {
	OK          bool             `json:"ok"`
	Car         map[string]any   `json:"car"`
	PoolModes   map[string]any   `json:"pool_modes"`
	LatestQuota []map[string]any `json:"latest_quota"`
	Me          map[string]any   `json:"me"`
	MyQuota     []MyPoolQuota    `json:"my_quota"`
	Carmates    []map[string]any `json:"carmates"`
	QuotaPool   map[string]any   `json:"quota_pool"`
}

// MyPoolQuota is this member's slice of one pool's current weekly window, as computed by the server
// (cost-weighted tokens; *_pct fields are percentage points of the weekly pool, nil until calibrated).
type MyPoolQuota struct {
	CanonicalGroup     string   `json:"canonical_group"`
	GroupName          string   `json:"group_name"`
	WindowStart        string   `json:"window_start"`
	WeeklyResetTime    string   `json:"weekly_reset_time"`
	WeeklyRemainingPct *float64 `json:"weekly_remaining_pct"`
	WeeklyUsedPct      *float64 `json:"weekly_used_pct"`
	H5RemainingPct     *float64 `json:"h5_remaining_pct"`
	MyEffective        int64    `json:"my_effective"`
	FamilyEffective    int64    `json:"family_effective"`
	MyShare            *float64 `json:"my_share"`
	TokensPerPct       *float64 `json:"tokens_per_pct"`
	CalibrationStatus  string   `json:"calibration_status"`
	MyPct              *float64 `json:"my_pct"`
	FamilyPct          *float64 `json:"family_pct"`
	UnattributedPct    *float64 `json:"unattributed_pct"`
	// Rolling 7-day share check from the server: pool % I used vs my share of the 7-day pool total.
	Share7dUsedPct      *float64 `json:"share_7d_used_pct"`
	Share7dAllowancePct *float64 `json:"share_7d_allowance_pct"`
	Share7dCapacityPct  *float64 `json:"share_7d_capacity_pct"`
	// Per-model split of my usage this window, and the server's measured cost factor per model.
	MyModels     []MyModelUsage `json:"my_models"`
	ModelFactors []ModelFactor  `json:"model_factors"`
	PricingDrift *PricingDrift  `json:"pricing_drift"`
}

type MyModelUsage struct {
	Model     string   `json:"model"`
	Effective int64    `json:"effective"`
	Pct       *float64 `json:"pct"`
}

// ModelFactor is measured cost / list price for one model family (status "measured" or "list_price").
type ModelFactor struct {
	Model       string   `json:"model"`
	Factor      float64  `json:"factor"`
	SE          *float64 `json:"se"`
	EvidencePct float64  `json:"evidence_pct"`
	Status      string   `json:"status"`
}

// PricingDrift is set when recent pool drops stopped matching the calibration (likely a pricing change).
type PricingDrift struct {
	Ratio     *float64 `json:"ratio"`
	Since     string   `json:"since"`
	MainModel *string  `json:"main_model"`
}

// factorsFrom collects the server's measured factors for local cost estimates.
func factorsFrom(st *ServerSelfStatus) map[string]map[string]float64 {
	out := map[string]map[string]float64{}
	for _, q := range st.MyQuota {
		for _, f := range q.ModelFactors {
			if f.Factor <= 0 {
				continue
			}
			if out[q.CanonicalGroup] == nil {
				out[q.CanonicalGroup] = map[string]float64{}
			}
			out[q.CanonicalGroup][f.Model] = f.Factor
		}
	}
	return out
}

type LiveStatus struct {
	Configured       bool               `json:"configured"`
	CarName          string             `json:"car_name"`
	MemberName       string             `json:"member_name"`
	ServerURL        string             `json:"server_url"`
	ServerOnline     bool               `json:"server_online"`
	AuthError        string             `json:"auth_error"`
	LastError        string             `json:"last_error"`
	LastSyncAt       string             `json:"last_sync_at"`
	OfflineQueueLen  int                `json:"offline_queue_len"`
	HeartbeatSec     int                `json:"heartbeat_interval_sec"`
	LocalScan        scanner.ScanResult `json:"local_scan"`
	LocalQuota       *usagecli.Snapshot `json:"local_quota"`
	QuotaCapable     bool               `json:"quota_capable"`
	QuotaError       string             `json:"quota_error"`
	ServerMe         *ServerSelfStatus  `json:"server_me"`
	LastUploadedJSON string             `json:"last_uploaded_json"`
	KVHitRate        float64            `json:"kv_hit_rate"`
	NotifyOverQuota  bool               `json:"notify_over_quota"`
	OverThresholdPct int                `json:"over_quota_threshold_pct"`
	NotifyReset      bool               `json:"notify_reset"`
	Live             *LiveView          `json:"live"`
	LiveSessions     []LiveView         `json:"-"` // served by /api/live only
}

type Engine struct {
	mu           sync.RWMutex
	cfg          *config.Config
	cfgPath      string
	store        *StateStore
	remoteClient *http.Client
	scanCache    map[string]scanner.SessionUsage
	status       LiveStatus
	hostname     string
	prevQuotaPct map[string]float64
	overNotified map[string]string
	onUpdate     func(LiveStatus)

	lastSampleAttempt time.Time
	quotaErr          string

	liveKey   string
	liveCache map[string]liveCacheEntry
}

// serverDirective is the quota sampling hint returned by /report and /report/batch.
type serverDirective struct {
	SampleQuota         bool `json:"sample_quota"`
	QuotaMinIntervalSec int  `json:"quota_min_interval_sec"`
}

func parseDirective(body []byte) serverDirective {
	var d serverDirective
	_ = json.Unmarshal(body, &d)
	return d
}

func (e *Engine) usageOpts(cfg *config.Config) usagecli.Options {
	return usagecli.Options{AgyPath: cfg.AgyPath, AgyProxy: cfg.AgyProxy}
}

// newPayload builds a report with the quota protocol fields filled in.
func (e *Engine) newPayload(cfg *config.Config, nowISO string, heartbeat bool, sessions []scanner.SessionUsage, summary LocalSummary) ReportPayload {
	e.mu.RLock()
	qerr := e.quotaErr
	e.mu.RUnlock()
	if sessions == nil {
		sessions = []scanner.SessionUsage{}
	}
	return ReportPayload{
		ReportID:     NewReportID(),
		MemberName:   cfg.MemberName,
		Machine:      e.hostname,
		MachineID:    cfg.MachineID,
		ReportedAt:   nowISO,
		Heartbeat:    heartbeat,
		Sessions:     sessions,
		Quota:        nil,
		QuotaCapable: usagecli.Capable(e.usageOpts(cfg)),
		QuotaError:   usagecli.TruncateErr(qerr),
		LocalSummary: summary,
	}
}

func NewEngine(cfg *config.Config, cfgPath string, store *StateStore) *Engine {
	host, _ := os.Hostname()
	return &Engine{
		cfg:     cfg,
		cfgPath: cfgPath,
		store:   store,
		remoteClient: &http.Client{
			Timeout: 15 * time.Second,
			Transport: &http.Transport{
				Proxy: http.ProxyFromEnvironment,
			},
		},
		scanCache:    make(map[string]scanner.SessionUsage),
		hostname:     host,
		prevQuotaPct: make(map[string]float64),
		overNotified: make(map[string]string),
		status: LiveStatus{
			Configured:       cfg.IsConfigured(),
			CarName:          cfg.CarName,
			MemberName:       cfg.MemberName,
			ServerURL:        cfg.ServerURL,
			HeartbeatSec:     cfg.HeartbeatIntervalSec,
			OfflineQueueLen:  store.QueueLen(),
			NotifyOverQuota:  cfg.NotifyOverQuota,
			OverThresholdPct: cfg.OverQuotaThresholdPct,
			NotifyReset:      cfg.NotifyReset,
		},
	}
}

func (e *Engine) SetOnUpdate(fn func(LiveStatus)) {
	e.mu.Lock()
	e.onUpdate = fn
	e.mu.Unlock()
}

func (e *Engine) GetConfig() *config.Config {
	e.mu.RLock()
	defer e.mu.RUnlock()
	cp := *e.cfg
	return &cp
}

func (e *Engine) UpdateConfig(newCfg *config.Config) error {
	e.mu.Lock()
	if newCfg.MachineID == "" {
		newCfg.MachineID = e.cfg.MachineID
	}
	e.cfg = newCfg
	cfgPath := e.cfgPath
	e.status.Configured = newCfg.IsConfigured()
	e.status.CarName = newCfg.CarName
	e.status.MemberName = newCfg.MemberName
	e.status.ServerURL = newCfg.ServerURL
	e.status.HeartbeatSec = newCfg.HeartbeatIntervalSec
	e.status.NotifyOverQuota = newCfg.NotifyOverQuota
	e.status.OverThresholdPct = newCfg.OverQuotaThresholdPct
	e.status.NotifyReset = newCfg.NotifyReset
	e.status.AuthError = ""
	e.liveKey = "" // context limits may have changed: re-evaluate the live session on next refresh
	e.mu.Unlock()
	return config.Save(cfgPath, newCfg)
}

func (e *Engine) GetStatus() LiveStatus {
	e.mu.RLock()
	defer e.mu.RUnlock()
	return e.status
}

func (e *Engine) DryRunPayload() (ReportPayload, scanner.ScanResult) {
	scan := e.scanLocal()
	cfg := e.GetConfig()
	payload := e.newPayload(cfg, time.Now().UTC().Format(time.RFC3339), true, scan.Sessions, LocalSummary{
		SessionCount: scan.TotalSessions,
		TotalTokens:  scan.TotalTokens,
	})
	return payload, scan
}

// RefreshLocalScan rescans conversation files and publishes the result without any network I/O.
func (e *Engine) RefreshLocalScan() {
	scan := e.scanLocal()
	e.mu.Lock()
	e.status.LocalScan = scan
	e.liveKey = ""
	e.mu.Unlock()
}

func (e *Engine) scanLocal() scanner.ScanResult {
	e.mu.Lock()
	cacheCopy := make(map[string]scanner.SessionUsage, len(e.scanCache))
	for k, v := range e.scanCache {
		cacheCopy[k] = v
	}
	e.mu.Unlock()

	res := scanner.ScanAll(nil, cacheCopy)

	e.mu.Lock()
	newCache := make(map[string]scanner.SessionUsage, len(res.Sessions))
	for _, s := range res.Sessions {
		newCache[s.Source+":"+s.SessionID] = s
	}
	e.scanCache = newCache
	e.mu.Unlock()
	return res
}

func computeKVHitRate(prompt, cached int64) float64 {
	if cached <= 0 {
		return 0
	}
	denom := prompt
	if cached > prompt {
		denom = prompt + cached
	}
	if denom <= 0 {
		return 0
	}
	r := float64(cached) / float64(denom)
	if r > 1 {
		r = 1
	}
	return r
}

// SyncOnce performs: scan -> offline queue drain -> dirty session upload -> optional quota sample + upload -> /api/me fetch.
func (e *Engine) SyncOnce() error {
	scan := e.scanLocal()
	cfg := e.GetConfig()

	nowISO := time.Now().UTC().Format(time.RFC3339)
	summary := LocalSummary{
		SessionCount: scan.TotalSessions,
		TotalTokens:  scan.TotalTokens,
	}

	e.mu.Lock()
	e.status.LocalScan = scan
	e.liveKey = "" // compaction points may have moved: rebuild the live list on next refresh
	e.status.KVHitRate = computeKVHitRate(scan.PromptTokens, scan.CachedTokens)
	e.status.Configured = cfg.IsConfigured()
	e.status.QuotaCapable = usagecli.Capable(e.usageOpts(cfg))
	e.status.QuotaError = e.quotaErr
	e.mu.Unlock()

	if !cfg.IsConfigured() {
		// Standalone (no family server): still show this account's own 5h / weekly quota.
		// Sample on first run, then only after local Antigravity activity, at most every 5 min.
		e.mu.RLock()
		last := e.lastSampleAttempt
		e.mu.RUnlock()
		e.maybeSampleQuota(cfg, serverDirective{SampleQuota: last.IsZero() || activitySince(scan, last)}, summary)
		e.emitUpdate()
		return nil
	}

	var directive serverDirective

	// Step 1: Drain offline queue first (chronological replay via POST /report/batch)
	if d, err := e.drainOfflineQueue(cfg); err != nil {
		// Server still unreachable -> enqueue current heartbeat snapshot for later resume (never carries quota).
		if !errors.Is(err, ErrUnauthorized) {
			p := e.newPayload(cfg, nowISO, true, nil, summary)
			p.Replayed = true
			_ = e.store.EnqueueOffline(p)
		}
		e.recordSyncError(err)
		return err
	} else if d != nil {
		directive = *d
	}

	// Step 2: Find dirty sessions (fingerprint changed since last 200 OK)
	var dirty []scanner.SessionUsage
	for _, s := range scan.Sessions {
		if e.store.IsDirty(s) {
			dirty = append(dirty, s)
		}
	}

	var lastPayloadBytes []byte

	// Step 3: Send heartbeat + dirty sessions in chunks of 40
	if len(dirty) == 0 {
		payload := e.newPayload(cfg, nowISO, true, nil, summary)
		raw, d, err := e.postSingleReport(cfg, payload)
		if err != nil {
			if !errors.Is(err, ErrUnauthorized) {
				_ = e.store.EnqueueOffline(payload)
			}
			e.recordSyncError(err)
			return err
		}
		lastPayloadBytes = raw
		directive = d
	} else {
		for start := 0; start < len(dirty); start += sessionBatchSize {
			end := start + sessionBatchSize
			if end > len(dirty) {
				end = len(dirty)
			}
			chunk := dirty[start:end]
			payload := e.newPayload(cfg, nowISO, start == 0, chunk, summary)
			raw, d, err := e.postSingleReport(cfg, payload)
			if err != nil {
				if !errors.Is(err, ErrUnauthorized) && start == 0 {
					_ = e.store.EnqueueOffline(payload)
				}
				e.recordSyncError(err)
				return err
			}
			lastPayloadBytes = raw
			directive = d
			_ = e.store.MarkCommitted(chunk)
		}
	}

	// Step 3b: optional quota sample, sent as its own report.
	sampledLocally := e.maybeSampleQuota(cfg, directive, summary)

	// Step 4: Pull /api/me for personal share bar & shared pool state
	selfSt, _ := e.fetchSelfStatus(cfg)

	e.mu.Lock()
	e.status.ServerOnline = true
	e.status.AuthError = ""
	e.status.LastError = ""
	e.status.LastSyncAt = nowISO
	e.status.OfflineQueueLen = e.store.QueueLen()
	e.status.QuotaError = e.quotaErr
	if len(lastPayloadBytes) > 0 {
		var pretty bytes.Buffer
		if json.Indent(&pretty, lastPayloadBytes, "", "  ") == nil {
			e.status.LastUploadedJSON = pretty.String()
		} else {
			e.status.LastUploadedJSON = string(lastPayloadBytes)
		}
	}
	if selfSt != nil {
		e.status.ServerMe = selfSt
		scanner.SetModelFactors(factorsFrom(selfSt))
		if name, ok := selfSt.Car["name"].(string); ok && name != "" {
			e.status.CarName = name
		}
		if hb, ok := selfSt.Car["heartbeat_interval_sec"].(float64); ok && int(hb) >= 30 {
			e.status.HeartbeatSec = int(hb)
		}
	}
	e.mu.Unlock()
	if selfSt != nil {
		if !sampledLocally {
			e.checkServerResetNotifications(selfSt.LatestQuota, cfg)
		}
		e.checkPersonalOverQuota(selfSt, cfg)
	}
	e.emitUpdate()
	return nil
}

// maybeSampleQuota runs the agy /usage sampler when the gate allows and uploads the result.
func (e *Engine) maybeSampleQuota(cfg *config.Config, d serverDirective, summary LocalSummary) bool {
	opts := e.usageOpts(cfg)
	capable := usagecli.Capable(opts)
	now := time.Now()

	e.mu.Lock()
	ok := usagecli.ShouldSample(cfg.QuotaSampling, d.SampleQuota, capable, now, e.lastSampleAttempt, d.QuotaMinIntervalSec)
	if ok {
		e.lastSampleAttempt = now // recorded even on failure
	}
	e.mu.Unlock()
	if !ok {
		return false
	}

	snap, err := usagecli.Sample(context.Background(), opts)
	if err != nil {
		e.mu.Lock()
		e.quotaErr = usagecli.TruncateErr(err.Error())
		e.status.QuotaError = e.quotaErr
		e.mu.Unlock()
		return false
	}

	e.mu.Lock()
	e.quotaErr = ""
	e.status.QuotaError = ""
	e.status.LocalQuota = snap
	e.mu.Unlock()
	e.checkNotifications(snap, cfg)
	if !cfg.IsConfigured() {
		return true
	}

	payload := e.newPayload(cfg, time.Now().UTC().Format(time.RFC3339), false, nil, summary)
	payload.Quota = snap
	if _, _, err := e.postSingleReport(cfg, payload); err != nil {
		// Quota reports are never queued offline; the next sample will retry.
		e.mu.Lock()
		e.quotaErr = usagecli.TruncateErr("额度上报失败: " + err.Error())
		e.mu.Unlock()
	}
	return true
}

// activitySince reports whether any local session has a request newer than t.
func activitySince(scan scanner.ScanResult, t time.Time) bool {
	for _, s := range scan.Sessions {
		if ts, err := time.Parse(time.RFC3339, s.LastTS); err == nil && ts.After(t) {
			return true
		}
	}
	return false
}

func (e *Engine) drainOfflineQueue(cfg *config.Config) (*serverDirective, error) {
	var last *serverDirective
	for e.store.QueueLen() > 0 {
		chunk := e.store.PeekQueue(queueBatchSize)
		if len(chunk) == 0 {
			break
		}
		body, err := json.Marshal(BatchReportPayload{Items: chunk})
		if err != nil {
			return nil, err
		}
		req, err := http.NewRequest("POST", cfg.ServerURL+"/report/batch", bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+cfg.MemberToken)

		resp, err := e.remoteClient.Do(req)
		if err != nil {
			return nil, fmt.Errorf("服务端未连接（已缓存待续传）: %w", err)
		}
		respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 65536))
		_ = resp.Body.Close()

		if resp.StatusCode == 401 {
			return nil, ErrUnauthorized
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return nil, fmt.Errorf("离线续传返回 HTTP %d: %s", resp.StatusCode, string(respBody))
		}
		dd := parseDirective(respBody)
		last = &dd
		_ = e.store.PopQueue(len(chunk))
	}
	return last, nil
}

func (e *Engine) postSingleReport(cfg *config.Config, payload ReportPayload) ([]byte, serverDirective, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, serverDirective{}, err
	}
	req, err := http.NewRequest("POST", cfg.ServerURL+"/report", bytes.NewReader(body))
	if err != nil {
		return nil, serverDirective{}, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+cfg.MemberToken)

	resp, err := e.remoteClient.Do(req)
	if err != nil {
		return nil, serverDirective{}, fmt.Errorf("服务端未连接（已加入离线续传队列）: %w", err)
	}
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 65536))
	_ = resp.Body.Close()

	if resp.StatusCode == 401 {
		return nil, serverDirective{}, ErrUnauthorized
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, serverDirective{}, fmt.Errorf("上报返回 HTTP %d: %s", resp.StatusCode, string(respBody))
	}
	return body, parseDirective(respBody), nil
}

func (e *Engine) fetchSelfStatus(cfg *config.Config) (*ServerSelfStatus, error) {
	req, err := http.NewRequest("GET", cfg.ServerURL+"/api/me?days=7", nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+cfg.MemberToken)
	resp, err := e.remoteClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	var out ServerSelfStatus
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

// SubmitTransfer executes a same-car quota transfer, public pool contribution, or public pool claim.
func (e *Engine) SubmitTransfer(action string, toMemberID int, amountPct float64, note string) (map[string]any, error) {
	cfg := e.GetConfig()
	if !cfg.IsConfigured() {
		return nil, errors.New("请先绑定车队接入码")
	}
	payload := map[string]any{
		"action":     action,
		"amount_pct": amountPct,
		"note":       note,
	}
	if action == "transfer" {
		payload["to_member_id"] = toMemberID
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest("POST", cfg.ServerURL+"/api/me/transfers", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+cfg.MemberToken)

	resp, err := e.remoteClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("连接车队服务器失败: %w", err)
	}
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 65536))
	_ = resp.Body.Close()

	if resp.StatusCode == 401 {
		return nil, ErrUnauthorized
	}
	var parsed map[string]any
	_ = json.Unmarshal(respBody, &parsed)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		if msg, ok := parsed["detail"].(string); ok && msg != "" {
			return nil, errors.New(msg)
		}
		return nil, fmt.Errorf("划转失败（HTTP %d）", resp.StatusCode)
	}
	_ = e.SyncOnce()
	return parsed, nil
}

func (e *Engine) recordSyncError(err error) {
	e.mu.Lock()
	e.status.ServerOnline = false
	e.status.OfflineQueueLen = e.store.QueueLen()
	if errors.Is(err, ErrUnauthorized) {
		e.status.AuthError = err.Error()
		e.status.LastError = err.Error()
	} else {
		e.status.LastError = err.Error()
	}
	e.mu.Unlock()
	e.emitUpdate()
}

type resetBucket struct {
	GroupName string
	Remaining float64
}

func (e *Engine) checkNotifications(quota *usagecli.Snapshot, cfg *config.Config) {
	if quota == nil {
		return
	}
	var buckets []resetBucket
	for _, g := range quota.Groups {
		for _, b := range g.Buckets {
			if b.Window == "5h" {
				buckets = append(buckets, resetBucket{GroupName: g.Name, Remaining: b.RemainingFraction})
			}
		}
	}
	e.checkResetNotifications(buckets, cfg)
}

func (e *Engine) checkServerResetNotifications(latestQuota []map[string]any, cfg *config.Config) {
	if len(latestQuota) == 0 {
		return
	}
	var buckets []resetBucket
	for _, q := range latestQuota {
		if w, _ := q["window"].(string); w != "5h" {
			continue
		}
		gn, _ := q["group_name"].(string)
		rem, ok := q["remaining_fraction"].(float64)
		if gn == "" || !ok {
			continue
		}
		buckets = append(buckets, resetBucket{GroupName: gn, Remaining: rem})
	}
	e.checkResetNotifications(buckets, cfg)
}

func (e *Engine) checkResetNotifications(buckets []resetBucket, cfg *config.Config) {
	if len(buckets) == 0 {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()

	for _, b := range buckets {
		key := b.GroupName + ":5h"
		prev, hasPrev := e.prevQuotaPct[key]
		cur := b.Remaining
		e.prevQuotaPct[key] = cur

		if cfg.NotifyReset && hasPrev && prev < 0.70 && cur >= 0.95 {
			go notify.Send(
				"Antigravity 额度已满血重置",
				fmt.Sprintf("%s 5h 额度已恢复至 %d%%，可以继续干活了！", b.GroupName, int(cur*100)),
			)
		}
	}
}

func (e *Engine) checkPersonalOverQuota(selfSt *ServerSelfStatus, cfg *config.Config) {
	e.mu.Lock()
	alerts := evaluatePersonalOverQuota(selfSt, cfg, e.overNotified, time.Now())
	e.mu.Unlock()
	for _, a := range alerts {
		go notify.Send(a[0], a[1])
	}
}

func evaluatePersonalOverQuota(selfSt *ServerSelfStatus, cfg *config.Config, notified map[string]string, now time.Time) [][2]string {
	if cfg == nil || !cfg.NotifyOverQuota || selfSt == nil || selfSt.Me == nil {
		return nil
	}
	expectedShare, _ := selfSt.Me["expected_share"].(float64)
	if expectedShare <= 0 {
		return nil
	}
	threshPct := cfg.OverQuotaThresholdPct
	if threshPct <= 0 {
		threshPct = 100
	}
	mult := float64(threshPct) / 100.0

	var alerts [][2]string
	hasCalibrated := false
	for _, q := range selfSt.MyQuota {
		// Newer servers: rolling 7-day pool % vs my share of the 7-day pool total (resets accounted for).
		if q.Share7dUsedPct != nil && q.Share7dAllowancePct != nil {
			hasCalibrated = true
			limitPct := *q.Share7dAllowancePct * mult
			if limitPct <= 0 {
				continue
			}
			if *q.Share7dUsedPct >= limitPct {
				if _, done := notified[q.CanonicalGroup]; !done {
					notified[q.CanonicalGroup] = now.UTC().Format("2006-01-02")
					alerts = append(alerts, [2]string{
						"Antigravity 个人用量超额提醒",
						fmt.Sprintf("%s 近 7 天个人已用池子约 %s（应得 %s，阈值 %d%%），建议控量或切换轻量模型。",
							PoolLabel(q.CanonicalGroup), FmtPct(*q.Share7dUsedPct), FmtPct(*q.Share7dAllowancePct), threshPct),
					})
				}
			} else if *q.Share7dUsedPct < limitPct*0.90 {
				delete(notified, q.CanonicalGroup)
			}
			continue
		}
		if q.MyPct == nil {
			continue
		}
		hasCalibrated = true
		limitPct := expectedShare * 100.0 * mult
		winKey := q.WindowStart
		if winKey == "" {
			winKey = q.WeeklyResetTime
		}
		if winKey == "" {
			winKey = now.UTC().Format("2006-01-02")
		}
		if *q.MyPct >= limitPct {
			if notified[q.CanonicalGroup] != winKey {
				notified[q.CanonicalGroup] = winKey
				alerts = append(alerts, [2]string{
					"Antigravity 个人用量超额提醒",
					fmt.Sprintf("%s 本周个人已用约 %s（应得份额 %.0f%%，阈值 %d%%），建议控量或切换轻量模型。",
						PoolLabel(q.CanonicalGroup), FmtPct(*q.MyPct), expectedShare*100, threshPct),
				})
			}
		} else if *q.MyPct < limitPct*0.90 {
			delete(notified, q.CanonicalGroup)
		}
	}

	if !hasCalibrated {
		shareExceeded, _ := selfSt.Me["share_exceeded"].(bool)
		actualShare, _ := selfSt.Me["actual_share"].(float64)
		dayKey := now.UTC().Format("2006-01-02")
		if shareExceeded && actualShare >= expectedShare*mult {
			if notified["_share"] != dayKey {
				notified["_share"] = dayKey
				alerts = append(alerts, [2]string{
					"Antigravity 个人用量超额提醒",
					fmt.Sprintf("近 7 天个人消耗占比已达 %.0f%%（应得 %.0f%%），建议适当控制用量。",
						actualShare*100, expectedShare*100),
				})
			}
		} else if !shareExceeded {
			delete(notified, "_share")
		}
	}
	return alerts
}

func (e *Engine) emitUpdate() {
	e.mu.RLock()
	fn := e.onUpdate
	st := e.status
	e.mu.RUnlock()
	if fn != nil {
		fn(st)
	}
}
