from __future__ import annotations

import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from agent_advanced import AdvancedAgent
from agent_baseline import BaselineAgent
from config import load_config
from memory_store import CompactMemoryManager, UserProfileStore, estimate_tokens

LONG_NOTE = "Ghi chép kỹ thuật dài về pipeline dữ liệu, log và cấu hình triển khai. " * 8


def norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def ask(agent, user_id: str, thread_id: str, message: str) -> str:
    result = agent.reply(user_id, thread_id, message)
    assert isinstance(result, dict) and isinstance(result["response"], str)
    return norm(result["response"])


def make_config(tmp_path: Path):
    """Config riêng cho từng test: state trong tmp_path, ngưỡng compact thấp để compact xảy ra nhanh."""

    config = load_config(tmp_path)
    return replace(
        config,
        state_dir=tmp_path / "state",
        compact_threshold_tokens=80,
        compact_keep_messages=2,
        live_mode=False,
    )


def test_user_markdown_read_write_edit(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    store = UserProfileStore(config.state_dir / "profiles")

    assert store.read_text("bao_chau") == "" and store.file_size("bao_chau") == 0
    path = store.write_text("bao_chau", "Cần Thơ, rồi lại Cần Thơ\n")
    assert path == store.path_for("bao_chau") and path.name == "User.md"
    store.write_text("khoi", "Vinh\n")

    # edit chỉ thay lần xuất hiện đầu tiên; chuỗi không có thì trả False và không đổi file.
    assert store.edit_text("bao_chau", "Cần Thơ", "Đà Lạt") is True
    assert store.read_text("bao_chau") == "Đà Lạt, rồi lại Cần Thơ\n"
    assert store.edit_text("bao_chau", "Pleiku", "x") is False
    assert store.read_text("bao_chau") == "Đà Lạt, rồi lại Cần Thơ\n"
    assert store.file_size("bao_chau") == len("Đà Lạt, rồi lại Cần Thơ\n".encode("utf-8"))

    # upsert fact: correction thay đúng dòng fact, giữ nội dung tự do, không chạm user khác.
    assert store.upsert_facts("bao_chau", {"location": "Cần Thơ"}) is True
    assert store.upsert_facts("bao_chau", {"location": "Đà Lạt"}) is True
    assert store.upsert_facts("bao_chau", {"location": "Đà Lạt"}) is False
    text = UserProfileStore(config.state_dir / "profiles").read_text("bao_chau")
    assert "- location: Đà Lạt" in text and "- location: Cần Thơ" not in text
    assert text.startswith("Đà Lạt, rồi lại Cần Thơ")
    assert store.read_text("khoi") == "Vinh\n"

    # ID có thể thoát thư mục profile phải bị từ chối.
    for unsafe in ("../escape", "..\\escape", "C:/escape", "a/b", ""):
        with pytest.raises(ValueError):
            store.path_for(unsafe)
    assert not (config.state_dir / "escape").exists()


def test_compact_trigger(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    manager = CompactMemoryManager(config.compact_threshold_tokens, config.compact_keep_messages)

    manager.append("short", "user", "Mình tên là Hà My.")
    manager.append("short", "assistant", "Mình đã ghi nhận.")
    assert manager.compaction_count("short") == 0 and manager.context("short")["summary"] == ""

    manager.append("long", "user", "Mình tên là Quốc Khánh. Mình sống ở Cần Thơ.")
    replaced = ["Mình tên là Quốc Khánh. Mình sống ở Cần Thơ."]
    for index in range(12):
        note = f"{LONG_NOTE} Mốc {index}."
        manager.append("long", "user", note)
        replaced.append(note)

    ctx = manager.context("long")
    assert manager.compaction_count("long") >= 2 and ctx["compactions"] == manager.compaction_count("long")
    # Giữ nguyên chính xác 2 message gần nhất.
    assert ctx["messages"] == [{"role": "user", "content": text} for text in replaced[-2:]]
    # Summary kế thừa fact từ message đầu tiên dù đã compact nhiều lần, và ngắn hơn phần lịch sử bị thay.
    summary = norm(ctx["summary"])
    assert "quốc khánh" in summary and "cần thơ" in summary
    assert estimate_tokens(ctx["summary"]) < sum(estimate_tokens(t) for t in replaced[:-2])
    # Thread khác không bị ảnh hưởng.
    assert manager.compaction_count("short") == 0
    assert len(manager.context("short")["messages"]) == 2


def test_cross_session_recall(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    learner = AdvancedAgent(config, force_offline=True)
    ask(learner, "bao_chau", "learn", "Mình tên là Bảo Châu. Mình sống ở Cần Thơ và làm data analyst.")
    ask(learner, "bao_chau", "learn", "Mình không còn ở Cần Thơ nữa, giờ mình chuyển sang sống ở Đà Lạt.")
    ask(learner, "bao_chau", "learn", "Tuần sau mình đi công tác ở Hà Nội vài ngày.")
    ask(learner, "bao_chau", "learn", "Mình có còn ở Cần Thơ không?")
    ask(learner, "khoi", "learn", "Mình tên là Minh Khôi. Mình sống ở Vinh.")

    # Instance mới + thread mới: chỉ có User.md mới giúp nhớ được.
    restarted = AdvancedAgent(config, force_offline=True)
    answer = ask(restarted, "bao_chau", "fresh", "Mình tên gì, đang sống ở đâu và làm nghề gì?")
    assert "bảo châu" in answer and "đà lạt" in answer and "data analyst" in answer
    assert "cần thơ" not in answer and "hà nội" not in answer
    assert "minh khôi" not in answer and "vinh" not in answer
    assert restarted.memory_file_size("bao_chau") > 0

    baseline = BaselineAgent(config, force_offline=True)
    ask(baseline, "bao_chau", "old", "Mình tên là Bảo Châu.")
    assert "bảo châu" in ask(baseline, "bao_chau", "old", "Mình tên gì?")
    assert "bảo châu" not in ask(baseline, "bao_chau", "new", "Mình tên gì?")
    assert baseline.memory_file_size("bao_chau") == 0


def test_compact_reduces_prompt_load_on_long_thread(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    baseline = BaselineAgent(config, force_offline=True)
    advanced = AdvancedAgent(config, force_offline=True)

    opening = "Mình tên là Thu Trang. Mình sống ở Quy Nhơn."
    baseline.reply("trang", "long", opening)
    advanced.reply("trang", "long", opening)
    advanced_turn_prompts = []
    for index in range(30):
        note = f"{LONG_NOTE} Mốc {index}."
        baseline.reply("trang", "long", note)
        advanced_turn_prompts.append(advanced.reply("trang", "long", note)["prompt_tokens"])

    assert advanced.compaction_count("long") > 0 and baseline.compaction_count("long") == 0
    assert 0 < advanced.prompt_token_usage("long") < baseline.prompt_token_usage("long") / 2
    # Prompt mỗi lượt của Advanced không phình theo độ dài thread (Baseline thì tăng tuyến tính).
    assert max(advanced_turn_prompts[10:]) - min(advanced_turn_prompts[10:]) < estimate_tokens(LONG_NOTE)
    # Giảm prompt không được đổi bằng việc quên: fact ở lượt đầu vẫn trả lời được trong cùng thread.
    answer = ask(advanced, "trang", "long", "Mình tên gì và sống ở đâu?")
    assert "thu trang" in answer and "quy nhơn" in answer
