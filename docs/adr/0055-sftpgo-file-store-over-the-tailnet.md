# ADR-0055: 소유자의 SFTPGo 파일 저장소를 tailnet 으로 쓴다

- 상태: 승인
- 날짜: 2026-11-28
- 관련: ADR-0013, ADR-0037, ADR-0039, ADR-0043, ADR-0044, ADR-0053, I-05, I-07, I-09

> 결정은 2026-11-28 소유자가 Slack 스레드에서 확정했다(SFTPGo 별도 서버, 맥·윈도우 PC·SFTPGo 를 Tailscale 로 묶음, 구글 Drive 서버는 걷어 냄, 접근 방식은 에닉 추천을 따름). 같은 날 첫 배포 뒤 소유자가 에이전트별 SFTPGo 사용자 대신 '키 하나를 함께 쓰고, 에이전트별 권한은 우리 쪽에서 제한' 으로 바꿨다(§2). ADR-0053 을 대체한다.

## 배경

- ADR-0053 의 구글 Drive 교환은 동작했지만, 소유자는 OAuth 와 비밀값 관리(API 방식)도, 맥 Drive 앱의 동기화 지연(마운트 방식, 같은 날 시험에서 수 분~20분)도 원하지 않았다.
- 소유자는 SFTPGo 2.7.6 을 별도 기기(`desktop-ryzen5600gt-3060ti`)에 세우고, 그 기기와 맥(클러스터), 윈도우 PC(Unity)를 Tailscale 로 묶었다. 웹·REST 는 10001(HTTPS), SFTP 는 10002, WebDAV 는 10003(HTTPS)으로 tailnet 에만 열려 있다.
- 클러스터의 Pod 는 맥의 Tailscale 을 거쳐 MagicDNS 이름을 풀고 세 포트에 닿는다(2026-11-28 확인: `/healthz` 200, SFTP 배너 `SFTPGo_2.7.6`).
- Tailscale 의 신원은 기기 단위라, SFTPGo 에서 보면 클러스터의 모든 에이전트가 같은 '맥'이다.

## 검토한 대안

