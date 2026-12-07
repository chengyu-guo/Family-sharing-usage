//go:build windows

package singleinst

import (
	"errors"
	"syscall"
	"unsafe"
)

var (
	kernel32        = syscall.NewLazyDLL("kernel32.dll")
	procCreateMutex = kernel32.NewProc("CreateMutexW")
)

const errAlreadyExists = 183

type Lock struct {
	handle syscall.Handle
}

func Acquire(name string) (*Lock, error) {
	ptr, err := syscall.UTF16PtrFromString("Global\\" + name)
	if err != nil {
		return nil, err
	}
	r, _, lastErr := procCreateMutex.Call(0, 0, uintptr(unsafe.Pointer(ptr)))
	if r == 0 {
		return nil, lastErr
	}
	if errno, ok := lastErr.(syscall.Errno); ok && errno == errAlreadyExists {
		_ = syscall.CloseHandle(syscall.Handle(r))
		return nil, errors.New("已有实例正在运行")
	}
	return &Lock{handle: syscall.Handle(r)}, nil
}

func (l *Lock) Release() {
	if l != nil && l.handle != 0 {
		_ = syscall.CloseHandle(l.handle)
		l.handle = 0
	}
}
