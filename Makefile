# Workloads are deployed by Argo CD from the kubesentinel-gitops repo, not from here.
CLUSTER   ?= kubesentinel
CONTEXT   := kind-$(CLUSTER)
NAMESPACE := demo
TAG       ?= dev
SERVICES  := payments orders api
TF_DIR    := infra/terraform
ARGOCD_NS := argocd
KUBECTL   := kubectl --context $(CONTEXT)
DURATION  ?= 5m
AGENT_NS  := kubesentinel
AGENT_IMAGE := kubesentinel-agent:$(TAG)
SECRETS_DIR ?= $(HOME)/.secrets

.DEFAULT_GOAL := help
.PHONY: help cluster-up images status gitops-status agent-secrets agent-logs agent-demo-logs load load-stop cluster-down

help: ## List the available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

cluster-up: ## Create the kind cluster and install Argo CD with Terraform
	terraform -chdir=$(TF_DIR) init -input=false
	terraform -chdir=$(TF_DIR) apply -auto-approve -input=false -var cluster_name=$(CLUSTER)

images: ## Build the demo and agent images and load them into the kind nodes
	@for svc in $(SERVICES); do \
		set -e; \
		image=kubesentinel-demo-$$svc:$(TAG); \
		echo "==> $$image"; \
		docker build -t $$image services/demo-$$svc; \
		kind load docker-image $$image --name $(CLUSTER); \
	done
	@echo "==> $(AGENT_IMAGE)"
	docker build -t $(AGENT_IMAGE) agent
	kind load docker-image $(AGENT_IMAGE) --name $(CLUSTER)

status: ## Show nodes and the demo deployments, pods and services
	$(KUBECTL) get nodes
	$(KUBECTL) -n $(NAMESPACE) get deployments,pods,services -o wide

gitops-status: ## Show the Argo CD applications (sync and health)
	$(KUBECTL) -n $(ARGOCD_NS) get applications -o wide

# The Secret is built from the files in $(SECRETS_DIR) and applied straight to the cluster: it is
# never written to disk or Git. $$(cat f) strips the trailing newline; <(...) keeps the values out of
# the process list. Restarting the pod makes it read the new values (envFrom is read at start).
agent-secrets: SHELL := /bin/bash
agent-secrets: ## Create/update Secret kubesentinel-agent from ~/.secrets (never in Git)
	@for f in groq_api_key slack_bot_token slack_app_token slack_channel_id github_token; do \
		test -s $(SECRETS_DIR)/$$f || { echo "missing or empty: $(SECRETS_DIR)/$$f"; exit 1; }; \
	done
	@$(KUBECTL) get namespace $(AGENT_NS) >/dev/null 2>&1 || $(KUBECTL) create namespace $(AGENT_NS)
	@$(KUBECTL) -n $(AGENT_NS) create secret generic kubesentinel-agent \
		--from-file=GROQ_API_KEY=<(printf '%s' "$$(cat $(SECRETS_DIR)/groq_api_key)") \
		--from-file=SLACK_BOT_TOKEN=<(printf '%s' "$$(cat $(SECRETS_DIR)/slack_bot_token)") \
		--from-file=SLACK_APP_TOKEN=<(printf '%s' "$$(cat $(SECRETS_DIR)/slack_app_token)") \
		--from-file=SLACK_CHANNEL_ID=<(printf '%s' "$$(cat $(SECRETS_DIR)/slack_channel_id)") \
		--from-file=GITHUB_TOKEN=<(printf '%s' "$$(cat $(SECRETS_DIR)/github_token)") \
		--dry-run=client -o yaml | $(KUBECTL) apply -f -
	@$(KUBECTL) -n $(AGENT_NS) delete pod -l app=agent --ignore-not-found >/dev/null

agent-logs: ## Follow the agent's logs
	$(KUBECTL) -n $(AGENT_NS) logs -f deploy/agent --tail=100

# Only the human-readable step lines (DEMO_LOG=true in the agent Deployment), without the marker.
agent-demo-logs: ## Follow only the agent's demo step lines (one line per step)
	@$(KUBECTL) -n $(AGENT_NS) logs -f deploy/agent --tail=200 | grep --line-buffered ' DEMO ' | sed -u 's/ DEMO / /'

load: ## Send 2 checkouts/s to api from inside the cluster for DURATION (default 5m)
	$(KUBECTL) -n $(NAMESPACE) delete job checkout-load --ignore-not-found --wait
	sed 's/__DURATION__/$(DURATION)/' chaos/load/checkout-load.yaml | $(KUBECTL) apply -f -
	@echo "Follow it with: $(KUBECTL) -n $(NAMESPACE) logs -f job/checkout-load"

load-stop: ## Stop the load generator
	$(KUBECTL) -n $(NAMESPACE) delete job checkout-load --ignore-not-found

cluster-down: ## Destroy the kind cluster
	terraform -chdir=$(TF_DIR) destroy -auto-approve -input=false -var cluster_name=$(CLUSTER)
