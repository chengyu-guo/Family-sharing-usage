package reporter

import (
	"encoding/json"
	"testing"

	"agy-helper/internal/scanner"
)

func TestSelfStatusModelFactorsDecodeAndApply(t *testing.T) {
	raw := `{"my_quota":[{"canonical_group":"gemini","my_models":[{"model":"Gemini 4 Hydrogen","effective":1200,"pct":0.4}],
	  "model_factors":[{"model":"Gemini 4 Hydrogen","factor":1.6,"se":0.05,"evidence_pct":5.2,"status":"measured"},
	                   {"model":"未分模型","factor":0.9,"se":null,"evidence_pct":0.3,"status":"list_price"}],
	  "pricing_drift":{"ratio":1.4,"since":"2026-12-04T12:00:00Z","main_model":"Gemini 4 Neon"}}]}`
	var st ServerSelfStatus
	if err := json.Unmarshal([]byte(raw), &st); err != nil {
		t.Fatal(err)
	}
	q := st.MyQuota[0]
	if len(q.MyModels) != 1 || q.MyModels[0].Pct == nil || *q.MyModels[0].Pct != 0.4 {
		t.Fatalf("my_models = %+v", q.MyModels)
	}
	if q.PricingDrift == nil || *q.PricingDrift.Ratio != 1.4 || *q.PricingDrift.MainModel != "Gemini 4 Neon" {
		t.Fatalf("drift = %+v", q.PricingDrift)
	}
	f := factorsFrom(&st)
	if f["gemini"]["Gemini 4 Hydrogen"] != 1.6 || len(f["gemini"]) != 2 {
		t.Fatalf("factors = %+v", f)
	}
	scanner.SetModelFactors(f)
	defer scanner.SetModelFactors(nil)
	if got := scanner.ModelFactor("gemini", "Gemini 4 Hydrogen (High)"); got != 1.6 {
		t.Fatalf("applied factor = %v", got)
	}
}
