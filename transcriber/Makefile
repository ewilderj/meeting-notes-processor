# Transcriber Appliance — remote management via SSH
#
# All targets operate on the Mac Mini "remote-transcriber" over SSH.
# Usage: cd transcriber && make <target>

REMOTE_HOST := user@remote-transcriber
REMOTE_DIR := ~/transcriber
WHISPER_DIR := ~/whisper.cpp
WHISPER_MODEL := large-v3
SERVICE_LABEL := com.transcriber
PLIST := $(SERVICE_LABEL).plist
VBAN_SERVICE_LABEL := com.vban-receiver
VBAN_PLIST := $(VBAN_SERVICE_LABEL).plist

.PHONY: check provision deploy deploy-vban logs logs-vban status ssh test model

# ---------------------------------------------------------------------------
# Connectivity & Status
# ---------------------------------------------------------------------------

check:
	@echo "=== Checking remote-transcriber connectivity ==="
	@ssh -o ConnectTimeout=5 $(REMOTE_HOST) '\
		eval "$$(/opt/homebrew/bin/brew shellenv 2>/dev/null)" 2>/dev/null; \
		echo "Hostname:  $$(hostname)"; \
		echo "Arch:      $$(uname -m)"; \
		echo "macOS:     $$(sw_vers -productVersion)"; \
		echo "CPU:       $$(sysctl -n machdep.cpu.brand_string)"; \
		echo "Memory:    $$(sysctl -n hw.memsize | awk "{print \$$1/1073741824 \" GB\"}")"; \
		echo "Disk free: $$(df -h / | tail -1 | awk "{print \$$4}")"; \
		echo "---"; \
		echo "Homebrew:  $$(brew --version 2>/dev/null | head -1 || echo "not installed")"; \
		echo "ffmpeg:    $$(ffmpeg -version 2>/dev/null | head -1 || echo "not installed")"; \
		echo "uv:        $$(uv --version 2>/dev/null || echo "not installed")"; \
		echo "whisper:   $$(test -x $(WHISPER_DIR)/build/bin/whisper-cli && echo "compiled" || echo "not built")"; \
		echo "model:     $$(test -f $(WHISPER_DIR)/models/ggml-$(WHISPER_MODEL).bin && echo "$(WHISPER_MODEL) downloaded" || echo "not downloaded")"; \
		echo "service:   $$(launchctl list 2>/dev/null | grep -q $(SERVICE_LABEL) && echo "loaded" || echo "not loaded")"; \
		echo "---"; \
		echo "Transcriber dir: $$(test -d $(REMOTE_DIR) && echo "exists" || echo "not deployed")"; \
	'
	@echo "=== remote-transcriber reachable ==="

ssh:
	ssh $(REMOTE_HOST)

status:
	@ssh $(REMOTE_HOST) 'curl -s http://localhost:8000/status 2>/dev/null || echo "Service not running"'

logs:
	@ssh $(REMOTE_HOST) 'tail -f ~/Library/Logs/transcriber.log 2>/dev/null || echo "No log file found"'

# ---------------------------------------------------------------------------
# Provisioning (run setup scripts remotely, in order)
# ---------------------------------------------------------------------------

provision: provision-homebrew provision-deps provision-whisper provision-service
	@echo "=== Provisioning complete ==="

provision-homebrew:
	@echo "=== [1/4] Homebrew ==="
	@ssh $(REMOTE_HOST) 'bash -s' < setup/01-homebrew.sh

provision-deps:
	@echo "=== [2/4] Dependencies ==="
	@ssh $(REMOTE_HOST) 'bash -s' < setup/02-dependencies.sh

provision-whisper:
	@echo "=== [3/4] whisper.cpp + CoreML ==="
	@ssh $(REMOTE_HOST) 'bash -s' < setup/03-whisper.sh

provision-service:
	@echo "=== [4/4] launchd service ==="
	@scp $(PLIST) $(REMOTE_HOST):~/Library/LaunchAgents/$(PLIST)
	@ssh $(REMOTE_HOST) 'bash -s' < setup/04-service.sh

# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

deploy:
	@echo "=== Deploying server to remote-transcriber ==="
	rsync -avz --delete server/ $(REMOTE_HOST):$(REMOTE_DIR)/
	@echo "=== Restarting service ==="
	@ssh $(REMOTE_HOST) '\
		launchctl bootout gui/$$(id -u) ~/Library/LaunchAgents/$(PLIST) 2>/dev/null; \
		sleep 1; \
		launchctl bootstrap gui/$$(id -u) ~/Library/LaunchAgents/$(PLIST); \
		sleep 2; \
		curl -s http://localhost:8000/status || echo "Warning: service may not have started"; \
	'
	@echo "=== Deploy complete ==="

# ---------------------------------------------------------------------------
# Model management
# ---------------------------------------------------------------------------

model:
	@echo "=== Downloading/updating whisper model ($(WHISPER_MODEL)) ==="
	@ssh $(REMOTE_HOST) 'cd $(WHISPER_DIR) && bash models/download-ggml-model.sh $(WHISPER_MODEL)'

# ---------------------------------------------------------------------------
# Testing
# ---------------------------------------------------------------------------

test:
	@echo "=== Running round-trip test ==="
	@ssh $(REMOTE_HOST) 'curl -s http://localhost:8000/status'

# ---------------------------------------------------------------------------
# VBAN Audio Streaming
# ---------------------------------------------------------------------------

deploy-vban:
	@echo "=== Deploying VBAN receiver to remote-transcriber ==="
	rsync -avz vban/vban_recv.py $(REMOTE_HOST):$(REMOTE_DIR)/
	scp vban/$(VBAN_PLIST) $(REMOTE_HOST):~/Library/LaunchAgents/$(VBAN_PLIST)
	@echo "=== Restarting VBAN receiver service ==="
	@ssh $(REMOTE_HOST) '\
		launchctl bootout gui/$$(id -u) ~/Library/LaunchAgents/$(VBAN_PLIST) 2>/dev/null; \
		sleep 1; \
		launchctl bootstrap gui/$$(id -u) ~/Library/LaunchAgents/$(VBAN_PLIST); \
		sleep 2; \
		launchctl list | grep -q $(VBAN_SERVICE_LABEL) && echo "VBAN receiver: running" || echo "Warning: service may not have started"; \
	'
	@echo "=== VBAN deploy complete ==="

stop-vban:
	@echo "=== Stopping VBAN receiver ==="
	@ssh $(REMOTE_HOST) 'launchctl bootout gui/$$(id -u) ~/Library/LaunchAgents/$(VBAN_PLIST) 2>/dev/null && echo "Stopped" || echo "Not running"'

logs-vban:
	@ssh $(REMOTE_HOST) 'tail -f ~/Library/Logs/vban-receiver.log 2>/dev/null || echo "No log file found"'

status-vban:
	@ssh $(REMOTE_HOST) 'launchctl list | grep $(VBAN_SERVICE_LABEL) && echo "VBAN receiver: running" || echo "VBAN receiver: not running"'
