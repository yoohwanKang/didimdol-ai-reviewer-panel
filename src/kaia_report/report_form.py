"""The KAIA report form's structure - the one place it is described.

Read out of the real form (`(양식) 기업 진단 리포트 표준양식(안).hwp`, 2026년
창업성장기술개발(디딤돌)) rather than invented here. Everything that needs to
know the report's shape derives from this module: the reviewer prompts (what
to write), `documents/field_schema.py` (what the deliverable carries),
`narrative/sections.py` (what the writer returns), the review checklist (what
to label), and the template builders. Four copies of a section list is how
the shape drifts; this is the single copy.

**Who writes what.** KAIA authors this report and sends it to investment
firms, so the narrative is written from the perspective of experienced senior
partner-level investment reviewers - the form is the container, not the point
of view. But only the narrative blocks are authored: chapter Ⅰ's two
subsections are tables of the company's own filed facts and figures
(사업자등록번호, 지재권 출원/등록 실적, 기술이전 실적 …), transcribed from
what the company submitted. A model does not judge those into existence, so
they are declared here as `TABLE_SECTIONS` and left unsourced until the
company's data is available.

**Where 자료 출처 및 추가 확인사항 went.** The official form has no section
for it, and it is not silently dropped: it becomes its own file beside the
deliverable (`review/sources.py`). That keeps the deterministic record of
what could not be confirmed - the thing this system exists to not lose -
without inventing a section the form does not have.
"""
from dataclasses import dataclass

# The form writes chapter Ⅱ's title as "기술개발 전략 분석" in the 목차 and
# "기술 개발 전략 분석" in the body. The 목차 spelling is used throughout here.
CHAPTER_I = "Ⅰ. 기관 역량 분석"
CHAPTER_II = "Ⅱ. 기술개발 전략 분석"
CHAPTER_III = "Ⅲ. 역량 강화 방안"


@dataclass(frozen=True)
class NarrativeBlock:
    """One □ block the panel writes and the deliverable renders."""

    field: str  # the field name carried by ReviewerAssessment / NarrativeSections / ReportFields
    label: str  # the □ heading as the form writes it
    chapter: str
    subsection: str


@dataclass(frozen=True)
class TableSection:
    """A subsection filled by transcription, not by judgement."""

    label: str
    chapter: str
    note: str
    # (StartupData attribute, the row's name on the form). Naming the backing
    # fields here rather than in the checklist keeps one list: a row added to
    # the form is added once, and whatever reports on blank rows follows.
    fields: tuple[tuple[str, str], ...] = ()


# Chapter Ⅰ: the company's own filed facts. Not model-authored - see the
# module docstring. Declared so the form's order and the wiring point exist
# before the data does.
TABLE_SECTIONS: tuple[TableSection, ...] = (
    TableSection(
        label="1. 기업 현황",
        chapter=CHAPTER_I,
        note=(
            "기업명·대표자명·설립일자·기업유형·사업자등록번호·법인등록번호·업종·"
            "주 생산품목·소재지·홈페이지·상시 종업원 수·대표전화·전자우편 및 연혁. "
            "기업 제출 자료에서 수치·데이터를 옮기는 작업이며 모델이 판단하지 않습니다."
        ),
        fields=(
            ("company_name", "기업명"),
            ("ceo_name", "대표자명"),
            ("founded_date", "설립일자"),
            ("company_type", "기업유형"),
            ("business_registration_number", "사업자등록번호"),
            ("corporate_registration_number", "법인등록번호"),
            ("industry", "업종"),
            ("main_products", "주 생산품목"),
            ("address", "소재지"),
            ("employee_count", "상시 종업원 수"),
            ("phone", "대표전화"),
            ("email", "전자우편"),
            ("history", "연혁"),
        ),
    ),
    TableSection(
        label="2. 기술개발 및 사업화 역량",
        chapter=CHAPTER_I,
        note=(
            "주요기술 개발실적(최근 5년)·지재권 출원/등록실적·기술이전 실적·"
            "사업화 실적·기술개발 계획. 같은 이유로 전사 작업입니다."
        ),
        fields=(
            ("tech_development_records", "주요기술 개발실적"),
            ("intellectual_property", "지재권 출원·등록실적"),
            ("tech_transfer_records", "기술이전 실적"),
            ("commercialization_records", "사업화 실적"),
            ("tech_plan_task_name", "기술개발 계획 - 과제명"),
            ("tech_plan_goal", "기술개발 계획 - 기술개발 목표"),
            ("tech_plan_method", "기술개발 계획 - 연구개발 방법"),
            ("tech_plan_expected_effect", "기술개발 계획 - 기대효과"),
            ("tech_plan_period", "기술개발 계획 - 개발기간"),
            ("tech_plan_lead_org", "기술개발 계획 - 주관연구개발기관"),
            ("tech_plan_joint_org", "기술개발 계획 - 공동연구개발기관"),
            ("tech_plan_commissioned_org", "기술개발 계획 - 위탁연구개발기관"),
            ("tech_plan_schedule", "기술개발 계획 - 기술개발 일정"),
        ),
    ),
)

