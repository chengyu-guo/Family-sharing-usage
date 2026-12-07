//go:build windows

package usagecli

import (
	"os/exec"
	"regexp"
	"strings"
	"syscall"
)

const inetKey = `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings`

var regLineRe = regexp.MustCompile(`(?m)^\s*(\S+)\s+(REG_\w+)\s*(.*?)\s*$`)

func regQuery(name string) (string, bool) {
	cmd := exec.Command("reg", "query", inetKey, "/v", name)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	out, err := cmd.Output()
	if err != nil {
		return "", false
	}
	for _, m := range regLineRe.FindAllStringSubmatch(string(out), -1) {
		if strings.EqualFold(m[1], name) {
			return m[3], true
		}
	}
	return "", false
}

// systemProxy reads the per-user WinINET proxy if enabled.
func systemProxy() string {
	en, ok := regQuery("ProxyEnable")
	if !ok || (en != "0x1" && en != "1") {
		return ""
	}
	v, _ := regQuery("ProxyServer")
	return v
}
