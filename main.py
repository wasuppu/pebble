import asyncio
import os
import re
import json
import time
import itertools
import schedule
import subprocess
import sys
import threading
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlparse
import anthropic
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from telegram import Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, TimedOut
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from dotenv import load_dotenv

load_dotenv()
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
LOCAL_TIMEZONE = os.getenv("PEBBLE_TIMEZONE", "Asia/Shanghai")
OWNER_ID = os.getenv("TELEGRAM_OWNER_ID")
OWNER_ID = int(OWNER_ID) if OWNER_ID else None
client = anthropic.Anthropic(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    base_url="https://api.deepseek.com/anthropic",
)

# ─── Configuration ───

WORKSPACE = os.path.expanduser(".pebble")
SESSIONS_DIR = os.path.join(WORKSPACE, "sessions")
MEMORY_DIR = os.path.join(WORKSPACE, "memory")
SKILLS_DIR = os.path.join(WORKSPACE, "skills")
CONVERSATIONS_DIR = os.path.join(WORKSPACE, "conversations")
APPROVALS_FILE = os.path.join(WORKSPACE, "exec-approvals.json")
HEARTBEAT_CONFIG_FILE = os.path.join(WORKSPACE, "heartbeat.json")
CRON_DIR = os.path.join(WORKSPACE, "cron")
CRON_JOBS_FILE = os.path.join(CRON_DIR, "jobs.json")
BACKGROUND_DIR = os.path.join(WORKSPACE, "background")
BACKGROUND_TASKS_FILE = os.path.join(BACKGROUND_DIR, "tasks.json")
MAX_TOOL_TURNS = 20
MAX_TOOL_OUTPUT_CHARS = 12000
MAX_TOOL_PROGRESS_CHARS = 300
COMMAND_APPROVAL_TIMEOUT_SECONDS = 600
TELEGRAM_MAX_LENGTH = 4096
TELEGRAM_SEND_RETRIES = 3
WEB_SEARCH_MAX_RESULTS = 5
WEB_FETCH_MAX_BYTES = 1_000_000
WEB_FETCH_TIMEOUT_SECONDS = 15
MAX_SKILL_DESCRIPTION_CHARS = 240
HEARTBEAT_SESSION_KEY = "cron:heartbeat"
HEARTBEAT_SCHEDULE_TAG = "pebble-heartbeat"
DEFAULT_HEARTBEAT_CONFIG = {"interval_seconds": 86400}
HEARTBEAT_SET_USAGE_TEXT = (
    "Usage: /heartbeat_set <interval> <task> (examples: 10s hello, 5m check, 30 check)"
)
HEARTBEAT_TEMPLATE = """# Pebble Heartbeat

Replace this template with a recurring instruction for Pebble.

Example:
Review recent memory and conversation notes, then tell me what needs attention.

Run /heartbeat to inspect status.
Run /trigger to test it manually.
"""
heartbeats_started = False
heartbeats_lock = threading.Lock()

# ─── Command Queue ───

session_locks = defaultdict(threading.Lock)
gateway_main_sessions = {}
pending_command_approvals = {}
pending_command_approvals_lock = threading.Lock()
pending_command_approval_counter = itertools.count(1)
telegram_gateway_bot = None
telegram_gateway_loop = None
telegram_gateway_default_chat_id = None

# ─── Permission Controls ───

SAFE_COMMANDS = {"ls", "cat", "head", "tail", "wc", "date", "whoami", "echo"}
DANGEROUS_PATTERNS = [r"\brm\b", r"\bsudo\b", r"\bchmod\b", r"\bcurl.*\|.*sh"]


def load_approvals():
    if os.path.exists(APPROVALS_FILE):
        with open(APPROVALS_FILE) as f:
            return json.load(f)
    return {"allowed": [], "denied": []}


def save_approval(command, approved):
    approvals = load_approvals()
    key = "allowed" if approved else "denied"
    if command not in approvals[key]:
        approvals[key].append(command)
    with open(APPROVALS_FILE, "w") as f:
        json.dump(approvals, f, indent=2)


def check_command_safety(command):
    """Returns 'safe', 'approved', or 'needs_approval'."""
    base_cmd = command.strip().split()[0] if command.strip() else ""
    if base_cmd in SAFE_COMMANDS:
        return "safe"

    approvals = load_approvals()
    if command in approvals["allowed"]:
        return "approved"

    for pattern in DANGEROUS_PATTERNS:
        if re.search(pattern, command):
            return "needs_approval"

    return "needs_approval"


def truncate_output(text):
    if len(text) <= MAX_TOOL_OUTPUT_CHARS:
        return text
    omitted = len(text) - MAX_TOOL_OUTPUT_CHARS
    return f"{text[:MAX_TOOL_OUTPUT_CHARS]}\n\n[truncated {omitted} characters]"


def ensure_workspace():
    for path in [
        WORKSPACE,
        SESSIONS_DIR,
        MEMORY_DIR,
        SKILLS_DIR,
        CONVERSATIONS_DIR,
        CRON_DIR,
        BACKGROUND_DIR,
    ]:
        os.makedirs(path, exist_ok=True)
    ensure_heartbeat_template()
    ensure_heartbeat_config()


def resolve_workspace_path(path):
    workspace = os.path.abspath(WORKSPACE)
    candidate = path if os.path.isabs(path) else os.path.join(workspace, path)
    resolved = os.path.abspath(candidate)
    if os.path.commonpath([workspace, resolved]) != workspace:
        raise ValueError(f"Path is outside workspace: {path}")
    return resolved


def web_search(query, max_results=WEB_SEARCH_MAX_RESULTS):
    max_results = max(1, min(int(max_results), 10))

    from ddgs import DDGS

    with DDGS() as ddgs:
        results = list(ddgs.text(query, max_results=max_results))

    lines = []
    for index, result in enumerate(results, start=1):
        title = result.get("title", "")
        url = result.get("href", "")
        snippet = result.get("body", "")
        lines.append(f"{index}. {title}\n{url}\n{snippet}")

    return "\n\n".join(lines) if lines else "No search results found."


class HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.skip_depth += 1
        elif tag in {"p", "div", "section", "article", "br", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.skip_depth:
            self.skip_depth -= 1
        elif tag in {"p", "div", "section", "article", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip_depth:
            return
        text = data.strip()
        if text:
            self.parts.append(text)

    def get_text(self):
        text = " ".join(self.parts)
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n\s+", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def extract_web_text(content, content_type):
    if "html" not in content_type.lower():
        return content.decode("utf-8", errors="replace").strip()

    html = content.decode("utf-8", errors="replace")
    parser = HTMLTextExtractor()
    parser.feed(html)
    return parser.get_text()


def web_fetch(url):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Only http and https URLs are supported.")

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Pebble/0.1 (+https://local)",
            "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=WEB_FETCH_TIMEOUT_SECONDS) as response:
        content_type = response.headers.get("content-type", "")
        content = response.read(WEB_FETCH_MAX_BYTES + 1)

    truncated = len(content) > WEB_FETCH_MAX_BYTES
    if truncated:
        content = content[:WEB_FETCH_MAX_BYTES]

    text = extract_web_text(content, content_type)
    if truncated:
        text += f"\n\n[truncated after {WEB_FETCH_MAX_BYTES} bytes]"
    return text or "(empty response)"


def search_memory(query):
    query = query.lower()
    results = []
    if os.path.exists(MEMORY_DIR):
        for fname in os.listdir(MEMORY_DIR):
            if fname.endswith(".md"):
                with open(os.path.join(MEMORY_DIR, fname), "r", encoding="utf-8") as f:
                    content = f.read()
                if any(word in content.lower() for word in query.split()):
                    results.append(f"--- {fname} ---\n{content}")
    return "\n\n".join(results) if results else "No matching memories found."


def list_sessions():
    if not os.path.isdir(SESSIONS_DIR):
        return "No sessions found."

    rows = []
    timezone = ZoneInfo(LOCAL_TIMEZONE)
    for entry in sorted(os.scandir(SESSIONS_DIR), key=lambda e: e.name.lower()):
        if not entry.is_file() or not entry.name.endswith(".jsonl"):
            continue
        stat = entry.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, timezone)
        rows.append(
            f"{entry.name} | {stat.st_size} bytes | "
            f"{modified.strftime('%Y-%m-%d %H:%M:%S %Z')}"
        )

    return "\n".join(rows) if rows else "No sessions found."


def parse_conversation_archive(path, date_key):
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except UnicodeDecodeError:
        return []

    entries = []
    for block in content.split("\n---\n"):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        header = next((line for line in lines if line.startswith("### ")), "")
        session_line = next(
            (line for line in lines if line.startswith("Session: `")), ""
        )
        if not header or not session_line:
            continue

        header_parts = [part.strip() for part in header[4:].split("|")]
        if len(header_parts) < 3:
            continue

        session_key = session_line.removeprefix("Session: `").removesuffix("`")
        user_index = lines.index("**User**") if "**User**" in lines else -1
        preview = ""
        if user_index != -1 and user_index + 1 < len(lines):
            preview = lines[user_index + 1]

        entries.append(
            {
                "id": f"{date_key}:{len(entries) + 1}",
                "timestamp": header_parts[0],
                "source": header_parts[1],
                "agent": header_parts[2],
                "session_key": session_key,
                "preview": preview,
            }
        )

    return entries


def discover_conversation_entries():
    if not os.path.isdir(CONVERSATIONS_DIR):
        return []

    entries = []
    for entry in sorted(os.scandir(CONVERSATIONS_DIR), key=lambda e: e.name.lower()):
        if not entry.is_file() or not entry.name.endswith(".md"):
            continue
        date_key = entry.name.removesuffix(".md")
        entries.extend(parse_conversation_archive(entry.path, date_key))
    return entries


def resumable_conversation_entries():
    return [
        entry
        for entry in discover_conversation_entries()
        if entry["session_key"].startswith(AGENTS["main"]["session_prefix"] + ":")
    ]


def list_conversations():
    entries = resumable_conversation_entries()
    if not entries:
        return "No resumable conversations found."

    rows = ["Use /resume <id> to continue a conversation."]
    for entry in entries[-20:]:
        preview = f" | {entry['preview'][:80]}" if entry["preview"] else ""
        rows.append(
            f"{entry['id']} | {entry['timestamp']} | {entry['source']} | "
            f"{entry['session_key']}{preview}"
        )

    return "\n".join(rows)


def find_conversation_entry(conversation_id):
    for entry in resumable_conversation_entries():
        if entry["id"] == conversation_id:
            return entry
    return None


def first_markdown_paragraph(content):
    lines = []
    in_frontmatter = False

    for line in content.splitlines():
        stripped = line.strip()
        if stripped == "---":
            in_frontmatter = not in_frontmatter
            continue
        if in_frontmatter or not stripped:
            if lines:
                break
            continue
        if stripped.startswith("#"):
            continue
        lines.append(stripped)

    return " ".join(lines)


def extract_frontmatter_field(content, field_name):
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{field_name}:"):
            value = stripped.split(":", 1)[1].strip().strip("\"'")
            if value:
                return value

    return ""


def extract_skill_description(content):
    description = extract_frontmatter_field(content, "description")
    if description:
        return description

    return first_markdown_paragraph(content)


def truncate_skill_description(description):
    if len(description) <= MAX_SKILL_DESCRIPTION_CHARS:
        return description
    return f"{description[:MAX_SKILL_DESCRIPTION_CHARS].rstrip()}..."


def iter_skill_files():
    if not os.path.isdir(SKILLS_DIR):
        return

    for entry in sorted(os.scandir(SKILLS_DIR), key=lambda e: e.name.lower()):
        if entry.is_dir():
            skill_path = os.path.join(entry.path, "SKILL.md")
            if os.path.isfile(skill_path):
                yield entry.name, skill_path
        elif entry.is_file() and entry.name.endswith(".SKILL.md"):
            fallback_name = entry.name.removesuffix(".SKILL.md")
            yield fallback_name, entry.path


def discover_skills():
    if not os.path.isdir(SKILLS_DIR):
        return []

    skills = []
    for fallback_name, skill_path in iter_skill_files():
        try:
            with open(skill_path, "r", encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError:
            continue

        name = extract_frontmatter_field(content, "name") or fallback_name
        description = truncate_skill_description(extract_skill_description(content))
        skills.append(
            {
                "name": name,
                "source": fallback_name,
                "path": os.path.relpath(skill_path, WORKSPACE),
                "description": description or "No description provided.",
            }
        )

    return skills


def list_skills():
    skills = discover_skills()
    if not skills:
        return "No skills installed."

    lines = []
    for skill in skills:
        lines.append(f"{skill['name']} | {skill['path']} | {skill['description']}")
    return "\n".join(lines)


def find_skill(skill_name):
    for skill in discover_skills():
        if skill["name"] == skill_name:
            return skill
    return None


def read_skill_content(skill):
    path = os.path.join(WORKSPACE, skill["path"])
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def build_skills_context():
    skills = discover_skills()
    if not skills:
        return ""

    lines = [
        "## Local skills",
        "The workspace has local skills. Do not execute skill scripts automatically.",
        "Before using a skill, read its SKILL.md with read_file and follow its instructions.",
    ]
    for skill in skills:
        lines.append(f"- {skill['name']} ({skill['path']}): {skill['description']}")
    return "\n".join(lines)


def build_skill_agent(skill, skill_content):
    return {
        "name": "Pebble",
        "soul": (
            "You are Pebble executing one explicitly requested local skill.\n"
            f"Active skill: {skill['name']}.\n\n"
            "Follow the SKILL.md instructions below as the primary behavior for this turn. "
            "Do not answer as the default assistant if that would bypass the skill. "
            "If the skill says to announce its use, ask questions, create a plan, or follow "
            "a specific output format, do that exactly. "
            "Use memory_search only when the skill or the user specifically asks for saved "
            "memory, or when missing user/project context is required. "
            "Use web_search or web_fetch when answering requires external factual knowledge "
            "that is not provided by the user or the skill. "
            "Do not search for or install remote skills. "
            "If the skill instructions explicitly require running a script, use the existing "
            "run_command tool and its approval flow.\n\n"
            "## SKILL.md\n"
            "```markdown\n"
            f"{skill_content}\n"
            "```"
        ),
        "session_prefix": f"skill:{skill['name']}",
        "include_skills_context": False,
    }


def build_agent_system_prompt(agent):
    if not agent.get("include_skills_context", True):
        return agent["soul"]

    skills_context = build_skills_context()
    if not skills_context:
        return agent["soul"]
    return f"{agent['soul']}\n\n{skills_context}"


def get_conversation_archive_path(now=None):
    ensure_workspace()
    now = now or datetime.now(ZoneInfo(LOCAL_TIMEZONE))
    return os.path.join(CONVERSATIONS_DIR, f"{now.strftime('%Y-%m-%d')}.md")


def append_conversation_archive(
    source, session_key, user_text, agent_name, response_text, now=None
):
    now = now or datetime.now(ZoneInfo(LOCAL_TIMEZONE))
    path = get_conversation_archive_path(now)
    timestamp = now.strftime("%Y-%m-%d %H:%M:%S %Z")
    entry = (
        f"\n---\n\n"
        f"### {timestamp} | {source} | {agent_name}\n\n"
        f"Session: `{session_key}`\n\n"
        f"**User**\n\n{user_text.strip() or '(empty)'}\n\n"
        f"**{agent_name}**\n\n{(response_text or '(no response)').strip()}\n"
    )
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)
    return path


# ─── Agents ───

AGENTS = {
    "main": {
        "name": "Pebble",
        "soul": (
            "You are Pebble, a personal AI assistant.\n"
            "Be genuinely helpful. Skip the pleasantries. Have opinions.\n"
            "You have tools — use them proactively.\n\n"
            "## Memory\n"
            f"Your workspace is {WORKSPACE}.\n"
            "Use save_memory to store important information across sessions.\n"
            "Use memory_search at the start of conversations to recall context.\n"
            "Memory is not a substitute for external facts. If the user asks for "
            "factual knowledge, current information, or anything you are not sure "
            "about from the conversation and memory, use web_search before answering. "
            "When search snippets are not enough, use web_fetch to read the source."
        ),
        "session_prefix": "agent:main",
    },
    "researcher": {
        "name": "Scout",
        "soul": """You are Scout, a research specialist.
Your job: find information and cite sources. Every claim needs evidence.
Use tools to gather data. Be thorough but concise.
Save important findings to memory for other agents to reference.""",
        "session_prefix": "agent:researcher",
    },
}


# ─── Tools ───

TOOLS = [
    {
        "name": "run_command",
        "description": "Run a shell command.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a file.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "list_dir",
        "description": "List files and directories in a workspace directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Optional workspace-relative directory to list.",
                },
            },
        },
    },
    {
        "name": "write_file",
        "description": "Write a file.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Edit a file by replacing exact text. By default the old_text must appear exactly once.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "search_files",
        "description": "Search files in the workspace for exact text and return matching file paths and line numbers.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "path": {
                    "type": "string",
                    "description": "Optional workspace-relative directory to search.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_search",
        "description": "Search the web and return result titles, URLs, and snippets.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {
                    "type": "integer",
                    "description": "Optional number of results to return, from 1 to 10.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch a web page URL and return readable text from the response body.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "HTTP or HTTPS URL to fetch.",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "save_memory",
        "description": "Save important information to long-term memory. Use for user preferences, key facts, and anything worth remembering across sessions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "Short label, e.g. 'user-preferences', 'project-notes'",
                },
                "content": {
                    "type": "string",
                    "description": "The information to remember",
                },
            },
            "required": ["key", "content"],
        },
    },
    {
        "name": "memory_search",
        "description": "Search long-term memory for relevant information. Use at the start of conversations to recall context.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "cron",
        "description": "Create, list, or remove saved cron jobs. Use structured schedules like 'at 09:00', 'every 30 minutes', or a five-field cron expression.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "One of: add, list, remove.",
                },
                "id": {
                    "type": "string",
                    "description": "Cron job id. Required for remove; optional for add.",
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable job name. Required for add.",
                },
                "schedule": {
                    "type": "string",
                    "description": "Required for add. Examples: at 09:00, every 30 minutes, */15 * * * *.",
                },
                "message": {
                    "type": "string",
                    "description": "Prompt/message to run when the job fires. Required for add.",
                },
                "channel": {
                    "type": "string",
                    "description": "Delivery channel, such as telegram. Required for add.",
                },
                "chat_id": {
                    "type": "string",
                    "description": "Optional channel chat id for delivery.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "background_task",
        "description": "Start, list, read, or cancel long-running background tasks. Use this for work that should not block the current conversation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "One of: start, list, read, cancel.",
                },
                "id": {
                    "type": "string",
                    "description": "Background task id. Required for read and cancel.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short task title for start.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Task prompt. Required for start.",
                },
            },
            "required": ["action"],
        },
    },
]


