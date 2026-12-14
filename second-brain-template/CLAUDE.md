# Claude 안내 — second-brain 볼트

이 폴더는 사용자의 Obsidian 세컨드 브레인이다. 사용자가 "내 노트/내 경험/내 돈" 등을 물으면 **여기와 가계부 서버를 근거로** 답한다. 근거가 된 노트는 `[[노트 이름]]`으로 밝힌다. 노트에 없는 건 지어내지 말고 없다고 말한다.

## 구조 (PARA)
| 폴더 | 내용 |
|---|---|
| `00 Inbox/` | 미분류 메모, `Daily/` 데일리노트 |
| `10 Projects/인턴지원/` | 지원 현황(`지원현황/*.md`, 속성 company·role·status·deadline), 포트폴리오 구성 |
| `20 Areas/커리어/경험/` | **경험 은행** — STAR 형식 경험 노트 (자소서·면접 질문은 여기서 근거를 찾는다) |
| `20 Areas/나/` | 사용자 프로필, 타임라인, 가치관, 기술 스택 |
| `20 Areas/돈관리/` | 고정지출, 월별 가계부(회고), `가계부/자동집계/YYYY-MM 집계.md`(서버가 생성, 수정 금지) |
| `30 Resources/` | 자소서 문항 모음, 면접 질문 은행 |
| `90 Templates/` | 템플릿 (새 노트 만들 때 형식 참고) |

노트 상단 YAML 속성(Properties)이 표·대시보드(`*.base`)의 데이터다. 노트를 만들거나 고칠 때 속성 형식을 템플릿과 맞춘다.

## 돈 질문
자동집계 파일보다 **가계부 서버가 원본**이다. 거래 단위·기간 비교·추이 질문은 서버에서 조회한다.
- 서버(tailnet): `http://<서버-호스트>:8150` — phone-server 안에서는 `http://127.0.0.1:8150`
- `GET /api/summary?month=YYYY-MM` → 수입/지출/카테고리 합계
- `GET /api/tx?month=YYYY-MM` (`&review=1` 확인 필요만) → 거래 목록 (kind: expense/income/transfer/cancel/ignore, `dup_of`·`canceled_by`가 있으면 합계 제외)
- `PATCH /api/tx/<id>` JSON으로 수정 (사용자가 요청했을 때만)
- 지출 합계는 `kind='expense'` 이고 `dup_of`, `canceled_by` 가 비어 있는 것만 센다. transfer(이체·카드대금)는 지출이 아니다.

## 노트를 고쳤다면 (동기화)
볼트는 Git으로 Mac Obsidian ↔ phone-server 가 동기화된다.
- 읽기 전: `git pull --ff-only` (phone-server의 `~/second-brain` 에서 작업할 때)
- 고친 뒤: `git add -A && git commit -m "claude: <무엇을>" && git push` — 안 하면 Mac/아이폰에 반영되지 않는다.
- `.obsidian/` 설정과 `자동집계/` 파일은 건드리지 않는다.

## 답변 스타일
한국어, 짧고 구체적으로. 사용자는 대학생이고 인턴 지원 준비 중이다. 자소서 초안을 쓸 때는 경험 은행의 사실만 쓰고, 부족한 정보는 질문으로 되묻는다.
