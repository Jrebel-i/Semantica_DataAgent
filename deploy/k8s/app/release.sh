#!/usr/bin/env bash
# 构建、推送并部署 dataagent 应用镜像。
#
# 构建在集群 worker 节点上完成，不依赖本机的 Docker Desktop：
#   1. 用 `git archive` 从 HEAD 打一份干净快照（不带 .git / node_modules / .venv）；
#   2. 送到 worker 节点，用节点上的 docker 构建并推送到集群内 registry；
#   3. 更新清单里的镜像 tag，经有 kubectl 的主机 apply，等待 rollout。
#
# 用法：
#   deploy/k8s/app/release.sh              # tag 取当前 HEAD 的 7 位短 sha
#   deploy/k8s/app/release.sh 66975a3      # 指定 tag
#   deploy/k8s/app/release.sh --no-deploy  # 只构建并推送
#
# 前置条件：
#   - 本机可 ssh 到 BUILD_HOST 与 DEPLOY_HOST；
#   - BUILD_HOST 已装 docker，并把 registry 配进 insecure-registries
#     （/etc/docker/daemon.json: {"insecure-registries": ["172.16.242.124:31640"]}）。
set -euo pipefail

REPO_ROOT=$(git rev-parse --show-toplevel)
REGISTRY=${REGISTRY:-172.16.242.124:31640}
IMAGE=${IMAGE:-$REGISTRY/dataagent-app}
BUILD_HOST=${BUILD_HOST:-ec2-user@172.16.242.152}   # worker-04
DEPLOY_HOST=${DEPLOY_HOST:-baize@172.16.242.124}    # 有 kubectl 的主机
NAMESPACE=${NAMESPACE:-semantica-dataagent}
DEPLOYMENT=${DEPLOYMENT:-dataagent}
NODE_PORT=${NODE_PORT:-31630}
REMOTE_BUILD_ROOT=${REMOTE_BUILD_ROOT:-sda-release}
REMOTE_DEPLOY_ROOT=${REMOTE_DEPLOY_ROOT:-sda-deploy}
DOCKER=${DOCKER:-sudo docker}
KEEP_BUILDS=${KEEP_BUILDS:-3}

DO_DEPLOY=1
TAG=""
for arg in "$@"; do
  case "$arg" in
    --no-deploy) DO_DEPLOY=0 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    -*) echo "未知参数: $arg" >&2; exit 2 ;;
    *) TAG=$arg ;;
  esac
done
TAG=${TAG:-$(git -C "$REPO_ROOT" rev-parse --short=7 HEAD)}
FULL_IMAGE="$IMAGE:$TAG"

cd "$REPO_ROOT"

if [[ -n $(git status --porcelain) ]]; then
  echo "警告: 工作区有未提交改动，镜像将按 HEAD ($(git rev-parse --short=7 HEAD)) 构建，不含这些改动。" >&2
fi

echo "==> 镜像 $FULL_IMAGE"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/sda-release.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

echo "==> 导出 HEAD 快照"
git archive --format=tar.gz -o "$WORK/context.tar.gz" HEAD
ls -lh "$WORK/context.tar.gz" | awk '{print "    上下文大小:", $5}'

echo "==> 送到 $BUILD_HOST 构建"
scp -q "$WORK/context.tar.gz" "$BUILD_HOST:$REMOTE_BUILD_ROOT/context-$TAG.tar.gz"
# ssh -n 断开 stdin：远端 docker 进程不再继承输入流，避免构建完成后会话挂住不返回。
ssh -n "$BUILD_HOST" "set -e
  root=\$HOME/$REMOTE_BUILD_ROOT
  dir=\$root/src-$TAG
  mkdir -p \"\$root\"
  rm -rf \"\$dir\"
  mkdir -p \"\$dir\"
  tar xzf \"\$root/context-$TAG.tar.gz\" -C \"\$dir\"
  rm \"\$root/context-$TAG.tar.gz\"
  cd \"\$dir\"
  $DOCKER build -f deploy/k8s/app/Dockerfile -t $FULL_IMAGE . 2>&1 | tail -n 5
  $DOCKER push $FULL_IMAGE 2>&1 | tail -n 3
"

echo "==> 清理节点上的旧构建目录（保留最近 $KEEP_BUILDS 份）"
ssh "$BUILD_HOST" "cd \$HOME/$REMOTE_BUILD_ROOT 2>/dev/null && ls -1dt src-* 2>/dev/null | tail -n +\$(( $KEEP_BUILDS + 1 )) | xargs -r rm -rf"

DIGEST=$(ssh "$BUILD_HOST" "$DOCKER image inspect --format='{{index .RepoDigests 0}}' $FULL_IMAGE")
echo "==> 推送结果 $DIGEST"

if (( ! DO_DEPLOY )); then
  echo "==> 已跳过部署（--no-deploy）"
  exit 0
fi

echo "==> 更新清单镜像引用"
MANIFEST="$REPO_ROOT/deploy/k8s/app/application.yaml"
python3 - "$MANIFEST" "$FULL_IMAGE" <<'PY'
import re, sys
path, image = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
new, n = re.subn(r"(?m)^(\s*image:\s*)\S*dataagent-app:\S*$", r"\g<1>" + image, text)
if n != 1:
    sys.exit(f"application.yaml 中 dataagent-app 镜像行匹配 {n} 次，期望 1 次")
open(path, "w", encoding="utf-8").write(new)
print("    " + image)
PY

echo "==> 同步清单到 $DEPLOY_HOST 并 apply"
for f in application.yaml kustomization.yaml network-policy.yaml rbac.yaml session-namespace.yaml; do
  scp -q "$REPO_ROOT/deploy/k8s/app/$f" "$DEPLOY_HOST:$REMOTE_DEPLOY_ROOT/$f"
done
ssh "$DEPLOY_HOST" "kubectl apply -k \$HOME/$REMOTE_DEPLOY_ROOT" 2>&1 | grep -vE '^\*\*|^$'

echo "==> 等待 rollout"
ssh "$DEPLOY_HOST" "kubectl -n $NAMESPACE rollout status deployment/$DEPLOYMENT --timeout=600s"

echo "==> 运行状态"
ssh "$DEPLOY_HOST" "kubectl -n $NAMESPACE get pods -l app=$DEPLOYMENT -o wide --no-headers
kubectl -n $NAMESPACE logs deployment/$DEPLOYMENT --tail=200 2>/dev/null | grep -E 'version (before|after)|backup:' | tail -n 5"

echo "==> 健康检查"
for path in /healthz /; do
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "http://172.16.242.124:$NODE_PORT$path" || true)
  echo "    http://172.16.242.124:$NODE_PORT$path -> $code"
done

echo "==> 完成: $FULL_IMAGE"
echo "    回滚: 把 deploy/k8s/app/application.yaml 的 image 改回上一版再 apply；"
echo "    若跨了数据库迁移，先按 docs/infrastructure.md 的「回滚」恢复迁移前备份。"
