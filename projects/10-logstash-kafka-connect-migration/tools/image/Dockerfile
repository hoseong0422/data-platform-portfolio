# ---------------------------------------------------------------------------
# Kafka Connect 워커 이미지 — 공식 cp-kafka-connect 위에 싱크 플러그인과 사내 SMT 를 굽는다.
#
# 왜 이미지인가 (이전: initContainer wget + SMT ConfigMap base64)
#   · 파드가 뜰 때마다 GitHub 에서 tar 를 받았다. GitHub 장애·rate limit 이면 워커가 못 뜬다.
#   · SMT ConfigMap 을 바꿔도 Deployment 에 checksum annotation 이 없어 파드가 재시작되지 않는다.
#     ArgoCD 는 Synced 인데 워커는 옛 jar 를 계속 쓴다.
#   · 이미지 태그 하나(<cp 버전>-<git sha>)로 플러그인 버전과 SMT 커밋이 함께 고정된다.
#
# 빌드 컨텍스트는 프로젝트 루트다(SMT 소스를 같이 넣어야 한다):
#   docker build -f tools/image/Dockerfile --build-arg GIT_COMMIT=<commit> .
# 공개본에서는 이미지 빌드와 외부 플러그인 다운로드를 검증하지 않았다.
#
# 플러그인 디렉터리 (plugin.path 에 /opt/connectors 를 넣는다. 디렉터리 하나 = 플러그인 하나):
#   /opt/connectors/opensearch-aiven   ES 싱크
#   /opt/connectors/bq-aiven           BigQuery 싱크
#   /opt/connectors/gcs-aiven          GCS 싱크
#   /opt/connectors/org-smt            사내 SMT (DateShardedTopic, FixedSchemaJson, LogstashTimestamp, TimestampNotToday, FieldDefault, FieldCondition, RecordDrop·FieldRemove, DlqReplay)
#   SMT 를 커넥터 디렉터리에 복사하지 않아도 된다 — 플러그인 디렉터리가 달라도 커넥터가
#   transforms.*.type 의 클래스를 찾는다(7.9.2 에서 ES 적재로 확인, 2026-11-10).
#
# JDK 교체 (TICKET, 2026-11-18): 베이스의 Temurin 17.0.15 RPM 을 지우고 Azul Zulu 17.0.21.1 RPM 을 넣는다.
#   이유: Java CVE-2026-114938 (Oracle 2026-11 CPU). cp-kafka-connect:7.9.2 의 Temurin 17.0.15 가 대상이다.
#   JRE 가 아니라 JDK headless 인 이유: 기동 스크립트는 java 만 쓰지만, 운영 문서(AGENTS.md §6-3, CLAUDE.md §1-1)의
#     SMT 빌드 확인이 워커 안의 `jar xf` 를 쓰고(unzip 없음), 장애 때 jcmd·jstack 이 필요하다. 베이스도 JDK 를 깔아 둔다.
#   롤백: values 의 image.tag 를 7.9.2-33c3aed 로 되돌린다.
#   업스트림 복귀: Confluent 가 수정 JDK(17.0.21 이상)로 7.9.x 이미지를 내면 아래 JDK 교체 단계를 지운다.
# ---------------------------------------------------------------------------
# 베이스 고정 (TICKET, 2026-11-18): 태그는 다시 푸시될 수 있어 index digest 로 고정한다.
#   같은 커밋을 나중에 다시 빌드해도 베이스(UBI 패키지, Confluent jar, JDK RPM 이름)가 조용히 바뀌지 않게 하려는 것이다.
#   🔴 CP_VERSION 을 올릴 때는 CP_DIGEST 도 함께 바꾼다. tag@digest 는 digest 가 이기므로 버전만 바꾸면 옛 베이스로 빌드된다
#      → 최종 스테이지에서 베이스의 confluent-kafka RPM 버전이 CP_VERSION 과 다르면 빌드를 실패시킨다.
#   digest 확인: crane digest confluentinc/cp-kafka-connect:<버전>   (multi-arch index digest 를 쓴다)
#   갱신: 루트 CLAUDE.md "고정한 이미지의 보안 패치 확인" 절차를 따른다.
ARG CP_VERSION=7.9.2
ARG CP_DIGEST=sha256:1f356c963f57e15e10c041f58fccdc94ac7aedaa62ecc896006f2c7c58911862

