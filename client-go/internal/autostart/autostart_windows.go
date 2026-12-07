//go:build windows

package autostart

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
)

const (
	regKey   = `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
	valueKey = "AntigravityUsageHelper"
)

func IsEnabled() bool {
	cmd := exec.Command("reg", "query", regKey, "/v", valueKey)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.Output()
	return err == nil && strings.Contains(string(out), valueKey)
}

func SetEnabled(enable bool) error {
	if !enable {
		cmd := exec.Command("reg", "delete", regKey, "/v", valueKey, "/f")
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		_ = cmd.Run()
		return nil
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	cmd := exec.Command("reg", "add", regKey, "/v", valueKey, "/t", "REG_SZ", "/d", fmt.Sprintf(`"%s" --tray`, exe), "/f")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd.Run()
}
