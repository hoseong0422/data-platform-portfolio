# Vector umbrella 차트

공식 Vector Agent 차트를 의존성으로 사용하고 부모 차트가 ConfigMap과 PriorityClass를 생성한다. `values.yaml`과 `configs/vector.yaml`은 공개 예시다.

```sh
helm repo add vector https://helm.vector.dev
helm dependency build .
helm lint .
helm template example-vector .
```

체크포인트는 노드의 `/var/lib/vector`에 저장한다. 같은 노드에서 파드가 재시작되는 경우를 위한 설정이며, 노드 디스크 소실까지 보호하지 않는다. 목적지와 수집 경로는 배포 환경에 맞춰 바꿔야 한다.
