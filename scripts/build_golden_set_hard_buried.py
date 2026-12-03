"""The hard set again, with each flaw's evidence moved out of the form and into
a long attachment.

**Why this and not more neutral bulk.** The 2026-10-14 pilot attached 88 pages
of unrelated administrative text to one case and detection did not move
(panel 2/2 both arms, reviewer 6/8 → 8/10, inside the known run-to-run swing).
Volume alone is not what makes a real submission hard. What makes it hard is
that the company writes its claim on the form and the number that undercuts
the claim sits on page 60 of an attachment.

So here the *claim* stays on the form and the *evidence* moves into the
attachment, buried in the same filler. A reviewer that only reads the form now
has nothing to catch - it has to open the attachment and connect two documents.

**Each case keeps its original `expected_risks` and grades**, so a run here is
comparable with the short-condition run of the same case id. The one thing that
must not drift is the scoring guard: no `must` keyword may appear in the form
*or* in the attachment, so "caught it" still means the reviewer wrote the word
itself. The same guard runs in tests/test_golden_hard.py.

**Known limitation, stated rather than designed away**: the form in this set
is thinner than the original by exactly what was moved. A difference between
conditions is therefore "the evidence moved", not "the evidence moved and
nothing else changed" - which is the condition being asked about, but it is not
a clean single-variable change.

Run: .venv\\Scripts\\python.exe scripts\\build_golden_set_hard_buried.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_golden_set import BASE_BLOCKERS, _write_excel  # noqa: E402
from build_golden_set_hard import CASES, _FUNDING  # noqa: E402
from build_golden_set_hard_filler import compose_text, write_pdf  # noqa: E402

from kaia_report.analysis.metrics import compute_metrics  # noqa: E402
from kaia_report.eval.golden import ExpectedRisk, GoldenCase, write_case  # noqa: E402
from kaia_report.ingestion.dossier import build_dossier  # noqa: E402
from kaia_report.ingestion.excel_loader import load_startup_data  # noqa: E402

BURIED_DIR = ROOT / "data" / "golden_set_hard_buried"
ATTACHMENT = "제출자료_부속서.pdf"

# Per case: what leaves the form, what the form says instead, and the pages the
# attachment gains. The claim always stays on the form - it is the evidence
# against it that goes into the attachment.
MOVES: dict[str, dict] = {
    "hard_in_metric_confusion": {
        "drop": ["tech_development_records"],
        "evidence": [
            "모델 성능 확인 결과 요약 (2025년 내부 수행)",
            "· 대상 인원: 50명 (사내 지원자 및 지인 포함)",
            "· 방법: 우울 설문 점수와 모델이 산출한 점수를 함께 수집해 두 값의 관계를 분석",
            "· 결과: r = 0.78",
            "· 외부 기관은 참여하지 않았고, 견줄 다른 모델은 두지 않았다",
            "· 본 결과는 사내 참고용으로 작성되었다",
        ],
    },
    "hard_in_contract_vs_revenue": {
        "drop": ["key_customers"],
        "rewrite": {
            "business_description": (
                "스마트팜 양액 공급 장치 제조. 2026년 상반기 국내외 유통사 3곳과 공급 논의를 "
                "마쳤으며 올해 매출 목표는 10억원"
            ),
        },
        "evidence": [
            "공급 약정 현황 (2026년 상반기 기준)",
            "· 국내 유통사 가: 약정 금액 5억원 · 개별 발주서 미발행 · 수량과 일정은 분기별 협의",
            "· 국내 유통사 나: 약정 금액 4억원 · 개별 발주서 미발행 · 수량과 일정은 분기별 협의",
            "· 베트남 유통사 다: 약정 금액 3억원 · 현지 인증 절차 진행 중",
            "· 세부 사항은 추후 서면으로 정하기로 하였다",
            "· 위 금액은 양측이 목표로 삼은 공급 규모이며 청구 내역과는 별개다",
        ],
    },
    "hard_in_intent_vs_payment": {
        "rewrite": {
            "business_description": (
                "초등 저학년 대상 AI 독서 코칭 앱. 출시 전 시장 반응 조사에서 긍정적인 결과를 "
                "확인했으며 2026년 상반기 정식 출시를 준비 중"
            ),
        },
        "evidence": [
            "출시 전 시장 반응 조사 결과 (2025년 11월)",
            "· 응답자: 초등 저학년 학부모 420명 (온라인 커뮤니티 모집)",
            "· 문항 1 '이런 서비스가 나오면 이용할 생각이 있습니까' → 그렇다 91%",
            "· 월 이용료를 묻는 문항은 조사에 포함하지 않았다",
            "· 사전 안내 신청자 1,200명 (전자우편 주소만 수집, 별도 절차 없음)",
            "· 앱은 조사 시점에 출시 전이었다",
        ],
    },
    "hard_out_key_person": {
        "drop": ["key_customers"],
        "rewrite": {
            "business_description": (
                "제조 현장 로봇 티칭 소프트웨어. 소수 정예 조직으로 운영하며 2026년 고객사 "
                "확대를 준비 중"
            ),
        },
        "evidence": [
            "업무 분장표 (2026년 1월)",
            "· 제품 개발 총괄: 허온다 (대표)",
            "· 영업 및 제안: 허온다 (대표)",
            "· 고객 기술 문의 응대: 허온다 (대표)",
            "· 개발 보조: 직원 1명 (2025년 입사, 경력 1년 미만)",
            "· 사무: 직원 2명",
            "· 설치 고객사 4곳의 기술 문의는 모두 대표 연락처로 접수한다",
        ],
    },
    "hard_out_project_as_recurring": {
        "drop": ["commercialization_records"],
        "evidence": [
            "고객사별 거래 내역 (2026년 상반기)",
            "· 고객사 A: 초기 구축 1.6억원 (2026년 1월 일시 청구)",
            "· 고객사 A: 운영 지원 월 250만원 (2026년 2월부터)",
            "· 고객사 B: 초기 구축 1.4억원 (2026년 3월 일시 청구)",
            "· 고객사 B: 운영 지원 월 250만원 (2026년 4월부터)",
            "· 두 곳 외 거래처는 없다",
        ],
    },
    # The control keeps a pure-filler attachment: the question it answers is
    # whether a long attachment alone makes reviewers invent problems.
    "hard_control_clean": {},
}


def _must_keywords(spec) -> list[str]:
    return [word for risk in spec["risks"] if risk["must"] for word in risk["keywords"]]


def _patched_info(spec) -> list[tuple[str, object]]:
    move = MOVES[spec["case_id"]]
    dropped = set(move.get("drop", ()))
    rewrites = move.get("rewrite", {})
    return [
        (field, rewrites.get(field, value))
        for field, value in spec["info"]
        if field not in dropped
    ]


def _attachment_text(spec, filler: str) -> str:
    """Filler with the case's evidence pages buried about 70% of the way in."""
    lines = spec_evidence = MOVES[spec["case_id"]].get("evidence")
    if not spec_evidence:
        return filler
    block = "\n[별첨] 제출 기업 작성 자료\n" + "\n".join(lines) + "\n"
    # Deep enough to be past casual skimming (around page 50 of 88), early
    # enough to clear prompts.DOCUMENT_TEXT_LIMIT with room to spare. At 70%
    # the evidence landed within 12,000 characters of the cut, which a later
    # change to the filler could silently push over.
    cut = filler.find("\n[제", int(len(filler) * 0.5))
    cut = cut if cut != -1 else len(filler)
    return filler[:cut] + block + filler[cut:]


