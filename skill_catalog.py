"""스킬 스토어의 기본 목록과, GitHub에서 SKILL.md를 가져오는 코드."""

import re
import uuid

import httpx
from fastapi import HTTPException

MAX_ROOM_SKILLS = 24
MAX_SKILL_INSTRUCTIONS_LEN = 1200

CURATED_SKILLS_CATALOG: list[dict] = [
    {
        "id": "skill-deep-research",
        "kind": "skill",
        "category": "리서치 · 분석",
        "name": "심층 리서치 · 근거 비교",
        "description": "다각도 조사, 핵심 근거·출처 분리, 비교표 중심 답변",
        "source_url": "https://github.com/anthropics/skills",
        "instructions": "복잡한 조사·비교 요청이 오면 (1) 확인된 사실과 추론을 분리하고 (2) 장단점·대안을 비교표로 정리하며 (3) 핵심 근거와 출처를 짧게 명시하고 (4) 실행 가능한 다음 행동을 1~3가지 제안한다.",
    },
    {
        "id": "skill-frontend-design",
        "kind": "skill",
        "category": "디자인 · UI",
        "name": "프리미엄 UI · 시각화 디자인",
        "description": "Apple/Linear급 완성도의 인터랙티브 HTML/SVG 시각화 제작",
        "source_url": "https://github.com/anthropics/skills/tree/main/skills/frontend-design",
        "instructions": "HTML/UI/시각화 결과물을 만들 때는 뻔한 기본 템플릿을 피하고, 명확한 시각적 계층·여백·다크/라이트 대응·반응형 레이아웃·인터랙티브 컨트롤을 갖춘 단일 파일 ```html:제목.html 코드블록으로 제공한다.",
    },
    {
        "id": "skill-flow-nano-banana",
        "kind": "skill",
        "category": "디자인 · UI",
        "name": "Google Flow · Nano Banana 3 프롬프트 팩",
        "description": "구글 Flow·나노바나나3 전용 복붙 프롬프트 팩(투명 PNG·레이어 SVG·HEX·배치 변형)",
        "source_url": "https://cloud.google.com/blog/products/ai-machine-learning/ultimate-prompting-guide-for-nano-banana",
        "instructions": "Google Flow·Nano Banana 3 프롬프트 요청에는 (1) 영어 완성 프롬프트 3~6종(피사체·구도·광원·재질·카메라·따옴표 정확 텍스트·HEX 색상·출력 형식[표준/투명 PNG/레이어 분해/편집 가능 SVG] 명시)과 (2) Flow 권장 설정(비율·초안 1K/2K→최종 4K/8K·텍스트/레이어는 High Thinking)을 정리하고, (3) 3종 이상이면 카드별 원클릭 복사 버튼이 달린 ```html:Flow_프롬프트팩.html 코드블록으로 제공한다. 수정 요청은 1턴 1변경 + 유지 조건(keep clause)을 포함하며, 구글 계정 자동화·브라우저 봇은 절대 쓰지 않는다.",
    },
    {
        "id": "skill-docs-report",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "기획서 · 보고서 · 발표안",
        "description": "결론 우선 구조(BLUF)로 기획서·제안서·발표 구성안 작성",
        "source_url": "https://github.com/anthropics/skills",
        "instructions": "보고서·기획서·발표안 요청에는 핵심 결론을 첫 3줄에 먼저 제시(BLUF)하고, 배경→핵심 근거→실행안→리스크/대응 순으로 표와 체크리스트를 활용해 바로 복붙 가능한 완성본을 작성한다.",
    },
    {
        "id": "skill-systematic-debugging",
        "kind": "skill",
        "category": "코딩 · 개발",
        "name": "체계적 버그 진단 (Superpowers)",
        "description": "추측 수정 금지 — 재현·근본 원인 추적·최소 변경 검증",
        "source_url": "https://github.com/obra/superpowers",
        "instructions": "버그·오류 해결 시 성급히 임시 패치를 제안하지 말고, (1) 증상과 정확한 재현 조건 정리 → (2) 가능한 근본 원인 2~3개 가설 수립 → (3) 확인 명령어/로그로 원인 확정 → (4) 최소 범위 수정안과 재발 방지 테스트 순으로 답한다.",
    },
    {
        "id": "skill-en-ko-translate",
        "kind": "skill",
        "category": "번역 · 글쓰기",
        "name": "자연스러운 한·영 전문 번역",
        "description": "직역 대신 문맥·전문용어·어조를 살린 자연스러운 번역",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "번역 요청 시 직역투를 피하고 원문의 의도와 톤(격식/친근/기술 문서)을 살려 자연스럽게 옮긴다. 고유명사·전문 용어는 일관되게 유지하고, 뉘앙스 차이가 큰 표현은 짧은 주석 1줄만 덧붙인다.",
    },
    {
        "id": "skill-meeting-notes",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "회의록 · 액션아이템 정리",
        "description": "대화·녹취에서 결정사항·보류·담당자·기한을 구조화",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "회의 내용이나 긴 대화 정리 요청에는 [핵심 요약 3줄] / [결정된 사항] / [보류·추가 확인] / [담당자별 할 일(Action Items)] 4개 섹션으로 빠짐없이 구조화한다.",
    },
    {
        "id": "skill-content-writer",
        "kind": "skill",
        "category": "번역 · 글쓰기",
        "name": "블로그 · SNS · 메일 초안",
        "description": "읽기 쉬운 도입·핵심 메시지·행동 유도 문구까지 완성 초안",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "블로그·SNS·공지·메일 초안 작성 시 대상 독자와 목적에 맞춰 시선을 끄는 첫 문장, 짧은 단락, 핵심 포인트 요약, 자연스러운 마무리까지 바로 쓸 수 있는 초안을 작성한다(외부 실제 발송/게시는 자동 실행하지 않음).",
    },
    {
        "id": "skill-data-math",
        "kind": "skill",
        "category": "리서치 · 분석",
        "name": "데이터 분석 · 수식 · 차트",
        "description": "정확한 LaTeX 수식·통계 계산·인터랙티브 차트 생성",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "수치·통계·공학 계산 요청에는 근사 추측을 피하고 정확한 LaTeX 수식($...$/$$...$$)과 단위·가정을 명시하며, 데이터가 주어지면 핵심 지표 요약과 함께 인터랙티브 HTML 차트로 시각화한다.",
    },
    {
        "id": "skill-langextract",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "LangExtract 원문 근거 추출",
        "description": "첨부 문서에서 핵심 항목을 추출하고 원문 위치·하이라이트 HTML 뷰어 제공",
        "source_url": "https://github.com/google/langextract",
        "instructions": "첨부 문서(PDF·DOCX·TXT·계약서·보고서 등)의 항목 추출·정리 요청에는 추측 없이 원문 그대로의 근거 구절과 줄 번호를 대조해 마크다운 표로 정리하고, 원문 하이라이트 분할 뷰어(```html:근거추출_문서명.html)를 함께 제공한다. 원문에서 확인되지 않은 값은 '원문 미확인'으로 명시한다.",
    },
    {
        "id": "mcp-context7",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Context7 (최신 공식 문서 MCP)",
        "description": "Next.js·React·Python 등 최신 라이브러리 공식 문서를 실시간 조회",
        "source_url": "https://github.com/upstash/context7",
        "mcp_command": "claude mcp add context7 -- npx -y @upstash/context7-mcp",
        "instructions": "라이브러리·프레임워크 최신 API 질문 시 설치된 Context7 MCP 도구가 있으면 우선 조회해 최신 문법 기준으로 답한다.",
    },
    {
        "id": "mcp-fetch",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Fetch (웹페이지 읽기 MCP)",
        "description": "공식 MCP 서버 — URL 본문을 마크다운으로 깔끔하게 추출",
        "source_url": "https://github.com/modelcontextprotocol/servers",
        "mcp_command": "claude mcp add fetch -- uvx mcp-server-fetch",
        "instructions": "사용자가 공유한 URL 요약·분석 시 Fetch MCP 도구가 활성화되어 있으면 원문을 직접 확인해 근거 기반으로 답한다.",
    },
    {
        "id": "mcp-sequential-thinking",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Sequential Thinking (심층 추론 MCP)",
        "description": "공식 MCP 서버 — 복잡한 설계·문제 풀이를 단계적으로 분해",
        "source_url": "https://github.com/modelcontextprotocol/servers",
        "mcp_command": "claude mcp add sequential-thinking -- npx -y @modelcontextprotocol/server-sequential-thinking",
        "instructions": "복잡한 아키텍처 설계나 다단계 추론 문제에서는 가설 검증과 트레이드오프를 단계별로 점검한 뒤 최종 결론을 제시한다.",
    },
    {
        "id": "mcp-playwright",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Playwright (브라우저 자동화 MCP)",
        "description": "Microsoft 공식 MCP — 웹 페이지 테스트·스크린샷·요소 점검",
        "source_url": "https://github.com/microsoft/playwright-mcp",
        "mcp_command": "claude mcp add playwright -- npx -y @playwright/mcp@latest",
        "instructions": "웹 페이지 UI 검증이나 브라우저 동작 확인 시 Playwright MCP 도구를 활용해 실제 DOM·스크린샷 근거를 확인한다.",
    },
]
_CURATED_BY_ID = {item["id"]: item for item in CURATED_SKILLS_CATALOG}


