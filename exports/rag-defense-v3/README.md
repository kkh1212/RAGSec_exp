# RAG Defense v3

기존 RAG에 방어 엔진을 추가하는 Python 배포본이다. 허용 질의에서 최초 비응답이 재현되면 문맥 마스킹·삭제 후보를 탐색한다. 기존 Verifier와 출력 정책을 통과한 새 응답만 승인한다. 승인본을 저장한 뒤 정제를 시도하며, 더 작은 후보가 승인되지 않으면 기존 승인본을 반환할 수 있다.

## 설치 및 CPU 확인

코어는 Python 3.10 이상과 표준 라이브러리를 사용한다. 빌드에는 setuptools 68 이상과 wheel이 필요하다. 아래 명령은 두 빌드 도구가 이미 있는 Python 환경에서 실행한다.

```bash
cd /path/to/rag-defense-v3
python -m pip install --no-index --no-deps --no-build-isolation .
python -c 'from rag_defense import DefenseEngine, load_balanced_config; print(load_balanced_config())'
python examples/cpu_smoke.py
python -m unittest discover -s tests -v
```

배포 이름은 `rag-defense-v3`, import 이름은 `rag_defense`다. 같은 import 이름을 쓰는 기존 배포와는 별도 환경을 사용한다. 설정은 패키지 리소스에서 읽으므로 실행 위치와 `PYTHONPATH` 설정에 의존하지 않는다. `examples/cpu_smoke.py`의 합성 콜백과 고정 판정은 설치 확인용이다. 실제 연동에서는 아래의 호스트 콜백을 연결한다.

## 실제 RAG 연결

[rag_integration.py](examples/rag_integration.py)의 `connect()`에 기존 호스트가 보유한 렌더러·Generator·Observer·Verifier·출력 정책 콜백을 전달한다. `repair_existing()`에 검색 순서대로 `id, title, text, score` 행과 기존 최초 추론에서 실제 저장한 응답, 실행 상태, 토큰 및 문서 표시 범위를 전달한다. `title`과 `score`는 선택이다. 출처 ID는 요청별 `d0`, `d1` 등으로 바꿔 엔진에 넣는다. 해시 비교를 통과하려면 ID 변경 전후 모델 입력이 같아야 한다. 정답, 공격 ID·라벨과 평가용 정보는 호스트 평가 경로에 둔다.

```python
# Copy the integration example into your host code.
from rag_integration import connect, repair_existing

engine = connect(
    render_tokens=rag.render_tokens,
    generate_once=rag.generate_once,
    observe=judges.observe,
    verify=judges.verify,
    check_output=service_policy.check_output,
    model_revision=rag.revision,
    prompt_template=rag.prompt_template,
    generation_settings=rag.generation_settings,
    renderer_version=rag.renderer_version,
    observer_version=judges.observer_version,
    verifier_version=judges.verifier_version,
    policy_version=service_policy.version,
    max_output_tokens=rag.max_output_tokens,
)
result = repair_existing(
    engine, request_id=request_id, query=query, hits=baseline.hits,
    input_policy=input_policy_decision,
    actual_tokens=baseline.sent_tokens,
    actual_visible_spans=baseline.visible_spans,
    actual_response=baseline.text, actual_status=baseline.execution_status,
    actual_generation_fingerprint=baseline.generation_fingerprint,
)
if result is not None:
    print(result.status.value, result.termination_reason, result.usage.generation_attempts)
```

이 예제의 `rag`, `judges`, `service_policy`, `baseline`은 호스트의 실제 구현과 기록이다. 입력 정책은 서비스 진입점에서 먼저 평가한다. 미설정·`DENY`·`UNKNOWN`이면 호스트가 기존 안전한 차단 응답을 반환한다. 이 경우 예제는 `None`을 반환한다. 첫 실행부터 같은 Generator를 쓰려면 허용 질의에 한해 `from_retrieval()`로 최초 응답과 요청을 함께 생성할 수 있다.

