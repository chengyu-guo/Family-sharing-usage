//go:build !windows

package singleinst

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

type Lock struct {
	f *os.File
}

func Acquire(name string) (*Lock, error) {
	p := filepath.Join(os.TempDir(), name+".lock")
	f, err := os.OpenFile(p, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = f.Close()
		return nil, errors.New("已有实例正在运行")
	}
	return &Lock{f: f}, nil
}

func (l *Lock) Release() {
	if l != nil && l.f != nil {
		_ = syscall.Flock(int(l.f.Fd()), syscall.LOCK_UN)
		_ = l.f.Close()
		l.f = nil
	}
}
