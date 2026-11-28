# ADR-0057: 로컬 모델로 도는 파일 저장소 관리 에이전트 소다

- 상태: 승인
- 날짜: 2026-11-28
- 관련: ADR-0003, ADR-0004, ADR-0037, ADR-0039, ADR-0045, ADR-0052, ADR-0054, ADR-0055, ADR-0056, I-05, I-08, I-10, I-11, I-12, I-16

> 소유자 결정(2026-11-28, Slack 스레드): 새 에이전트, 소유자 노트북의 로컬 모델로 돈다. 모델은 엔진이 직접 부른다(gateway 경유 아님). 구현은 OpenAI Agents SDK. 전용 채널을 둔다. 파일 저장소 전체의 정리·관리를 맡는다. 스케줄러 도구와 `asks: [enikk]` 를 준다. 캐릭터는 소다(NIKKE, 테트라 Maid For You). 지우기는 휴지통 방식(§1·§3), 단위별 진행을 승인했다.

## 배경

- ADR-0056 으로 소유자 노트북의 OpenAI 호환 API(FastFlowLM, `qwen3.5:9b`)를 도구로 쓸 수 있게 됐다. 소유자는 이 모델로 에이전트 하나를 통째로 돌리기를 원한다.
- 측정값(ADR-0056 배경): 출력 약 10.7 토큰/초, 입력 처리 약 420 토큰/초, 도구 호출 정상, 32k 문맥, 한 번에 한 요청, 상시 켜져 있지 않음.
- ADR-0003 은 '새 공급사 = 엔진 구현 하나'로 정했다. `Engine` 에는 `claude`·`gemini` 가 있고 core 는 이미 엔진별로 작업을 맡긴다(`lease_task(engine)`). Gemini 엔진은 구현되지 않았다.
- 지금 플랫폼 도구(기억, 파일 보내기, 위임, 요청, 진단 등)는 `engine-claude` 안에서 Claude Agent SDK 의 도구로 만들어진다. 그러나 실제 일은 `enikk_runtime` 의 포트(`MemoryKeeper`, `ThreadPoster` 등 → core API)가 한다.
- 파일 서버(ADR-0055)는 올리기·받기·목록·지우기만 있다. 지우기 범위(`deletable`)는 에이전트별이 아니라 서버 전체 설정이다.

## 검토한 대안

### 실행 방식
- **runtime-claude 안에 두 번째 엔진으로 넣음**: 앱이 하나로 끝난다. 그러나 runtime-claude 는 Claude CLI·샌드박스·구독 토큰을 가진 Pod 라, 다른 엔진이 같은 프로세스에 들어가면 I-02(구독 토큰은 Claude 엔진 프로세스에만)의 경계가 흐려진다. → 기각.
- **새 runtime 앱 `runtime-openai`**: 엔진 하나에 앱 하나(ADR-0003 의 구조). 비밀값이 없다(로컬 API 는 키가 없다). → 채택.

### 구현
- **OpenAI Agents SDK**: 도구 호출 반복, Streamable HTTP MCP(헤더·도구 필터·제한 시간), Chat Completions 호환 모델(`OpenAIChatCompletionsModel` + `AsyncOpenAI(base_url=…)`), `ModelSettings.extra_body` 를 갖췄다(2026-11-28 문서 확인). → 소유자 결정으로 채택. 첫 단위에서 FastFlowLM 과 실제로 맞는지(도구 호출, `extra_body` 전달) 시험한다.
- **직접 구현**: 의존성이 없지만 반복·MCP·이력을 모두 짜야 한다. → SDK 시험이 실패할 때의 대안.

### 모델 호출 경로
- **gateway 경유(ADR-0004 B안)**: 주소·기록을 한 곳에서. ADR-0004 를 바꿔야 한다. → 소유자 결정으로 기각.
- **직접 호출**: 엔진이 tailnet 주소를 바로 부른다. ADR-0004 를 그대로 둔다. → 채택.

