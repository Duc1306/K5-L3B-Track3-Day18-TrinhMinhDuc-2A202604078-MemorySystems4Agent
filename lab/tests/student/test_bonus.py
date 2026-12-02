"""Bonus B1 (confidence threshold) và B2 (memory decay) — đồng hồ giả lập để kết quả xác định."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agent_advanced import AdvancedAgent
from config import load_config
from memory_store import SECONDS_PER_DAY, DecayPolicy, extract_profile_candidates, extract_profile_updates


def make_config(tmp_path: Path, threshold: float = 0.7):
    return replace(load_config(tmp_path), state_dir=tmp_path / "state", confidence_threshold=threshold)


class FakeClock:
    def __init__(self) -> None:
        self.day = 0.0

    def __call__(self) -> float:
        return self.day * SECONDS_PER_DAY


# ---------------------------------------------------------------- B1


def confidence(message: str, key: str) -> float:
    return next(c.confidence for c in extract_profile_candidates(message) if c.key == key)


def test_confidence_orders_explicit_inferred_and_hedged() -> None:
    explicit = confidence("Mình sống ở Huế.", "location")
    unknown_place = confidence("Mình sống ở Pleiku.", "location")
    hedged = confidence("Có lẽ mình sẽ chuyển ra Hà Nội.", "location")
    assert explicit > unknown_place > 0.7 > hedged
    assert confidence("Mình tên là Gia Hân.", "name") > confidence("Tôi là Gia Hân.", "name")
    # Rào đón chỉ tính trong mệnh đề chứa giá trị: kế hoạch ở mệnh đề sau không làm yếu nơi ở hiện tại.
    assert confidence("Mình sống ở Huế, tháng sau sẽ đi Đà Lạt chơi.", "location") == explicit


def test_threshold_changes_what_is_written(tmp_path: Path) -> None:
    turns = [
        "Mình sống ở Huế và làm data engineer.",
        "Có lẽ mình sẽ chuyển ra Hà Nội vào năm sau.",
        "Hình như mình sắp chuyển sang làm product manager.",
    ]
    results = {}
    for threshold in (0.0, 0.7):
        agent = AdvancedAgent(make_config(tmp_path / str(threshold), threshold), force_offline=True)
        for turn in turns:
            agent.reply("han", "learn", turn)
        results[threshold] = agent.profile_store.facts("han")
    # Trước (ngưỡng 0): phỏng đoán ghi đè fact thật. Sau (ngưỡng 0.7): giữ fact đã khẳng định.
    assert results[0.0]["location"] == "Hà Nội" and results[0.0]["profession"] == "product manager"
    assert results[0.7]["location"] == "Huế" and results[0.7]["profession"] == "data engineer"


def test_confident_correction_still_passes_threshold(tmp_path: Path) -> None:
    agent = AdvancedAgent(make_config(tmp_path, 0.7), force_offline=True)
    agent.reply("tu", "learn", "Mình sống ở Huế.")
    agent.reply("tu", "learn", "Mình đã dọn từ Huế vào Sài Gòn.")
    assert agent.profile_store.facts("tu")["location"] == "Sài Gòn"


def test_default_extraction_matches_config_threshold() -> None:
    assert extract_profile_updates("Có lẽ mình sẽ chuyển ra Hà Nội.") == {}
    assert extract_profile_updates("Có lẽ mình sẽ chuyển ra Hà Nội.", min_confidence=0.0) == {"location": "Hà Nội"}


# ---------------------------------------------------------------- B2


def decaying_agent(tmp_path: Path, clock: FakeClock, policy: DecayPolicy | None = None) -> AdvancedAgent:
    return AdvancedAgent(make_config(tmp_path), force_offline=True, decay=policy or DecayPolicy(), clock=clock)


def tick(agent: AdvancedAgent, clock: FakeClock, day: float) -> dict[str, str]:
    clock.day = day
    agent.reply("huy", f"day-{day:g}", "Xin chào.")  # câu không chứa fact: chỉ kích hoạt decay
    return agent.profile_store.facts("huy")


def test_single_mention_decays_after_half_life(tmp_path: Path) -> None:
    clock = FakeClock()
    agent = decaying_agent(tmp_path, clock)
    agent.reply("huy", "learn", "Mình tên là Quang Huy. Đồ uống yêu thích là trà sen.")
    assert tick(agent, clock, 29)["favorite_drink"] == "trà sen"
    facts = tick(agent, clock, 31)
    assert "favorite_drink" not in facts
    assert facts["name"] == "Quang Huy"  # field được bảo vệ
    assert "favorite_drink=trà sen" in agent.forgotten


def test_frequency_and_refresh_extend_lifetime(tmp_path: Path) -> None:
    clock = FakeClock()
    agent = decaying_agent(tmp_path, clock)
    for _ in range(3):
        agent.reply("huy", "learn", "Mình sống ở Vinh.")
    agent.reply("huy", "learn", "Món ăn yêu thích là bún bò.")
    clock.day = 25
    agent.reply("huy", "learn", "Món ăn yêu thích là bún bò.")  # nhắc lại → làm mới
    facts = tick(agent, clock, 50)
    assert facts["location"] == "Vinh"  # 3 lần nhắc: sống tới ~60 ngày
    assert facts["favorite_food"] == "bún bò"  # 2 lần, lần cuối ngày 25
    assert "location" not in tick(agent, clock, 61)


def test_correction_resets_mentions(tmp_path: Path) -> None:
    clock = FakeClock()
    agent = decaying_agent(tmp_path, clock)
    for _ in range(3):
        agent.reply("huy", "learn", "Mình sống ở Vinh.")
    clock.day = 1
    agent.reply("huy", "learn", "Mình đã dọn từ Vinh vào Sài Gòn.")
    # Giá trị mới chỉ có 1 lần nhắc nên hết hạn sau ~30 ngày, không thừa hưởng 3 lần nhắc của Vinh.
    assert tick(agent, clock, 30)["location"] == "Sài Gòn"
    assert "location" not in tick(agent, clock, 32)


def test_protected_fields_and_list_items(tmp_path: Path) -> None:
    clock = FakeClock()
    policy = DecayPolicy(protected_fields=frozenset({"name", "location"}))
    agent = decaying_agent(tmp_path, clock, policy)
    agent.reply("huy", "learn", "Mình tên là Quang Huy. Mình sống ở Vinh. Mình thích Java và PHP.")
    clock.day = 50
    agent.reply("huy", "learn", "Mình thích Rust.")
    facts = tick(agent, clock, 60)
    assert facts["name"] == "Quang Huy" and facts["location"] == "Vinh"
    assert facts["interests"] == "Rust"  # mục cũ của danh sách quên riêng, mục mới còn


# ---------------------------------------------------------------- B3 (không gọi mạng: model giả)


class FakeLiveModel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, str]]]] = []

    def chat(self, system: str, messages: list[dict[str, str]]) -> tuple[str, int, int]:
        self.calls.append((system, [dict(m) for m in messages]))
        return f"live-{len(self.calls)}", 100, 7


def test_live_advanced_sends_profile_summary_and_recent(tmp_path: Path) -> None:
    model = FakeLiveModel()
    config = replace(make_config(tmp_path), compact_threshold_tokens=80, compact_keep_messages=2)
    agent = AdvancedAgent(config, force_offline=False, live_model=model)
    agent.reply("han", "t", "Mình tên là Gia Hân. Mình sống ở Huế.")
    for index in range(6):
        agent.reply("han", "t", "Ghi chú dài về pipeline và cấu hình triển khai. " * 6 + str(index))
    result = agent.reply("han", "t", "Mình tên gì?")
    system, messages = model.calls[-1]
    assert result["mode"] == "live" and result["response"] == f"live-{len(model.calls)}"
    assert "- name: Gia Hân" in system and "Tóm tắt" in system  # User.md + summary nằm trong system prompt
    assert messages[-1] == {"role": "user", "content": "Mình tên gì?"} and len(messages) <= 2
    assert agent.provider_token_usage("t") == (100 * len(model.calls), 7 * len(model.calls))
    # Ghi nhớ vẫn đi qua CP1: User.md có fact dù response do model sinh.
    assert agent.profile_store.facts("han")["location"] == "Huế"


def test_force_offline_ignores_live_model(tmp_path: Path) -> None:
    model = FakeLiveModel()
    agent = AdvancedAgent(make_config(tmp_path), force_offline=True, live_model=model)
    assert agent.reply("han", "t", "Mình tên gì?")["mode"] == "offline" and not model.calls


def test_converse_messages_start_with_user_and_alternate() -> None:
    from agent_baseline import BedrockChatModel

    shaped = BedrockChatModel._converse_messages([
        {"role": "assistant", "content": "a0"},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a1"},
    ])
    assert [m["role"] for m in shaped] == ["user", "assistant"]
    assert shaped[0]["content"][0]["text"] == "u1\n\nu2"


def test_decay_is_off_by_default(tmp_path: Path) -> None:
    agent = AdvancedAgent(make_config(tmp_path), force_offline=True)
    agent.reply("huy", "learn", "Đồ uống yêu thích là trà sen.")
    assert agent.decay_tracker is None
    assert agent.memory_file_size("huy") == agent.profile_store.file_size("huy")
    assert not list((tmp_path / "state").rglob("memory_meta.json"))
