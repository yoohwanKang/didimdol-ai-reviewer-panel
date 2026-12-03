"""넘겨주는 스킬 묶음이 실제로 단독 실행 가능한지.

`scripts/build_reviewer_kit.py`가 만드는 폴더는 다른 저장소에 복사되어
이 프로젝트 없이 돈다. 그러니 "조립이 됐다"가 아니라 "조립된 것이 이 저장소
밖에서 돈다"를 확인해야 한다 - 받는 쪽이 처음 실행할 때 깨지면 도입 자체가
멈춘다.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _build(tmp_path: Path) -> Path:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_reviewer_kit", ROOT / "scripts" / "build_reviewer_kit.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build(tmp_path)


def test_the_kit_carries_everything_it_needs(tmp_path):
    kit = _build(tmp_path)

    assert (kit / "SKILL.md").is_file()
    assert (kit / "README.md").is_file()
    assert len(list((kit / "personas").glob("*.md"))) == 5
    assert (kit / "precedents" / "cards.jsonl").is_file()
    assert (kit / "precedents" / "search.py").is_file()

    # 성향 본문이 실제로 담겼는지 (빈 템플릿이 나가면 받는 쪽은 모른다)
    forensic = (kit / "personas" / "forensic.md").read_text(encoding="utf-8")
    assert "심사역 성향:" in forensic and "주요 관심사:" in forensic
    assert len(forensic) > 1000


def test_the_kit_runs_outside_this_repository(tmp_path):
    """이 저장소의 src/ 없이, 설치한 패키지 없이 돌아야 한다."""
    kit = _build(tmp_path)

    result = subprocess.run(
        [sys.executable, "-I", "precedents/search.py",
         "--cards", "precedents/cards.jsonl",
         "--situation", "계약 금액을 확정 매출처럼 제시한다", "--k", "2"],
        cwd=kit, capture_output=True, text=True, encoding="utf-8",
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok"
    assert payload["hits"]
    assert all("keywords" not in hit for hit in payload["hits"])


def test_the_skill_keeps_the_query_guidance_that_was_measured(tmp_path):
    """쟁점별 질의 요령은 측정으로 효과가 확인된 것이다. 템플릿을 손보다
    이 부분이 빠지면 받는 쪽은 뭉친 질의를 쓰게 되고, 맞는 선례가 10위 밖으로
    밀려난다."""
    skill = (_build(tmp_path) / "SKILL.md").read_text(encoding="utf-8")

    assert "쟁점 하나만" in skill
    assert "나눠서" in skill
    assert "지어내지 않는다" in skill  # 선례 날조 금지