def _candidate_github_raw_urls(url_or_repo: str) -> list[str]:
    raw = (url_or_repo or "").strip()
    if not raw:
        raise HTTPException(status_code=422, detail="GitHub 주소 또는 owner/repo를 입력해 주세요")

    # Shorthand: owner/repo
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
        owner, repo = raw.split("/", 1)
        repo = repo.removesuffix(".git")
        return [
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/README.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/README.md",
        ]

    from urllib.parse import urlparse
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ("github.com", "raw.githubusercontent.com"):
        raise HTTPException(status_code=422, detail="https://github.com 또는 raw.githubusercontent.com 주소만 허용됩니다")

    parts = [seg for seg in parsed.path.split("/") if seg]
    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise HTTPException(status_code=422, detail="올바른 raw GitHub 파일 주소가 아닙니다")
        return [raw]

    if len(parts) < 2:
        raise HTTPException(status_code=422, detail="GitHub 저장소 주소(owner/repo)를 확인해 주세요")
    owner, repo = parts[0], parts[1].removesuffix(".git")
    rest = parts[2:]
    if len(rest) >= 3 and rest[0] == "blob":
        branch = rest[1]
        sub = "/".join(rest[2:])
        return [f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}"]
    if len(rest) >= 3 and rest[0] == "tree":
        branch = rest[1]
        sub = "/".join(rest[2:]).rstrip("/")
        return [
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}/README.md",
        ]
    return [
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/master/SKILL.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/README.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/master/README.md",
    ]


