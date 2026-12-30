# Meeting Notes Processor — deploy to webhook.example.com
#
# The daemon (meetingnotesd) runs on webhook.example.com as a system-level systemd service.
# Deploy by pushing to git, pulling on webhook.example.com, and restarting the service.
# Note: restart requires sudo (will prompt for password via interactive SSH).
#
# Usage: make deploy

# Optional, gitignored overrides (e.g. REMOTE_HOST := user@myhost)
-include Makefile.local

REMOTE_HOST ?= user@webhook.example.com
REMOTE_DIR ?= ~/git/meeting-notes-processor
SERVICE := meetingnotes-webhook

.PHONY: deploy status logs restart ssh push pull runtime check-public

# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

deploy: push pull restart  ## Push to git, pull on webhook.example.com, restart service

push:  ## Push local changes to remote
	@git push

pull:  ## Pull latest code on webhook.example.com
	@echo "=== Pulling on webhook.example.com ==="
	@ssh $(REMOTE_HOST) 'cd $(REMOTE_DIR) && git pull --ff-only && make runtime'

runtime:  ## Install webhook and summarizer dependencies before starting services
	bash transcriber/server/prepare-runtime.sh "$(CURDIR)/.venv" meetingnotesd.py run_summarization.py

check-public:  ## Scan for private or setup-specific details before committing
	@bash scripts/check-public.sh

# ---------------------------------------------------------------------------
# Service management (requires sudo — will prompt for password)
# ---------------------------------------------------------------------------

restart:  ## Restart the service on webhook.example.com (needs sudo)
	@echo "=== Restarting service (sudo required) ==="
	ssh -t $(REMOTE_HOST) 'sudo systemctl restart $(SERVICE) && sleep 2 && sudo systemctl is-active $(SERVICE)'

status:  ## Show service status on webhook.example.com
	ssh -t $(REMOTE_HOST) 'sudo systemctl status $(SERVICE) --no-pager'

logs:  ## Tail service logs on webhook.example.com
	ssh -t $(REMOTE_HOST) 'sudo journalctl -t $(SERVICE) -f --no-pager'

ssh:  ## SSH to webhook.example.com
	@ssh $(REMOTE_HOST)
