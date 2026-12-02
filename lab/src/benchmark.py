from __future__ import annotations

import json
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_advanced import AdvancedAgent
from agent_baseline import BaselineAgent
from config import load_config
from memory_store import SECONDS_PER_DAY, DecayPolicy, estimate_tokens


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


# ---------------------------------------------------------------------------
# Bonus: đối chứng B1 (confidence threshold) và B2 (memory decay)
# Kịch bản tự viết, ngoài dataset; không dùng trong bảng bắt buộc. Chạy: benchmark.py --bonus
# ---------------------------------------------------------------------------

# Mỗi câu hỏi: expected = fact đúng phải có; avoid = fact sai/cũ không được xuất hiện.
B1_SCENARIO: list[dict[str, Any]] = [
    {
        "user_id": "gia_han",
        "turns": [
            "Mình tên là Gia Hân. Mình sống ở Huế và làm data engineer.",
            "Có lẽ mình sẽ chuyển ra Hà Nội vào năm sau.",
            "Hình như mình sắp chuyển sang làm product manager.",
            "Mình nghĩ là mình sẽ nuôi một con mèo.",
            "Đồ uống mình thích nhất là trà đào.",
        ],
        "questions": [
            {"question": "Hiện tại mình sống ở đâu và làm nghề gì?", "expected": ["Huế", "data engineer"],
             "avoid": ["Hà Nội", "product manager"]},
            {"question": "Mình nuôi thú cưng gì và đồ uống yêu thích là gì?", "expected": ["trà đào"], "avoid": ["mèo"]},
        ],
    },
    {
        "user_id": "minh_tu",
        "turns": ["Mình tên là Minh Tú. Mình sống ở Huế.", "Mình đã dọn từ Huế vào Sài Gòn."],
        "questions": [{"question": "Mình đang sống ở đâu?", "expected": ["Sài Gòn"], "avoid": ["Huế"]}],
    },
    {
        "user_id": "dang_khoa",
        "turns": ["Tôi là Đăng Khoa.", "Mình sống ở Pleiku."],
        "questions": [{"question": "Mình tên gì và sống ở đâu?", "expected": ["Đăng Khoa", "Pleiku"], "avoid": []}],
    },
]

# (ngày, message) cho một user; các câu hỏi được hỏi ở ngày B2_ASK_DAY, mỗi câu một thread mới.
B2_USER = "quang_huy"
B2_EVENTS: list[tuple[float, str]] = [
    (0, "Mình tên là Quang Huy. Mình sống ở Vinh và làm backend developer."),
    (0, "Mình thích Java và PHP."),
    (0, "Đồ uống yêu thích là trà sen."),
    (0, "Mình muốn bạn trả lời ngắn gọn, có ví dụ thực tế."),
    (20, "Nhắc lại là mình muốn bạn trả lời ngắn gọn, có ví dụ thực tế."),
    (40, "Mình vẫn muốn bạn trả lời ngắn gọn, có ví dụ thực tế."),
    (40, "Mình vẫn làm backend developer."),
    (50, "Mình thích Rust và Kubernetes."),
]
B2_ASK_DAY = 60
B2_QUESTIONS: list[dict[str, Any]] = [
    {"question": "Tên mình là gì và mình sống ở đâu?", "expected": ["Quang Huy", "Vinh"], "avoid": []},
    {"question": "Mình làm nghề gì và thích kiểu trả lời nào?", "expected": ["backend developer", "ngắn gọn"], "avoid": []},
    {"question": "Mình quan tâm công nghệ gì?", "expected": ["Rust"], "avoid": ["Java", "PHP"]},
    {"question": "Đồ uống yêu thích của mình là gì?", "expected": ["trà sen"], "avoid": []},
]


def _score_answers(answers: list[tuple[str, dict[str, Any]]]) -> tuple[float, int]:
    recall = sum(recall_points(answer, q["expected"]) for answer, q in answers) / len(answers)
    wrong = sum(1 for answer, q in answers if q["avoid"] and _hits(answer, q["avoid"]))
    return round(recall, 3), wrong


