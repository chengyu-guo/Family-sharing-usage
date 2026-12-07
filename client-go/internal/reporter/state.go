package reporter

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"sync"

	"agy-helper/internal/config"
	"agy-helper/internal/scanner"
	"agy-helper/internal/usagecli"
)

const MaxOfflineQueueItems = 2000

type SessionFingerprint struct {
	FileFingerprint string `json:"file_fingerprint"`
	StepCount       int64  `json:"step_count"`
	TotalTokens     int64  `json:"total_tokens"`
	LastTS          string `json:"last_ts"`
	Format          int    `json:"format,omitempty"`
}

// payloadFormat bumps when the uploaded session shape changes, so every session is re-sent once
// (the server replaces a session's rows, so re-sending is safe). 2 = per-model time buckets.
const payloadFormat = 2

type LocalSummary struct {
	SessionCount int   `json:"session_count"`
	TotalTokens  int64 `json:"total_tokens"`
}

type ReportPayload struct {
	ReportID     string                 `json:"report_id"`
	MemberName   string                 `json:"member_name"`
	Machine      string                 `json:"machine"`
	MachineID    string                 `json:"machine_id"`
	ReportedAt   string                 `json:"reported_at"`
	Heartbeat    bool                   `json:"heartbeat"`
	Replayed     bool                   `json:"replayed,omitempty"`
	Sessions     []scanner.SessionUsage `json:"sessions"`
	Quota        *usagecli.Snapshot     `json:"quota"`
	QuotaCapable bool                   `json:"quota_capable"`
	QuotaError   string                 `json:"quota_error"`
	LocalSummary LocalSummary           `json:"local_summary"`
}

type BatchReportPayload struct {
	Items []ReportPayload `json:"items"`
}

type StateStore struct {
	mu           sync.Mutex
	statePath    string
	queuePath    string
	Fingerprints map[string]SessionFingerprint `json:"fingerprints"`
	Queue        []ReportPayload               `json:"-"`
}

func NewReportID() string {
	b := make([]byte, 12)
	_, _ = rand.Read(b)
	return "rpt_" + hex.EncodeToString(b)
}

func OpenStateStore() (*StateStore, error) {
	dir, err := config.DataDir()
	if err != nil {
		return nil, err
	}
	st := &StateStore{
		statePath:    filepath.Join(dir, "state.json"),
		queuePath:    filepath.Join(dir, "offline_queue.json"),
		Fingerprints: make(map[string]SessionFingerprint),
	}
	if data, err := os.ReadFile(st.statePath); err == nil {
		_ = json.Unmarshal(data, &st.Fingerprints)
		if st.Fingerprints == nil {
			st.Fingerprints = make(map[string]SessionFingerprint)
		}
	}
	if data, err := os.ReadFile(st.queuePath); err == nil {
		_ = json.Unmarshal(data, &st.Queue)
	}
	return st, nil
}

func (s *StateStore) IsDirty(sess scanner.SessionUsage) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	key := sess.Source + ":" + sess.SessionID
	prev, ok := s.Fingerprints[key]
	if !ok {
		return true
	}
	return prev.Format != payloadFormat ||
		prev.TotalTokens != sess.TotalTokens() ||
		prev.StepCount != sess.StepCount ||
		prev.LastTS != sess.LastTS ||
		prev.FileFingerprint != sess.FileFingerprint
}

func (s *StateStore) MarkCommitted(sessions []scanner.SessionUsage) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, sess := range sessions {
		key := sess.Source + ":" + sess.SessionID
		s.Fingerprints[key] = SessionFingerprint{
			FileFingerprint: sess.FileFingerprint,
			StepCount:       sess.StepCount,
			TotalTokens:     sess.TotalTokens(),
			LastTS:          sess.LastTS,
			Format:          payloadFormat,
		}
	}
	return writeAtomicJSON(s.statePath, s.Fingerprints)
}

func (s *StateStore) ResetFingerprints() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.Fingerprints = make(map[string]SessionFingerprint)
	return writeAtomicJSON(s.statePath, s.Fingerprints)
}

func (s *StateStore) EnqueueOffline(item ReportPayload) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	// Strip heavy session arrays from offline heartbeat queue; dirty sessions stay tracked
	// by state.json and will sync cleanly in batches once server reconnects!
	queued := item
	queued.Sessions = []scanner.SessionUsage{}
	queued.Replayed = true
	if queued.ReportID == "" {
		queued.ReportID = NewReportID()
	}
	s.Queue = append(s.Queue, queued)
	if len(s.Queue) > MaxOfflineQueueItems {
		s.Queue = s.Queue[len(s.Queue)-MaxOfflineQueueItems:]
	}
	return writeAtomicJSON(s.queuePath, s.Queue)
}

func (s *StateStore) QueueLen() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.Queue)
}

func (s *StateStore) PeekQueue(maxItems int) []ReportPayload {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.Queue) == 0 {
		return nil
	}
	n := len(s.Queue)
	if maxItems > 0 && n > maxItems {
		n = maxItems
	}
	out := make([]ReportPayload, n)
	copy(out, s.Queue[:n])
	return out
}

func (s *StateStore) PopQueue(count int) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if count <= 0 {
		return nil
	}
	if count >= len(s.Queue) {
		s.Queue = nil
	} else {
		s.Queue = s.Queue[count:]
	}
	return writeAtomicJSON(s.queuePath, s.Queue)
}

func writeAtomicJSON(path string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}
