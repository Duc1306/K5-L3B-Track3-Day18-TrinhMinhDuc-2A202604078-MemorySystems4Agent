from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from config import LabConfig, load_config
from memory_store import (
    PROFILE_FIELDS,
    estimate_tokens,
    extract_profile_updates,
    is_question,
    merge_profile_facts,
)
from model_provider import build_chat_model
from vi_text import split_sentences

# Từ khoá trong câu hỏi → field hồ sơ được hỏi tới. Dùng chung cho Baseline và Advanced.
_FIELD_CUES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("name", re.compile(r"\btên\b|\blà ai\b|\bbiết .+ không\b", re.IGNORECASE)),
    ("location", re.compile(r"\bở đâu\b|\bnơi ở\b|\bsống\b|\bđang ở\b|\bcòn ở\b", re.IGNORECASE)),
    ("profession", re.compile(r"\bnghề\b|\blàm gì\b|\bcông việc\b", re.IGNORECASE)),
    ("response_style", re.compile(r"\bstyle\b|\bkiểu trả lời\b|\bcách trả lời\b|\btrả lời\b", re.IGNORECASE)),
    ("interests", re.compile(r"\bquan tâm\b|\bsở thích\b", re.IGNORECASE)),
    ("favorite_drink", re.compile(r"\buống\b", re.IGNORECASE)),
    ("favorite_food", re.compile(r"\bmón\b|\băn\b", re.IGNORECASE)),
    ("pet", re.compile(r"\bnuôi\b|\bthú cưng\b", re.IGNORECASE)),
)
_SUMMARY_CUE = re.compile(r"\btóm tắt\b|\blà ai\b|\bvề mình\b", re.IGNORECASE)
_SUMMARY_FIELDS = ("name", "profession", "interests")
_RECALL_REQUEST = re.compile(r"\b(nhắc lại|nhắc ngắn|nhớ lại|tóm tắt|cho mình biết)\b", re.IGNORECASE)

ACK_RESPONSE = "Mình đã ghi nhận."

# ---------------------------------------------------------------------------
# Bonus B3: live mode qua AWS Bedrock (Converse API)
# `config.py`/`model_provider.py` (khoá) không có provider Bedrock, nên client nằm ở đây và chỉ bật khi
# truyền `live_model` vào agent. Credential lấy từ biến môi trường AWS_* (đọc từ `.env`), không bao giờ log.
# ---------------------------------------------------------------------------

DEFAULT_BEDROCK_MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
LIVE_SYSTEM_PROMPT = (
    "Bạn là trợ lý cá nhân nói tiếng Việt. Trả lời ngắn gọn, tối đa 3 câu. "
    "Khi người dùng hỏi về thông tin của chính họ, chỉ dùng thông tin hiện tại có trong hồ sơ hoặc hội thoại; "
    "nếu thông tin đã được đính chính thì chỉ nêu giá trị mới. Nếu không có thông tin thì nói là bạn chưa biết, không đoán."
)