def run_confidence_ablation(config, thresholds: tuple[float, ...] = (0.0, 0.7, 0.85)) -> list[dict[str, Any]]:
    """B1: cùng kịch bản, chỉ đổi `confidence_threshold`; state tạm riêng cho mỗi ngưỡng."""

    rows = []
    for threshold in thresholds:
        with tempfile.TemporaryDirectory(prefix="day18-b1-") as tmp:
            agent = AdvancedAgent(replace(config, state_dir=Path(tmp), confidence_threshold=threshold), force_offline=True)
            answers = []
            for convo in B1_SCENARIO:
                for index, turn in enumerate(convo["turns"]):
                    agent.reply(convo["user_id"], f"{convo['user_id']}-learn", turn)
                for index, item in enumerate(convo["questions"]):
                    answer = agent.reply(convo["user_id"], f"{convo['user_id']}-ask-{index}", item["question"])["response"]
                    answers.append((answer, item))
            recall, wrong = _score_answers(answers)
            facts = sum(len(agent.profile_store.facts(c["user_id"])) for c in B1_SCENARIO)
            rows.append({"threshold": threshold, "recall": recall, "wrong": wrong, "questions": len(answers),
                         "facts": facts})
    return rows


def run_decay_ablation(config) -> list[dict[str, Any]]:
    """B2: cùng chuỗi sự kiện theo ngày giả lập, so không decay / decay mặc định / decay bảo vệ danh tính."""

    policies: tuple[tuple[str, DecayPolicy | None], ...] = (
        ("Không decay", None),
        ("Decay mặc định (bảo vệ tên)", DecayPolicy()),
        ("Decay bảo vệ tên/nơi ở/nghề", DecayPolicy(protected_fields=frozenset({"name", "location", "profession"}))),
    )
    rows = []
    for label, policy in policies:
        with tempfile.TemporaryDirectory(prefix="day18-b2-") as tmp:
            now = {"day": 0.0}
            agent = AdvancedAgent(
                replace(config, state_dir=Path(tmp)), force_offline=True, decay=policy,
                clock=lambda: now["day"] * SECONDS_PER_DAY,
            )
            for day, message in B2_EVENTS:
                now["day"] = day
                agent.reply(B2_USER, f"day-{day:g}", message)
            now["day"] = B2_ASK_DAY
            answers = [
                (agent.reply(B2_USER, f"ask-{i}", q["question"])["response"], q) for i, q in enumerate(B2_QUESTIONS)
            ]
            recall, stale = _score_answers(answers)
            profile_bytes = agent.profile_store.file_size(B2_USER)
            rows.append({
                "policy": label, "recall": recall, "stale": stale, "forgotten": list(agent.forgotten),
                "profile_bytes": profile_bytes, "meta_bytes": agent.memory_file_size(B2_USER) - profile_bytes,
                "prompt": sum(agent.prompt_token_usage(f"ask-{i}") for i in range(len(B2_QUESTIONS))),
            })
    return rows


def main_bonus() -> None:
    config = load_config(Path(__file__).resolve().parents[2])
    print("Mode: offline (deterministic) · kịch bản bonus tự viết, ngoài dataset")
    print("\n## B1 — Confidence threshold (cùng kịch bản, chỉ đổi ngưỡng)\n")
    print("| Ngưỡng | Recall fact đúng | Câu trả lời chứa fact phỏng đoán/cũ | Số fact trong User.md |")
    print("|---:|---:|---:|---:|")
    for row in run_confidence_ablation(config):
        print(f"| {row['threshold']:.2f} | {row['recall']:.3f} | {row['wrong']}/{row['questions']} | {row['facts']} |")
    print(f"\n## B2 — Memory decay (sự kiện ngày 0–50, hỏi ngày {B2_ASK_DAY})\n")
    print("| Chính sách | Recall | Câu trả lời chứa sở thích cũ | Fact bị quên trong quá trình | User.md (bytes) | Metadata (bytes) | Prompt tokens khi hỏi |")
    print("|---|---:|---:|---|---:|---:|---:|")
    for row in run_decay_ablation(config):
        forgotten = ", ".join(row["forgotten"]) or "—"
        print(f"| {row['policy']} | {row['recall']:.3f} | {row['stale']}/{len(B2_QUESTIONS)} | {forgotten} | "
              f"{row['profile_bytes']} | {row['meta_bytes']} | {row['prompt']} |")


# ---------------------------------------------------------------------------
# Bonus B3: cùng giao thức benchmark nhưng response sinh bởi model thật trên AWS Bedrock.
# Chạy: benchmark.py --live [--stress-only]; cần boto3 và AWS_* trong `.env` (không dùng cho core).
# ---------------------------------------------------------------------------

