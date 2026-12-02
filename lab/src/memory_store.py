from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from vi_text import find_known_locations, normalize_text, split_sentences

# Schema gợi ý (CHO SẴN): các field mà câu hỏi recall trong `lab/raw-data/` cần tới.
# Không bắt buộc lưu đúng dạng key-value này (lưu câu khẳng định nguyên văn rồi truy xuất
# theo từ khoá cũng được); tách fact thành field có cấu trúc là hướng bonus "Entity extraction".
PROFILE_FIELDS = {
    "name": "Tên",
    "location": "Nơi ở hiện tại",
    "profession": "Nghề nghiệp hiện tại",
    "response_style": "Style trả lời mong muốn",
    "interests": "Mối quan tâm kỹ thuật",
    "favorite_drink": "Đồ uống yêu thích",
    "favorite_food": "Món ăn yêu thích",
    "pet": "Thú cưng",
}

# Field dạng danh sách: giá trị mới được gộp vào giá trị cũ thay vì ghi đè.
LIST_FIELDS = {"response_style": 6, "interests": 8}
LIST_SEPARATOR = ", "
REMOVE_PREFIX = "-"


def estimate_tokens(text: str) -> int:
    """Ước lượng token xác định: ~4 ký tự NFC mỗi token, chuỗi rỗng/khoảng trắng = 0."""

    cleaned = normalize_text(text)
    if not cleaned:
        return 0
    return max(1, math.ceil(len(cleaned) / 4))


# ---------------------------------------------------------------------------
# Persistent profile: một file User.md cho mỗi user
# ---------------------------------------------------------------------------

_SAFE_USER_ID = re.compile(r"[\w-][\w.-]{0,127}")
_FACT_LINE = re.compile(r"^- ([a-z_]+): (.*)$")
PROFILE_HEADER = "# User Profile\n"


def render_fact_line(key: str, value: str) -> str:
    return f"- {key}: {value}"


def merge_profile_facts(old: dict[str, str], updates: dict[str, str]) -> dict[str, str]:
    """Gộp fact mới vào fact cũ: field đơn ghi đè (correction), field danh sách thì hợp nhất."""

    merged = dict(old)
    for key, value in updates.items():
        value = normalize_text(value)
        if not value:
            continue
        limit = LIST_FIELDS.get(key)
        if limit is None:
            merged[key] = value
            continue
        items = _split_list(merged.get(key, ""))
        for item in _split_list(value):
            # Mục bắt đầu bằng REMOVE_PREFIX là yêu cầu bỏ (vd. "-bullet" từ "không cần bullet nữa").
            removing = item.startswith(REMOVE_PREFIX)
            target = item[len(REMOVE_PREFIX):].strip() if removing else item
            items = [x for x in items if not _same_list_item(x, target)]
            if not removing:
                items.append(target)
        if key == "response_style":
            items = _prune_style(items)
        if items:
            merged[key] = LIST_SEPARATOR.join(items[-limit:])
        else:
            merged.pop(key, None)
    return merged


def _same_list_item(existing: str, target: str) -> bool:
    existing, target = existing.casefold(), target.casefold()
    if existing == target:
        return True
    # Bỏ "bullet" thì bỏ luôn "3 bullet".
    return target == "bullet" and bool(re.fullmatch(r"\d+ bullet", existing))


