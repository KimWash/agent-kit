# agent-kit

휴대폰 서버(헤드리스 리눅스) 위에서 Claude Code로 돌리는 개인 에이전트 구성.
개인 데이터·시크릿(.env, DB, 로그, 볼트 노트, 암호화된 금고 파일)은 포함하지 않는다.

| 폴더 | 내용 |
|---|---|
| `refvault/cli` | 비밀번호를 **값이 아니라 참조**(`{{vault:github.password}}`)로 채우는 금고. 마스터 비밀번호·값 조회는 사람이 터미널에서만, 에이전트는 `fill`만 가능 |
| `refvault/extension` | 같은 개념의 브라우저 확장 |
| `skills/vault-browsing` | Claude Code 스킬: 헤드리스 Chromium + refvault 로 로그인·폼 입력, 캡차는 텔레그램으로 사람에게 넘김 |
| `second-brain-template` | Obsidian 볼트 뼈대(PARA, 템플릿, Bases 대시보드)와 에이전트용 `CLAUDE.md` |
| `daily-brief` | 아침 브리핑: 채용공고·코드(Draft PR)·가계부·볼트·날씨·GeekNews 를 서브에이전트로 병렬 수집 → 볼트 노트 + 텔레그램 |
| `ledger` | 가계부 API: 카드/은행 알림 파싱(정규식 + LLM 보정), 카카오 로컬 검색으로 카테고리, 소비 인사이트 |
| `bin`, `systemd` | 상시 실행용 루프 스크립트와 유닛 파일 (`YOUR_USER` 바꿔서 사용) |

## 설치 요약
1. `refvault/cli`: `npm ci` → `refvault init` → `refvault add github --origin https://github.com`
2. 스킬: `skills/vault-browsing` 을 `~/.claude/skills/` 에 복사하고 `npm ci`. 문서의 `/home/YOU` 를 실제 경로로.
3. 볼트: `second-brain-template` 를 볼트로 쓰고 git 원격을 연결 (Mac Obsidian ↔ 서버 동기화).
4. `daily-brief`, `ledger`: `.env.example` → `.env` 채우고 systemd 유닛 등록.
