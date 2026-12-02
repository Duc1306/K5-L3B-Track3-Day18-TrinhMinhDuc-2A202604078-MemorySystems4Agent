from __future__ import annotations

import json
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_advanced import AdvancedAgent
from agent_baseline import BaselineAgent
from config import load_config
from memory_store import estimate_tokens


@dataclass
class BenchmarkRow:
    agent_name: str
    agent_tokens_only: int
    prompt_tokens_processed: int
    recall_score: float
    response_quality: float
    memory_growth_bytes: int
    compactions: int


QUALITY_FORMULA = (
    "quality = 3 × (tỉ lệ chuỗi kỳ vọng xuất hiện) + 1 (nếu response khác rỗng và ≤ 80 token) "
    "+ 1 (nếu response không phải câu từ chối/không biết); 0 nếu response rỗng; tối đa 5"
)
_UNKNOWN_MARKERS = ("chưa có thông tin", "không biết", "chưa rõ", "không nhớ")
CONCISE_TOKEN_LIMIT = 80

COLUMNS = (
    "Agent",
    "Agent tokens only",
    "Prompt tokens processed",
    "Cross-session recall",
    "Response quality",
    "Memory growth (bytes)",
    "Compactions",
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").casefold()


def load_conversations(path: Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    conversations = data.get("conversations", data) if isinstance(data, dict) else data
    if not isinstance(conversations, list):
        raise ValueError(f"{path}: expected a list of conversations")
    return conversations


def _hits(answer: str, expected: list[str]) -> int:
    normalized = _norm(answer)
    return sum(1 for item in expected if _norm(item) in normalized)


def recall_points(answer: str, expected: list[str]) -> float:
    """1 nếu có đủ mọi chuỗi kỳ vọng, 0.5 nếu có một phần, 0 nếu không có hoặc expected rỗng (NFC + casefold)."""

    if not expected:
        return 0
    hits = _hits(answer, expected)
    if hits == len(expected):
        return 1
    return 0.5 if hits else 0


def heuristic_quality(answer: str, expected: list[str]) -> float:
    """Heuristic 0–5 (xem `QUALITY_FORMULA`). Không phải đánh giá ngữ nghĩa của một LLM thật."""

    if not (answer or "").strip():
        return 0.0
    coverage = _hits(answer, expected) / len(expected) if expected else 0.0
    concise = 1.0 if estimate_tokens(answer) <= CONCISE_TOKEN_LIMIT else 0.0
    committed = 0.0 if any(marker in _norm(answer) for marker in _UNKNOWN_MARKERS) else 1.0
    return round(min(5.0, 3.0 * coverage + concise + committed), 3)


def run_agent_benchmark(agent_name: str, agent, conversations: list[dict[str, Any]], config) -> BenchmarkRow:
    """Chạy một agent trên một suite theo giao thức trong `docs/contracts.md`.

    Mỗi conversation nạp vào một training thread riêng; ngay sau đó mỗi câu recall dùng một thread
    mới chưa có message. Token/prompt/compaction cộng trên mọi thread (training + recall); memory
    growth = tổng kích thước hồ sơ các user của suite sau trừ trước. `expected_contains` chỉ đi vào
    hàm chấm, không bao giờ vào agent.
    """

    user_ids = sorted({conv["user_id"] for conv in conversations})
    size_before = sum(agent.memory_file_size(user) for user in user_ids)
    threads: list[str] = []
    recall_scores: list[float] = []
    quality_scores: list[float] = []

    for index, conv in enumerate(conversations):
        user_id = conv["user_id"]
        train_thread = f"{index:02d}-{conv['id']}-train"
        threads.append(train_thread)
        for turn in conv["turns"]:
            agent.reply(user_id, train_thread, turn)
        for q_index, item in enumerate(conv.get("recall_questions", [])):
            recall_thread = f"{index:02d}-{conv['id']}-recall-{q_index}"
            threads.append(recall_thread)
            answer = agent.reply(user_id, recall_thread, item["question"])["response"]
            expected = item.get("expected_contains", [])
            recall_scores.append(recall_points(answer, expected))
            quality_scores.append(heuristic_quality(answer, expected))

    size_after = sum(agent.memory_file_size(user) for user in user_ids)
    return BenchmarkRow(
        agent_name=agent_name,
        agent_tokens_only=sum(agent.token_usage(t) for t in threads),
        prompt_tokens_processed=sum(agent.prompt_token_usage(t) for t in threads),
        recall_score=round(sum(recall_scores) / len(recall_scores), 3) if recall_scores else 0.0,
        response_quality=round(sum(quality_scores) / len(quality_scores), 3) if quality_scores else 0.0,
        memory_growth_bytes=size_after - size_before,
        compactions=sum(agent.compaction_count(t) for t in threads),
    )


def format_rows(rows: list[BenchmarkRow]) -> str:
    """Bảng markdown với đúng 6 chỉ số của hợp đồng."""

    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "|".join(["---"] + ["---:"] * (len(COLUMNS) - 1)) + "|"]
    for row in rows:
        cells = (
            row.agent_name,
            str(row.agent_tokens_only),
            str(row.prompt_tokens_processed),
            f"{row.recall_score:.3f}",
            f"{row.response_quality:.3f}",
            str(row.memory_growth_bytes),
            str(row.compactions),
        )
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def describe_suite(conversations: list[dict[str, Any]]) -> str:
    turns = sum(len(c["turns"]) for c in conversations)
    questions = sum(len(c.get("recall_questions", [])) for c in conversations)
    return f"{len(conversations)} conversation, {turns} lượt, {questions} câu recall"


def run_suite(conversations: list[dict[str, Any]], config) -> list[BenchmarkRow]:
    """Mỗi agent của suite nhận state tạm riêng, sạch, tự dọn khi xong."""

    rows = []
    for name, agent_cls in (("Baseline", BaselineAgent), ("Advanced", AdvancedAgent)):
        with tempfile.TemporaryDirectory(prefix=f"day18-{name.lower()}-") as tmp:
            suite_config = replace(config, state_dir=Path(tmp))
            agent = agent_cls(suite_config, force_offline=True)
            rows.append(run_agent_benchmark(name, agent, conversations, suite_config))
    return rows


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    config = load_config(root)
    suites = (
        ("Standard", root / "lab/raw-data/conversations.json"),
        ("Long-Context Stress", root / "lab/raw-data/advanced_long_context.json"),
    )
    print(
        f"Mode: offline (deterministic) · compact threshold={config.compact_threshold_tokens} tokens, "
        f"keep={config.compact_keep_messages} messages"
    )
    print(f"Response quality: {QUALITY_FORMULA}")
    for title, path in suites:
        conversations = load_conversations(path)
        print(f"\n## {title} ({describe_suite(conversations)})\n")
        print(format_rows(run_suite(conversations, config)))


if __name__ == "__main__":
    main()
