APP_NAME=agy-helper
DIST_DIR=../dist
VERSION?=v1.0.0
LD_VERSION=-X agy-helper/internal/version.Version=$(VERSION)

.PHONY: windows windows-console darwin-arm64 darwin-amd64 linux test clean docker-build-win

windows:
	mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -ldflags="-s -w -H=windowsgui $(LD_VERSION)" -o $(DIST_DIR)/$(APP_NAME)-windows-amd64.exe ./cmd/agy-helper

windows-console:
	mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -ldflags="-s -w $(LD_VERSION)" -o $(DIST_DIR)/$(APP_NAME)-windows-cli.exe ./cmd/agy-helper

darwin-arm64:
	mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build -ldflags="-s -w $(LD_VERSION)" -o $(DIST_DIR)/$(APP_NAME)-darwin-arm64 ./cmd/agy-helper

darwin-amd64:
	mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 GOOS=darwin GOARCH=amd64 go build -ldflags="-s -w $(LD_VERSION)" -o $(DIST_DIR)/$(APP_NAME)-darwin-amd64 ./cmd/agy-helper

linux:
	mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w $(LD_VERSION)" -o $(DIST_DIR)/$(APP_NAME)-linux-amd64 ./cmd/agy-helper

test:
	CGO_ENABLED=0 go test ./...

# 本机没装 Go 时，直接用 Docker 编译 Windows 无黑框单文件 .exe
docker-build-win:
	docker run --rm -v "$(CURDIR):/src" -w /src golang:1.23-alpine sh -c "go mod tidy && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -ldflags='-s -w -H=windowsgui $(LD_VERSION)' -o /src/agy-helper.exe ./cmd/agy-helper"

clean:
	rm -rf $(DIST_DIR)