# ── 1) 사내 SMT 빌드 (테스트 포함) ────────────────────────────────────────────
# 빌드 단계 이미지도 digest 로 고정한다(2026-11-18). 최종 이미지에는 /out 의 jar 만 넘어가고 이 JDK 는 넘어가지 않는다.
# 🔴 메이저 17 을 지킨다. 부모 pom 은 --release 없이 source/target 17 이라, 더 높은 JDK 로 컴파일하면
#    17 에 없는 API 를 참조해도 빌드가 통과하고 워커(17)에서 런타임에 터진다.
# 갱신: 루트 CLAUDE.md "고정한 이미지의 보안 패치 확인" 절차를 따른다.
FROM maven:3.9.16-eclipse-temurin-17@sha256:1a352420f7aba21f5ad08df31bab55f74c013fb491f1ae8ab1dd7ff9ed698584 AS smt
ARG GIT_COMMIT=unknown
WORKDIR /w
COPY smt/ /w/
RUN mvn -B -q -Dgit.commit="${GIT_COMMIT}" clean package \
 && mkdir -p /out \
 && cp date-sharded-topic/target/date-sharded-topic.jar \
       fixed-schema-json/target/fixed-schema-json.jar \
       logstash-timestamp/target/logstash-timestamp.jar \
       timestamp-not-today/target/timestamp-not-today.jar \
       field-default/target/field-default.jar \
       field-condition/target/field-condition.jar \
       drop-rule/target/drop-rule.jar \
       dlq-replay/target/dlq-replay.jar /out/

