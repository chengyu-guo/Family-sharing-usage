//go:build !windows

package updater

import "os/exec"

func configureDetachedCmd(_ *exec.Cmd) {}