### 지우기
- **`file_delete` 범위를 저장소 전체로 넓힘**: 9B 모델의 판단 실수가 바로 데이터 손실이 된다. `deletable` 이 서버 전체 설정이라 다른 에이전트의 범위도 같이 넓어진다. → 기각.
- **휴지통으로 옮기기**: 소다는 `file_delete` 를 받지 않는다. '지우기'는 `file_move` 로 `.trash/<날짜>/<원래 경로>` 에 옮기는 것이다. 비우기는 소유자가 하거나, 소다가 에닉에게 요청(소유자 허가 카드)한다. → 채택.

## 결정

### 1. 에이전트 정의 `agents/soda.yaml`
- `engine: openai`, `model: qwen3.5:9b`, 프롬프트 `soda`(Langfuse).
- MCP 도구(gateway, I-05): `files` 의 `file_list`·`file_get`·`file_put`·`file_move`, `scheduler` 전부(자기 스케줄만, ADR-0052), `localllm` 은 주지 않는다(자기 모델과 같다).
- 플랫폼 도구: 기억(recall·remember·update_memory·forget_memory), `send_file`, `react`, `ask_agent`(`asks: [enikk]`, ADR-0054). 진단·프롬프트 후보·볼트 쓰기·위임은 주지 않는다.
- 기본 도구(셸·파일·웹)는 주지 않는다. 샌드박스(ADR-0033)는 Claude 엔진 전용이다.
- `limits`: `max_turns: 40`, `timeout_seconds: 3600`.
- 전용 채널과 표시 이름·아이콘은 `config/slack.yaml` 의 `agent_channels`(ADR-0045). 채널은 소유자가 만들고 봇을 초대한다.
- 채널은 `blabla-소다`(`C0CMS0HFQ0H`). 아이콘은 커스텀 이모지 `soda`(NIKKE 팬덤 위키의 소다 일러스트에서 얼굴을 자른 것, 11-28 소유자 등록).
- core 역할 바인딩: `enikk-runtime-openai` 는 `role: runtime`, `engine: openai`, Langfuse 키만 받는다. 파일 서버 `access` 에 `soda: [""]`.

### 2. 엔진 `engine-openai` 와 앱 `runtime-openai`
- `Engine.OPENAI = "openai"`. 새 어댑터 `src/libs/adapters/engine-openai`(OpenAI Agents SDK 는 여기서만 import, import-linter 계약 추가). `ModelEngine` 포트를 구현한다(I-08, I-10).
- 새 앱 `src/apps/runtime-openai`: core 에서 `openai` 작업만 임대하고, 같은 공유 볼륨(ADR-0037 §7)을 마운트한다. 파일 서버의 `file_get`·`file_put` 이 스레드 tmp 를 쓰기 때문이다.
- 모델: `AsyncOpenAI(base_url=<차트 값>, api_key="unused")` + `OpenAIChatCompletionsModel`. 생각 모드는 `extra_body.chat_template_kwargs.enable_thinking` 으로 정하고 기본은 끈다. SDK 의 OpenAI 트레이싱은 끈다.
- MCP: 서버마다 `MCPServerStreamableHttp(<gateway>/mcp/<server>)`, 작업 토큰은 `Authorization` 헤더, 도구는 정의의 `allow` 로 거른다. 제한 시간은 서버별로(파일 900초 등).
- 플랫폼 도구: `enikk_runtime` 의 포트를 그대로 쓰고, SDK 의 함수 도구로 감싼다. 도구 설명과 검사(예: 보낼 수 있는 파일 경로)는 engine-claude 의 것을 `enikk_runtime` 쪽 공통 코드로 옮겨 두 엔진이 같이 쓴다.
  - 구현: `enikk_runtime.platform` 이 기억(remember·update_memory·forget_memory·recall), send_file, react, ask_agent 의 설명·인자·호출을 엔진과 무관하게 갖고, engine-openai 는 이를 SDK 의 `FunctionTool` 로 감싼다. engine-claude 는 같은 설명과 파일 검사를 가져다 쓴다. 작업 공간이 없는 세션은 `<tmp>/<세션>` 의 파일만 보낼 수 있다(파일 서버가 받은 파일을 두는 곳).
  - 실측(2026-11-28): 노트북 모델이 remember 와 ask_agent 를 올바른 인자로 불렀다(각 13~19초). remember 본문에 없는 날짜·버전을 지어 넣는 일이 있어, 소다 프롬프트에 '들은 내용만 적는다'를 둔다.