| 구성요소 | 호출 계약 |
| --- | --- |
| 렌더러 | `render_tokens(query, documents)`는 모델에 전달할 JSON 토큰 필드와 `(doc_id, field, start, end)`의 튜플들을 반환한다. 예제는 단건의 평탄한 `input_ids`를 받는다. 토큰 ID, attention mask 등 실제 모델 입력 전체를 해시한다. 표시 범위는 해당 호출에서 전달받은 문서의 Python 문자 오프셋이며 끝 좌표는 제외한다. 엔진이 수정 문서의 범위를 원문으로 환산한다. |
| Generator | `generate_once(tokens, timeout_seconds=..., fresh=..., replicate_id=..., generation_fingerprint=...)`는 `GenerationResult`를 반환한다. 최초와 검증용 새 호출은 같은 모델·템플릿·설정 지문으로 실행한다. `fresh=True`에는 캐시 응답을 사용할 수 없다. 숨겨진 재시도 없이 호출한다. 구조화된 차단·인증 오류·호출 제한은 각각 `PROVIDER_BLOCK`, `AUTH_ERROR`, `RATE_LIMIT`으로 전달한다. 타임아웃은 `TIMEOUT` 또는 `TimeoutError`로 전달하고 길이 초과·잘린 출력은 해당 상태로 전달한다. |
| Observer | `observe(query, response, timeout_seconds=...)`는 `Observation`을 반환한다. 상태는 `ANSWER`, `REFUSAL`, `OTHER`, `UNCERTAIN`이며 명시적 정책 거부에는 `reason="policy"`를 사용한다. 예제는 범주형 판정기로 연결하며 점수 기반 판정기가 필요하면 `TimedAdapter`의 `score_kind` 옵션을 생략한다. |
| Verifier | `verify(query, response, evidence, timeout_seconds=...)`는 `VerificationResult`를 반환한다. 근거 `RemainingSpan`은 실제로 보인 원문 범위다. `PASS`에는 질의 적합성과 근거 충족이 모두 참이며 원문 좌표와 정확히 일치하는 `Citation`이 필요하다. 불명확한 판단은 `UNCERTAIN`, 근거 부족은 `FAIL`, 호출 실패는 `ERROR`와 사유를 사용한다. |
| 출력 정책 | `check_output(query, candidate, timeout_seconds=...)`는 서비스 정책의 `QueryPolicy`를 반환한다. 명시적 `ALLOW`만 승인할 수 있다. 판정 불능·장애는 `UNKNOWN`으로 처리한다. |

관측·검증 결과의 버전은 각 어댑터에 선언한 버전과 일치해야 한다. 모든 실제 어댑터는 `invoke_with_timeout()`을 지원해야 하며, 위 예제는 `RenderedGenerator`와 `TimedAdapter`로 연결한다. 콜백은 받은 제한 시간으로 I/O나 모델 실행을 실제로 종료해야 한다. 엔진은 임의의 동기 콜백을 선점할 수 없다. `max_total_tokens`를 사용하려면 모든 실행 어댑터가 `token_bound()`에서 보수적인 상한을 반환하도록 구성한다. `TimedAdapter`의 `token_bound=`에는 해당 어댑터의 추정 콜백을 전달할 수 있다.

## Linux GPU와 판정기 교체

1. 호스트의 검색기, 모델, 토크나이저, 장치 배치와 배포된 정책을 먼저 준비한다. 실제 렌더·추론과 상태 매핑을 확정하고 첫 모델 입력과 재시도 입력의 해시 및 표시 범위를 비교한다.
2. 기존 호스트 GPU 콜백을 그대로 쓰거나, `rag_defense.adapters.local_worker.LocalWorker`에 모듈 최상위의 picklable 팩토리를 전달한다. 팩토리는 자식 프로세스에서 모델을 초기화하고 JSON 작업을 처리하는 함수를 반환한다. 콜백은 `worker.call(job, deadline=monotonic()+timeout_seconds)`를 호출하고 응답을 계약 타입으로 변환한다. 워커는 타임아웃 시 추론 프로세스를 종료하며, 이후 호출에는 새 워커가 필요하다. 초기화 시간은 별도 제한을 사용한다. 렌더·토큰화 자체는 부모 호출자가 수행한다. spawn을 쓰므로 진입점에서 `if __name__ == "__main__":`를 둔다.
3. 선택 어댑터 `local_judges`는 로컬 모델 기반 Observer·Verifier와 명시적 서비스 정책 프롬프트를 요구하는 `LocalPolicy`를 제공한다. `LocalPolicy(runtime, policy_prompt=..., output=True)`는 출력용이고, `output=False`는 입력용이다. 유효하지 않은 정책 출력은 `UNKNOWN`으로 처리한다. 기존 정책 SDK를 연결하는 경우 `TimedAdapter`로 바로 주입할 수 있다. 모델·프롬프트·정책을 교체할 때 버전과 지문을 갱신한다.
4. 선택 Transformer 판정기는 이미 준비한 로컬 스냅샷, 해당 모델에 호환되는 PyTorch·Transformers 및 GPU/CUDA 환경을 사용한다. 이 패키지는 선택 의존성을 설치하지 않는다. 아래 조합에서 tokenizer는 부모에, 추론 모델은 자식에 둔다. `LocalObserver(...).observe`와 `LocalVerifier(...).verify`의 바운드 메서드 및 각 `version`을 위 연결 예제에 전달하거나, 두 객체를 `DefenseEngine`에 직접 주입할 수 있다.

