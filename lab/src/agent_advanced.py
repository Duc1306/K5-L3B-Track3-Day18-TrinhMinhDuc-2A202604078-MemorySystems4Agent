from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from config import LabConfig, load_config
from memory_store import (
    CompactMemoryManager,
    DecayPolicy,
    FactDecayTracker,
    UserProfileStore,
    estimate_tokens,
    extract_profile_updates,
)
from agent_baseline import LIVE_SYSTEM_PROMPT, BedrockChatModel, compose_offline_reply
from model_provider import build_chat_model


@dataclass
class AgentContext:
    user_id: str
    memory_path: str


class AdvancedAgent:
    """Agent B: nhớ trong thread (recent + summary), hồ sơ bền vững `User.md` và compact memory."""

    def __init__(
        self,
        config: LabConfig | None = None,
        force_offline: bool = False,
        *,
        decay: DecayPolicy | None = None,
        clock: Callable[[], float] = time.time,
        live_model: BedrockChatModel | None = None,
    ) -> None:
        """`decay` (bonus B2) mặc định tắt để phần bắt buộc không đổi; `clock` cho phép test/benchmark giả lập thời gian.
        `live_model` (bonus B3) chỉ có tác dụng khi `force_offline=False`."""

        self.config = config or load_config()
        self.force_offline = force_offline
        self.live_model = None if force_offline else live_model
        self.provider_tokens: dict[str, list[int]] = {}
        self.profile_store = UserProfileStore(self.config.state_dir / "profiles")
        self.decay_tracker = FactDecayTracker(self.profile_store, decay, clock) if decay else None
        self.forgotten: list[str] = []
        self.compact_memory = CompactMemoryManager(
            threshold_tokens=self.config.compact_threshold_tokens,
            keep_messages=self.config.compact_keep_messages,
        )
        self.thread_tokens: dict[str, int] = {}
        self.thread_prompt_tokens: dict[str, int] = {}
        self._thread_keys: dict[str, set[str]] = {}

        # (Tuỳ chọn, bonus) bật live mode khi config cho phép, ví dụ:
        # if not force_offline and self.config.live_mode:
        #     self.langchain_agent = self._maybe_build_langchain_agent()
        self.langchain_agent = None

    def reply(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        # Phần bắt buộc luôn đi đường offline xác định; live (B3) chỉ khác ở bước sinh response.
        return self._reply_offline(user_id, thread_id, message)

    def provider_token_usage(self, thread_id: str) -> tuple[int, int]:
        """(input, output) token do provider báo về cho thread; (0, 0) ở offline."""

        used = self.provider_tokens.get(thread_id, [0, 0])
        return used[0], used[1]

    def _live_system_prompt(self, user_id: str, key: str) -> str:
        """System prompt live = chỉ dẫn chung + User.md + summary; recent messages đi riêng trong `messages`."""

        parts = [LIVE_SYSTEM_PROMPT]
        if profile := self.profile_store.read_text(user_id).strip():
            parts.append("Hồ sơ người dùng (User.md, đã cập nhật correction):\n" + profile)
        if summary := str(self.compact_memory.context(key)["summary"]).strip():
            parts.append("Tóm tắt phần hội thoại cũ của thread này:\n" + summary)
        return "\n\n".join(parts)

    def token_usage(self, thread_id: str) -> int:
        return self.thread_tokens.get(thread_id, 0)

    def prompt_token_usage(self, thread_id: str) -> int:
        return self.thread_prompt_tokens.get(thread_id, 0)

    def memory_file_size(self, user_id: str) -> int:
        # Khi bật decay, metadata cũng là bộ nhớ bền vững nên tính vào memory growth.
        meta = self.decay_tracker.meta_size(user_id) if self.decay_tracker else 0
        return self.profile_store.file_size(user_id) + meta

    def compaction_count(self, thread_id: str) -> int:
        return sum(self.compact_memory.compaction_count(key) for key in self._thread_keys.get(thread_id, ()))

    def _memory_key(self, user_id: str, thread_id: str) -> str:
        """Khoá compact memory theo (user, thread): hai user dùng cùng tên thread không thấy lịch sử của nhau."""

        key = f"{user_id}::{thread_id}"
        self._thread_keys.setdefault(thread_id, set()).add(key)
        return key

    def _reply_offline(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        key = self._memory_key(user_id, thread_id)
        # 1-2. Fact ổn định có độ tin cậy >= ngưỡng (B1) → User.md (correction ghi đè, câu hỏi/nhiễu không tạo fact).
        updates = extract_profile_updates(message, self.config.confidence_threshold)
        self.profile_store.upsert_facts(user_id, updates)
        if self.decay_tracker:
            # B2: làm mới fact vừa được khẳng định, rồi quên fact đã yếu trước khi đọc hồ sơ cho lượt này.
            self.decay_tracker.observe(user_id, updates)
            self.forgotten.extend(self.decay_tracker.apply(user_id))
        # 3. Message hiện tại vào compact memory (có thể kích hoạt compact).
        self.compact_memory.append(key, "user", message)
        # 4. Prompt của lượt = User.md + summary + recent (đã gồm message hiện tại đúng một lần).
        prompt_tokens = self._estimate_prompt_context_tokens(user_id, key)
        # 5. Sinh response: offline từ hồ sơ bền vững; live gửi đúng các phần đã đo ở bước 4 + system prompt.
        result: dict[str, Any] = {"mode": "offline"}
        if self.live_model is None:
            response = self._offline_response(user_id, key, message)
        else:
            prompt_tokens += estimate_tokens(LIVE_SYSTEM_PROMPT)
            recent = self.compact_memory.context(key)["messages"]
            response, input_tokens, output_tokens = self.live_model.chat(self._live_system_prompt(user_id, key), recent)  # type: ignore[arg-type]
            used = self.provider_tokens.setdefault(thread_id, [0, 0])
            used[0] += input_tokens
            used[1] += output_tokens
            result = {"mode": "live", "provider_input_tokens": input_tokens, "provider_output_tokens": output_tokens}
        # 6. Lưu lượt assistant và cộng counter.
        self.compact_memory.append(key, "assistant", response)
        self.thread_prompt_tokens[thread_id] = self.prompt_token_usage(thread_id) + prompt_tokens
        self.thread_tokens[thread_id] = self.token_usage(thread_id) + estimate_tokens(message) + estimate_tokens(response)
        return {"response": response, "prompt_tokens": prompt_tokens, **result}

    def _estimate_prompt_context_tokens(self, user_id: str, thread_id: str) -> int:
        # `thread_id` ở đây là khoá compact memory đã gắn user (xem `_memory_key`).
        return estimate_tokens(self.profile_store.read_text(user_id)) + self.compact_memory.context_tokens(thread_id)

    def _offline_response(self, user_id: str, thread_id: str, message: str) -> str:
        # Hồ sơ đã được cập nhật từ message hiện tại, nên nó phản ánh cả fact vừa nói trong thread này.
        return compose_offline_reply(self.profile_store.facts(user_id), message)

    def _maybe_build_langchain_agent(self):
        """TUỲ CHỌN (bonus live mode) — bỏ qua được nếu chỉ làm offline.

        Wire a live agent with tools and compact middleware.

        High-level design:
        - `build_chat_model(self.config.model)` for the selected provider
        - `InMemorySaver` for short-term thread state
        - tool to read `User.md`
        - tool to write/edit `User.md`
        - dynamic prompt that injects profile memory
        - summarization middleware for long threads
        """

        raise NotImplementedError