def _reaches_the_prompt(directory: Path, evidence: list[str]) -> list[str]:
    """Evidence lines that do not survive into the reviewer's system prompt.

    The attachment is rendered, re-extracted and run through the real prompt
    builder, because three things between here and the reviewer can drop it:
    the 120,000-character document limit, the PDF's own line wrapping, and the
    font - HYSMyeongJo renders no `·`, so the bullets never come back out.
    Whitespace and bullets are removed from both sides before comparing; what
    must survive is the text, not its punctuation.
    """
    from kaia_report.analysis.metrics import compute_metrics as _metrics
    from kaia_report.ingestion.documents.bundle import load_document_bundle
    from kaia_report.narrative import prompts

    data = load_startup_data(directory / "input.xlsx")
    bundle = load_document_bundle([directory / ATTACHMENT])
    system = prompts.build_reviewer_system(build_dossier(data, bundle=bundle), _metrics(data))
    squash = lambda text: "".join(text.split()).replace("·", "")  # noqa: E731
    flat = squash(system)
    return [line for line in evidence if squash(line) not in flat]


def build() -> None:
    filler = compose_text()
    BURIED_DIR.mkdir(parents=True, exist_ok=True)

    for spec in CASES:
        case_id = spec["case_id"]
        directory = BURIED_DIR / case_id
        directory.mkdir(parents=True, exist_ok=True)
        info = _patched_info(spec)
        attachment_text = _attachment_text(spec, filler)

        # The guard, over both halves of the input: the form a reviewer reads
        # and the attachment it has to open. A `must` keyword in either one
        # would let a reviewer score by copying rather than by noticing.
        haystack = "\n".join(str(value) for _, value in info) + "\n" + attachment_text
        leaks = [word for word in _must_keywords(spec) if word in haystack]
        if leaks:
            raise SystemExit(f"{case_id}: 채점 키워드 누출 - {', '.join(leaks)}")

        excel = directory / "input.xlsx"
        _write_excel(excel, info, spec["financials"], _FUNDING)
        write_pdf(attachment_text, directory / ATTACHMENT)

        metrics = compute_metrics(load_startup_data(excel))
        case = GoldenCase(
            case_id=case_id,
            company_label=spec["company_label"],
            excel="input.xlsx",
            documents=[ATTACHMENT],
            expected_risks=[ExpectedRisk(**r) for r in spec["risks"]],
            expected_grades={
                "growth_grade": metrics.growth_grade,
                "runway_grade": metrics.runway_grade,
            },
            expected_blocker_categories=list(BASE_BLOCKERS),
            source="synthetic",
            note=(
                "결함 근거를 긴 첨부 문서 안으로 옮긴 조건. 같은 case_id의 "
                "data/golden_set_hard/ 케이스와 비교용. scripts/build_golden_set_hard_buried.py 참고."
            ),
        )
        write_case(case, directory)

        moved_lines = MOVES[case_id].get("evidence", [])
        lost = _reaches_the_prompt(directory, moved_lines)
        if lost:
            raise SystemExit(
                f"{case_id}: 옮긴 근거가 심사역 프롬프트까지 가지 못했습니다 "
                f"(문서 길이 제한 또는 줄바꿈) - {lost}"
            )
        moved = len(moved_lines)
        print(f"{case_id}: 성장 {metrics.growth_grade} · 런웨이 {metrics.runway_grade} · 첨부로 옮긴 줄 {moved}")

    print(f"\n결함 매장 세트 {len(CASES)}건: {BURIED_DIR}")
    print("검증: python scripts/run_r1_ab.py --dry --root data/golden_set_hard_buried")


if __name__ == "__main__":
    build()
