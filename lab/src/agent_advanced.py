from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from config import LabConfig, load_config
from memory_store import CompactMemoryManager, UserProfileStore, estimate_tokens, extract_profile_updates
from agent_baseline import compose_offline_reply
from model_provider import build_chat_model


@dataclass
class AgentContext:
    user_id: str
    memory_path: str


class AdvancedAgent:
    """Agent B: nhớ trong thread (recent + summary), hồ sơ bền vững `User.md` và compact memory."""

    def __init__(self, config: LabConfig | None = None, force_offline: bool = False) -> None:
        self.config = config or load_config()
        self.force_offline = force_offline
        self.profile_store = UserProfileStore(self.config.state_dir / "profiles")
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
        # Live mode là bonus chưa làm; phần bắt buộc luôn đi đường offline xác định.
        return self._reply_offline(user_id, thread_id, message)

    def token_usage(self, thread_id: str) -> int:
        return self.thread_tokens.get(thread_id, 0)

    def prompt_token_usage(self, thread_id: str) -> int:
        return self.thread_prompt_tokens.get(thread_id, 0)

    def memory_file_size(self, user_id: str) -> int:
        return self.profile_store.file_size(user_id)

    def compaction_count(self, thread_id: str) -> int:
        return sum(self.compact_memory.compaction_count(key) for key in self._thread_keys.get(thread_id, ()))

    def _memory_key(self, user_id: str, thread_id: str) -> str:
        """Khoá compact memory theo (user, thread): hai user dùng cùng tên thread không thấy lịch sử của nhau."""

        key = f"{user_id}::{thread_id}"
        self._thread_keys.setdefault(thread_id, set()).add(key)
        return key

    def _reply_offline(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        key = self._memory_key(user_id, thread_id)
        # 1-2. Fact ổn định → User.md (correction ghi đè, câu hỏi/nhiễu không tạo fact).
        self.profile_store.upsert_facts(user_id, extract_profile_updates(message))
        # 3. Message hiện tại vào compact memory (có thể kích hoạt compact).
        self.compact_memory.append(key, "user", message)
        # 4. Prompt của lượt = User.md + summary + recent (đã gồm message hiện tại đúng một lần).
        prompt_tokens = self._estimate_prompt_context_tokens(user_id, key)
        # 5. Sinh response từ hồ sơ bền vững.
        response = self._offline_response(user_id, key, message)
        # 6. Lưu lượt assistant và cộng counter.
        self.compact_memory.append(key, "assistant", response)
        self.thread_prompt_tokens[thread_id] = self.prompt_token_usage(thread_id) + prompt_tokens
        self.thread_tokens[thread_id] = self.token_usage(thread_id) + estimate_tokens(message) + estimate_tokens(response)
        return {"response": response, "prompt_tokens": prompt_tokens, "mode": "offline"}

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
