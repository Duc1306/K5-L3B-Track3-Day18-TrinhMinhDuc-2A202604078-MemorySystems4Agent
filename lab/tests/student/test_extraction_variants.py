"""Các cách diễn đạt ngoài dataset: người chấm có thể dùng tên, correction và câu chữ khác."""
from __future__ import annotations

import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from agent_advanced import AdvancedAgent
from config import load_config
from memory_store import CompactMemoryManager, estimate_tokens, extract_profile_updates


def norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


@pytest.mark.parametrize(
    "message, expected",
    [
        ("Tôi là Hoàng Nam.", {"name": "Hoàng Nam"}),
        ("Mình đã dọn từ Hà Nội vào Sài Gòn.", {"location": "Sài Gòn"}),
        ("Mình chuyển ra Hà Nội làm việc rồi.", {"location": "Hà Nội"}),
        ("Mình không làm data analyst nữa mà chuyển qua product designer.", {"profession": "product designer"}),
        ("Đồ uống mình thích nhất là trà đào.", {"favorite_drink": "trà đào"}),
        ("Mình mê nhất món phở bò.", {"favorite_food": "phở bò"}),
        # "mình là <chức danh>" là nghề, không được hiểu thành tên.
        ("Mình là backend engineer.", {"profession": "backend engineer", "name": None}),
    ],
)
def test_alternative_phrasings_are_extracted(message: str, expected: dict[str, str | None]) -> None:
    facts = extract_profile_updates(message)
    for key, value in expected.items():
        assert facts.get(key) == value


@pytest.mark.parametrize(
    "message",
    [
        "Mình không ở Hà Nội.",
        "Mình không làm product manager.",
        "Tuần trước mình bay ra Đà Nẵng dự hội thảo.",
        "Mình đang du lịch ở Đà Lạt.",
        "Bạn còn nhớ mình tên gì không?",
    ],
)
def test_negations_trips_and_questions_create_no_identity_fact(message: str) -> None:
    facts = extract_profile_updates(message)
    assert not {"name", "location", "profession"} & facts.keys(), facts


def test_style_negation_removes_old_preference(tmp_path: Path) -> None:
    config = replace(load_config(tmp_path), state_dir=tmp_path / "state")
    agent = AdvancedAgent(config, force_offline=True)
    agent.reply("lan", "learn", "Mình muốn bạn trả lời ngắn gọn thành 3 bullet.")
    agent.reply("lan", "learn", "Không cần bullet nữa, cứ trả lời dạng đoạn văn.")
    answer = norm(AdvancedAgent(config, force_offline=True).reply("lan", "fresh", "Mình thích kiểu trả lời nào?")["response"])
    assert "ngắn gọn" in answer and "đoạn văn" in answer
    assert "bullet" not in answer


def test_summary_keeps_entities_and_figures_within_budget() -> None:
    manager = CompactMemoryManager(threshold_tokens=120, keep_messages=2)
    news = (
        "Tin hôm nay: tàu Orion II của dự án Lumen bay thử đạt Mach 2.3 vào tháng 9 năm 2031, "
        "chi phí tăng 35 phần trăm so với kế hoạch. "
    ) * 3
    manager.append("t", "user", news)
    replaced = [news]
    for index in range(15):
        filler = "Bối cảnh vận hành pipeline, log và cấu hình dài dòng. " * 6 + str(index)
        manager.append("t", "user", filler)
        replaced.append(filler)
    summary = manager.context("t")["summary"]
    for detail in ("Orion II", "Mach 2.3", "năm 2031", "35 phần trăm"):
        assert detail in summary
    assert estimate_tokens(summary) < sum(estimate_tokens(t) for t in replaced[:-2]) / 4