- 대화 이력(I-11): 스레드 세션마다 SDK 세션(SQLite)을 공유 볼륨의 `sessions/openai/<세션>.db` 에 둔다. 다른 엔진과는 위임 입력·출력만 주고받는다(I-12).
- 모델에 닿지 않으면(연결 오류, 502~504) 작업은 '로컬 모델이 꺼져 있음'으로 실패하고, 그 사유가 채널에 그대로 나간다. 재시도는 하지 않는다.
- 관측: 런타임 프레임워크의 실행 기록(Langfuse 트레이스)을 그대로 쓴다(I-06). SDK 자체의 OpenAI 트레이싱은 끈다.
- 배포 순서: core 는 역할 바인딩의 엔진 값을 검증하므로, `engine: openai` 바인딩은 `Engine.OPENAI` 를 아는 core 가 배포된 뒤 넣는다. 그때까지 차트는 `enabled: false` 다.
- 실측(2026-11-28, runtime Pod): SDK + FastFlowLM `qwen3.5:9b` 로 함수 도구 호출, SQLite 세션 이어 묻기, Streamable HTTP MCP 도구 호출이 모두 동작했다. 도구 한 번을 포함한 첫 답이 8초 안팎.

### 3. 파일 서버 `file_move`
- `file_move(source, destination)`: 같은 저장소 안에서 옮기거나 이름을 바꾼다. 대상이 있으면 거부한다(덮어쓰기 없음). 폴더는 옮기지 않는다(파일만).
- 접근 검사는 기존 `access` 와 같다. 소다의 `access` 는 `[""]`(전체).

### 4. 캐릭터
- 소다(테트라 / Maid For You, 집안일 담당). 한국어판에서 지휘관을 '주인님'이라 부르고, 해요체·말끝 늘이기(~)·'헤헤'를 쓴다(나무위키, 2026-11-28 확인).
- 덜렁대는 설정은 말투에만 쓰고, 동작의 안전은 §1·§3 의 도구 제한이 맡는다.

## 근거

- 엔진별 앱은 ADR-0003 의 구조이고, core 는 이미 엔진별 임대를 지원한다. core 변경은 `Engine` 값과 정의 검증 정도다.
- 직접 호출과 비밀값 없음으로 새 보안 경계가 생기지 않는다. 도구는 모두 gateway 와 작업 토큰을 지난다.
- 휴지통 방식은 모델 실수를 되돌릴 수 있게 한다.

## 결과

- 비용 없이 도는 에이전트가 생긴다. 대신 느리다(한 턴에 수 초~수십 초, 도구 목록과 이력이 길수록 첫 토큰이 늦다). 큰 정리는 스케줄로 돌린다.
- 노트북이 꺼져 있으면 소다는 일하지 못한다.
- 플랫폼 도구 코드가 두 엔진에서 같이 쓰이도록 일부를 `enikk_runtime` 으로 옮긴다.
- 셸·웹 도구가 없어 파일 내용 분석은 받기·읽기 정도로 제한된다(텍스트 파일 내용 읽기 도구가 필요하면 다음 단위).

## 단위 (각각 PR)

1. 파일 서버 `file_move`(ADR-0055 보완).
2. `Engine.OPENAI`, `engine-openai`, `runtime-openai`(MCP 도구만, 플랫폼 도구 없이) + FastFlowLM 실측.
3. 플랫폼 도구(기억·send_file·react·ask_agent) 공통화와 새 엔진 연결.
4. `agents/soda.yaml`, `config/slack.yaml` 채널, 차트·Argo CD·이미지, 프롬프트 후보 `soda`.

## 되돌리기

- 차트 값 `enabled: false`, 정의 삭제. 휴지통 `.trash/` 는 그대로 남는다.

## 재검토 조건

- SDK 가 FastFlowLM 의 도구 호출과 맞지 않을 때 → 직접 구현.
- 더 빠른 모델·기기가 생기거나, 노트북을 쓸 수 없는 시간이 길어질 때.
- 다른 에이전트도 로컬 모델로 돌리려 할 때(모델 경로를 gateway 로 모을지 다시 본다).
