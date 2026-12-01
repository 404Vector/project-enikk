# ADR-0060: 소유자 PC 의 ComfyUI 를 도구 서버로 쓴다

- 상태: 승인
- 날짜: 2026-12-01
- 관련: ADR-0037, ADR-0039, ADR-0043, ADR-0044, ADR-0055, ADR-0056, I-05, I-09

> 결정은 2026-12-01 소유자가 Slack 스레드에서 확정했다(중계 서버안 찬성, 소유자 본인의 로컬이므로 워크플로 제한 없이 모두 연다).

## 배경

- 소유자가 윈도우 PC(`desktop-ryzen5600gt-3060ti`, RTX 3060 Ti)에서 ComfyUI 를 돌린다. tailnet 주소 `http://desktop-ryzen5600gt-3060ti.tailddb3a7.ts.net:10007` 이고, 인증이 없다.
- 소유자는 Comfy-Org 의 `comfy-mcp`(stdio, 윈도우 exe, comfy-cli 기반) 설정을 주며 이것으로 그림 생성 도구를 만들어 리타에게 주기를 원했다.
- 에이전트는 맥의 클러스터에서 돈다. 윈도우 exe 를 실행할 수 없고, 클러스터의 Pod 는 맥의 Tailscale 을 거쳐 tailnet 에 닿는다(ADR-0055).
- API 비용은 없지만 한 장에 수십 초 이상 걸릴 수 있고, PC 가 꺼지면 닿지 않는다.

## 검토한 대안

- **`comfy-mcp` 를 컨테이너에서 그대로 돌림**: 도구를 직접 만들 필요가 없다. 그러나 comfy-cli 와 로컬 ComfyUI 설치를 전제로 하고(노드 설치 같은 관리 기능 포함), stdio 를 HTTP 로 옮기는 층이 더 필요하며, 결과 파일을 스레드 tmp 로 가져오는 길이 없다. → 기각.
- **미리 등록한 워크플로의 빈칸만 채우는 도구**: 커스텀 노드가 PC 에서 코드를 돌릴 수 있는 위험을 줄인다. 소유자가 자기 로컬이니 제한 없이 열기를 원했다. → 기각.
- **ComfyUI HTTP API 를 직접 부르는 MCP 서버 `enikk-comfyui`**: 지금 도구 서버의 틀(gateway 뒤, 작업 토큰, 공유 볼륨)에 맞는다. → 채택.

## 결정

### 1. 서버
- 새 앱 `enikk-comfyui`(`src/apps/comfyui`, 차트 `deploy/helm/comfyui`). gateway 의 `/mcp/comfyui` 로만 닿는다(I-05). ComfyUI 주소는 차트 값 `baseUrl`.
- 비밀값이 없다. ComfyUI 가 키를 받지 않는다.

### 2. 도구와 토큰
- 아홉 개를 모두 연다(§4 의 `comfy_generate` 를 더해 열 개): `comfy_run`(API 형식 워크플로 아무것이나 실행, 직접 또는 스레드의 JSON 파일), `comfy_result`(오래 걸린 실행의 결과 받기), `comfy_upload_image`(스레드의 이미지를 ComfyUI 입력 폴더로), `comfy_status`, `comfy_models`, `comfy_nodes`, `comfy_history`, `comfy_interrupt`, `comfy_free`. 워크플로 내용은 제한하지 않는다.
- 한 호출은 실행을 최대 290초 기다린다. 끝나지 않으면 `running` 과 `prompt_id` 를 돌려주고, `comfy_result` 로 나중에 받는다. gateway 경로의 제한 시간은 330초다.
- 이 서버는 공유 볼륨을 읽고 쓰며, 그 Service 는 gateway 없이도 닿는다(ADR-0044 §5). 그래서 Unity 중계·파일 서버와 같이 core 의 작업 토큰을 다시 확인하고(`enikk_core_client.mcp_tokens`), 세션은 헤더가 아니라 토큰에서 얻는다. core 의 공개 키만 읽으므로 core 토큰을 마운트하지 않는다.
- 도구는 리타와 에닉에게 준다.

