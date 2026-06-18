#!/usr/bin/env bash
# deploy.sh — build, push, and roll out leader and/or sub-agent images
#
# Usage:
#   ./deploy.sh            # deploy both leader and sub-agent
#   ./deploy.sh leader     # deploy leader only
#   ./deploy.sh sub-agent  # deploy sub-agent only

set -euo pipefail

REGISTRY="us-central1-docker.pkg.dev/reinforce-labs-assessment"
LEADER_IMAGE="$REGISTRY/reinforce-labs-assessment-leader/leader:latest"
SUB_AGENT_IMAGE="$REGISTRY/reinforce-labs-assessment-sub-agent/sub-agent:latest"
NAMESPACE="research"

TARGET="${1:-both}"

build_leader() {
    echo "==> Building leader..."
    docker build --platform linux/amd64 -t "$LEADER_IMAGE" -f Dockerfile.leader .
    echo "==> Pushing leader..."
    docker push "$LEADER_IMAGE"
}

deploy_leader() {
    echo "==> Applying leader-deployment.yaml..."
    kubectl apply -f k8s/leader-deployment.yaml
    echo "==> Restarting leader pods..."
    kubectl rollout restart deployment/leader-agent -n "$NAMESPACE"
    kubectl rollout status deployment/leader-agent -n "$NAMESPACE"
    echo "==> Leader deployed."
}

build_sub_agent() {
    echo "==> Building sub-agent..."
    docker build --platform linux/amd64 -t "$SUB_AGENT_IMAGE" -f Dockerfile.sub_agent .
    echo "==> Pushing sub-agent..."
    docker push "$SUB_AGENT_IMAGE"
}

case "$TARGET" in
    leader)
        build_leader
        deploy_leader
        ;;
    sub-agent)
        build_sub_agent
        echo "==> Sub-agent image pushed. New jobs will use it automatically."
        ;;
    both)
        build_leader
        build_sub_agent
        deploy_leader
        echo "==> Sub-agent image pushed. New jobs will use it automatically."
        ;;
    *)
        echo "Usage: $0 [leader|sub-agent|both]"
        exit 1
        ;;
esac

echo ""
echo "==> Done. Leader pods:"
kubectl get pods -n "$NAMESPACE" -l app=leader-agent -L role
