//go:build !windows

package usagecli

import "os/exec"

func hideCmdWindow(cmd *exec.Cmd) {}