- **SFTPGo 외부 인증 훅으로 core 의 작업 토큰을 직접 검증**: 에이전트 신원이 SFTPGo 까지 그대로 간다. 그러나 SFTPGo 기기가 클러스터 안의 서비스에 닿아야 해서 클러스터를 tailnet 에 열어야 한다. → 기각.
- **SFTPGo 사용자 하나를 모든 에이전트가 같이 씀**: 단순하다. SFTPGo 의 기록에 에이전트가 드러나지 않는다. → 처음에는 기각했으나 소유자 결정으로 채택(§2). 에이전트 구분과 권한은 파일 서버의 기록과 설정이 맡는다.
- **SFTP 프로토콜로 접속**: 표준이지만 SSH 라이브러리가 하나 더 든다. REST 는 httpx 로 충분하고 업로드를 본문 스트리밍으로 보낸다. → REST 채택.
- **사용자에 묶이지 않은 API 키 하나 + 에이전트별 SFTPGo 사용자**: SFTPGo 는 이런 키 뒤에 `.<사용자>` 를 붙여 그 사용자로 행동하게 한다. 처음 구현(PR #146)은 이 방식이었다. 소유자가 SFTPGo 쪽 사용자·키 관리를 하나로 줄이기를 원해 바꿨다.

## 결정

### 1. 서버와 경로
- 새 앱 `enikk-files`(`src/apps/files`, 차트 `deploy/helm/files`). gateway 의 `/mcp/files` 로만 닿는다. SFTPGo REST 주소는 차트 값 `apiUrl`(`https://desktop-ryzen5600gt-3060ti.tailddb3a7.ts.net:10001/api/v2`).
- gateway 의 이 경로는 큰 파일 때문에 `requestTimeout`·`backendRequestTimeout` 을 900초로 둔다.

### 2. 도구와 권한
- 도구: `file_put(path, dest, overwrite)`, `file_get(path)`, `file_list(folder)`. 결과에는 경로·크기·시각만 있고 바이트는 없다. 올리기는 그 스레드의 `tmp`·`worktrees` 에서만 읽고, 받기는 `tmp/<세션>/files/` 에만 쓴다. 파일당 500MB(차트 값 `maxFileMb`).
- 모든 에이전트는 SFTPGo 계정 하나를 API 키 하나로 함께 쓴다. 키가 그 계정에 묶여 있으면 그대로 보내고, 사용자에 묶이지 않은 키면 차트 값 `account` 로 `.<계정>` 을 붙인다.
- 에이전트별 권한은 파일 서버가 정한다. 차트 값 `access` 가 에이전트마다 닿을 수 있는 폴더를 준다(지금: `enikk` 은 전체, `rita` 는 `exchange`). 모든 경로는 이름 단위로 그 폴더 아래인지 확인하고, 아니면 SFTPGo 를 부르기 전에 거부한다. 목록에 없는 에이전트는 거부한다. 에이전트는 검사한 작업 토큰의 `agent` 에서 정한다.
- 서버 기록(로그)에 어느 에이전트가 무엇을 올리고 받았는지 남긴다. SFTPGo 의 기록에는 공유 계정으로만 남는다.
- 같은 이름이 있으면 `overwrite=true` 일 때만 바꾼다(SFTPGo 업로드는 기본이 덮어쓰기라 서버가 먼저 확인한다). 삭제는 §7 의 `file_delete` 로만, 정해 둔 폴더 안에서만 한다.

### 3. 토큰 검사
- ADR-0044 §5·ADR-0053 §4 와 같다. gateway 는 작업 토큰을 `x-enikk-mcp-token` 으로 넘기고, 서버는 core 의 공개 키로 확인한 뒤 `files:<도구>` 를 요구한다. 에이전트와 세션은 토큰에서 정한다.

### 4. 비밀값
- `sftpgo.api-key` 하나. 공유 계정의 API 키다(그 계정에 묶어 만드는 것을 권한다). `enikk-files` 에만 준다(I-09). 그 계정에서 'API 키 인증 허용' 을 켜고, 관리자 계정에는 켜지 않는다.
- 새 비밀값 이름을 core 가 먼저 알아야 하므로(ADR-0053 배포에서 겪은 순서 문제) 역할 바인딩은 이 이름이 담긴 core 가 배포된 뒤 별도 PR 로 넣는다.

### 5. 윈도우 쪽
- 윈도우 PC 는 같은 공유 계정(또는 소유자가 정한 계정)으로 접근한다. 권장은 rclone(WinFsp) 으로 SFTP(10002)를 드라이브 문자로 마운트하는 것이다. 윈도우 기본 WebDAV 클라이언트는 파일 크기 기본 한도(50MB)와 재연결 문제가 있어 두 번째 선택이다.
- 리타는 Unity 쪽에서 그 드라이브 경로를 쓴다. 경로는 리타 프롬프트에 둔다.

### 6. ADR-0053 정리
- 구글 Drive 서버(`enikk-drive`), 비밀값 셋(`drive.oauth-*`), `enikk-ops drive-auth` 는 이 서버가 동작한 뒤 걷어 낸다(2026-11-28 리타 시험 성공 뒤 소유자 지시). 두 단계로 한다.
  - 1단계: Drive 서버를 멈추고(`enabled: false`), 에이전트 권한·gateway 경로·core 역할 바인딩·`drive-auth` 를 없애고, Argo Application 에 `resources-finalizer.argocd.argoproj.io` 를 단다. finalizer 가 먼저 배포되어야 다음 단계에서 Application 을 지울 때 Deployment·Service 가 함께 지워진다(ADR-0037 4e-1 과 같은 이유).
  - 2단계: Application, 차트, 앱 코드, 이미지 빌드·갱신 항목, ServiceAccount, 비밀값 이름 `drive.oauth-*` 를 지운다. 비밀값 이름은 바인딩이 빠진 core 가 배포된 뒤에 지워야 옛 core 가 모르는 이름 때문에 멈추지 않는다.
  - 소유자 PC 의 비밀값 파일은 이름을 모르는 `enikk-ops` 가 읽지 못한다. 그래서 2단계 코드로 `enikk-ops` 를 갱신하기 전에, 지금의 `enikk-ops` 로 `secret unset drive.oauth-*` 세 개와 `secret sync` 를 먼저 한다.
  - 두 단계 모두 끝났다(2026-11-28). 진단 도구의 서비스 목록에서도 `drive` 를 뺐다.

### 7. 폴더 제한 삭제 (2026-11-28 추가)
- 처음에는 ADR-0053 의 조건(삭제 도구 없음, 지우는 일은 소유자)을 그대로 가져왔다. 시험 파일을 매번 소유자가 지워야 해서, 소유자가 세 안(휴지통으로 옮기기, 제한 없는 삭제, 폴더 제한 삭제) 가운데 폴더 제한 삭제를 골랐다.
- 도구 `file_delete(path)`. 파일 하나만 지운다(SFTPGo `DELETE /user/files`). 폴더는 지우지 않는다. `DELETE /user/dirs` 는 하위까지 지우므로 부르지 않는다.
- 차트 값 `deletable`(지금 `["exchange"]`)의 폴더 안, 그리고 그 에이전트의 `access` 안일 때만 지운다. 폴더 자체(`exchange`)는 대상이 아니다. 빈 목록이면 삭제가 꺼진다. 범위 밖이면 SFTPGo 를 부르기 전에 거부한다.
- `exchange` 는 PC 와 주고받는 교환 구역이라 오래 둘 파일이 없다는 판단이다. 되돌릴 수 없으므로, 에이전트 프롬프트에 지우기 전 소유자 확인을 둔다.
- 에닉·리타 둘 다 받는다. gateway 의 이 서버 상한에도 `file_delete` 를 더한다.

### 8. 옮기기 (2026-11-28 추가, ADR-0057 §3)
- 도구 `file_move(source, dest)`. 파일 하나를 저장소 안에서 옮기거나 이름을 바꾼다(SFTPGo `POST /user/file-actions/move`). 없는 폴더는 만든다. 대상에 파일이 있으면 거부하고(덮어쓰기 없음), 폴더는 옮기지 않는다. 출발지와 대상 모두 그 에이전트의 `access` 안이어야 한다.
- 에닉·리타가 받고, 소다는 지우기 대신 이것으로 `.trash/` 에 옮긴다.

## 근거

- SFTPGo 2.7.6 OpenAPI(2026-11-28, 소유자 서버의 `/openapi/openapi.yaml`): `X-SFTPGO-API-KEY` 의 `.<username>` 대리 규칙, `GET /user/dirs`, `GET /user/files`, `POST /user/files/upload`(본문 하나, `mkdir_parents`, 덮어씀).
- 클러스터 Pod 에서의 접속 확인(2026-11-28): 10001 `/healthz` 200, 10003 401(인증 필요), 10002 SSH 배너.

## 결과

- 지연이 없다. 같은 tailnet 안의 직접 전송이다.
- 구글 계정·OAuth 가 필요 없다. 비밀값은 SFTPGo 키 하나다.
- SFTPGo 기기와 맥이 tailnet 에 붙어 있어야 한다. SFTPGo 가 꺼지면 도구는 오류로 끝난다.
- 에이전트 사이의 경계는 SFTPGo 가 아니라 파일 서버의 `access` 검사가 지킨다. 키 자체는 공유 계정 전체에 닿는다.

## 되돌리기

- 차트 값 `enabled: false` 로 멈추고, 에이전트 정의에서 `files` 를 빼면 도구가 사라진다. SFTPGo 에서 키를 지우면 즉시 끊긴다.

## 재검토 조건

- 에이전트가 늘거나 권한을 나눌 때(`access`). SFTPGo 쪽에서도 에이전트를 구분해야 할 때는 에이전트별 사용자 방식으로 돌아간다.
- SFTPGo 를 클러스터 안이나 다른 기기로 옮길 때.
