# Meeting Notes Processor — deploy to webhook.example.com
#
# The daemon (meetingnotesd) runs on webhook.example.com as a systemd user service.
# Deploy by pushing to git, pulling on webhook.example.com, and restarting the service.
#
# Usage: make deploy

REMOTE_HOST := user@webhook.example.com
REMOTE_DIR := ~/git/meeting-notes-processor
SERVICE := meetingnotes-webhook

.PHONY: deploy status logs restart ssh push

# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

deploy: push  ## Push to git and deploy to webhook.example.com
	@echo "=== Deploying to webhook.example.com ==="
	@ssh $(REMOTE_HOST) '\
		cd $(REMOTE_DIR) && \
		git pull --ff-only && \
		systemctl --user restart $(SERVICE) && \
		sleep 2 && \
		systemctl --user is-active $(SERVICE) && \
		echo "=== Deploy complete ===" \
	'

push:  ## Push local changes to remote
	@git push

# ---------------------------------------------------------------------------
# Service management
# ---------------------------------------------------------------------------

restart:  ## Restart the service on webhook.example.com
	@ssh $(REMOTE_HOST) 'systemctl --user restart $(SERVICE)'
	@echo "Service restarted"

status:  ## Show service status on webhook.example.com
	@ssh $(REMOTE_HOST) 'systemctl --user status $(SERVICE) --no-pager'

logs:  ## Tail service logs on webhook.example.com
	@ssh $(REMOTE_HOST) 'journalctl --user -u $(SERVICE) -f --no-pager'

ssh:  ## SSH to webhook.example.com
	@ssh $(REMOTE_HOST)