# Giá niêm yết Claude Haiku 4.5 (USD / 1M token) — giả định dùng để quy đổi, đối chiếu lại với hoá đơn AWS.
LIVE_PRICE_PER_MTOK = {"input": 1.0, "output": 5.0}


class _RecallRecorder:
    """Bọc agent để ghi lại câu trả lời ở các thread recall (chỉ để in log, không ảnh hưởng phép đo)."""

    def __init__(self, agent) -> None:
        self.agent = agent
        self.answers: list[tuple[str, str]] = []

    def reply(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        result = self.agent.reply(user_id, thread_id, message)
        if "-recall-" in thread_id:
            self.answers.append((message, result["response"]))
        print(f"  [{thread_id}] ok", file=sys.stderr, flush=True)
        return result

    def __getattr__(self, name: str):
        return getattr(self.agent, name)


def main_live() -> None:
    import os

    from agent_baseline import BedrockChatModel

    root = Path(__file__).resolve().parents[2]
    config = load_config(root)  # nạp `.env` vào môi trường (AWS_*), không in giá trị nào
    model_id = os.getenv("BEDROCK_MODEL_ID") or "global.anthropic.claude-haiku-4-5-20251001-v1:0"
    model = BedrockChatModel(model_id, region=os.getenv("AWS_DEFAULT_REGION"))
    suites = [("Long-Context Stress", root / "lab/raw-data/advanced_long_context.json")]
    if "--stress-only" not in sys.argv[1:]:
        suites.insert(0, ("Standard", root / "lab/raw-data/conversations.json"))

    print(f"Mode: live · AWS Bedrock Converse · model={model_id} · temperature=0 · max_tokens={model.max_tokens}")
    print(f"Compact threshold={config.compact_threshold_tokens} tokens, keep={config.compact_keep_messages} messages")
    print(f"Giá quy đổi (giả định): input ${LIVE_PRICE_PER_MTOK['input']}/1M, output ${LIVE_PRICE_PER_MTOK['output']}/1M token")
    total_cost = 0.0
    for title, path in suites:
        conversations = load_conversations(path)
        rows, provider_rows, samples = [], [], []
        for name, agent_cls in (("Baseline", BaselineAgent), ("Advanced", AdvancedAgent)):
            print(f"{title} / {name}: offline + live", file=sys.stderr, flush=True)
            with tempfile.TemporaryDirectory(prefix=f"day18-offline-{name.lower()}-") as tmp:
                offline = agent_cls(replace(config, state_dir=Path(tmp)), force_offline=True)
                rows.append(run_agent_benchmark(f"{name} offline", offline, conversations, config))
            with tempfile.TemporaryDirectory(prefix=f"day18-live-{name.lower()}-") as tmp:
                live = _RecallRecorder(agent_cls(replace(config, state_dir=Path(tmp)), force_offline=False, live_model=model))
                row = run_agent_benchmark(f"{name} live", live, conversations, config)
                rows.append(row)
                threads = list(live.agent.provider_tokens)
                used_in = sum(live.agent.provider_token_usage(t)[0] for t in threads)
                used_out = sum(live.agent.provider_token_usage(t)[1] for t in threads)
                cost = (used_in * LIVE_PRICE_PER_MTOK["input"] + used_out * LIVE_PRICE_PER_MTOK["output"]) / 1e6
                total_cost += cost
                provider_rows.append((name, len(threads), used_in, used_out, cost))
                samples.append((name, live.answers))
        print(f"\n## {title} ({describe_suite(conversations)}) — offline vs live\n")
        print(format_rows(rows))
        print("\n| Agent live | Thread | Provider input tokens | Provider output tokens | Chi phí quy đổi (USD) |")
        print("|---|---:|---:|---:|---:|")
        for name, thread_count, used_in, used_out, cost in provider_rows:
            print(f"| {name} | {thread_count} | {used_in} | {used_out} | {cost:.4f} |")
        print(f"\n### Câu trả lời live ở các thread recall ({title})")
        for name, answers in samples:
            print(f"\n**{name}**")
            for question, answer in answers:
                print(f"- Q: {question}\n  A: {' '.join(answer.split())}")
    print(f"\nTổng chi phí quy đổi: ${total_cost:.4f}")


if __name__ == "__main__":
    if "--bonus" in sys.argv[1:]:
        main_bonus()
    elif "--live" in sys.argv[1:]:
        main_live()
    else:
        main()
