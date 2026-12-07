# 배포 검토

## 비교 범위

기존 코어와 배포본의 공통 파일을 바이트 단위로 비교했다. 엔진, v3 세션, 탐색·정제, 패치·세그먼트, 근거 검증, 호출 예산, 관측·타입 계약 및 검증된 BALANCED 설정은 동일하다. 탐색은 원본과 같이 `refine_v2` 및 `SearchPlan`을 재사용한다.

| 변경 파일 | 차이 |
| --- | --- |
| `src/rag_defense/__init__.py`, `config.py` | 패키지 리소스에서 기존 BALANCED 설정을 읽는 함수와 export를 추가했다. `DefenseConfig` 기본값은 그대로 유지했다. |
| `src/rag_defense/integration.py` | 프로젝트의 평가·Replay 레코드 변환 전용 `read_mapped_request`와 Replay 의존성을 제외했다. 토큰 렌더, 최초 생성, opaque ID 및 저장 입력 대조를 유지했다. |
| `src/rag_defense/adapters/` | GPU 파일럿에서 분리한 로컬 워커·엄격 판정 및 기존 호스트 콜백 연결을 제공한다. 서비스 정책과 모델은 명시적으로 주입한다. |
| 패키징, 예제, 테스트 | 독립 설치와 외부 호스트 연동을 검증하기 위해 추가했다. |

배포 디렉터리를 게시 대상으로 제한한다. 원본 실험 저장소, 팀원 데이터 또는 상위 경로를 게시 목록에 추가하지 않는다. 대상 GitHub 저장소와 브랜치가 지정되면 게시 범위를 확인한다. 배포 라이선스는 원본에 명시된 파일을 찾지 못해 별도로 지정하지 않았다.

## 게시 후보 파일

```text
.gitignore
MANIFEST.in
README.md
RELEASE_CHECK.md
examples/cpu_smoke.py
examples/rag_integration.py
pyproject.toml
src/rag_defense/__init__.py
src/rag_defense/adapters/__init__.py
src/rag_defense/adapters/callable.py
src/rag_defense/adapters/execution.py
src/rag_defense/adapters/local_judges.py
src/rag_defense/adapters/local_worker.py
src/rag_defense/adapters/timed.py
src/rag_defense/adapters/transformers_judge.py
src/rag_defense/adapters/verdicts.py
src/rag_defense/budget.py
src/rag_defense/config.py
src/rag_defense/defense.v3.balanced.yaml
src/rag_defense/engine.py
src/rag_defense/fingerprint.py
src/rag_defense/integration.py
src/rag_defense/interfaces.py
src/rag_defense/observer.py
src/rag_defense/patch.py
src/rag_defense/probe.py
src/rag_defense/search.py
src/rag_defense/segment.py
src/rag_defense/types.py
src/rag_defense/v3.py
src/rag_defense/verify.py
src/rag_defense/version.py
tests/test_integration_example.py
tests/test_optional_adapters.py
```

## 검증 기록

- Python 3.11과 기존 pip·setuptools·wheel로 로컬 wheel을 빌드했다. 네트워크 인덱스와 의존성 해석을 끄고 검증용 격리 환경에 방금 빌드한 wheel만 설치했다. 현재 디렉터리를 `/`로 바꾸고 Python 격리 모드에서 import가 검증 환경의 `site-packages`를 참조하는지와 BALANCED 설정을 읽는지 확인했다.
- CPU 설치 스모크 테스트 5개가 통과했다. 정상 응답 유지, 입력 정책 불확실 또는 출력 정책 미설정 시 탐색 금지, 근거 검증 실패와 출력 정책 불확실 시 원본 유지, 정제 실패 시 같은 서명의 승인본 반환을 확인했다.
- 선택 어댑터·실제 RAG 연결 예제에 대한 별도 테스트 6개가 통과했다. 실제 토큰 캡처 대조 및 ID 변환, 정책 누락, 엄격한 판정 파싱, 원문 인용 좌표와 로컬 워커 타임아웃을 합성 입력으로 확인했다.
- 게시 후보 34개와 wheel 내부 경로를 대조했다. 공통 Python 모듈 16개와 BALANCED 설정은 원본과 바이트 단위로 일치했다. 3개 공통 Python 파일의 차이는 위 표에 기록했다. 게시 후보에 원시 결과, 팀원 데이터, 모델, 가상환경 또는 캐시가 없음을 목록으로 확인했다. 키·인증정보 패턴 또는 런타임 프로젝트 경로 의존성은 발견되지 않았다.
- 이 배포본의 GPU 모델 추론, 실제 서비스 정책, 독립 모델 품질 및 Python 3.10 런타임 실행은 미검증이다. Python 3.10 문법 호환은 파서로 확인했다. 외부 평가와 신규 공격 실험은 미실행이다.