### 3. 파일
- 입력(업로드할 이미지, 워크플로 JSON)은 부른 스레드의 tmp 나 worktree 안에서만 읽는다.
- 결과는 출력 노드의 모든 파일(이미지, 영상, 오디오, 미리보기)을 `/data/tmp/<세션>/comfyui/` 에 받는다. 파일 하나는 최대 `maxFileMb`(200MB). 파일이 아닌 출력(글 등)은 결과에 그대로 담는다.
- ComfyUI 가 돌려주는 내용은 신뢰하지 않는 입력이다.

### 4. 기본 모델 (2026-12-01 추가)
- 소유자가 쓰는 모델을 기본값으로 둔다: 이미지 모델 `qwen_image_2.1_int8_convrot.safetensors`, 텍스트 인코더 `qwen3vl_8b_w4a8.safetensors`(Qwen3-VL 8B, W4A8, CLIPLoader 형식 `qwen_image`), VAE `qwen_image_2.1_vae_bf16.safetensors`. 차트 값 `defaults` 에서 바꾼다.
- 도구 `comfy_generate` 가 이 모델로 워크플로를 만들어 돌린다: `TextEncodeQwenImage21` → `KSampler`(euler, simple, 25단계, cfg 1, ComfyUI 공식 템플릿 값) → `VAEDecode` → `SaveImage`. 크기·단계·cfg·시드는 호출 인자로 바꾸고, 시드를 비우면 무작위로 정해 결과에 적는다.
- 참조 이미지(최대 4장)는 ComfyUI 입력 폴더 `enikk/` 에 올려 인코더의 `images.image_N` 에 잇고, 잠재는 인코더가 첫 참조 크기로 만든 것을 쓴다.
- 배포 뒤 같은 그래프로 시험했다(2026-12-01): 1024×1024 생성 40초, 참조 한 장 편집 56초. 편집 결과는 색이 과하고 거칠어 설정을 더 맞춰야 한다.
- 다른 모델이나 그래프는 `comfy_run` 으로 돌린다.

## 근거

- 도구 서버의 틀은 imagegen·Unity 중계·파일 서버·로컬 LLM 이 이미 갖췄다. 새 보안 경계가 생기지 않는다.
- ComfyUI HTTP API(`/prompt`, `/history/{id}`, `/view`, `/upload/image`, `/object_info`, `/models`, `/system_stats`, `/queue`, `/interrupt`, `/free`)는 ComfyUI 서버의 기본 경로다.

## 결과

- 리타가 소유자의 로컬 모델과 워크플로로 비용 없이 그림을 만들 수 있다. 대신 느리고, PC 가 꺼지면 도구가 실패한다.
- 워크플로를 제한하지 않으므로, 도구를 받은 세션은 ComfyUI 에 설치된 커스텀 노드가 할 수 있는 일을 소유자 PC 에서 할 수 있다. 소유자가 감수했다.
- ComfyUI 는 인증이 없어 tailnet 의 다른 기기도 같은 주소를 쓸 수 있다. 이 서버는 그 위험을 늘리지도 줄이지도 않는다.
- 모델의 라이선스(예: 비상업 연구용)는 소유자가 판단한다. 서버는 검사하지 않는다.
- 호출 기록은 서버 로그와 ComfyUI 의 기록뿐이다. Langfuse 트레이스는 없다.

## 되돌리기

- 차트 값 `enabled: false` 로 멈추고, 에이전트 정의에서 `comfyui` 를 빼면 도구가 사라진다.

## 재검토 조건

- ComfyUI 에 인증을 붙이거나 주소가 바뀔 때.
- 소유자 외의 사람이 같은 ComfyUI 를 쓰게 될 때.
- 결과를 Langfuse 에 남기거나 하루 사용량을 제한해야 할 때.
