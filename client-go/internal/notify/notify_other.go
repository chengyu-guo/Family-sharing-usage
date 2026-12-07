//go:build !windows

package notify

import (
	"fmt"
	"os/exec"
	"runtime"
	"strings"
)

func Send(title, message string) {
	if runtime.GOOS == "darwin" {
		t := strings.ReplaceAll(title, `"`, `\"`)
		m := strings.ReplaceAll(message, `"`, `\"`)
		_ = exec.Command("osascript", "-e", fmt.Sprintf(`display notification "%s" with title "%s"`, m, t)).Start()
		return
	}
	_ = exec.Command("notify-send", title, message).Start()
}