NARRATIVE_BLOCKS: tuple[NarrativeBlock, ...] = (
    # Ⅱ-1 국내·외 시장 동향 분석
    NarrativeBlock("market_trend", "시장트렌드 분석", CHAPTER_II, "1. 국내·외 시장 동향 분석"),
    NarrativeBlock("competitors", "경쟁사 분석", CHAPTER_II, "1. 국내·외 시장 동향 분석"),
    NarrativeBlock(
        "regulatory_environment", "규제·정책 환경 분석", CHAPTER_II, "1. 국내·외 시장 동향 분석"
    ),
    NarrativeBlock("key_customers", "주요 수요처 분석", CHAPTER_II, "1. 국내·외 시장 동향 분석"),
    # Ⅱ-2 역량 및 취약점 분석
    NarrativeBlock(
        "tech_development_capability", "기술 개발 역량", CHAPTER_II, "2. 역량 및 취약점 분석"
    ),
    NarrativeBlock(
        "productization_capability", "제품화 및 양산 역량", CHAPTER_II, "2. 역량 및 취약점 분석"
    ),
    NarrativeBlock(
        "distribution_channels", "유통 및 판로개척 방안", CHAPTER_II, "2. 역량 및 취약점 분석"
    ),
    NarrativeBlock("global_expansion", "글로벌 진출 방안", CHAPTER_II, "2. 역량 및 취약점 분석"),
    # Ⅲ-1 보완점 및 개선방안
    NarrativeBlock(
        "tech_improvements", "기술개발 보완 및 개선방안", CHAPTER_III, "1. 보완점 및 개선방안"
    ),
    NarrativeBlock(
        "commercialization_improvements",
        "사업화 보완 및 개선방안",
        CHAPTER_III,
        "1. 보완점 및 개선방안",
    ),
    NarrativeBlock(
        "support_needs",
        "사업화 업무지원기관 지원 필요사항",
        CHAPTER_III,
        "1. 보완점 및 개선방안",
    ),
    # Ⅲ-2 종합의견
    NarrativeBlock("overall_opinion", "총평", CHAPTER_III, "2. 종합의견"),
)

NARRATIVE_FIELDS: tuple[str, ...] = tuple(block.field for block in NARRATIVE_BLOCKS)

BLOCK_LABELS: dict[str, str] = {block.field: block.label for block in NARRATIVE_BLOCKS}

# The one block whose ungroundedness is not a finding but a failure: if no
# reviewer could form an overall opinion, the report has no conclusion. Every
# other block may legitimately come back "we could not assess this" - a
# domestic-only startup's 글로벌 진출 방안, say - which must be visible but
# does not stop delivery. See review/checklist.py.
CONCLUSION_FIELD = "overall_opinion"


def blank_table_fields(data: object) -> dict[str, list[str]]:
    """Per Ⅰ장 subsection, the row names this submission left empty.

    Duck-typed rather than importing `StartupData`, so this module keeps its
    zero-import purity and the form's shape never depends on the ingestion
    model's module graph.

    Exists because a blank Ⅰ장 row is invisible to every other check in the
    system: the chapter's cells are transcription targets with no
    `{{ field }}` token behind them, so `documents.docx_generator.
    missing_fields()` - which only diffs template tokens against
    `ReportFields` - cannot see them, and a report with the entire chapter
    empty otherwise reaches the approval gate reading "clean".
    """
    blanks: dict[str, list[str]] = {}
    for section in TABLE_SECTIONS:
        empty = [label for attr, label in section.fields if not getattr(data, attr, None)]
        if empty:
            blanks[section.label] = empty
    return blanks


def table_field_counts() -> dict[str, int]:
    """How many rows each Ⅰ장 subsection has, to tell partial from empty."""
    return {section.label: len(section.fields) for section in TABLE_SECTIONS}


def blocks_of(subsection: str) -> tuple[NarrativeBlock, ...]:
    return tuple(block for block in NARRATIVE_BLOCKS if block.subsection == subsection)


def subsections() -> tuple[tuple[str, str], ...]:
    """`((chapter, subsection), ...)` in the form's own order, deduplicated."""
    seen: list[tuple[str, str]] = []
    for block in NARRATIVE_BLOCKS:
        key = (block.chapter, block.subsection)
        if key not in seen:
            seen.append(key)
    return tuple(seen)


def outline(*, include_tables: bool = True) -> str:
    """The form's structure as text, for prompts and for the operator.

    Rendered from the same tuples the schema is built from, so a prompt can
    never describe a section the deliverable has no field for.
    """
    lines: list[str] = []
    if include_tables:
        lines.append(CHAPTER_I)
        for table in TABLE_SECTIONS:
            lines.append(f"  {table.label} — [기업 제출 자료 전사, 작성 대상 아님]")
    current: tuple[str, str] | None = None
    for block in NARRATIVE_BLOCKS:
        key = (block.chapter, block.subsection)
        if key != current:
            if current is None or key[0] != current[0]:
                lines.append(key[0])
            lines.append(f"  {key[1]}")
            current = key
        lines.append(f"    □ {block.label}")
    return "\n".join(lines)


__all__ = [
    "BLOCK_LABELS",
    "CHAPTER_I",
    "CHAPTER_II",
    "CHAPTER_III",
    "CONCLUSION_FIELD",
    "NARRATIVE_BLOCKS",
    "NARRATIVE_FIELDS",
    "NarrativeBlock",
    "TABLE_SECTIONS",
    "TableSection",
    "blank_table_fields",
    "blocks_of",
    "table_field_counts",
    "outline",
    "subsections",
]
