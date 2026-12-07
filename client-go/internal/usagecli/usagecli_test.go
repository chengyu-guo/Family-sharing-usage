package usagecli

import (
	"strings"
	"testing"
	"time"
)

const sample = `{"status":"SUCCESS","response":"x","num_turns":0,"usage":{},"command":{"name":"usage","data":{"description":"d","groups":[{"name":"Gemini Models","description":"g","buckets":[{"id":"gemini-weekly","name":"Weekly Limit Remaining","window":"weekly","remaining_fraction":0.5627,"reset_time":"2026-12-08T06:25:12Z"},{"id":"gemini-5h","window":"5h","remaining_fraction":1,"reset_time":"2026-12-05T21:37:23Z"}]},{"name":"Claude and GPT models","buckets":[{"id":"c","window":"Weekly","remaining_fraction":1.7,"reset_time":"1970-01-01T00:00:00Z"},{"id":"c5","window":"5 hours","remaining_fraction":-2,"reset_time":""}]}]}}}`

func TestParseSuccessAndTrailing(t *testing.T) {
	now := time.Date(2026, 12, 5, 1, 2, 3, 0, time.UTC)
	for _, in := range []string{sample, "warn text\n" + sample + "\nextra {garbage"} {
		s, err := Parse([]byte(in), now)
		if err != nil {
			t.Fatal(err)
		}
		if s.Source != "agy_cli_usage" || s.SampledAt != "2026-12-05T01:02:03Z" || s.Credits != nil {
			t.Fatalf("bad header %+v", s)
		}
		if len(s.Groups) != 2 || s.Groups[0].Name != "Gemini Models" || len(s.Groups[0].Buckets) != 2 {
			t.Fatalf("bad groups %+v", s.Groups)
		}
		b := s.Groups[0].Buckets[0]
		if b.Window != "weekly" || b.RemainingFraction != 0.5627 || b.ResetTime != "2026-12-08T06:25:12Z" {
			t.Fatalf("bad bucket %+v", b)
		}
		c := s.Groups[1].Buckets
		if c[0].Window != "weekly" || c[0].RemainingFraction != 1 || c[0].ResetTime != "" {
			t.Fatalf("norm %+v", c[0])
		}
		if c[1].Window != "5h" || c[1].RemainingFraction != 0 {
			t.Fatalf("norm %+v", c[1])
		}
	}
}

func TestParseErrors(t *testing.T) {
	long := strings.Repeat("login ", 100)
	_, err := Parse([]byte(`{"status":"ERROR","response":"`+long+`"}`), time.Now())
	if err == nil || len([]rune(err.Error())) > 200 || !strings.Contains(err.Error(), "login") {
		t.Fatalf("got %v", err)
	}
	if _, err := Parse([]byte(`{"status":"SUCCESS","command":{"data":{"groups":[]}}}`), time.Now()); err == nil {
		t.Fatal("expected no-groups error")
	}
	if _, err := Parse([]byte("no json"), time.Now()); err == nil {
		t.Fatal("expected error")
	}
}

func TestParseProxyValue(t *testing.T) {
	cases := map[string]string{
		"127.0.0.1:7890":     "http://127.0.0.1:7890",
		"http=a:1;https=b:2": "http://b:2",
		"http=a:1":           "http://a:1",
		"http://x:3":         "http://x:3",
		"https=s:5;http=a:1": "http://s:5",
		"socks5://h:1":       "socks5://h:1",
		"":                   "",
	}
	for in, want := range cases {
		if got := ParseProxyValue(in); got != want {
			t.Errorf("%q: got %q want %q", in, got, want)
		}
	}
}

func TestShouldSample(t *testing.T) {
	now := time.Now()
	old := now.Add(-301 * time.Second)
	recent := now.Add(-100 * time.Second)
	type c struct {
		mode      string
		directive bool
		last      time.Time
		srvMin    int
		want      bool
	}
	cases := []c{
		{"auto", true, time.Time{}, 300, true},
		{"auto", true, old, 300, true},
		{"auto", true, recent, 300, false},
		{"auto", false, old, 300, false},
		{"", true, old, 300, true},
		{"always", false, old, 300, true},
		{"always", false, recent, 300, false},
		{"always", true, time.Time{}, 0, true},
		{"never", true, old, 300, false},
		{"never", false, time.Time{}, 300, false},
		{"auto", true, old, 600, false},
		{"auto", true, now.Add(-601 * time.Second), 600, true},
	}
	for i, k := range cases {
		if got := ShouldSample(k.mode, k.directive, true, now, k.last, k.srvMin); got != k.want {
			t.Errorf("case %d %+v: got %v", i, k, got)
		}
	}
	if ShouldSample("always", true, false, now, time.Time{}, 300) {
		t.Error("not capable must not sample")
	}
}