def _split_list(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def _prune_style(items: list[str]) -> list[str]:
    folded = {x.casefold() for x in items}
    has_counted_bullet = any(re.fullmatch(r"\d+ bullet", x) for x in folded)
    pruned = []
    for item in items:
        key = item.casefold()
        if key == "bullet" and has_counted_bullet:
            continue
        if key == "ngắn" and "ngắn gọn" in folded:
            continue
        pruned.append(item)
    return pruned


@dataclass
class UserProfileStore:
    """Persistent storage for `User.md`: `<root_dir>/<user_id>/User.md`."""

    root_dir: Path

    def __post_init__(self) -> None:
        self.root_dir = Path(self.root_dir)

    def path_for(self, user_id: str) -> Path:
        # Từ chối ID không an toàn thay vì chuẩn hoá, để hai user khác nhau không bao giờ
        # bị ánh xạ về cùng một file (vd. "a/b" và "a_b").
        user_id = normalize_text(user_id)
        if not _SAFE_USER_ID.fullmatch(user_id) or ".." in user_id:
            raise ValueError(f"Unsafe user id: {user_id!r}")
        root = self.root_dir.resolve()
        path = (root / user_id / "User.md").resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"User id escapes profile root: {user_id!r}")
        return path

    def read_text(self, user_id: str) -> str:
        path = self.path_for(user_id)
        if not path.exists():
            return ""
        return path.read_bytes().decode("utf-8")

    def write_text(self, user_id: str, content: str) -> Path:
        path = self.path_for(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Ghi bytes để không đổi "\n" thành "\r\n" trên Windows: file_size khớp nội dung.
        path.write_bytes(content.encode("utf-8"))
        return path

    def edit_text(self, user_id: str, search_text: str, replacement: str) -> bool:
        content = self.read_text(user_id)
        if not search_text or search_text not in content:
            return False
        self.write_text(user_id, content.replace(search_text, replacement, 1))
        return True

    def file_size(self, user_id: str) -> int:
        path = self.path_for(user_id)
        return path.stat().st_size if path.exists() else 0

    def facts(self, user_id: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for line in self.read_text(user_id).splitlines():
            match = _FACT_LINE.match(line)
            if match:
                result[match.group(1)] = match.group(2).strip()
        return result

    def upsert_facts(self, user_id: str, updates: dict[str, str]) -> bool:
        """Cập nhật từng dòng fact trong User.md, giữ nguyên mọi nội dung khác. Trả về True nếu file đổi."""

        current = self.facts(user_id)
        merged = merge_profile_facts(current, updates)
        if merged == current:
            return False
        lines = self.read_text(user_id).splitlines() or [PROFILE_HEADER.rstrip("\n"), ""]
        removed = current.keys() - merged.keys()
        lines = [line for line in lines if not any(line.startswith(f"- {key}: ") for key in removed)]
        for key, value in merged.items():
            if current.get(key) == value:
                continue
            new_line = render_fact_line(key, value)
            index = next((i for i, line in enumerate(lines) if line.startswith(f"- {key}: ")), None)
            if index is None:
                lines.append(new_line)
            else:
                lines[index] = new_line
        self.write_text(user_id, "\n".join(lines) + "\n")
        return True


# ---------------------------------------------------------------------------
# Trích fact ổn định từ lời người dùng
# ---------------------------------------------------------------------------

_INTERROGATIVES = {"gì", "đâu", "nào", "ai", "sao", "mấy", "không", "chưa"}
# Không IGNORECASE: "AI." cuối câu là từ viết tắt, không phải đại từ nghi vấn "ai".
_QUESTION_END = re.compile(r"\b(gì|đâu|nào|ai|sao|mấy|bao nhiêu|không|chưa|phải không)\s*[.!…]*$")
_CONDITIONAL_START = re.compile(r"^(nếu|giả sử|lỡ như|khi nào)\b", re.IGNORECASE)
_CLAUSE_BREAK = re.compile(r"[,;:()]")

# Từ ngay trước/ sau một giá trị khiến giá trị đó là fact cũ, giả định hoặc nhiễu.
_NEGATING_PREFIX = re.compile(
    r"\b(không còn|chứ không|không phải|không sống|không làm|không là|không ở|lúc đầu|trước đó|trước đây|đã từng|nhắc|đùa|đừng|"
    r"họp|công tác|du lịch|đi chơi|ghé|thăm|bay ra)\b",
    re.IGNORECASE,
)
_NEGATING_PREFIX_END = re.compile(r"\b(từ|khỏi|rời)\s*$", re.IGNORECASE)
_NEGATING_SUFFIX = re.compile(
    r"^\s*(chỉ là|không phải|là câu đùa|là nơi đi họp|nữa\b|cũ\b|để họp|đi họp|công tác)", re.IGNORECASE
)

_RESIDENCE_CUE = re.compile(r"\b(ở|sống|sang|chuyển|tại|về)\s*(hiện tại\s*)?(là\s*)?$|\bnơi ở\b", re.IGNORECASE)
# Câu có động từ dời chỗ ("dọn từ A vào B", "chuyển ra B") thì "vào/ra/qua/đến/tới" cũng là từ gợi ý.
_MOVE_VERB = re.compile(r"\b(dọn|chuyển)\b", re.IGNORECASE)
_RESIDENCE_MOVE_CUE = re.compile(_RESIDENCE_CUE.pattern + r"|\b(vào|ra|qua|đến|tới)\s*$", re.IGNORECASE)
_PROFESSION_CUE = re.compile(r"\b(làm|là|nghề|sang|qua|thành|vị trí|role)\s*(một\s+)?$", re.IGNORECASE)

_CAPITALIZED_PLACE = re.compile(r"(?<=\bở )(?:tại )?([A-ZĐ][\wÀ-ỹ]*(?: [A-ZĐ][\wÀ-ỹ]*){0,3})")
_JOB_TITLE = re.compile(
    r"\b((?:[A-Za-z][A-Za-z0-9+#./-]*\s+){0,2}"
    r"(?:engineer|developer|manager|scientist|designer|analyst|researcher|architect|consultant|tester|lead|intern))\b"
    r"|\b(kỹ sư(?: [a-zà-ỹ]+){0,2}|lập trình viên|giáo viên|giảng viên|bác sĩ|y tá|kế toán|luật sư|nhà thiết kế|sinh viên)",
    re.IGNORECASE,
)
_ASCII_FILLER = {"sang", "qua", "con", "nay", "cho", "va", "la", "lam", "thi", "nhu", "voi"}

_NAME = re.compile(
    r"\b(?:(?:mình|tôi|em|tớ)\s+tên\s+là|tên\s+(?:của\s+)?(?:mình|tôi|em|tớ)\s+là|gọi\s+(?:mình|tôi|em)\s+là)\s+([^,.;!?]+)",
    re.IGNORECASE,
)
# "Mình là Hoàng Nam": chỉ nhận khi sau "là" là cụm từ viết hoa đứng cuối mệnh đề, để không lấy
# nhầm "mình là backend engineer" hay "mình là người thích...".
_NAME_PLAIN = re.compile(
    r"\b(?i:mình|tôi|em|tớ)\s+(?i:là)\s+([A-ZĐ][\wÀ-ỹ]*(?:\s+[A-ZĐ][\wÀ-ỹ]*){0,3})(?=\s*(?:[,.;!?…]|$|\s(?i:và|nhé|nha|đây)\b))"
)
_FAVORITE_LIKE = r"(?:yêu thích|(?:(?:mình|tôi|em|tớ)\s+)?(?:thích|mê|ghiền|khoái)(?:\s+nhất)?)"
_FAVORITE = {
    "favorite_drink": (
        re.compile(rf"\b(?:đồ uống|thức uống|nước uống)\s+{_FAVORITE_LIKE}(?:\s+của\s+\w+)?\s*(?:là|:)\s*([^,.;!?]+)", re.IGNORECASE),
        re.compile(r"\b(?:thích|mê|ghiền|khoái)\s+uống\s+nhất\s+(?:là\s+)?([^,.;!?]+)", re.IGNORECASE),
    ),
    "favorite_food": (
        re.compile(rf"\b(?:món ăn|món)\s+{_FAVORITE_LIKE}(?:\s+của\s+\w+)?\s*(?:là|:)\s*([^,.;!?]+)", re.IGNORECASE),
        re.compile(r"\b(?:thích|mê|ghiền|khoái)\s+(?:ăn\s+)?nhất\s+(?:là\s+)?(?:món(?: ăn)?\s+)([^,.;!?]+)", re.IGNORECASE),
    ),
}
_PET = re.compile(r"\bnuôi\s+(?:một\s+|1\s+)?(?:bé|con|chú|em)?\s*([^,.;!?]+)", re.IGNORECASE)
_LIKE = re.compile(r"(?<!không )(?<!giải )\b(?:thích|quan tâm(?: nhiều)?(?: đến| tới| về)?|đam mê|yêu thích)\s+(.+)$", re.IGNORECASE)
_DRINK_WORDS = re.compile(r"\b(cà phê|trà|sữa|sinh tố|nước ép|bia|matcha)\b", re.IGNORECASE)
_TECH_WORDS = {
    "python", "ai", "ml", "mlops", "llm", "rag", "agent", "java", "javascript", "typescript", "go", "rust",
    "sql", "docker", "kubernetes", "devops", "data", "cloud", "backend", "frontend", "markdown", "memory",
    "benchmark", "nlp", "react", "c++", "c#",
}
_STYLE_CUE = re.compile(r"\b(trả lời|giải thích|style|trình bày|bullet)\b", re.IGNORECASE)
# (pattern, nhãn, có thể bị phủ định). "không lan man" tự nó đã là phủ định nên không đảo nghĩa thêm.
_STYLE_FEATURES = (
    (re.compile(r"ngắn gọn", re.IGNORECASE), lambda m: "ngắn gọn", True),
    (re.compile(r"(\d+)\s*bullet", re.IGNORECASE), lambda m: f"{m.group(1)} bullet", True),
    (re.compile(r"(?<!\d )\bbullet", re.IGNORECASE), lambda m: "bullet", True),
    (re.compile(r"\bngắn\b(?! gọn)", re.IGNORECASE), lambda m: "ngắn", True),
    (re.compile(r"ví dụ thực (tế|chiến)", re.IGNORECASE), lambda m: f"ví dụ thực {m.group(1).lower()}", True),
    (re.compile(r"rõ ý", re.IGNORECASE), lambda m: "rõ ý", True),
    (re.compile(r"có cấu trúc", re.IGNORECASE), lambda m: "có cấu trúc", True),
    (re.compile(r"trade-off", re.IGNORECASE), lambda m: "so sánh trade-off", True),
    (re.compile(r"\b(dạng|thành|bằng|kiểu) đoạn văn", re.IGNORECASE), lambda m: "dạng đoạn văn", True),
    (re.compile(r"(không|quá|đừng) lan man", re.IGNORECASE), lambda m: "không lan man", False),
)
_STYLE_NEGATION = re.compile(r"\b(không cần|không muốn|không thích|không dùng|đừng|bỏ|thôi|khỏi)\b", re.IGNORECASE)


def is_question(sentence: str) -> bool:
    sentence = sentence.strip()
    return sentence.endswith("?") or bool(_QUESTION_END.search(sentence))


def _clean_value(value: str, max_words: int = 6) -> str:
    value = re.split(r"\s+(?:và|nhé|nha|ạ|nhưng|chứ)\b", value.strip(), maxsplit=1)[0]
    words = value.split()[:max_words]
    value = " ".join(words).strip(" -:\"'“”")
    if not value or value.casefold() in _INTERROGATIVES or value.split()[-1].casefold() in _INTERROGATIVES:
        return ""
    return value


def _clause_window(sentence: str, start: int, floor: int) -> str:
    """Đoạn văn trước một giá trị, giới hạn trong mệnh đề hiện tại và sau giá trị liền trước."""

    window = sentence[floor:start]
    breaks = list(_CLAUSE_BREAK.finditer(window))
    return window[breaks[-1].end():] if breaks else window


def _clause_suffix(sentence: str, end: int) -> str:
    return _CLAUSE_BREAK.split(sentence[end:], maxsplit=1)[0]


def _current_value(sentence: str, spans: list[tuple[str, int, int]], cue: re.Pattern[str]) -> str | None:
    """Chọn giá trị 'hiện tại' cuối cùng: có từ gợi ý ngay trước, không bị phủ định/đánh dấu nhiễu."""

    chosen = None
    floor = 0
    for value, start, end in sorted(spans, key=lambda s: s[1]):
        window = _clause_window(sentence, start, floor)
        floor = end
        if _NEGATING_PREFIX.search(window) or _NEGATING_PREFIX_END.search(window):
            continue
        if _NEGATING_SUFFIX.search(sentence[end:]):
            continue
        if not cue.search(window):
            continue
        chosen = value
    return chosen


def _location_spans(sentence: str) -> list[tuple[str, int, int]]:
    spans = []
    for name, _ in find_known_locations(sentence):
        for match in re.finditer(re.escape(name), sentence, re.IGNORECASE):
            spans.append((name, match.start(), match.end()))
    for match in _CAPITALIZED_PLACE.finditer(sentence):
        if not any(s <= match.start(1) < e for _, s, e in spans):
            spans.append((match.group(1), match.start(1), match.end(1)))
    return sorted(set(spans), key=lambda s: s[1])


def _profession_spans(sentence: str) -> list[tuple[str, int, int]]:
    spans = []
    for match in _JOB_TITLE.finditer(sentence):
        group = 1 if match.group(1) else 2
        start = match.start(group)
        words = match.group(group).split()
        while len(words) > 1 and words[0].casefold() in _ASCII_FILLER:
            start += len(words[0]) + 1
            words = words[1:]
        spans.append((" ".join(words), start, match.end(group)))
    return spans


def _interest_items(sentence: str) -> tuple[list[str], str | None]:
    match = _LIKE.search(sentence)
    if not match:
        return [], None
    tail = re.split(r"\s+(?:vì|để|hơn là|nhưng)\b", match.group(1).rstrip(" .!…"), maxsplit=1)[0]
    interests, drink = [], None
    for raw in re.split(r",|;|\bvà\b", tail):
        item = " ".join(raw.split()[:4]).strip()
        if not item:
            continue
        if _DRINK_WORDS.search(item) and not re.search(r"[A-Za-z]", item):
            drink = drink or item
        elif any(word.casefold() in _TECH_WORDS for word in re.findall(r"[A-Za-z][A-Za-z+#-]*", item)):
            interests.append(item)
    return interests, drink


def _extract_name(sentence: str) -> str:
    match = _NAME.search(sentence)
    if match and (name := _clean_value(match.group(1), max_words=4)):
        return name
    match = _NAME_PLAIN.search(sentence)
    if not match:
        return ""
    candidate = match.group(1)
    # Loại địa danh/từ kỹ thuật viết hoa ("Mình là Python dev" không khớp vì có chữ thường theo sau).
    if find_known_locations(candidate) or candidate.casefold() in _TECH_WORDS:
        return ""
    return candidate


def _style_items(sentence: str) -> list[str]:
    """Đặc trưng style trong câu; đặc trưng nằm trong mệnh đề có "không cần/đừng/bỏ…" thành yêu cầu bỏ."""

    items = []
    for pattern, label, negatable in _STYLE_FEATURES:
        match = pattern.search(sentence)
        if not match:
            continue
        clause = _clause_window(sentence, match.start(), 0)
        if negatable and _STYLE_NEGATION.search(clause):
            items.append(REMOVE_PREFIX + label(match))
        else:
            items.append(label(match))
    return items


def extract_profile_updates(message: str) -> dict[str, str]:
    """Trích fact ổn định từ lời người dùng thành dict field → giá trị (xem `PROFILE_FIELDS`).

    - Bỏ câu hỏi; câu điều kiện ("Nếu ...") không cập nhật danh tính/nơi ở/nghề.
    - Nơi ở/nghề: chọn giá trị có từ gợi ý ("ở", "sống", "làm", "là") và không bị đánh dấu là
      cũ ("không còn", "từ X sang", "lúc đầu"), nhiễu ("chỉ là", "đùa", "đi họp").
    - Style/mối quan tâm trả về danh sách phân tách bằng dấu phẩy; profile store sẽ gộp dần.
    """

    facts: dict[str, str] = {}
    styles: list[str] = []
    interests: list[str] = []
    for sentence in split_sentences(message):
        if is_question(sentence):
            continue
        conditional = bool(_CONDITIONAL_START.match(sentence))

        if not conditional:
            if name := _extract_name(sentence):
                facts["name"] = name
            residence_cue = _RESIDENCE_MOVE_CUE if _MOVE_VERB.search(sentence) else _RESIDENCE_CUE
            if location := _current_value(sentence, _location_spans(sentence), residence_cue):
                facts["location"] = location
            if profession := _current_value(sentence, _profession_spans(sentence), _PROFESSION_CUE):
                facts["profession"] = profession
            for key, patterns in _FAVORITE.items():
                for pattern in patterns:
                    match = pattern.search(sentence)
                    if match and (value := _clean_value(match.group(1))):
                        facts[key] = value
                        break
            pet_match = _PET.search(sentence)
            if pet_match and (pet := _clean_value(pet_match.group(1))):
                facts["pet"] = pet
            items, drink = _interest_items(sentence)
            interests.extend(items)
            if drink and "favorite_drink" not in facts:
                facts["favorite_drink"] = drink

        if _STYLE_CUE.search(sentence):
            styles.extend(_style_items(sentence))

    if styles:
        kept = [s for s in dict.fromkeys(styles) if s.startswith(REMOVE_PREFIX)]
        kept += _prune_style([s for s in dict.fromkeys(styles) if not s.startswith(REMOVE_PREFIX)])
        facts["response_style"] = LIST_SEPARATOR.join(kept)
    if interests:
        facts["interests"] = LIST_SEPARATOR.join(dict.fromkeys(interests))
    return facts


# ---------------------------------------------------------------------------
# Compact memory cho từng thread
# ---------------------------------------------------------------------------

NOTE_CHARS = 60
MAX_KEYWORDS = 20

# Thực thể viết hoa/tên mã ("NASA", "Artemis III", "X-59", "Mach 1.1", "British Columbia").
_ENTITY = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*(?:\s+(?:[A-Z][A-Za-z0-9-]*|[IVX]+|\d+(?:[.,]\d+)?)(?![^\W\d_]))*")
# Mốc thời gian và số liệu có đơn vị ("năm 2027", "80 phần trăm", "29 nghìn 500 feet").
_FIGURE = re.compile(
    r"\b(?:năm|tháng|ngày)\s+\d{1,4}\b"
    r"|\b\d+(?:[.,]\d+)?(?:\s+nghìn(?:\s+\d+)?)?\s*(?:%|phần trăm|feet|km|USD|đô|triệu|tỷ)",
    re.IGNORECASE,
)


def _keywords(text: str) -> list[str]:
    """Từ khoá giữ lại chi tiết mà câu mở đầu bị cắt sẽ làm mất: thực thể và số liệu."""

    found: list[tuple[int, str]] = []
    for match in _ENTITY.finditer(text):
        value = match.group(0).strip()
        next_char = text[match.end(): match.end() + 1]
        if next_char.isalpha():  # chỉ khớp được một phần của từ tiếng Việt ("Gi" trong "Giờ")
            continue
        uppercase = sum(ch.isupper() for ch in value)
        if " " in value or any(ch.isdigit() for ch in value) or uppercase >= 2:
            found.append((match.start(), value))
    found.extend((m.start(), normalize_text(m.group(0))) for m in _FIGURE.finditer(text))
    return [value for _, value in sorted(found)]


def _gist(text: str, limit: int = NOTE_CHARS) -> str:
    sentences = split_sentences(text)
    first = sentences[0] if sentences else normalize_text(text)
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


@dataclass
class _SummaryState:
    """Nội dung có cấu trúc phía sau chuỗi summary; mỗi phần đều có giới hạn kích thước."""

    facts: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)

    def fold(self, messages: list[dict[str, str]], max_items: int) -> None:
        """Gộp message cũ: fact được merge (kế thừa summary trước), ghi chú giữ `max_items` dòng mới nhất,
        từ khoá giữ `MAX_KEYWORDS` mục mới nhất (nhắc lại thì được làm mới)."""

        for message in messages:
            if message.get("role") != "user":
                continue
            content = message.get("content", "")
            self.facts = merge_profile_facts(self.facts, extract_profile_updates(content))
            if gist := _gist(content):
                self.notes.append(gist)
            for keyword in _keywords(content):
                self.keywords = [k for k in self.keywords if k.casefold() != keyword.casefold()] + [keyword]
        self.notes = self.notes[-max_items:] if max_items > 0 else []
        self.keywords = self.keywords[-MAX_KEYWORDS:]

    def render(self) -> str:
        parts = []
        if self.facts:
            parts.append("Facts: " + "; ".join(f"{k}={v}" for k, v in self.facts.items()))
        if self.keywords:
            parts.append("Keywords: " + ", ".join(self.keywords))
        if self.notes:
            parts.append("Earlier: " + " | ".join(self.notes))
        return "\n".join(parts)


def summarize_messages(messages: list[dict[str, str]], max_items: int = 6) -> str:
    """Summary heuristic: fact ổn định + từ khoá/số liệu + câu mở đầu (cắt ngắn) của tối đa `max_items` message user."""

    summary = _SummaryState()
    summary.fold(messages, max_items)
    return summary.render()


@dataclass
class CompactMemoryManager:
    """Giữ nguyên `keep_messages` message gần nhất; khi context vượt ngưỡng thì nén phần cũ vào summary."""

    threshold_tokens: int
    keep_messages: int
    max_summary_items: int = 6
    state: dict[str, dict[str, object]] = field(default_factory=dict)

    def _thread(self, thread_id: str) -> dict[str, object]:
        return self.state.setdefault(
            thread_id, {"messages": [], "summary": "", "compactions": 0, "summary_state": _SummaryState()}
        )

    def append(self, thread_id: str, role: str, content: str) -> None:
        thread = self._thread(thread_id)
        messages: list[dict[str, str]] = thread["messages"]  # type: ignore[assignment]
        messages.append({"role": role, "content": content})
        keep = max(0, self.keep_messages)
        if self.context_tokens(thread_id) <= self.threshold_tokens or len(messages) <= keep:
            return
        split = len(messages) - keep
        older, thread["messages"] = messages[:split], messages[split:]
        summary: _SummaryState = thread["summary_state"]  # type: ignore[assignment]
        summary.fold(older, self.max_summary_items)
        thread["summary"] = summary.render()
        thread["compactions"] = int(thread["compactions"]) + 1  # type: ignore[call-overload]

    def context(self, thread_id: str) -> dict[str, object]:
        thread = self.state.get(thread_id)
        if thread is None:
            return {"messages": [], "summary": "", "compactions": 0}
        return {
            "messages": [dict(m) for m in thread["messages"]],  # type: ignore[union-attr]
            "summary": thread["summary"],
            "compactions": thread["compactions"],
        }

    def context_tokens(self, thread_id: str) -> int:
        """Token của summary + toàn bộ message đang giữ, dùng cùng estimator với agent."""

        ctx = self.context(thread_id)
        return estimate_tokens(str(ctx["summary"])) + sum(
            estimate_tokens(m["content"]) for m in ctx["messages"]  # type: ignore[union-attr]
        )

    def compaction_count(self, thread_id: str) -> int:
        thread = self.state.get(thread_id)
        return int(thread["compactions"]) if thread else 0  # type: ignore[call-overload]
