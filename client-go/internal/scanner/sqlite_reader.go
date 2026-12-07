package scanner

import (
	"database/sql"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	_ "modernc.org/sqlite"
)

// OpenReadOnlySQLite opens an Antigravity SQLite conversation DB strictly read-only.
// If the live WAL-mode file is locked on Windows, it safely copies .db + -wal + -shm
// to a temporary folder (still 100% read-only on the source directory) and reads that copy.
func OpenReadOnlySQLite(dbPath string) (*sql.DB, func(), error) {
	noop := func() {}
	uri := fileURI(dbPath) + "?mode=ro&_pragma=query_only(1)&_pragma=busy_timeout(1000)"
	db, err := sql.Open("sqlite", uri)
	if err == nil {
		if pingErr := db.Ping(); pingErr == nil {
			// Verify we can read sqlite_master without lock failure
			var cnt int
			if qErr := db.QueryRow("SELECT COUNT(*) FROM sqlite_master").Scan(&cnt); qErr == nil {
				return db, func() { _ = db.Close() }, nil
			}
		}
		_ = db.Close()
	}

	// Safe read-only temp copy fallback (copies .db, -wal, -shm if present)
	tmpDir, tmpErr := os.MkdirTemp("", "agy-ro-*")
	if tmpErr != nil {
		return nil, noop, fmt.Errorf("open %s failed and temp dir failed: %w", dbPath, tmpErr)
	}
	cleanup := func() { _ = os.RemoveAll(tmpDir) }

	base := filepath.Base(dbPath)
	dstDB := filepath.Join(tmpDir, base)
	if err := copyFile(dbPath, dstDB); err != nil {
		cleanup()
		return nil, noop, err
	}
	for _, suffix := range []string{"-wal", "-shm"} {
		src := dbPath + suffix
		if _, err := os.Stat(src); err == nil {
			_ = copyFile(src, dstDB+suffix)
		}
	}

	tmpURI := fileURI(dstDB) + "?mode=ro&_pragma=query_only(1)&_pragma=busy_timeout(1000)"
	db2, err2 := sql.Open("sqlite", tmpURI)
	if err2 != nil {
		cleanup()
		return nil, noop, err2
	}
	return db2, func() {
		_ = db2.Close()
		cleanup()
	}, nil
}

func fileURI(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		abs = p
	}
	slashed := filepath.ToSlash(abs)
	if runtime.GOOS == "windows" && !strings.HasPrefix(slashed, "/") {
		slashed = "/" + slashed
	}
	u := url.URL{Scheme: "file", Path: slashed}
	return u.String()
}

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.Create(dst)
	if err != nil {
		return err
	}
	defer out.Close()
	_, err = io.Copy(out, in)
	return err
}