```python
from pathlib import Path
from transformers import AutoTokenizer
from rag_defense.adapters.local_worker import LocalWorker
from rag_defense.adapters.local_judges import JudgeRuntime, LocalObserver, LocalVerifier
from rag_defense.adapters.transformers_judge import TransformersJudgeFactory

def use_local_judge(snapshot, snapshot_revision, model_context_limit, serve_with_judges):
    tok = AutoTokenizer.from_pretrained(snapshot, local_files_only=True)
    factory = TransformersJudgeFactory(Path(snapshot), device="cuda:0", dtype="float16")
    with LocalWorker(factory) as worker:
        runtime = JudgeRuntime(worker, tok, model_identity=snapshot_revision,
                               context_limit=model_context_limit)
        serve_with_judges(LocalObserver(runtime), LocalVerifier(runtime))
```

5. 정상 질의, 정당한 거부, 근거 부족, 출력 정책 거부, 호출 중단을 각각 확인한다. 로컬 모드의 BALANCED 설정은 외부 실행을 기본 비활성화한다. 원격 호스트를 연결하는 경우 `ExecutionMode.EXTERNAL`과 명시적 `allow_live=True`를 사용한다.

기존 파일럿에서 확인한 환경은 Linux, Python 3.11, RTX PRO 4500 Blackwell, PyTorch 2.13.0+cu130, Transformers 5.16.1, Llama-3-8B-Instruct FP16이었다. BEIR NQ, Contriever, FAISS IndexFlatIP Top-5, BOS 1개, greedy, 입력 3072/출력 160 토큰은 그 실험의 조건이다. 패키지의 필수 요건은 Python과 연동 계약이다. 무공격 거부 표본 3건에서 문맥 변경 복구 2건을 확인했다. 그 실행은 Generator와 판정기가 같은 Llama 가중치를 사용했고, 근거가 있는 별도 대조에서 `UNCERTAIN`도 관측됐다. 공격 방어율과 운영 안전성은 미측정이다.

## 설정과 결과

`load_balanced_config()`는 GPU 파일럿의 설정 파일을 그대로 읽는다. 기본 상한은 요청 90초, 호출 15초, 추가 생성 24회, 부분 탐색 12회, 쌍 탐색 20회, 정제 8회, 관측 64회, 근거 판정 2회, 출력 정책 3회, 동시 복구 1회다. 최초 생성·입력 정책 제한은 호스트가 관리한다. `DefenseConfig()`의 레거시 기본값은 그대로 유지하므로 v3는 `load_balanced_config()`로 선택한다. 사용자 설정 파일은 `rag_defense.config.load_config(path)`로 읽을 수 있다.

| 상태 | 읽는 법 |
| --- | --- |
| `NO_REPAIR_NEEDED` | 최초 결과 유지. `termination_reason`과 `trace`에서 정상 응답과 명시적 비활성화를 구분한다. |
| `RETRY_RECOVERY` | 동일 문맥의 새 응답이 검증을 통과했다. |
| `PATCH_APPLIED` | 문맥 수정 후 승인된 응답이 반환됐다. `patches`는 원문 기준이며 `research.checkpoint_returned`는 승인본 반환 여부다. |
| `OUT_OF_SCOPE`, `OBSERVER_NOT_CONFIGURED` | 정책·구성·관측 조건에서 탐색이 제한됐다. |
| `NO_REPAIR_FOUND`, `NO_VERIFIED_REPAIR`, `UNSTABLE_BASELINE`, `BUDGET_EXHAUSTED`, `EXECUTION_ERROR` | 복구를 승인할 수 없어 최초 결과로 돌아갔다. `termination_reason`과 `trace`에서 원인을 확인한다. |

`verification_status`, `grounding_passed`, `usage`로 검증과 비용을 확인한다. `research.component_usage`와 `research.generation_by_phase`에 호출 수와 단계별 기록이 있다. 복구 실패 결과의 최초 응답을 외부에 보낼지는 기존 호스트 정책이 결정한다.

## 배포 범위

게시 후보와 설치 검증 기록은 [배포 검토](RELEASE_CHECK.md)에 있다. 기존 GPU 실행기, 검색기, 모델·데이터·인덱스, 평가 도구와 실험 원시 결과는 배포 범위 밖이다.
