"""Server-side chat provider boundary, configurable LLM provider, and deterministic local provider."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from typing import Iterator, Protocol

import httpx

from revora.security import redact_secrets


class ProviderConfigurationError(RuntimeError):
    """Raised when the live LLM provider is unconfigured or unavailable."""


@dataclass(frozen=True)
class ChatTurnResult:
    """Structured result from a chat provider turn."""

    provider_name: str
    model_name: str
    reply: str
    language: str = "python"
    run_command: str = ""
    suggested_title: str | None = None
    files: dict[str, str] | None = None
    version_summary: str | None = None


class ChatProvider(Protocol):
    """Server-side model provider boundary for General Chat Mode."""

    provider_name: str
    model_name: str

    def generate_turn(
        self,
        *,
        prompt: str,
        attachments: list[str],
        current_files: dict[str, str] | None,
        history: list[dict[str, str]],
        current_language: str | None = None,
    ) -> ChatTurnResult: ...

    def stream_reply_chunks(self, reply: str) -> Iterator[str]: ...


def _stream_words(reply: str) -> Iterator[str]:
    words = reply.split(" ")
    chunk_size = 4
    for idx in range(0, len(words), chunk_size):
        part = " ".join(words[idx : idx + chunk_size])
        if idx + chunk_size < len(words):
            part += " "
        yield part


def detect_requested_language(
    prompt: str, current_language: str | None = None
) -> tuple[str, bool]:
    """Detect explicitly requested language or carry over/default to python.

    Returns (language, defaulted_to_python).
    """
    lower = prompt.lower()
    patterns: tuple[tuple[str, str], ...] = (
        (r"\bjavascript\b|\bnode\.js\b|\bnodejs\b|\bjs\b", "javascript"),
        (r"\btypescript\b|\bts\b", "typescript"),
        (r"\bpython\b|\bpy\b", "python"),
        (r"\bjava\b", "java"),
        (r"\bgolang\b|\bgo\b", "go"),
        (r"\brust\b", "rust"),
    )
    for pattern, lang in patterns:
        if re.search(pattern, lower):
            return lang, False
    if current_language:
        return current_language.lower(), False
    return "python", True


class LLMChatProvider:
    """Configurable server-side OpenAI-compatible ChatProvider."""

    provider_name: str = "llm-openai-compatible"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model_name: str | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = (
            api_key
            if api_key is not None
            else (
                os.environ.get("REVORA_MODEL_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or ""
            )
        ).strip()
        if not self._api_key:
            raise ProviderConfigurationError(
                "Live LLM provider is not configured: set REVORA_MODEL_API_KEY "
                "(or OPENAI_API_KEY) on the server, or set REVORA_CHAT_PROVIDER=deterministic."
            )
        self.base_url = (
            base_url
            or os.environ.get("REVORA_MODEL_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")
        self.model_name = (
            model_name
            or os.environ.get("REVORA_MODEL_NAME")
            or "gpt-4o-mini"
        )
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else float(os.environ.get("REVORA_MODEL_TIMEOUT_SECONDS", "60"))
        )
        self._transport = transport

    def stream_reply_chunks(self, reply: str) -> Iterator[str]:
        return _stream_words(reply)

    def generate_turn(
        self,
        *,
        prompt: str,
        attachments: list[str],
        current_files: dict[str, str] | None,
        history: list[dict[str, str]],
        current_language: str | None = None,
    ) -> ChatTurnResult:
        requested_lang, defaulted = detect_requested_language(prompt, current_language)
        system_prompt = (
            "You are Revora, a software engineering assistant. "
            "Respond with a single JSON object containing keys: "
            '"language" (lowercase string), "explanation" (concise string), '
            '"run_command" (exact command string or empty), '
            '"examples" (list of {"input": str, "expected_output": str}), '
            '"files" (object mapping relative file paths to complete runnable source, or null if Q&A only), '
            '"version_summary" (short summary string), "suggested_title" (short title). '
            f"Target language: {requested_lang}."
            + (
                " Language was omitted; default to python and state that choice in explanation."
                if defaulted
                else ""
            )
        )
        user_context = {
            "prompt": prompt,
            "attachments": attachments,
            "current_language": current_language,
            "current_files": current_files,
        }
        messages = [{"role": "system", "content": system_prompt}]
        for item in history[-6:]:
            messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": json.dumps(user_context)})

        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = client.post(
                    "/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.model_name,
                        "messages": messages,
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                    },
                )
        except httpx.HTTPError as exc:
            safe_err = redact_secrets(str(exc), [self._api_key])
            raise ProviderConfigurationError(
                f"Live LLM provider request failed: {safe_err}"
            ) from exc

        if resp.status_code >= 400:
            safe_body = redact_secrets(resp.text[:300], [self._api_key])
            raise ProviderConfigurationError(
                f"Live LLM provider returned HTTP {resp.status_code}: {safe_body}"
            )

        try:
            data = resp.json()
            raw_content = data["choices"][0]["message"]["content"]
            cleaned = raw_content.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\n|\n```$", "", cleaned).strip()
            parsed = json.loads(cleaned)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderConfigurationError(
                f"Live LLM provider returned invalid structured JSON: {exc}"
            ) from exc

        lang = str(parsed.get("language") or requested_lang).strip().lower()
        explanation = str(parsed.get("explanation") or "").strip()
        run_command = str(parsed.get("run_command") or "").strip()
        examples = parsed.get("examples") or []
        raw_files = parsed.get("files")
        files: dict[str, str] | None = (
            {str(k): str(v) for k, v in raw_files.items()}
            if isinstance(raw_files, dict) and raw_files
            else None
        )

        reply_parts = [explanation] if explanation else []
        if run_command:
            reply_parts.append(f"Run: `{run_command}`")
        if isinstance(examples, list) and examples:
            ex_lines = [
                f"- Input: `{ex.get('input', '')}` -> Expected: `{ex.get('expected_output', '')}`"
                for ex in examples
                if isinstance(ex, dict)
            ]
            if ex_lines:
                reply_parts.append("Examples:\n" + "\n".join(ex_lines))

        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply="\n\n".join(reply_parts) or "Generated response.",
            language=lang,
            run_command=run_command,
            suggested_title=parsed.get("suggested_title"),
            files=files,
            version_summary=parsed.get("version_summary"),
        )


_FASTAPI_SQLITE_SCAFFOLD: dict[str, str] = {
    "README.md": (
        "# Notes Service\n\n"
        "A minimal FastAPI + SQLite service generated by Revora.\n\n"
        "## Run tests\n\n"
        "```bash\n"
        "pytest\n"
        "```\n"
    ),
    "pyproject.toml": (
        "[project]\n"
        'name = "notes-service"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
        'dependencies = ["fastapi>=0.115", "uvicorn>=0.30"]\n'
    ),
    "app/__init__.py": '"""Notes service package."""\n',
    "app/db.py": (
        '"""SQLite persistence helpers for the notes service."""\n\n'
        "from __future__ import annotations\n\n"
        "from pathlib import Path\n"
        "import sqlite3\n\n\n"
        "def init_db(db_path: Path) -> None:\n"
        "    with sqlite3.connect(str(db_path)) as conn:\n"
        "        conn.execute(\n"
        '            "CREATE TABLE IF NOT EXISTS notes ("\n'
        '            "id INTEGER PRIMARY KEY AUTOINCREMENT, "\n'
        '            "title TEXT NOT NULL, "\n'
        '            "body TEXT NOT NULL)"\n'
        "        )\n\n\n"
        "def create_note(db_path: Path, title: str, body: str) -> int:\n"
        "    with sqlite3.connect(str(db_path)) as conn:\n"
        "        cur = conn.execute(\n"
        '            "INSERT INTO notes (title, body) VALUES (?, ?)",\n'
        "            (title, body),\n"
        "        )\n"
        "        assert cur.lastrowid is not None\n"
        "        return int(cur.lastrowid)\n\n\n"
        "def list_notes(db_path: Path) -> list[dict[str, object]]:\n"
        "    with sqlite3.connect(str(db_path)) as conn:\n"
        "        conn.row_factory = sqlite3.Row\n"
        '        rows = conn.execute("SELECT id, title, body FROM notes ORDER BY id ASC").fetchall()\n'
        '    return [{"id": int(r["id"]), "title": r["title"], "body": r["body"]} for r in rows]\n'
    ),
    "app/main.py": (
        '"""FastAPI application entrypoint for the notes service."""\n\n'
        "from __future__ import annotations\n\n"
        "from pathlib import Path\n\n"
        "from fastapi import FastAPI\n"
        "from pydantic import BaseModel\n\n"
        "from app.db import create_note, init_db, list_notes\n\n"
        'DB_PATH = Path("notes.db")\n'
        'app = FastAPI(title="Notes Service", version="0.1.0")\n\n\n'
        "class NoteIn(BaseModel):\n"
        "    title: str\n"
        "    body: str\n\n\n"
        '@app.on_event("startup")\n'
        "def _startup() -> None:\n"
        "    init_db(DB_PATH)\n\n\n"
        '@app.get("/notes")\n'
        "def get_notes() -> list[dict[str, object]]:\n"
        "    init_db(DB_PATH)\n"
        "    return list_notes(DB_PATH)\n\n\n"
        '@app.post("/notes", status_code=201)\n'
        "def post_note(payload: NoteIn) -> dict[str, object]:\n"
        "    init_db(DB_PATH)\n"
        "    note_id = create_note(DB_PATH, payload.title, payload.body)\n"
        '    return {"id": note_id, "title": payload.title, "body": payload.body}\n'
    ),
    "tests/test_app.py": (
        "from pathlib import Path\n\n"
        "from app.db import create_note, init_db, list_notes\n\n\n"
        "def test_create_and_list_notes(tmp_path: Path) -> None:\n"
        '    db_file = tmp_path / "notes.db"\n'
        "    init_db(db_file)\n"
        '    note_id = create_note(db_file, "First", "Hello SQLite")\n'
        "    assert note_id == 1\n"
        "    items = list_notes(db_file)\n"
        '    assert items == [{"id": 1, "title": "First", "body": "Hello SQLite"}]\n'
    ),
}


_GENERIC_PYTHON_SCAFFOLD: dict[str, str] = {
    "README.md": (
        "# Python Starter Project\n\n"
        "Generated by Revora.\n\n"
        "```bash\n"
        "pytest\n"
        "```\n"
    ),
    "src/starter.py": (
        '"""Core helper module."""\n\n'
        "def greet(name: str) -> str:\n"
        "    clean = name.strip() or 'world'\n"
        '    return f"Hello, {clean}!"\n'
    ),
    "tests/test_starter.py": (
        "from src.starter import greet\n\n\n"
        "def test_greet() -> None:\n"
        '    assert greet("Revora") == "Hello, Revora!"\n'
    ),
}


class DeterministicChatProvider:
    """Deterministic local chat provider for offline tests and demos."""

    provider_name: str = "deterministic-local"
    model_name: str = "revora-chat-deterministic-v1"

    def stream_reply_chunks(self, reply: str) -> Iterator[str]:
        return _stream_words(reply)

    def generate_turn(
        self,
        *,
        prompt: str,
        attachments: list[str],
        current_files: dict[str, str] | None,
        history: list[dict[str, str]],
        current_language: str | None = None,
    ) -> ChatTurnResult:
        del history
        text = prompt.strip()
        lower = text.lower()
        attach_note = f" (attachments: {', '.join(attachments)})" if attachments else ""
        lang, defaulted = detect_requested_language(text, current_language)
        default_note = " (defaulted to Python since no language was specified)" if defaulted else ""

        # Handle language translation / follow-up revisions when a workspace already exists
        if current_files:
            if lang != (current_language or "python") and any(
                kw in lower for kw in ("same program", "translate", "rewrite", "convert", "in java", "in javascript", "in python")
            ):
                return self._translate_workspace(text, lower, lang, current_files)
            return self._revise_workspace(text, lower, lang, current_files)

        # Palindrome checker generation in Python / Java / JavaScript
        if "palindrome" in lower:
            ignore_spaces_case = "ignore" in lower and ("space" in lower or "case" in lower)
            return self._generate_palindrome(lang, ignore_spaces_case, default_note)

        # Word-frequency counter generation
        if "word" in lower and ("frequency" in lower or "count" in lower):
            return self._generate_word_frequency(lang, default_note)

        if any(kw in lower for kw in ("fastapi", "sqlite")) and any(
            kw in lower for kw in ("scaffold", "project", "app", "service", "create", "build", "generate")
        ):
            files = dict(_FASTAPI_SQLITE_SCAFFOLD)
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    f"Generated a FastAPI + SQLite project scaffold ({len(files)} files){attach_note}. "
                    "Run `pytest` to execute tests."
                ),
                language="python",
                run_command="pytest",
                suggested_title="FastAPI + SQLite scaffold",
                files=files,
                version_summary="Initial FastAPI and SQLite scaffold",
            )

        if "scaffold" in lower or ("project" in lower and "generate" in lower):
            files = dict(_GENERIC_PYTHON_SCAFFOLD)
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=f"Generated a minimal Python project scaffold ({len(files)} files){attach_note}.",
                language="python",
                run_command="pytest",
                suggested_title="Python starter scaffold",
                files=files,
                version_summary="Initial Python starter scaffold",
            )

        if any(kw in lower for kw in ("create file", "generate a file", "single file", "create a module", "full code", "give me the full")):
            return self._generate_general_program(text, lang, default_note, attach_note)

        if "explain" in lower:
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    f"Code explanation{attach_note}:\n"
                    "1. Trace the function inputs and boundary conditions first (empty strings, None, or zero-length slices).\n"
                    "2. Check state mutations and return values along both the happy path and error branches.\n"
                    "3. Add a focused unit test for the boundary case before modifying the implementation."
                ),
                language=lang,
                suggested_title=self._title_from_prompt(text, fallback="Explain code"),
            )

        if any(kw in lower for kw in ("debug", "bug", "error", "traceback", "fix", "failing")):
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    f"Debugging diagnosis{attach_note}:\n"
                    "- Likely cause: an unhandled boundary condition or off-by-one index in the failing path.\n"
                    "- Next step: reproduce with a minimal pytest case, guard empty/invalid inputs explicitly, and re-run the suite."
                ),
                language=lang,
                suggested_title=self._title_from_prompt(text, fallback="Debug issue"),
            )

        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply=(
                f"Revora coding answer{attach_note}:\n"
                f"Regarding `{text[:80]}`: keep side effects isolated behind explicit interfaces, "
                "validate inputs at the boundary, and verify behavior with deterministic tests."
            ),
            language=lang,
            suggested_title=self._title_from_prompt(text, fallback="Coding question"),
        )

    def _generate_palindrome(
        self, lang: str, ignore_spaces_case: bool, default_note: str
    ) -> ChatTurnResult:
        if lang == "java":
            norm_block = (
                '        String normalized = text.replaceAll("\\\\s+", "").toLowerCase();\n'
                if ignore_spaces_case
                else "        String normalized = text;\n"
            )
            java_src = (
                "import java.util.Scanner;\n\n"
                "public class Main {\n"
                "    public static boolean isPalindrome(String text) {\n"
                "        if (text == null) return false;\n"
                f"{norm_block}"
                "        int left = 0;\n"
                "        int right = normalized.length() - 1;\n"
                "        while (left < right) {\n"
                "            if (normalized.charAt(left) != normalized.charAt(right)) {\n"
                "                return false;\n"
                "            }\n"
                "            left++;\n"
                "            right--;\n"
                "        }\n"
                "        return true;\n"
                "    }\n\n"
                "    public static void main(String[] args) {\n"
                '        String input = args.length > 0 ? String.join(" ", args) : new Scanner(System.in).nextLine();\n'
                "        System.out.println(isPalindrome(input) ? \"Palindrome\" : \"Not a palindrome\");\n"
                "    }\n"
                "}\n"
            )
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    "Generated a complete Java palindrome checker in `Main.java`.\n\n"
                    "Run: `javac Main.java && java Main racecar`\n\n"
                    "Examples:\n- Input: `racecar` -> Expected: `Palindrome`\n- Input: `hello` -> Expected: `Not a palindrome`"
                ),
                language="java",
                run_command="javac Main.java && java Main racecar",
                suggested_title="Java palindrome checker",
                files={"Main.java": java_src},
                version_summary="Generate Java palindrome checker",
            )

        if lang == "javascript":
            norm_expr = 'text.replace(/\\s+/g, "").toLowerCase()' if ignore_spaces_case else "text"
            js_src = (
                "function isPalindrome(text) {\n"
                f"  const normalized = {norm_expr};\n"
                '  return normalized === normalized.split("").reverse().join("");\n'
                "}\n\n"
                'const input = process.argv.slice(2).join(" ") || "racecar";\n'
                'console.log(isPalindrome(input) ? "Palindrome" : "Not a palindrome");\n'
            )
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    "Generated a runnable JavaScript palindrome checker in `palindrome.js`.\n\n"
                    "Run: `node palindrome.js racecar`"
                ),
                language="javascript",
                run_command="node palindrome.js racecar",
                suggested_title="JavaScript palindrome checker",
                files={"palindrome.js": js_src},
                version_summary="Generate JavaScript palindrome checker",
            )

        # Default: Python
        norm_line = (
            '    normalized = "".join(text.split()).lower()\n'
            if ignore_spaces_case
            else "    normalized = text\n"
        )
        py_src = (
            '"""Runnable palindrome checker."""\n\n'
            "import sys\n\n\n"
            "def is_palindrome(text: str) -> bool:\n"
            f"{norm_line}"
            "    return normalized == normalized[::-1]\n\n\n"
            'if __name__ == "__main__":\n'
            '    sample = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else input()\n'
            '    print("Palindrome" if is_palindrome(sample) else "Not a palindrome")\n'
        )
        test_lines = [
            "from palindrome import is_palindrome\n\n\n",
            "def test_basic_palindrome() -> None:\n",
            '    assert is_palindrome("racecar") is True\n',
            '    assert is_palindrome("hello") is False\n',
        ]
        if ignore_spaces_case:
            test_lines.extend(
                [
                    "\n\ndef test_ignores_spaces_and_case() -> None:\n",
                    '    assert is_palindrome("Race Car") is True\n',
                    '    assert is_palindrome("A man a plan a canal Panama") is True\n',
                    '    assert is_palindrome("Not a Palindrome") is False\n',
                ]
            )
        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply=(
                f"Generated a complete Python palindrome checker{default_note} in `palindrome.py` with tests in `tests/test_palindrome.py`.\n\n"
                "Run: `python palindrome.py racecar` (or `pytest`)\n\n"
                "Examples:\n"
                "- Input: `racecar` -> Expected: `Palindrome`\n"
                "- Input: `hello` -> Expected: `Not a palindrome`"
            ),
            language="python",
            run_command="python palindrome.py racecar",
            suggested_title="Python palindrome checker",
            files={
                "palindrome.py": py_src,
                "tests/test_palindrome.py": "".join(test_lines),
            },
            version_summary=(
                "Palindrome checker ignoring spaces and case"
                if ignore_spaces_case
                else "Initial Python palindrome checker"
            ),
        )

    def _generate_word_frequency(self, lang: str, default_note: str) -> ChatTurnResult:
        if lang == "javascript":
            js_src = (
                "function wordFrequency(text) {\n"
                "  const counts = Object.create(null);\n"
                '  const words = text.toLowerCase().match(/[a-z0-9_]+/g) || [];\n'
                "  for (const word of words) {\n"
                "    counts[word] = (counts[word] || 0) + 1;\n"
                "  }\n"
                "  return counts;\n"
                "}\n\n"
                'const input = process.argv.slice(2).join(" ") || "hello world hello revora";\n'
                "console.log(JSON.stringify(wordFrequency(input), null, 2));\n"
            )
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    "Generated a runnable JavaScript word-frequency counter in `word_frequency.js`.\n\n"
                    'Run: `node word_frequency.js "hello world hello"`\n\n'
                    'Examples:\n- Input: `"hello world hello"` -> Expected: `{"hello": 2, "world": 1}`'
                ),
                language="javascript",
                run_command='node word_frequency.js "hello world hello"',
                suggested_title="JavaScript word-frequency counter",
                files={"word_frequency.js": js_src},
                version_summary="Generate JavaScript word-frequency counter",
            )

        py_src = (
            '"""Word frequency counter."""\n\n'
            "from collections import Counter\n"
            "import re\n"
            "import sys\n\n\n"
            "def word_frequency(text: str) -> dict[str, int]:\n"
            '    words = re.findall(r"[a-z0-9_]+", text.lower())\n'
            "    return dict(Counter(words))\n\n\n"
            'if __name__ == "__main__":\n'
            '    sample = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "hello world hello"\n'
            "    print(word_frequency(sample))\n"
        )
        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply=(
                f"Generated a Python word-frequency counter{default_note} in `word_frequency.py`.\n\n"
                'Run: `python word_frequency.py "hello world hello"`'
            ),
            language="python",
            run_command='python word_frequency.py "hello world hello"',
            suggested_title="Python word-frequency counter",
            files={"word_frequency.py": py_src},
            version_summary="Generate Python word-frequency counter",
        )

    def _generate_general_program(
        self, text: str, lang: str, default_note: str, attach_note: str
    ) -> ChatTurnResult:
        if lang == "javascript":
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=f"Generated `index.js`{attach_note}.\n\nRun: `node index.js`",
                language="javascript",
                run_command="node index.js",
                suggested_title=self._title_from_prompt(text, fallback="JavaScript module"),
                files={"index.js": 'console.log("Revora generated JavaScript module");\n'},
                version_summary="Generated index.js",
            )
        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply=f"Generated `utils.py`{default_note}{attach_note}.\n\nRun: `python utils.py`",
            language="python",
            run_command="python utils.py",
            suggested_title="Generate utils.py",
            files={
                "utils.py": (
                    '"""Generated utility module."""\n\n'
                    "def normalize_slug(value: str) -> str:\n"
                    '    return "-".join(value.strip().lower().split())\n'
                )
            },
            version_summary="Generated utils.py",
        )

    def _translate_workspace(
        self,
        text: str,
        lower: str,
        target_lang: str,
        current_files: dict[str, str],
    ) -> ChatTurnResult:
        joined = "\n".join(current_files.values()).lower()
        if "palindrome" in joined or "palindrome" in lower:
            ignore_spaces_case = "normalized = text" not in joined and (
                "lower()" in joined or "tolowercase" in joined
            )
            return self._generate_palindrome(target_lang, ignore_spaces_case, "")
        return self._generate_general_program(text, target_lang, "", "")

    def _revise_workspace(
        self,
        text: str,
        lower: str,
        lang: str,
        current_files: dict[str, str],
    ) -> ChatTurnResult:
        updated = dict(current_files)

        if "palindrome.py" in updated and ("ignore" in lower or "space" in lower or "case" in lower):
            res = self._generate_palindrome("python", ignore_spaces_case=True, default_note="")
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    "Updated `palindrome.py` and `tests/test_palindrome.py` to ignore spaces and case.\n\n"
                    "Run: `python palindrome.py \"Race Car\"` (or `pytest`)\n\n"
                    "Examples:\n"
                    "- Input: `Race Car` -> Expected: `Palindrome`\n"
                    "- Input: `hello` -> Expected: `Not a palindrome`"
                ),
                language="python",
                run_command='python palindrome.py "Race Car"',
                files=res.files,
                version_summary="Ignore spaces and case in palindrome checker",
            )

        # Support explicit file deletion requests when requested.
        delete_match = re.search(r"(?:delete|remove)\s+([A-Za-z0-9_./-]+)", text, re.IGNORECASE)
        if delete_match:
            target = delete_match.group(1).strip()
            if target in updated and len(updated) > 1:
                del updated[target]
                return ChatTurnResult(
                    provider_name=self.provider_name,
                    model_name=self.model_name,
                    reply=f"Removed `{target}` while preserving the remaining {len(updated)} files.",
                    language=lang,
                    files=updated,
                    version_summary=f"Removed {target}",
                )

        if "health" in lower and "app/main.py" in updated:
            main_src = updated["app/main.py"]
            if "/health" not in main_src:
                updated["app/main.py"] = (
                    main_src.rstrip()
                    + "\n\n\n@app.get(\"/health\")\n"
                    + "def health() -> dict[str, str]:\n"
                    + '    return {"status": "ok"}\n'
                )
            if "app/routes_health.py" not in updated:
                updated["app/routes_health.py"] = (
                    '"""Health-check helper."""\n\n'
                    "def health_payload() -> dict[str, str]:\n"
                    '    return {"status": "ok"}\n'
                )
            if "tests/test_app.py" in updated and "test_health_payload" not in updated["tests/test_app.py"]:
                updated["tests/test_app.py"] = (
                    updated["tests/test_app.py"].rstrip()
                    + "\n\n\ndef test_health_payload() -> None:\n"
                    + "    from app.routes_health import health_payload\n\n"
                    + '    assert health_payload() == {"status": "ok"}\n'
                )
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply=(
                    "Updated `app/main.py` with `/health`, added `app/routes_health.py`, and added a health test "
                    "while preserving unrelated files."
                ),
                language="python",
                run_command="pytest",
                files=updated,
                version_summary="Add /health endpoint and test",
            )

        if "delete" in lower or "pagination" in lower or "search" in lower:
            if "app/db.py" in updated and "search_notes" not in updated["app/db.py"]:
                updated["app/db.py"] = (
                    updated["app/db.py"].rstrip()
                    + "\n\n\ndef search_notes(db_path: Path, query: str) -> list[dict[str, object]]:\n"
                    + "    pattern = f\"%{query.strip()}%\"\n"
                    + "    with sqlite3.connect(str(db_path)) as conn:\n"
                    + "        conn.row_factory = sqlite3.Row\n"
                    + "        rows = conn.execute(\n"
                    + '            "SELECT id, title, body FROM notes WHERE title LIKE ? OR body LIKE ? ORDER BY id ASC",\n'
                    + "            (pattern, pattern),\n"
                    + "        ).fetchall()\n"
                    + '    return [{"id": int(r["id"]), "title": r["title"], "body": r["body"]} for r in rows]\n'
                )
                return ChatTurnResult(
                    provider_name=self.provider_name,
                    model_name=self.model_name,
                    reply="Added `search_notes` to `app/db.py` while preserving all unrelated files.",
                    language="python",
                    run_command="pytest",
                    files=updated,
                    version_summary="Add search_notes helper",
                )

        if "README.md" in updated:
            updated["README.md"] = (
                updated["README.md"].rstrip()
                + f"\n\n## Revision Note\n\n- Applied request: {text[:120]}\n"
            )
            return ChatTurnResult(
                provider_name=self.provider_name,
                model_name=self.model_name,
                reply="Updated `README.md` with the requested revision note; all other files are preserved.",
                language=lang,
                files=updated,
                version_summary="Update README revision note",
            )

        updated["REVISION_NOTES.md"] = f"# Revision Notes\n\n- {text[:120]}\n"
        return ChatTurnResult(
            provider_name=self.provider_name,
            model_name=self.model_name,
            reply="Added `REVISION_NOTES.md` while preserving existing files.",
            language=lang,
            files=updated,
            version_summary="Add REVISION_NOTES.md",
        )

    @staticmethod
    def _title_from_prompt(prompt: str, *, fallback: str) -> str:
        first_line = prompt.splitlines()[0].strip() if prompt.splitlines() else ""
        if not first_line:
            return fallback
        return first_line[:44] + ("…" if len(first_line) > 44 else "")


def resolve_chat_provider() -> ChatProvider:
    """Resolve the configured server-side ChatProvider from environment settings."""
    mode = os.environ.get("REVORA_CHAT_PROVIDER", "auto").strip().lower()
    if mode == "deterministic":
        return DeterministicChatProvider()
    if mode == "llm":
        return LLMChatProvider()
    has_key = bool(
        (os.environ.get("REVORA_MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    )
    if has_key:
        return LLMChatProvider()
    return DeterministicChatProvider()
