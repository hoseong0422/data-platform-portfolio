#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Kafka Connect SMT 빌드.
#
# 호스트 JDK 에 의존하지 않도록 도커로 빌드한다. 누가 어디서 돌려도 같은 결과가 나와야 한다.
#
# 산출물:
#   date-sharded-topic/target/date-sharded-topic.jar
#   fixed-schema-json/target/fixed-schema-json.jar
#   logstash-timestamp/target/logstash-timestamp.jar
#   timestamp-not-today/target/timestamp-not-today.jar
#   key-value-array/target/key-value-array.jar
#   field-default/target/field-default.jar
#   field-condition/target/field-condition.jar
#   drop-rule/target/drop-rule.jar
#   dlq-replay/target/dlq-replay.jar
#
# 사용법:
#   ./build.sh                       빌드 + 테스트
#   ./build.sh --values [release]    빌드 후 그 릴리스의 ConfigMap values(base64) 를 표준출력으로 찍는다
#                                    release: service-c(기본) | service-b
#
# 배포 절차는 README.md §6 을 본다. 이 스크립트는 jar 를 만들 뿐 배포하지 않는다.
# ---------------------------------------------------------------------------
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAVEN_IMAGE="maven:3.9-eclipse-temurin-17"
M2_CACHE="${SMT_M2_CACHE:-${HOME}/.m2-org-smt}"
EMIT_VALUES="${1:-}"
RELEASE="${2:-service-c}"
ALL_JARS="date-sharded-topic fixed-schema-json logstash-timestamp timestamp-not-today key-value-array field-default field-condition drop-rule dlq-replay"

# 릴리스별로 싣는 jar 와 파드 안 경로. 워커가 쓰지 않는 jar 는 싣지 않는다(ConfigMap 1MiB 제한).
# 경로는 initContainer 가 SMT 를 복사하는 커넥터 디렉터리다(service-c 과 같이 커넥터와 같은 디렉터리).
case "${RELEASE}" in
  service-c)         JARS="date-sharded-topic fixed-schema-json logstash-timestamp timestamp-not-today"; POD_DIR="/opt/connectors/bq-aiven" ;;
  service-b)       JARS="key-value-array";                      POD_DIR="/opt/connectors/gcs-aiven" ;;
  *) printf '[smt/build] 알 수 없는 release: %s (service-c|service-b)\n' "${RELEASE}" >&2; exit 2 ;;
esac

log() { printf '[smt/build] %s\n' "$*" >&2; }

# jar MANIFEST 에 심을 커밋. dirty 면 표시해서 "어디서 나온 jar 인지" 가 남게 한다.
GIT_COMMIT="$(git -C "${HERE}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
# --porcelain 은 수정·스테이징·untracked 를 전부 잡는다. git diff 만 쓰면 신규 파일을 놓쳐
# 커밋되지 않은 코드로 만든 jar 이 깨끗한 커밋에서 나온 것처럼 보인다.
if [[ -n "$(git -C "${HERE}" status --porcelain -- "${HERE}" 2>/dev/null)" ]]; then
  GIT_COMMIT="${GIT_COMMIT}-dirty"
fi
log "git.commit=${GIT_COMMIT}"

mkdir -p "${M2_CACHE}"

# 🔴 clean 을 뺴면 안 된다. maven-jar-plugin 의 forceCreation 기본값이 false 라
#    클래스가 그대로면 jar 를 다시 만들지 않고, MANIFEST 의 Git-Commit 이 이전 빌드 값으로
#    남는다. 출처 추적이 목적인데 그 값이 거짓말을 하게 된다(실측으로 확인).
log "maven clean package (${MAVEN_IMAGE})"
docker run --rm \
  -v "${HERE}":/w -w /w \
  -v "${M2_CACHE}":/root/.m2 \
  "${MAVEN_IMAGE}" mvn -B -q -Dgit.commit="${GIT_COMMIT}" clean package

for j in ${ALL_JARS}; do
  f="${HERE}/${j}/target/${j}.jar"
  [[ -f "$f" ]] || { log "!! ${j}.jar 이 생성되지 않았다"; exit 1; }
  log "$(printf '%-20s %7d B  md5=%s' "${j}.jar" "$(wc -c <"$f")" "$(md5 -q "$f" 2>/dev/null || md5sum "$f" | cut -d' ' -f1)")"
done

if [[ "${EMIT_VALUES}" == "--values" ]]; then
  # k8s-manifests 의 kafka-connect-<release>-plugins-values.yaml 내용.
  # 손으로 base64 를 만들지 않는다 — 한 글자만 틀려도 파드가 조용히 잘못된 jar 를 싣는다.
  echo "# Kafka Connect (${RELEASE}) — 사내 빌드 SMT jar (base64)"
  echo "#"
  echo "# 🔴 이 파일은 kafka-connect/smt/build.sh --values 로 생성한다. 직접 편집하지 않는다."
  echo "#    (example-org/platform)"
  echo "#"
  echo "# kafka-connect-${RELEASE}-values.yaml 과 **함께** 넘긴다. 가독성 때문에 분리했을 뿐"
  echo "# 하나의 릴리스에 속한다. 클래스명을 바꿨다면 반드시 같은 PR 로 올린다 —"
  echo "# 따로 올리면 그 사이에 태스크가 ClassNotFoundException 으로 죽는다."
  echo "#"
  echo "# 생성 커밋: ${GIT_COMMIT}"
  echo "# base64 는 눈으로 검증할 수 없으므로 md5 를 같이 남긴다. 배포 후 대조:"
  echo "#   kubectl exec <pod> -n kafka-connect -- md5sum ${POD_DIR}/<jar>"
  for j in ${JARS}; do
    printf '#   %-22s %s\n' "${j}.jar" \
      "$(md5 -q "${HERE}/${j}/target/${j}.jar" 2>/dev/null || md5sum "${HERE}/${j}/target/${j}.jar" | cut -d' ' -f1)"
  done
  echo "pluginFiles:"
  for j in ${JARS}; do
    printf '  %s.jar: %s\n' "$j" "$(base64 < "${HERE}/${j}/target/${j}.jar" | tr -d '\n')"
  done
fi

log "완료."
