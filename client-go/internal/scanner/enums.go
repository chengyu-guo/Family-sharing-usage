package scanner

import (
	"fmt"
	"strings"
)

// Built-in fallback map for Antigravity model enums.
// Dynamic mappings extracted from gen_metadata always take precedence.
var baseModelEnums = map[int]string{
	// Observed in real gen_metadata (agy 1.5.15, 2026-12). Dynamic map always wins.
	1016: "Gemini 3.1 Pro (High)",
	1020: "Gemini 3.5 Flash (Medium)",
	1132: "Gemini 3.5 Flash (High)",
	1318: "Gemini 3.8 Flash (High)",
	1525: "Gemini 4 Hydrogen (High)",
	1528: "Gemini 4 Hydrogen (XHigh)",
	1530: "Gemini 4 Hydrogen (High)",
	1531: "Gemini 4 Hydrogen (XHigh)",
	1532: "Gemini 4 Neon (High)",
	1535: "Gemini 4 Neon (XHigh)",
	1404: "Claude Sonnet 5.5 (Medium)", // seen as Orchestrator executor, 2026-12-05
}

var KnownModelEnums map[int]string

func init() {
	KnownModelEnums = make(map[int]string, len(baseModelEnums)*2)
	for k, v := range baseModelEnums {
		KnownModelEnums[k] = v
	}
}

func ResolveModelName(enumNum int, dynamicMap map[int]string) string {
	if dynamicMap != nil {
		if name, ok := dynamicMap[enumNum]; ok && name != "" {
			return name
		}
	}
	if name, ok := KnownModelEnums[enumNum]; ok && name != "" {
		return name
	}
	if enumNum <= 0 {
		return "unknown"
	}
	return fmt.Sprintf("enum-%d", enumNum)
}

func ClassifyPoolGroup(modelName string) string {
	m := strings.ToLower(modelName)
	for _, kw := range []string{"claude", "opus", "sonnet", "haiku", "gpt", "o1-", "o3-", "o4-", "anthropic", "openai"} {
		if strings.Contains(m, kw) {
			return "claude_gpt"
		}
	}
	for _, kw := range []string{"gemini", "flash", "neon", "carbon", "hydrogen", "argon"} {
		if strings.Contains(m, kw) {
			return "gemini"
		}
	}
	return "other"
}