# ── 2) 외부 플러그인 다운로드 + sha256 검증 ──────────────────────────────────
# 🔴 Aiven 은 릴리스에 checksum 파일을 올리지 않는다. 아래 값은 2026-11-10 에 받은 tar 의
#    sha256 이다(처음 받은 값을 기준으로 삼는다). 버전을 올릴 때는 tar 를 받아
#    `shasum -a 256` 으로 새 값을 구해 함께 바꾼다. 값이 다르면 빌드가 실패한다.
# 받기·sha256 확인·tar 해제만 한다. 산출물은 아래 sha256 으로 검증되므로 이 이미지 버전은 결과에 영향이 없다.
# apk add 를 하지 않는다(빌드마다 그 시점 패키지를 받아 digest 고정이 무의미해지고 alpine 저장소 의존이 생긴다).
#   busybox wget 이 https·리다이렉트를 처리한다.
# 갱신: 루트 CLAUDE.md "고정한 이미지의 보안 패치 확인" 절차를 따른다.
FROM alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS plugins
ARG OS_V=3.1.1
ARG OS_SHA256=08c7acff078f2d5ffb9798982e662ec94ce847a94c5327d849aae3a167d46ed9
ARG BQ_V=2.14.0
ARG BQ_SHA256=0eeb4f1ac175fd9e0ac31a6d70c635841294185f3819d1febe0568668e784b11
ARG GCS_V=3.4.2
ARG GCS_SHA256=bf3c529bb9329caebda6258924a8d4a5b204dc83dfb44ef0cac39173408d4119
RUN set -eu; mkdir -p /opt/connectors; cd /tmp; \
    get() { wget -q -O "$1" "$2"; echo "$3  $1" | sha256sum -c -; }; \
    \
    get os.tar  "https://github.com/Aiven-Open/opensearch-connector-for-apache-kafka/releases/download/v${OS_V}/opensearch-connector-for-apache-kafka-${OS_V}.tar" "${OS_SHA256}"; \
    mkdir /opt/connectors/opensearch-aiven; \
    tar -xf os.tar -C /opt/connectors/opensearch-aiven --strip-components=1; \
    \
    get bq.tar  "https://github.com/Aiven-Open/bigquery-connector-for-apache-kafka/releases/download/v${BQ_V}/bigquery-connector-for-apache-kafka-${BQ_V}.tar" "${BQ_SHA256}"; \
    mkdir /opt/connectors/bq-aiven; \
    # 🔴 BQ tar 는 감싸는 디렉터리가 없다. --strip-components 를 쓰면 0개가 풀리고 tar 는 exit 0 이다.
    tar -xf bq.tar -C /opt/connectors/bq-aiven; \
    \
    get gcs.tar "https://github.com/Aiven-Open/cloud-storage-connectors-for-apache-kafka/releases/download/v${GCS_V}/gcs-sink-connector-for-apache-kafka-${GCS_V}.tar" "${GCS_SHA256}"; \
    mkdir /opt/connectors/gcs-aiven; \
    tar -xf gcs.tar -C /opt/connectors/gcs-aiven --strip-components=1; \
    \
    # tar 구조가 바뀌면 조용히 빈 디렉터리가 된다. 실물을 확인하고 죽는다.
    test -f "/opt/connectors/opensearch-aiven/opensearch-connector-for-apache-kafka-${OS_V}.jar"; \
    test -f "/opt/connectors/bq-aiven/kcbq-connector-${BQ_V}.jar"; \
    test -f "/opt/connectors/gcs-aiven/gcs-sink-connector-for-apache-kafka-${GCS_V}.jar"; \
    rm -f /tmp/*.tar

# ── 3) 워커 이미지 ────────────────────────────────────────────────────────────
# SMT 를 맨 마지막 레이어에 둔다. SMT 만 바뀌면 플러그인 레이어(수십 MB)는 캐시를 그대로 쓴다.
FROM confluentinc/cp-kafka-connect:${CP_VERSION}@${CP_DIGEST}
ARG CP_VERSION
RUN v="$(rpm -q --qf '%{VERSION}' confluent-kafka)" \
 && [ "$v" = "${CP_VERSION}" ] \
 || { echo "!! 베이스 confluent-kafka=$v 인데 CP_VERSION=${CP_VERSION} 이다. CP_DIGEST 를 같은 버전의 digest 로 바꿔라"; exit 1; }
# JDK 교체는 플러그인보다, GIT_COMMIT ARG 보다 앞에 둔다(ARG 가 바뀌면 뒤 RUN 캐시가 깨진다).
# 버전 고정 + gpgcheck. 빌드 중 java -version 이 17.0.21.1 이 아니면 실패한다.
# cacerts: Temurin RPM 은 RHEL 시스템 트러스트(/etc/pki/java/cacerts, ca-certificates RPM)를 링크해 썼고,
#   Zulu 는 자체 번들(루트 CA 목록이 다르다)을 쓴다. 신뢰하는 CA 가 바뀌지 않게 시스템 트러스트로 다시 링크한다.
ARG ZULU_VERSION=17.0.21.1
USER root
RUN printf '[zulu-openjdk]\nname=zulu\nbaseurl=https://repos.azul.com/zulu/rpm\ngpgkey=https://assets.azul.com/files/0xB1998361219BD9C9.txt\nenabled=1\ngpgcheck=1\n' > /etc/yum.repos.d/zulu.repo \
 && microdnf -y install "zulu17-ca-jdk-headless-${ZULU_VERSION}" \
 && microdnf -y remove temurin-17-jdk temurin-17-jre \
 && microdnf clean all \
 && ! rpm -qa | grep -qi temurin \
 && ln -sf /etc/pki/java/cacerts "$(dirname "$(readlink -f "$(command -v java)")")/../lib/security/cacerts" \
 && keytool -list -cacerts -storepass changeit >/dev/null \
 && java -version 2>&1 | grep -q "\"${ZULU_VERSION}\"" \
 && jar --version >/dev/null \
 && java -version
USER appuser
ARG GIT_COMMIT=unknown
LABEL org.opencontainers.image.source="https://github.com/example-org/platform" \
      org.opencontainers.image.revision="${GIT_COMMIT}"
COPY --from=plugins /opt/connectors /opt/connectors
COPY --from=smt /out/ /opt/connectors/org-smt/