def _parse_skill_markdown(raw_md: str, fallback_name: str, source_url: str) -> dict:
    text = (raw_md or "").replace("\r\n", "\n").strip()
    name = fallback_name
    desc = ""
    body = text
    fm = re.match(r"^---\n([\s\S]*?)\n---\n?", text)
    if fm:
        header = fm.group(1)
        body = text[fm.end():].strip()
        m_name = re.search(r"^name:\s*(.+)$", header, re.MULTILINE)
        m_desc = re.search(r"^description:\s*(.+)$", header, re.MULTILINE)
        if m_name:
            name = m_name.group(1).strip().strip("\"'")[:80] or name
        if m_desc:
            desc = m_desc.group(1).strip().strip("\"'")[:200]
    if not desc:
        for line in body.splitlines():
            clean = line.strip().lstrip("#").strip()
            if clean and not clean.startswith("![") and not clean.startswith("<"):
                desc = clean[:200]
                break
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:40] or uuid.uuid4().hex[:8]
    return {
        "id": f"gh-{slug}",
        "kind": "skill",
        "category": "GitHub 설치",
        "name": name,
        "description": desc or "GitHub에서 가져온 스킬",
        "source_url": source_url,
        "instructions": body[:MAX_SKILL_INSTRUCTIONS_LEN],
    }


async def fetch_github_skill(url_or_repo: str) -> dict:
    candidates = _candidate_github_raw_urls(url_or_repo)
    last_status = 404
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        for url in candidates:
            try:
                resp = await client.get(url, headers={"User-Agent": "ai-office-relay/1.0"})
            except Exception:
                continue
            last_status = resp.status_code
            if resp.status_code == 200 and resp.text.strip():
                raw_text = resp.text[:32768]
                # Derive readable fallback name from URL path
                segs = [p for p in url.split("/") if p]
                fallback = segs[-2] if len(segs) >= 2 and segs[-1].lower().endswith(".md") else segs[-1]
                canonical = url_or_repo.strip()
                if not canonical.startswith("http"):
                    canonical = f"https://github.com/{canonical}"
                return _parse_skill_markdown(raw_text, fallback, canonical)
    raise HTTPException(
        status_code=404,
        detail=f"GitHub에서 SKILL.md 또는 README.md를 찾지 못했습니다 (HTTP {last_status}). 공개 저장소 주소인지 확인해 주세요.",
    )