class BedrockChatModel:
    """Client tối giản cho Bedrock Converse; trả (text, input_tokens, output_tokens) do provider báo về."""

    def __init__(self, model_id: str = DEFAULT_BEDROCK_MODEL, region: str | None = None, max_tokens: int = 300) -> None:
        import boto3  # lazy: phần offline không cần SDK
        from botocore.config import Config

        self.model_id = model_id
        self.max_tokens = max_tokens
        retry = Config(retries={"max_attempts": 8, "mode": "adaptive"}, read_timeout=60)
        self.client = boto3.client("bedrock-runtime", region_name=region, config=retry)

    @staticmethod
    def _converse_messages(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Converse yêu cầu bắt đầu bằng user và xen kẽ vai trò: bỏ assistant đầu, gộp message liền vai."""

        result: list[dict[str, Any]] = []
        for message in messages:
            if not result and message["role"] != "user":
                continue
            if result and result[-1]["role"] == message["role"]:
                result[-1]["content"][0]["text"] += "\n\n" + message["content"]
            else:
                result.append({"role": message["role"], "content": [{"text": message["content"]}]})
        return result

    def chat(self, system: str, messages: list[dict[str, str]]) -> tuple[str, int, int]:
        response = self.client.converse(
            modelId=self.model_id,
            system=[{"text": system}],
            messages=self._converse_messages(messages),
            inferenceConfig={"maxTokens": self.max_tokens, "temperature": 0},
        )
        text = "".join(block.get("text", "") for block in response["output"]["message"]["content"]).strip()
        usage = response.get("usage", {})
        return text, int(usage.get("inputTokens", 0)), int(usage.get("outputTokens", 0))


def is_recall_request(message: str) -> bool:
    return any(is_question(s) or _RECALL_REQUEST.search(s) for s in split_sentences(message))


def requested_fields(message: str) -> list[str]:
    fields = [name for name, cue in _FIELD_CUES if cue.search(message)]
    if _SUMMARY_CUE.search(message):
        fields += [f for f in _SUMMARY_FIELDS if f not in fields]
    return fields


def compose_offline_reply(facts: dict[str, str], message: str) -> str:
    """Phản hồi xác định từ các fact đang biết.

    Câu hỏi/yêu cầu nhắc lại → trả đúng các field được hỏi, chỉ dùng giá trị hiện tại (không liệt kê
    giá trị cũ). Lời kể bình thường → xác nhận ngắn.
    """

    if not is_recall_request(message):
        return ACK_RESPONSE
    fields = requested_fields(message)
    if not fields:
        return "Mình chưa rõ bạn muốn mình nhắc lại thông tin nào."
    known = [f"{PROFILE_FIELDS[f]}: {facts[f]}" for f in fields if facts.get(f)]
    missing = [PROFILE_FIELDS[f].lower() for f in fields if not facts.get(f)]
    parts = []
    if known:
        parts.append("Theo những gì mình nhớ: " + "; ".join(known) + ".")
    if missing:
        parts.append("Mình chưa có thông tin về " + ", ".join(missing) + ".")
    return " ".join(parts)


@dataclass
class SessionState:
    messages: list[dict[str, str]] = field(default_factory=list)
    token_usage: int = 0
    prompt_tokens_processed: int = 0


class BaselineAgent:
    """Agent A: chỉ nhớ trong một thread (lịch sử đầy đủ trên RAM), không có `User.md`."""

    def __init__(
        self, config: LabConfig | None = None, force_offline: bool = False, *, live_model: BedrockChatModel | None = None
    ) -> None:
        self.config = config or load_config()
        self.force_offline = force_offline
        self.sessions: dict[str, SessionState] = {}
        # Bonus B3: chỉ chạy live khi được truyền model và không bị ép offline (test/benchmark core luôn offline).
        self.live_model = None if force_offline else live_model
        self.provider_tokens: dict[str, list[int]] = {}

        # (Tuỳ chọn, bonus) bật live mode khi config cho phép, ví dụ:
        # if not force_offline and self.config.live_mode:
        #     self.langchain_agent = self._maybe_build_langchain_agent()
        self.langchain_agent = None

    def reply(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        if self.live_model is not None:
            return self._reply_live(thread_id, message)
        return self._reply_offline(thread_id, message)

    def provider_token_usage(self, thread_id: str) -> tuple[int, int]:
        """(input, output) token do provider báo về cho thread; (0, 0) ở offline."""

        used = self.provider_tokens.get(thread_id, [0, 0])
        return used[0], used[1]

    def _reply_live(self, thread_id: str, message: str) -> dict[str, Any]:
        session = self.sessions.setdefault(thread_id, SessionState())
        session.messages.append({"role": "user", "content": message})
        prompt_tokens = estimate_tokens(LIVE_SYSTEM_PROMPT) + sum(estimate_tokens(m["content"]) for m in session.messages)
        response, input_tokens, output_tokens = self.live_model.chat(LIVE_SYSTEM_PROMPT, session.messages)
        session.messages.append({"role": "assistant", "content": response})
        session.prompt_tokens_processed += prompt_tokens
        session.token_usage += estimate_tokens(message) + estimate_tokens(response)
        used = self.provider_tokens.setdefault(thread_id, [0, 0])
        used[0] += input_tokens
        used[1] += output_tokens
        return {"response": response, "prompt_tokens": prompt_tokens, "mode": "live",
                "provider_input_tokens": input_tokens, "provider_output_tokens": output_tokens}

    def token_usage(self, thread_id: str) -> int:
        session = self.sessions.get(thread_id)
        return session.token_usage if session else 0

    def prompt_token_usage(self, thread_id: str) -> int:
        session = self.sessions.get(thread_id)
        return session.prompt_tokens_processed if session else 0

    def compaction_count(self, thread_id: str) -> int:
        # Baseline has no compact memory.
        return 0

    def memory_file_size(self, user_id: str) -> int:
        # Baseline has no persistent memory file, so memory growth is always 0.
        return 0

    def _reply_offline(self, thread_id: str, message: str) -> dict[str, Any]:
        session = self.sessions.setdefault(thread_id, SessionState())
        session.messages.append({"role": "user", "content": message})

        # Prompt của lượt này = toàn bộ lịch sử thread (đã gồm message hiện tại đúng một lần).
        prompt_tokens = sum(estimate_tokens(m["content"]) for m in session.messages)

        # "Bộ nhớ" duy nhất: fact đọc lại từ các message user của chính thread này.
        facts: dict[str, str] = {}
        for item in session.messages:
            if item["role"] == "user":
                facts = merge_profile_facts(facts, extract_profile_updates(item["content"]))
        response = compose_offline_reply(facts, message)

        session.messages.append({"role": "assistant", "content": response})
        session.prompt_tokens_processed += prompt_tokens
        session.token_usage += estimate_tokens(message) + estimate_tokens(response)
        return {"response": response, "prompt_tokens": prompt_tokens, "mode": "offline"}

    def _maybe_build_langchain_agent(self):
        """TUỲ CHỌN (bonus live mode) — bỏ qua được nếu chỉ làm offline.

        Optionally wire `create_agent` + `InMemorySaver` here.

        Use `build_chat_model(self.config.model)` so the baseline can run with any supported provider.
        """

        raise NotImplementedError