def execute_tool(name, tool_input, approval_callback=None, tool_context=None):
    if name == "run_command":
        cmd = tool_input["command"]
        safety = check_command_safety(cmd)
        if safety == "needs_approval":
            if approval_callback is None:
                print(f"\n  ⚠️  Command: {cmd}")
                confirm = input("  Allow? (y/n): ").strip().lower()
                if confirm != "y":
                    save_approval(cmd, False)
                    return "Permission denied by user."
                save_approval(cmd, True)
            else:
                approval = approval_callback(cmd)
                if approval == "approved":
                    save_approval(cmd, True)
                elif approval == "denied":
                    save_approval(cmd, False)
                    return "Permission denied by user."
                else:
                    return "Permission approval timed out."
        try:
            ensure_workspace()
            result = subprocess.run(
                cmd,
                shell=True,
                cwd=WORKSPACE,
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = result.stdout + result.stderr
            return truncate_output(output) if output else "(no output)"
        except subprocess.TimeoutExpired:
            return "Command timed out after 30 seconds"
        except Exception as e:
            return f"Error: {e}"

    elif name == "read_file":
        try:
            path = resolve_workspace_path(tool_input["path"])
            with open(path, "r") as f:
                return truncate_output(f.read())
        except Exception as e:
            return f"Error: {e}"

    elif name == "list_dir":
        try:
            ensure_workspace()
            path = resolve_workspace_path(tool_input.get("path", "."))
            if not os.path.isdir(path):
                return f"Error: Not a directory: {tool_input.get('path', '.')}"

            entries = []
            for entry in sorted(
                os.scandir(path), key=lambda e: (not e.is_dir(), e.name.lower())
            ):
                if entry.is_dir():
                    entries.append(f"[dir]  {entry.name}/")
                else:
                    entries.append(
                        f"[file] {entry.name} ({entry.stat().st_size} bytes)"
                    )
            return "\n".join(entries) if entries else "(empty directory)"
        except Exception as e:
            return f"Error: {e}"

    elif name == "write_file":
        try:
            path = resolve_workspace_path(tool_input["path"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(tool_input["content"])
            return f"Wrote to {path}"
        except Exception as e:
            return f"Error: {e}"

    elif name == "edit_file":
        try:
            path = resolve_workspace_path(tool_input["path"])
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()

            old_text = tool_input["old_text"]
            new_text = tool_input["new_text"]
            replace_all = tool_input.get("replace_all", False)
            matches = content.count(old_text)

            if matches == 0:
                return (
                    f"Error editing {tool_input['path']}: old_text matched 0 times. "
                    "Re-read the file and retry with exact current text."
                )
            if matches > 1 and not replace_all:
                return (
                    f"Error editing {tool_input['path']}: old_text matched {matches} times. "
                    "Use a more specific old_text or set replace_all=true."
                )

            count = -1 if replace_all else 1
            updated = content.replace(old_text, new_text, count)
            with open(path, "w", encoding="utf-8") as f:
                f.write(updated)
            return f"Edited {path}: replaced {matches if replace_all else 1} occurrence(s)."
        except Exception as e:
            return f"Error: {e}"

    elif name == "search_files":
        try:
            query = tool_input["query"]
            root = resolve_workspace_path(tool_input.get("path", "."))
            if os.path.isfile(root):
                files = [root]
            else:
                files = []
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [
                        d for d in dirnames if d not in {".git", "__pycache__", ".venv"}
                    ]
                    for filename in filenames:
                        files.append(os.path.join(dirpath, filename))

            matches = []
            workspace = os.path.abspath(WORKSPACE)
            for file_path in files:
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        for line_number, line in enumerate(f, start=1):
                            if query in line:
                                relpath = os.path.relpath(file_path, workspace)
                                matches.append(
                                    f"{relpath}:{line_number}: {line.rstrip()}"
                                )
                                if len(matches) >= 50:
                                    return truncate_output("\n".join(matches))
                except UnicodeDecodeError:
                    continue

            return (
                truncate_output("\n".join(matches)) if matches else "No matches found."
            )
        except Exception as e:
            return f"Error: {e}"

    elif name == "web_search":
        try:
            return truncate_output(
                web_search(
                    tool_input["query"],
                    tool_input.get("max_results", WEB_SEARCH_MAX_RESULTS),
                )
            )
        except Exception as e:
            return f"Error: {e}"

    elif name == "web_fetch":
        try:
            return truncate_output(web_fetch(tool_input["url"]))
        except Exception as e:
            return f"Error: {e}"

    elif name == "save_memory":
        os.makedirs(MEMORY_DIR, exist_ok=True)
        filepath = os.path.join(MEMORY_DIR, f"{tool_input['key']}.md")
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(tool_input["content"])
        return f"Saved to memory: {tool_input['key']}"

    elif name == "memory_search":
        return search_memory(tool_input["query"])

    elif name == "cron":
        return run_cron_tool(tool_input, tool_context)

    elif name == "background_task":
        return run_background_task_tool(tool_input, tool_context)

    return f"Unknown tool: {name}"


# ─── Agent Loop ───


def serialize_content(content):
    """Convert API response content blocks to JSON-serializable dicts."""
    serialized = []
    for block in content:
        if block.type == "text":
            serialized.append({"type": "text", "text": block.text})
        elif block.type == "tool_use":
            serialized.append(
                {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.input,
                }
            )
    return serialized


def build_runtime_context():
    now = datetime.now(ZoneInfo(LOCAL_TIMEZONE))
    return (
        "[Runtime context]\n"
        f"Current local date and time: {now.strftime('%Y-%m-%d %H:%M:%S %Z')}.\n"
        f"Timezone: {LOCAL_TIMEZONE}.\n"
        "When the user asks about current, recent, today, yesterday, last night, "
        "or other time-sensitive events, use web_search before answering."
    )


def messages_with_runtime_context(messages, user_message_index):
    prepared = list(messages)
    user_message = dict(prepared[user_message_index])
    user_message["content"] = f"{build_runtime_context()}\n\n{user_message['content']}"
    prepared[user_message_index] = user_message
    return prepared


def format_tool_progress(name, tool_input):
    payload = json.dumps(tool_input, ensure_ascii=False)
    if len(payload) > MAX_TOOL_PROGRESS_CHARS:
        payload = f"{payload[:MAX_TOOL_PROGRESS_CHARS].rstrip()}..."
    return f"Tool: {name}({payload})"


def run_agent(
    session_key,
    user_text,
    agent,
    progress_callback=None,
    approval_callback=None,
    tools=TOOLS,
    tool_context=None,
):
    """Run a full agent turn: load session, call LLM in a loop, save."""
    with session_locks[session_key]:
        messages = load_session(session_key)
        messages = compact_session(session_key, messages)
        user_message_index = len(messages)
        messages.append({"role": "user", "content": user_text})

        for _ in range(MAX_TOOL_TURNS):
            response = client.messages.create(
                model=MODEL,
                max_tokens=4096,
                system=build_agent_system_prompt(agent),
                thinking={"type": "disabled"},
                tools=tools,
                messages=messages_with_runtime_context(messages, user_message_index),
            )

            content = serialize_content(response.content)
            messages.append({"role": "assistant", "content": content})

            # If the AI is done (no tool use), return the text
            if response.stop_reason == "end_turn":
                text = ""
                for block in response.content:
                    if hasattr(block, "text"):
                        text += block.text
                save_session(session_key, messages)
                return text

            # Process tool calls
            if response.stop_reason == "tool_use":
                tool_results = []
                for block in response.content:
                    if block.type == "tool_use":
                        progress_text = format_tool_progress(block.name, block.input)
                        print(f"  {progress_text}")
                        if progress_callback is not None:
                            progress_callback(progress_text)
                        result = execute_tool(
                            block.name, block.input, approval_callback, tool_context
                        )
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": str(result),
                            }
                        )

                messages.append({"role": "user", "content": tool_results})

        save_session(session_key, messages)
        return "(max turns reached)"


def run_skill(skill_name, user_text, peer_id, progress_callback=None, approval_callback=None):
    skill = find_skill(skill_name)
    if skill is None:
        return None

    skill_content = read_skill_content(skill)
    skill_agent = build_skill_agent(skill, skill_content)
    session_key = f"{skill_agent['session_prefix']}:{peer_id}"
    response_text = run_agent(
        session_key, user_text, skill_agent, progress_callback, approval_callback
    )
    return skill, session_key, response_text


def build_resume_confirmation(entry):
    return f"Resumed conversation: {entry['id']}"


def split_telegram_message(text):
    for i in range(0, len(text), TELEGRAM_MAX_LENGTH):
        yield text[i : i + TELEGRAM_MAX_LENGTH]


async def reply_text_with_retries(message, text):
    last_error = None
    for attempt in range(TELEGRAM_SEND_RETRIES):
        try:
            await message.reply_text(text, disable_web_page_preview=True)
            return
        except (NetworkError, TimedOut) as e:
            last_error = e
            if attempt + 1 == TELEGRAM_SEND_RETRIES:
                raise
            await asyncio.sleep(2**attempt)
    raise last_error


async def reply_long_text(message, text):
    text = text or "(no response)"
    for chunk in split_telegram_message(text):
        await reply_text_with_retries(message, chunk)


async def send_telegram_text_with_retries(bot, chat_id, text):
    last_error = None
    for attempt in range(TELEGRAM_SEND_RETRIES):
        try:
            await bot.send_message(
                chat_id=chat_id, text=text, disable_web_page_preview=True
            )
            return
        except (NetworkError, TimedOut) as e:
            last_error = e
            if attempt + 1 == TELEGRAM_SEND_RETRIES:
                raise
            await asyncio.sleep(2**attempt)
    raise last_error


async def send_long_telegram_text(bot, chat_id, text):
    text = text or "(no response)"
    for chunk in split_telegram_message(text):
        await send_telegram_text_with_retries(bot, chat_id, chunk)


def remember_telegram_gateway_context(chat_id, loop=None):
    global telegram_gateway_loop, telegram_gateway_default_chat_id

    telegram_gateway_default_chat_id = str(chat_id)
    if loop is not None:
        telegram_gateway_loop = loop


def build_telegram_tool_context(chat_id, bot, loop):
    remember_telegram_gateway_context(chat_id, loop)
    return {
        "notify_channel": "telegram",
        "notify_chat_id": str(chat_id),
        "telegram_bot": bot,
        "telegram_loop": loop,
    }


def send_telegram_gateway_text(chat_id, text):
    if telegram_gateway_bot is None:
        raise ValueError("telegram gateway bot is not available")

    coroutine = send_long_telegram_text(telegram_gateway_bot, str(chat_id), text)
    if telegram_gateway_loop is not None and telegram_gateway_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(coroutine, telegram_gateway_loop)
        future.result(timeout=TELEGRAM_SEND_RETRIES * 5)
        return

    asyncio.run(coroutine)


def is_owner(update):
    return OWNER_ID is None or (
        update.effective_user is not None and update.effective_user.id == OWNER_ID
    )


def create_pending_command_approval(command, chat_id):
    approval_id = str(next(pending_command_approval_counter))
    approval = {
        "id": approval_id,
        "chat_id": chat_id,
        "command": command,
        "event": threading.Event(),
        "decision": None,
        "created_at": time.time(),
    }
    with pending_command_approvals_lock:
        pending_command_approvals[approval_id] = approval
    return approval


def find_latest_pending_command_approval(chat_id):
    candidates = [
        approval
        for approval in pending_command_approvals.values()
        if approval["chat_id"] == chat_id
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda approval: approval["created_at"])


def resolve_pending_command_approval(approval_id, decision, chat_id=None):
    with pending_command_approvals_lock:
        if approval_id:
            approval = pending_command_approvals.get(approval_id)
            if approval is not None and chat_id is not None and approval["chat_id"] != chat_id:
                return None
        else:
            approval = find_latest_pending_command_approval(chat_id)
        if approval is None:
            return None
        approval["decision"] = decision
        approval["event"].set()
        return approval


def request_telegram_command_approval(message, loop, command):
    approval = create_pending_command_approval(command, message.chat_id)
    asyncio.run_coroutine_threadsafe(
        reply_text_with_retries(
            message,
            (
                "Approval required for command:\n"
                f"{command}\n\n"
                "/approve\n"
                "/deny"
            ),
        ),
        loop,
    )

    approved = approval["event"].wait(COMMAND_APPROVAL_TIMEOUT_SECONDS)
    with pending_command_approvals_lock:
        pending_command_approvals.pop(approval["id"], None)

    if not approved:
        return "timed_out"
    return approval["decision"]


def build_cli_help_text():
    return """Pebble

Commands:
  /help                Show this help
  /new                 Start a new session
  /clear               Clear current session
  /sessions            List local sessions
  /conversations       List resumable conversations
  /resume <id>         Resume a conversation
  /heartbeat           Show heartbeat status
  /heartbeat_set <interval> <task>
                       Configure heartbeat
  /heartbeat_clear     Disable heartbeat
  /trigger             Run heartbeat now
  /skills              List installed skills
  /skill <name> [text] Use an installed skill
  /quit, /exit, /q     Exit CLI
  /memory <query>      Search local memory
  /research <query>    Ask the research agent"""


def build_gateway_help_text():
    return """Pebble

Commands:
  /start               Show welcome message
  /help                Show this help
  /new                 Start a new session
  /clear               Clear current session
  /sessions            List local sessions
  /conversations       List resumable conversations
  /resume <id>         Resume a conversation
  /heartbeat           Show heartbeat status
  /heartbeat_set <interval> <task>
                       Configure heartbeat
  /heartbeat_clear     Disable heartbeat
  /trigger             Run heartbeat now
  /skills              List installed skills
  /skill <name> [text] Use an installed skill
  /memory <query>      Search local memory
  /research <query>    Ask the research agent"""


# ─── Multi-Agent Routing ───


def resolve_agent(message_text):
    """Route messages to the right agent based on prefix commands."""
    if message_text.startswith("/research "):
        return "researcher", message_text[len("/research ") :]
    return "main", message_text


# ─── Session Management ───


def get_session_path(session_key):
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    safe_key = session_key.replace(":", "_").replace("/", "_")
    return os.path.join(SESSIONS_DIR, f"{safe_key}.jsonl")


def default_main_session_key(peer_id):
    return f"{AGENTS['main']['session_prefix']}:{peer_id}"


def new_main_session_key(peer_id):
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{default_main_session_key(peer_id)}:{timestamp}"


def load_session(user_id):
    """Load conversation history from disk."""
    path = get_session_path(user_id)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def append_to_session(user_id, message):
    """Append a single message to the session file."""
    with open(get_session_path(user_id), "a", encoding="utf-8") as f:
        f.write(json.dumps(message, ensure_ascii=False) + "\n")


def save_session(user_id, messages):
    """Overwrite the session file with the full message list."""
    with open(get_session_path(user_id), "w", encoding="utf-8") as f:
        for message in messages:
            f.write(json.dumps(message, ensure_ascii=False) + "\n")


def clear_session(session_key):
    path = get_session_path(session_key)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


# ─── Compaction ───


def estimate_tokens(messages):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 4


def compact_session(session_key, messages):
    if estimate_tokens(messages) < 100_000:
        return messages
    split = len(messages) // 2
    old, recent = messages[:split], messages[split:]
    print("\n  📦 Compacting session history...")
    summary = client.messages.create(
        model="claude-sonnet-4-5-20250929",
        max_tokens=2000,
        messages=[
            {
                "role": "user",
                "content": (
                    "Summarize this conversation concisely. Preserve key facts, "
                    "decisions, and open tasks:\n\n"
                    f"{json.dumps(old, indent=2, ensure_ascii=False)}"
                ),
            }
        ],
    )
    compacted = [
        {
            "role": "user",
            "content": f"[Conversation summary]\n{summary.content[0].text}",
        }
    ] + recent
    save_session(session_key, compacted)
    return compacted


# ─── Cron / Heartbeats ───


CRON_JOB_FIELDS = [
    "id",
    "name",
    "schedule",
    "message",
    "channel",
    "chat_id",
    "enabled",
    "next_run",
    "last_run",
    "last_error",
]
CRON_JOB_REQUIRED_STRINGS = ["id", "name", "schedule", "message", "channel"]
CRON_JOB_OPTIONAL_STRINGS = ["chat_id", "next_run", "last_run", "last_error"]


def normalize_cron_required_string(record, field, index):
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Cron job #{index} field '{field}' must be a non-empty string.")
    return value.strip()


def normalize_cron_optional_string(record, field, index):
    value = record.get(field)
    if value is None:
        return None
    if field == "chat_id" and isinstance(value, int):
        return str(value)
    if not isinstance(value, str):
        raise ValueError(f"Cron job #{index} field '{field}' must be a string or null.")
    return value.strip() or None


def normalize_cron_job(record, index):
    if not isinstance(record, dict):
        raise ValueError(f"Cron job #{index} must be an object.")

    normalized = {}
    for field in CRON_JOB_REQUIRED_STRINGS:
        normalized[field] = normalize_cron_required_string(record, field, index)

    enabled = record.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError(f"Cron job #{index} field 'enabled' must be true or false.")
    normalized["enabled"] = enabled

    for field in CRON_JOB_OPTIONAL_STRINGS:
        normalized[field] = normalize_cron_optional_string(record, field, index)

    return {field: normalized[field] for field in CRON_JOB_FIELDS}


def load_cron_jobs():
    ensure_workspace()
    if not os.path.exists(CRON_JOBS_FILE):
        return []

    with open(CRON_JOBS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("jobs.json must contain a JSON list.")

    return [normalize_cron_job(record, index) for index, record in enumerate(data, 1)]


def save_cron_jobs(jobs):
    ensure_workspace()
    normalized = [
        normalize_cron_job(record, index) for index, record in enumerate(jobs, 1)
    ]
    with open(CRON_JOBS_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return normalized


def format_cron_job_summary(job):
    state = "enabled" if job["enabled"] else "disabled"
    next_run = job["next_run"] or "none"
    last_run = job["last_run"] or "never"
    summary = (
        f"{job['id']} | {state} | {job['schedule']} | {job['channel']} | "
        f"next_run: {next_run} | last_run: {last_run} | {job['name']}"
    )
    if job["last_error"]:
        summary += f" | error: {job['last_error']}"
    return summary


def list_cron_jobs():
    try:
        jobs = load_cron_jobs()
    except json.JSONDecodeError as exc:
        return f"Cron job file error: jobs.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
    except ValueError as exc:
        return f"Cron job file error: {exc}"

    if not jobs:
        return "No cron jobs configured."

    return "\n".join(format_cron_job_summary(job) for job in jobs)


def validate_cron_schedule(schedule_text):
    schedule_text = schedule_text.strip()
    if not schedule_text:
        raise ValueError("schedule must be a non-empty string.")

    if schedule_text.startswith("at "):
        time_text = schedule_text.removeprefix("at ").strip()
        if not re.fullmatch(r"\d{2}:\d{2}", time_text):
            raise ValueError("at schedule must use HH:MM.")
        hour, minute = [int(part) for part in time_text.split(":")]
        if hour > 23 or minute > 59:
            raise ValueError("at schedule time must be between 00:00 and 23:59.")
        return schedule_text

    if schedule_text.startswith("every "):
        parts = schedule_text.split()
        if len(parts) != 3:
            raise ValueError("every schedule must look like: every 30 minutes.")
        try:
            count = int(parts[1])
        except ValueError:
            raise ValueError("every schedule interval must be a number.") from None
        if count < 1:
            raise ValueError("every schedule interval must be positive.")
        if parts[2] not in {"minute", "minutes", "hour", "hours", "day", "days"}:
            raise ValueError("every schedule unit must be minutes, hours, or days.")
        return schedule_text

    if len(schedule_text.split()) == 5:
        cron_fields = schedule_text.split()
        ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]
        for expression, (minimum, maximum) in zip(cron_fields, ranges):
            for part in expression.split(","):
                if part == "*":
                    continue
                if part.startswith("*/"):
                    if not part[2:].isdigit() or int(part[2:]) < 1:
                        raise ValueError("cron step values must be positive integers.")
                    continue
                if not part.isdigit():
                    raise ValueError("cron fields support only *, */N, numbers, and commas.")
                value = int(part)
                if value < minimum or value > maximum:
                    raise ValueError("cron field value is out of range.")
        return schedule_text

    raise ValueError("schedule must be 'at HH:MM', 'every N minutes', or five-field cron.")


def slugify_cron_job_id(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "job"


def next_cron_job_id(name, jobs):
    existing = {job["id"] for job in jobs}
    base = slugify_cron_job_id(name)
    if base not in existing:
        return base

    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


def add_cron_job(tool_input, tool_context=None):
    jobs = load_cron_jobs()
    missing = [
        field
        for field in ["name", "schedule", "message", "channel"]
        if not str(tool_input.get(field, "")).strip()
    ]
    if missing:
        return f"Cron job error: missing fields: {', '.join(missing)}."

    explicit_id = str(tool_input.get("id", "")).strip()
    existing = {job["id"] for job in jobs}
    if explicit_id and explicit_id in existing:
        return f"Cron job error: id already exists: {explicit_id}"

    name = str(tool_input["name"]).strip()
    try:
        schedule_text = validate_cron_schedule(str(tool_input["schedule"]))
    except ValueError as exc:
        return f"Cron job error: {exc}"

    chat_id = tool_input.get("chat_id")
    channel = str(tool_input["channel"]).strip()
    if (
        not chat_id
        and channel == "telegram"
        and tool_context
        and tool_context.get("notify_channel") == "telegram"
    ):
        chat_id = tool_context.get("notify_chat_id")

    job = {
        "id": explicit_id or next_cron_job_id(name, jobs),
        "name": name,
        "schedule": schedule_text,
        "message": str(tool_input["message"]).strip(),
        "channel": channel,
        "chat_id": chat_id,
        "enabled": True,
        "next_run": None,
        "last_run": None,
    }
    jobs.append(job)
    normalized = save_cron_jobs(jobs)
    return f"Cron job added:\n{format_cron_job_summary(normalized[-1])}"


def remove_cron_job(job_id):
    jobs = load_cron_jobs()
    remaining = [job for job in jobs if job["id"] != job_id]
    if len(remaining) == len(jobs):
        return f"Cron job not found: {job_id}"

    save_cron_jobs(remaining)
    return f"Cron job removed: {job_id}"


def run_cron_tool(tool_input, tool_context=None):
    action = str(tool_input.get("action", "")).strip().lower()
    try:
        if action == "list":
            return list_cron_jobs()
        if action == "add":
            return add_cron_job(tool_input, tool_context)
        if action == "remove":
            job_id = str(tool_input.get("id", "")).strip()
            if not job_id:
                return "Cron job error: missing field: id."
            return remove_cron_job(job_id)
    except json.JSONDecodeError as exc:
        return f"Cron job file error: jobs.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
    except ValueError as exc:
        return f"Cron job file error: {exc}"

    return "Cron job error: action must be add, list, or remove."


def deliver_cron_result(job, response_text):
    channel = job["channel"]
    if channel != "telegram":
        return

    chat_id = job["chat_id"] or telegram_gateway_default_chat_id
    if not chat_id:
        raise ValueError("telegram cron job is missing chat_id")

    message = f"[Cron:{job['name']}]\n{response_text}"
    send_telegram_gateway_text(chat_id, message)


def deliver_heartbeat_result(response_text):
    if not telegram_gateway_default_chat_id:
        raise ValueError("telegram heartbeat delivery is missing chat_id")

    send_telegram_gateway_text(
        telegram_gateway_default_chat_id, f"[Heartbeat]\n{response_text}"
    )


BACKGROUND_TASK_FIELDS = [
    "id",
    "title",
    "prompt",
    "status",
    "session_key",
    "created_at",
    "started_at",
    "completed_at",
    "result",
    "error",
    "notify_channel",
    "notify_chat_id",
    "cancel_requested",
]
BACKGROUND_TASK_STATUSES = {"running", "succeeded", "failed", "canceled"}
background_tasks_lock = threading.Lock()
background_task_notification_contexts = {}
background_task_notification_lock = threading.Lock()


def background_now_text():
    return datetime.now(ZoneInfo(LOCAL_TIMEZONE)).isoformat()


def normalize_background_task(record, index):
    if not isinstance(record, dict):
        raise ValueError(f"Background task #{index} must be an object.")

    normalized = {}
    for field in ["id", "title", "prompt", "session_key", "created_at"]:
        value = record.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"Background task #{index} field '{field}' must be a non-empty string."
            )
        normalized[field] = value.strip()

    status = record.get("status")
    if status not in BACKGROUND_TASK_STATUSES:
        raise ValueError(f"Background task #{index} has invalid status.")
    normalized["status"] = status

    for field in [
        "started_at",
        "completed_at",
        "result",
        "error",
        "notify_channel",
        "notify_chat_id",
    ]:
        value = record.get(field)
        if value is None:
            normalized[field] = None
        elif isinstance(value, str):
            normalized[field] = value
        else:
            raise ValueError(
                f"Background task #{index} field '{field}' must be a string or null."
            )

    normalized["cancel_requested"] = bool(record.get("cancel_requested", False))

    return {field: normalized[field] for field in BACKGROUND_TASK_FIELDS}


def load_background_tasks_unlocked():
    ensure_workspace()
    if not os.path.exists(BACKGROUND_TASKS_FILE):
        return []

    with open(BACKGROUND_TASKS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("tasks.json must contain a JSON list.")

    return [
        normalize_background_task(record, index)
        for index, record in enumerate(data, 1)
    ]


def save_background_tasks_unlocked(tasks):
    ensure_workspace()
    normalized = [
        normalize_background_task(record, index)
        for index, record in enumerate(tasks, 1)
    ]
    with open(BACKGROUND_TASKS_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return normalized


def load_background_tasks():
    with background_tasks_lock:
        return load_background_tasks_unlocked()


def save_background_tasks(tasks):
    with background_tasks_lock:
        return save_background_tasks_unlocked(tasks)


def next_background_task_id(tasks):
    existing = {task["id"] for task in tasks}
    timestamp = datetime.now(ZoneInfo(LOCAL_TIMEZONE)).strftime("%Y%m%d%H%M%S")
    base = f"bg-{timestamp}"
    if base not in existing:
        return base

    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


def update_background_task(task_id, **updates):
    with background_tasks_lock:
        tasks = load_background_tasks_unlocked()
        for task in tasks:
            if task["id"] == task_id:
                task.update(updates)
                save_background_tasks_unlocked(tasks)
                return task
    return None


def get_background_task(task_id):
    with background_tasks_lock:
        tasks = load_background_tasks_unlocked()
        for task in tasks:
            if task["id"] == task_id:
                return task
    return None


def restricted_background_tools():
    return [
        tool
        for tool in TOOLS
        if tool["name"] not in {"cron", "background_task"}
    ]


def register_background_notification(task_id, tool_context):
    if not tool_context:
        return
    if tool_context.get("notify_channel") != "telegram":
        return

    chat_id = tool_context.get("notify_chat_id")
    bot = tool_context.get("telegram_bot")
    loop = tool_context.get("telegram_loop")
    if not chat_id or bot is None or loop is None:
        return

    with background_task_notification_lock:
        background_task_notification_contexts[task_id] = {
            "chat_id": chat_id,
            "bot": bot,
            "loop": loop,
        }


def format_background_task_notification(task):
    if task["status"] == "succeeded":
        body = task["result"] or "(no result)"
        return f"Background task completed: {task['id']}\n\n{body}"
    if task["status"] == "failed":
        body = task["error"] or "(no error detail)"
        return f"Background task failed: {task['id']}\n\n{body}"
    if task["status"] == "canceled":
        body = task["error"] or "Canceled by user."
        return f"Background task canceled: {task['id']}\n\n{body}"
    return f"Background task updated: {task['id']} | {task['status']}"


def notify_background_task(task):
    if task.get("notify_channel") != "telegram" or not task.get("notify_chat_id"):
        return

    with background_task_notification_lock:
        context = background_task_notification_contexts.pop(task["id"], None)
    if context is None:
        return

    message = format_background_task_notification(task)
    future = asyncio.run_coroutine_threadsafe(
        send_long_telegram_text(context["bot"], context["chat_id"], message),
        context["loop"],
    )
    try:
        future.result(timeout=TELEGRAM_SEND_RETRIES * 5)
    except Exception as exc:
        print(f"Background task notification failed for {task['id']}: {exc}")


def run_background_task(task_id):
    task = update_background_task(task_id, status="running", started_at=background_now_text())
    if task is None:
        return
    if task["cancel_requested"] or task["status"] == "canceled":
        canceled = update_background_task(
            task_id,
            status="canceled",
            completed_at=background_now_text(),
            error="Canceled by user.",
        )
        if canceled is not None:
            notify_background_task(canceled)
        return

    try:
        result = run_agent(
            task["session_key"],
            task["prompt"],
            AGENTS["main"],
            tools=restricted_background_tools(),
        )
        latest = get_background_task(task_id)
        if latest is not None and (
            latest["cancel_requested"] or latest["status"] == "canceled"
        ):
            canceled = update_background_task(
                task_id,
                status="canceled",
                completed_at=latest["completed_at"] or background_now_text(),
                error=latest["error"] or "Canceled by user.",
            )
            if canceled is not None:
                notify_background_task(canceled)
            return

        completed = update_background_task(
            task_id,
            status="succeeded",
            completed_at=background_now_text(),
            result=result,
            error=None,
        )
        if completed is not None:
            notify_background_task(completed)
    except Exception as exc:
        latest = get_background_task(task_id)
        if latest is not None and (
            latest["cancel_requested"] or latest["status"] == "canceled"
        ):
            canceled = update_background_task(
                task_id,
                status="canceled",
                completed_at=latest["completed_at"] or background_now_text(),
                error=latest["error"] or "Canceled by user.",
            )
            if canceled is not None:
                notify_background_task(canceled)
            return

        failed = update_background_task(
            task_id,
            status="failed",
            completed_at=background_now_text(),
            error=str(exc),
        )
        if failed is not None:
            notify_background_task(failed)


def start_background_task(tool_input, tool_context=None):
    prompt = str(tool_input.get("prompt", "")).strip()
    if not prompt:
        return "Background task error: missing field: prompt."

    title = str(tool_input.get("title") or prompt[:80]).strip()
    with background_tasks_lock:
        tasks = load_background_tasks_unlocked()
        task_id = next_background_task_id(tasks)
        task = {
            "id": task_id,
            "title": title,
            "prompt": prompt,
            "status": "running",
            "session_key": f"background:{task_id}",
            "created_at": background_now_text(),
            "started_at": None,
            "completed_at": None,
            "result": None,
            "error": None,
            "notify_channel": None,
            "notify_chat_id": None,
            "cancel_requested": False,
        }
        if tool_context and tool_context.get("notify_channel") == "telegram":
            chat_id = str(tool_context.get("notify_chat_id") or "").strip()
            if chat_id:
                task["notify_channel"] = "telegram"
                task["notify_chat_id"] = chat_id
        tasks.append(task)
        save_background_tasks_unlocked(tasks)

    register_background_notification(task_id, tool_context)
    threading.Thread(target=run_background_task, args=(task_id,), daemon=True).start()
    return f"Background task started: {task_id}"


def format_background_task_summary(task):
    completed = task["completed_at"] or "not completed"
    return f"{task['id']} | {task['status']} | completed: {completed} | {task['title']}"


def list_background_tasks():
    try:
        tasks = load_background_tasks()
    except json.JSONDecodeError as exc:
        return f"Background task file error: tasks.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
    except ValueError as exc:
        return f"Background task file error: {exc}"

    if not tasks:
        return "No background tasks found."

    return "\n".join(format_background_task_summary(task) for task in tasks)


def read_background_task(task_id):
    try:
        tasks = load_background_tasks()
    except json.JSONDecodeError as exc:
        return f"Background task file error: tasks.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
    except ValueError as exc:
        return f"Background task file error: {exc}"

    for task in tasks:
        if task["id"] != task_id:
            continue
        lines = [
            f"Background task: {task['id']}",
            f"Title: {task['title']}",
            f"Status: {task['status']}",
            f"Session: {task['session_key']}",
            f"Created: {task['created_at']}",
            f"Started: {task['started_at'] or 'not started'}",
            f"Completed: {task['completed_at'] or 'not completed'}",
        ]
        if task["result"]:
            lines.append(f"Result:\n{task['result']}")
        if task["error"]:
            lines.append(f"Error:\n{task['error']}")
        if task["cancel_requested"]:
            lines.append("Cancellation: requested")
        return "\n".join(lines)

    return f"Background task not found: {task_id}"


def cancel_background_task(task_id):
    try:
        tasks = load_background_tasks()
    except json.JSONDecodeError as exc:
        return f"Background task file error: tasks.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
    except ValueError as exc:
        return f"Background task file error: {exc}"

    for task in tasks:
        if task["id"] != task_id:
            continue
        if task["status"] in {"succeeded", "failed", "canceled"}:
            return f"Background task is already {task['status']}: {task_id}"
        canceled = update_background_task(
            task_id,
            status="canceled",
            completed_at=background_now_text(),
            error="Canceled by user.",
            cancel_requested=True,
        )
        if canceled is not None:
            return f"Background task canceled: {task_id}"
        return f"Background task not found: {task_id}"

    return f"Background task not found: {task_id}"


def run_background_task_tool(tool_input, tool_context=None):
    action = str(tool_input.get("action", "")).strip().lower()
    if action == "start":
        return start_background_task(tool_input, tool_context)
    if action == "list":
        return list_background_tasks()
    if action == "read":
        task_id = str(tool_input.get("id", "")).strip()
        if not task_id:
            return "Background task error: missing field: id."
        return read_background_task(task_id)
    if action == "cancel":
        task_id = str(tool_input.get("id", "")).strip()
        if not task_id:
            return "Background task error: missing field: id."
        return cancel_background_task(task_id)
    return "Background task error: action must be start, list, read, or cancel."


cron_service_lock = threading.Lock()


def cron_now():
    return datetime.now(ZoneInfo(LOCAL_TIMEZONE)).replace(second=0, microsecond=0)


def format_cron_datetime(value):
    return value.isoformat()


def parse_cron_datetime(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(LOCAL_TIMEZONE))
    return parsed


def compute_at_next_run(schedule_text, now):
    time_text = schedule_text.removeprefix("at ").strip()
    hour, minute = [int(part) for part in time_text.split(":")]
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def compute_every_delta(schedule_text):
    _, count_text, unit = schedule_text.split()
    count = int(count_text)
    if unit in {"minute", "minutes"}:
        return timedelta(minutes=count)
    if unit in {"hour", "hours"}:
        return timedelta(hours=count)
    return timedelta(days=count)


def compute_every_next_run(job, now):
    delta = compute_every_delta(job["schedule"])
    base = parse_cron_datetime(job["last_run"]) or now
    candidate = base + delta
    while candidate <= now:
        candidate += delta
    return candidate


def cron_field_matches(value, expression, minimum, maximum):
    if expression == "*":
        return True

    for part in expression.split(","):
        if part.startswith("*/"):
            step = int(part[2:])
            if step < 1:
                return False
            if (value - minimum) % step == 0:
                return True
            continue

        expected = int(part)
        if expected < minimum or expected > maximum:
            return False
        if value == expected:
            return True

    return False


def cron_expression_matches(candidate, schedule_text):
    minute, hour, day, month, weekday = schedule_text.split()
    return (
        cron_field_matches(candidate.minute, minute, 0, 59)
        and cron_field_matches(candidate.hour, hour, 0, 23)
        and cron_field_matches(candidate.day, day, 1, 31)
        and cron_field_matches(candidate.month, month, 1, 12)
        and cron_field_matches(candidate.weekday(), weekday, 0, 6)
    )


def compute_cron_expression_next_run(schedule_text, now):
    candidate = now + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        if cron_expression_matches(candidate, schedule_text):
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError("cron expression did not match within one year.")


def compute_cron_next_run(job, now=None):
    now = now or cron_now()
    schedule_text = validate_cron_schedule(job["schedule"])
    if schedule_text.startswith("at "):
        return compute_at_next_run(schedule_text, now)
    if schedule_text.startswith("every "):
        return compute_every_next_run(job, now)
    return compute_cron_expression_next_run(schedule_text, now)


def run_due_cron_jobs(now=None):
    now = now or cron_now()
    if not cron_service_lock.acquire(blocking=False):
        return "Cron service skipped: already running."

    try:
        try:
            jobs = load_cron_jobs()
        except json.JSONDecodeError as exc:
            return f"Cron job file error: jobs.json is invalid JSON at line {exc.lineno}, column {exc.colno}."
        except ValueError as exc:
            return f"Cron job file error: {exc}"

        changed = False
        for job in jobs:
            if not job["enabled"]:
                continue

            attempted = False
            try:
                next_run = parse_cron_datetime(job["next_run"])
                if next_run is None:
                    job["next_run"] = format_cron_datetime(compute_cron_next_run(job, now))
                    job["last_error"] = None
                    changed = True
                    continue

                if next_run > now:
                    continue

                upcoming_run = compute_cron_next_run(job, now)
                attempted = True
                response_text = run_agent(f"cron:{job['id']}", job["message"], AGENTS["main"])
                print(f"\n⏰ Cron job {job['id']}")
                print(f"🤖 {response_text}\n")
                deliver_cron_result(job, response_text)
                job["last_run"] = format_cron_datetime(now)
                job["next_run"] = format_cron_datetime(upcoming_run)
                job["last_error"] = None
                changed = True
            except Exception as exc:
                job["last_error"] = str(exc)
                if attempted:
                    job["last_run"] = format_cron_datetime(now)
                try:
                    job["next_run"] = format_cron_datetime(compute_cron_next_run(job, now))
                except Exception:
                    pass
                changed = True

        if changed:
            save_cron_jobs(jobs)
        return "Cron service scan complete."
    finally:
        cron_service_lock.release()


def get_heartbeat_path():
    return os.path.join(WORKSPACE, "HEARTBEAT.md")


def normalize_heartbeat_content(content):
    return content.strip().replace("\r\n", "\n")


def is_heartbeat_template(content):
    return normalize_heartbeat_content(content) == normalize_heartbeat_content(
        HEARTBEAT_TEMPLATE
    )


def ensure_heartbeat_template():
    path = get_heartbeat_path()
    if os.path.exists(path):
        return
    with open(path, "w", encoding="utf-8") as f:
        f.write(HEARTBEAT_TEMPLATE)


def ensure_heartbeat_config():
    if os.path.exists(HEARTBEAT_CONFIG_FILE):
        return
    save_heartbeat_config(DEFAULT_HEARTBEAT_CONFIG)


def normalize_heartbeat_config(config):
    if not isinstance(config, dict):
        raise ValueError("heartbeat.json must contain an object.")

    interval_seconds = config.get("interval_seconds")
    if interval_seconds is None:
        interval_minutes = config.get("interval_minutes")
        if not isinstance(interval_minutes, int) or interval_minutes < 1:
            raise ValueError(
                "heartbeat interval_seconds must be a positive integer."
            )
        interval_seconds = interval_minutes * 60

    if not isinstance(interval_seconds, int) or interval_seconds < 1:
        raise ValueError("heartbeat interval_seconds must be a positive integer.")

    return {"interval_seconds": interval_seconds}


def load_heartbeat_config():
    ensure_heartbeat_config()
    with open(HEARTBEAT_CONFIG_FILE, "r", encoding="utf-8") as f:
        return normalize_heartbeat_config(json.load(f))


def save_heartbeat_config(config):
    normalized = normalize_heartbeat_config(config)
    os.makedirs(WORKSPACE, exist_ok=True)
    with open(HEARTBEAT_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return normalized


def format_heartbeat_schedule(config):
    interval_seconds = config["interval_seconds"]
    if interval_seconds % 60 == 0:
        interval_minutes = interval_seconds // 60
        unit = "minute" if interval_minutes == 1 else "minutes"
        return f"every {interval_minutes} {unit}"

    unit = "second" if interval_seconds == 1 else "seconds"
    return f"every {interval_seconds} {unit}"


def parse_heartbeat_interval_token(token):
    value = token.strip().lower()
    unit = "minutes"
    number_text = value
    if value.endswith("s"):
        number_text = value[:-1]
        unit = "seconds"
    elif value.endswith("m"):
        number_text = value[:-1]

    try:
        interval = int(number_text)
    except ValueError:
        raise ValueError(
            "Heartbeat interval must be structured, such as 10s, 5m, or 30."
        ) from None

    if interval < 1:
        raise ValueError("Heartbeat interval must be positive.")

    if unit == "minutes":
        interval *= 60
    return interval


def parse_heartbeat_config_input(text):
    parts = text.strip().split(maxsplit=1)
    if len(parts) < 2:
        raise ValueError(HEARTBEAT_SET_USAGE_TEXT)

    config = normalize_heartbeat_config(
        {"interval_seconds": parse_heartbeat_interval_token(parts[0])}
    )
    return config, parts[1].strip()


def write_heartbeat_task(task_text):
    ensure_workspace()
    with open(get_heartbeat_path(), "w", encoding="utf-8") as f:
        f.write(task_text.strip() + "\n")


def configure_heartbeat(schedule_and_task):
    config, task_text = parse_heartbeat_config_input(schedule_and_task)
    if not task_text:
        raise ValueError("Heartbeat task cannot be empty.")

    save_heartbeat_config(config)
    write_heartbeat_task(task_text)
    configure_heartbeat_schedule()
    return (
        f"Heartbeat configured\n"
        f"Schedule: {format_heartbeat_schedule(config)}\n"
        f"Task length: {len(task_text)} characters"
    )


def clear_heartbeat():
    ensure_workspace()
    with open(get_heartbeat_path(), "w", encoding="utf-8") as f:
        f.write(HEARTBEAT_TEMPLATE)
    configure_heartbeat_schedule()
    return "Heartbeat disabled."


def load_heartbeat_task():
    ensure_workspace()
    path = get_heartbeat_path()
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        task = f.read().strip()
    if is_heartbeat_template(task):
        return None
    return task or None


def build_heartbeat_status_text():
    ensure_workspace()
    path = get_heartbeat_path()
    try:
        config = load_heartbeat_config()
        schedule_text = format_heartbeat_schedule(config)
    except (json.JSONDecodeError, ValueError) as exc:
        schedule_text = f"invalid ({exc})"

    if not os.path.exists(path):
        return f"Heartbeat: disabled\nFile: {path}\nSchedule: {schedule_text}\nReason: file does not exist\nNext: /heartbeat_set 30 <task>"

    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    task = content.strip()
    if not task:
        return f"Heartbeat: disabled\nFile: {path}\nSchedule: {schedule_text}\nReason: file is empty\nNext: /heartbeat_set 30 <task>"

    if is_heartbeat_template(task):
        return f"Heartbeat: disabled\nFile: {path}\nSchedule: {schedule_text}\nReason: default template\nNext: /heartbeat_set 30 <task>"

    return (
        f"Heartbeat: enabled\nFile: {path}\nSchedule: {schedule_text}\n"
        f"Task length: {len(task)} characters\nManual test: /trigger"
    )


def run_heartbeat_task(
    progress_callback=None,
    approval_callback=None,
    tool_context=None,
):
    task = load_heartbeat_task()
    if task is None:
        return None
    return run_agent(
        HEARTBEAT_SESSION_KEY,
        task,
        AGENTS["main"],
        progress_callback,
        approval_callback,
        tool_context=tool_context,
    )


def configure_heartbeat_schedule():
    schedule.clear(HEARTBEAT_SCHEDULE_TAG)

    if load_heartbeat_task() is None:
        return

    try:
        config = load_heartbeat_config()
    except (json.JSONDecodeError, ValueError):
        return

    schedule.every(config["interval_seconds"]).seconds.do(heartbeat_tick).tag(
        HEARTBEAT_SCHEDULE_TAG
    )


def heartbeat_tick():
    response_text = run_heartbeat_task()
    if response_text is None:
        return

    print("\n⏰ Heartbeat")
    print(f"🤖 {response_text}\n")
    if telegram_gateway_default_chat_id:
        try:
            deliver_heartbeat_result(response_text)
        except Exception as exc:
            print(f"Heartbeat delivery error: {exc}")


def setup_heartbeats():
    """Configure recurring agent tasks."""
    global heartbeats_started

    configure_heartbeat_schedule()

    with heartbeats_lock:
        if heartbeats_started:
            return
        heartbeats_started = True

    # Run the scheduler in a background thread
    def scheduler_loop():
        while True:
            schedule.run_pending()
            run_due_cron_jobs()
            time.sleep(1)

    threading.Thread(target=scheduler_loop, daemon=True).start()


def run_gateway_turn(
    channel_name,
    peer_id,
    original_text,
    progress_callback=None,
    approval_callback=None,
    tool_context=None,
):
    agent_id, message_text = resolve_agent(original_text)
    agent = AGENTS[agent_id]
    if agent_id == "main":
        session_key = gateway_main_sessions.get(
            peer_id, default_main_session_key(peer_id)
        )
    else:
        session_key = f"{agent['session_prefix']}:{peer_id}"

    response_text = run_agent(
        session_key,
        message_text,
        agent,
        progress_callback,
        approval_callback,
        tool_context=tool_context,
    )
    append_conversation_archive(
        f"gateway:{channel_name}",
        session_key,
        original_text,
        agent["name"],
        response_text,
    )
    return agent, session_key, response_text


async def handle_message(update: Update, context) -> None:
    if not is_owner(update) or not update.message or not update.message.text:
        return

    peer_id = str(update.effective_user.id)
    original_text = update.message.text

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )
    loop = asyncio.get_running_loop()

    def progress_callback(progress_text):
        asyncio.run_coroutine_threadsafe(
            reply_text_with_retries(update.message, progress_text), loop
        )

    def approval_callback(command):
        return request_telegram_command_approval(update.message, loop, command)

    tool_context = build_telegram_tool_context(update.effective_chat.id, context.bot, loop)

    turn_result = await loop.run_in_executor(
        None,
        lambda: run_gateway_turn(
            "telegram",
            peer_id,
            original_text,
            progress_callback,
            approval_callback,
            tool_context=tool_context,
        ),
    )
    agent, session_key, response_text = turn_result
    await reply_long_text(update.message, f"[{agent['name']}] {response_text}")


async def handle_start(update: Update, context) -> None:
    if not is_owner(update):
        return

    await reply_text_with_retries(
        update.message,
        "Pebble is awake.\n\nUse /help to see available commands.",
    )


async def handle_help(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_long_text(update.message, build_gateway_help_text())


async def handle_approval_decision(update: Update, decision) -> None:
    if not is_owner(update) or update.message is None or update.effective_chat is None:
        return

    parts = update.message.text.split(maxsplit=1)
    approval_id = parts[1] if len(parts) > 1 else None

    approval = resolve_pending_command_approval(
        approval_id, decision, update.effective_chat.id
    )
    if approval is None:
        await reply_text_with_retries(update.message, "Approval request not found.")
        return

    await reply_text_with_retries(
        update.message, f"Command approval {decision}: {approval['id']}"
    )


async def handle_approve(update: Update, context) -> None:
    await handle_approval_decision(update, "approved")


async def handle_deny(update: Update, context) -> None:
    await handle_approval_decision(update, "denied")


async def handle_memory(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    query = update.message.text.split(maxsplit=1)
    if len(query) == 1:
        await reply_text_with_retries(update.message, "Usage: /memory <query>")
        return

    await reply_long_text(update.message, search_memory(query[1]))


async def handle_sessions(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_long_text(update.message, list_sessions())


async def handle_conversations(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_long_text(update.message, list_conversations())


async def handle_resume(update: Update, context) -> None:
    if not is_owner(update) or update.effective_user is None or update.message is None:
        return

    parts = update.message.text.split(maxsplit=1)
    if len(parts) == 1:
        await reply_text_with_retries(update.message, "Usage: /resume <id>")
        return

    entry = find_conversation_entry(parts[1])
    if entry is None:
        await reply_text_with_retries(update.message, "Conversation not found.")
        return

    gateway_main_sessions[str(update.effective_user.id)] = entry["session_key"]
    await reply_text_with_retries(update.message, build_resume_confirmation(entry))


async def handle_skills(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_long_text(update.message, list_skills())


async def handle_skill(update: Update, context) -> None:
    if not is_owner(update) or update.effective_user is None or update.message is None:
        return

    parts = update.message.text.split(maxsplit=2)
    if len(parts) == 1:
        await reply_text_with_retries(update.message, "Usage: /skill <name> [text]")
        return

    skill_name = parts[1]
    user_text = parts[2] if len(parts) > 2 else ""
    loop = asyncio.get_running_loop()

    def progress_callback(progress_text):
        asyncio.run_coroutine_threadsafe(
            reply_text_with_retries(update.message, progress_text), loop
        )

    def approval_callback(command):
        return request_telegram_command_approval(update.message, loop, command)

    result = await loop.run_in_executor(
        None,
        lambda: run_skill(
            skill_name,
            user_text,
            str(update.effective_user.id),
            progress_callback,
            approval_callback,
        ),
    )
    if result is None:
        await reply_text_with_retries(update.message, "Skill not found.")
        return

    skill, session_key, response_text = result
    append_conversation_archive(
        "gateway:telegram",
        session_key,
        update.message.text,
        skill["name"],
        response_text,
    )
    await reply_long_text(update.message, response_text)


async def handle_heartbeat(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_long_text(update.message, build_heartbeat_status_text())


async def handle_heartbeat_set(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    remember_telegram_gateway_context(update.effective_chat.id, asyncio.get_running_loop())
    parts = update.message.text.split(maxsplit=1)
    if len(parts) == 1:
        await reply_text_with_retries(update.message, HEARTBEAT_SET_USAGE_TEXT)
        return

    try:
        result = configure_heartbeat(parts[1])
    except ValueError as exc:
        await reply_text_with_retries(update.message, f"Heartbeat config error: {exc}")
        return

    await reply_text_with_retries(update.message, result)


async def handle_heartbeat_clear(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    await reply_text_with_retries(update.message, clear_heartbeat())


async def handle_trigger(update: Update, context) -> None:
    if not is_owner(update) or update.message is None:
        return

    loop = asyncio.get_running_loop()

    def progress_callback(progress_text):
        asyncio.run_coroutine_threadsafe(
            reply_text_with_retries(update.message, progress_text), loop
        )

    def approval_callback(command):
        return request_telegram_command_approval(update.message, loop, command)

    tool_context = build_telegram_tool_context(update.effective_chat.id, context.bot, loop)
    response_text = await loop.run_in_executor(
        None,
        lambda: run_heartbeat_task(
            progress_callback,
            approval_callback,
            tool_context=tool_context,
        ),
    )
    if response_text is None:
        await reply_text_with_retries(
            update.message, "Heartbeat skipped: heartbeat is not configured."
        )
    else:
        await reply_long_text(update.message, f"[Pebble] {response_text}")


async def handle_new(update: Update, context) -> None:
    if not is_owner(update) or update.effective_user is None or update.message is None:
        return

    user_id = str(update.effective_user.id)
    gateway_main_sessions[user_id] = new_main_session_key(user_id)
    await reply_text_with_retries(update.message, "Started a new session.")


async def handle_clear(update: Update, context) -> None:
    if not is_owner(update) or update.effective_user is None or update.message is None:
        return

    user_id = str(update.effective_user.id)
    session_key = gateway_main_sessions.get(user_id, default_main_session_key(user_id))
    clear_session(session_key)
    await reply_text_with_retries(update.message, "Session cleared. Starting fresh!")


async def handle_error(update, context) -> None:
    print(f"Telegram error: {context.error}")


def run_cli():
    ensure_workspace()

    setup_heartbeats()

    session_key = "agent:main:repl"

    print("Pebble")
    print(f"  Agents: {', '.join(a['name'] for a in AGENTS.values())}")
    print(f"  Workspace: {WORKSPACE}")
    print(
        "  Commands: /help, /sessions, /conversations, /resume <id>, /new, "
        "/clear, /heartbeat, /heartbeat_set, /heartbeat_clear, /trigger, "
        "/skills, /skill <name> [text], /quit, "
        "/memory <query>, /research <query>"
    )

    while True:
        try:
            user_input = input("You: ").strip()
        except EOFError, KeyboardInterrupt:
            print("\nGoodbye!")
            return

        if not user_input:
            continue
        if user_input.lower() == "/help":
            print(build_cli_help_text())
            continue
        if user_input.lower() == "/memory":
            print("Usage: /memory <query>")
            continue
        if user_input.lower().startswith("/memory "):
            print(search_memory(user_input.split(maxsplit=1)[1]))
            continue
        if user_input.lower() == "/sessions":
            print(list_sessions())
            continue
        if user_input.lower() == "/conversations":
            print(list_conversations())
            continue
        if user_input.lower() == "/resume":
            print("Usage: /resume <id>")
            continue
        if user_input.lower().startswith("/resume "):
            conversation_id = user_input.split(maxsplit=1)[1]
            entry = find_conversation_entry(conversation_id)
            if entry is None:
                print("Conversation not found.")
                continue

            session_key = entry["session_key"]
            print(build_resume_confirmation(entry))
            continue
        if user_input.lower() == "/skills":
            print(list_skills())
            continue
        if user_input.lower() == "/skill":
            print("Usage: /skill <name> [text]")
            continue
        if user_input.lower().startswith("/skill "):
            parts = user_input.split(maxsplit=2)
            skill_name = parts[1]
            skill_input = parts[2] if len(parts) > 2 else ""
            result = run_skill(skill_name, skill_input, "repl")
            if result is None:
                print("Skill not found.")
                continue

            skill, skill_session_key, response_text = result
            append_conversation_archive(
                "cli", skill_session_key, user_input, skill["name"], response_text
            )
            print(f"🤖 {response_text}")
            continue
        if user_input.lower() == "/heartbeat":
            print(build_heartbeat_status_text())
            continue
        if user_input.lower() == "/heartbeat_set":
            print(HEARTBEAT_SET_USAGE_TEXT)
            continue
        if user_input.lower().startswith("/heartbeat_set "):
            try:
                print(configure_heartbeat(user_input.split(maxsplit=1)[1]))
            except ValueError as exc:
                print(f"Heartbeat config error: {exc}")
            continue
        if user_input.lower() == "/heartbeat_clear":
            print(clear_heartbeat())
            continue
        if user_input.lower() == "/trigger":
            response_text = run_heartbeat_task()
            if response_text is None:
                print("Heartbeat skipped: heartbeat is not configured.")
            else:
                print(f"🤖 [Pebble] {response_text}")
            continue
        if user_input.lower() in ["/quit", "/exit", "/q"]:
            print("Goodbye!")
            return
        if user_input.lower() == "/new":
            session_key = new_main_session_key("repl")
            print("  Started a new session.")
            continue
        if user_input.lower() == "/clear":
            clear_session(session_key)
            print("  Session cleared. Starting fresh!")
            continue

        agent_id, message_text = resolve_agent(user_input)
        agent = AGENTS[agent_id]
        sk = session_key if agent_id == "main" else f"{agent['session_prefix']}:repl"

        response_text = run_agent(sk, message_text, agent)
        append_conversation_archive("cli", sk, user_input, agent["name"], response_text)
        print(f"🤖 [{agent['name']}] {response_text}")


def run_gateway():
    global telegram_gateway_bot

    ensure_workspace()
    app = (
        Application.builder()
        .token(os.environ["TELEGRAM_BOT_TOKEN"])
        .concurrent_updates(True)
        .build()
    )
    telegram_gateway_bot = app.bot
    setup_heartbeats()
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler("help", handle_help))
    app.add_handler(CommandHandler("approve", handle_approve))
    app.add_handler(CommandHandler("deny", handle_deny))
    app.add_handler(CommandHandler("memory", handle_memory))
    app.add_handler(CommandHandler("research", handle_message))
    app.add_handler(CommandHandler("sessions", handle_sessions))
    app.add_handler(CommandHandler("conversations", handle_conversations))
    app.add_handler(CommandHandler("resume", handle_resume))
    app.add_handler(CommandHandler("skills", handle_skills))
    app.add_handler(CommandHandler("skill", handle_skill))
    app.add_handler(CommandHandler("heartbeat", handle_heartbeat))
    app.add_handler(CommandHandler("heartbeat_set", handle_heartbeat_set))
    app.add_handler(CommandHandler("heartbeat_clear", handle_heartbeat_clear))
    app.add_handler(CommandHandler("trigger", handle_trigger))
    app.add_handler(CommandHandler("new", handle_new))
    app.add_handler(CommandHandler("clear", handle_clear))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(handle_error)
    app.run_polling()


def print_usage():
    print("Usage: python main.py [cli|gateway]")


def main():
    argv = sys.argv[1:]
    if len(argv) != 1 or argv[0] not in {"cli", "gateway"}:
        print_usage()
        return 1

    if argv[0] == "cli":
        run_cli()
    else:
        run_gateway()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
