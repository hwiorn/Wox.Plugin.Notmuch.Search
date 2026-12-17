import html
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from email import message_from_string
from email.header import decode_header
from html.parser import HTMLParser
from typing import Any

from wox_plugin import (
    ActionContext,
    Context,
    Plugin,
    PluginInitParams,
    PublicAPI,
    Query,
    Result,
    ResultAction,
    WoxImage,
    WoxImageType,
    WoxPreview,
    WoxPreviewType,
)


NOISY_NOTMUCH_TAGS = frozenset(
    {
        "attachment",
        "signed",
        "encrypted",
        "passed",
        "replied",
        "inbox",
        "sent",
        "unread",
        "new",
        "draft",
        "deleted",
        "killed",
        "muted",
        "flagged",
        "list",
        "archive",
    }
)


class _HTMLToTextParser(HTMLParser):
    """Lightweight HTML-to-plain-text converter that drops style/script/head noise."""

    _SKIP_TAGS = frozenset({"style", "script", "head", "title", "noscript", "svg", "meta", "link"})
    _BLOCK_TAGS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "hr", "section", "article"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in raw.splitlines()]
        collapsed = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


class NotmuchSearchPlugin(Plugin):
    api: PublicAPI
    profiles: list[dict[str, str]]
    max_lines: int
    notmuch_cmd: str | None
    wkhtmltopdf_cmd: str | None

    async def init(self, ctx: Context, init_params: PluginInitParams) -> None:
        self.api = init_params.api

        # Initialize all attributes with default values first
        self.profiles = []
        self.notmuch_cmd = None
        self.wkhtmltopdf_cmd = None
        self.max_lines = 40

        await self._load_settings(ctx)

        if hasattr(self.api, "on_setting_changed"):
            try:
                await self.api.on_setting_changed(ctx, self._on_setting_changed)
            except Exception:
                pass

    async def _on_setting_changed(self, ctx: Context, key: str, value: str) -> None:
        if key in ("notmuch_path", "wkhtmltopdf_path", "profiles", "notmuch_config"):
            await self._load_settings(ctx)

    async def _load_settings(self, ctx: Context) -> None:
        notmuch_path_config = ""
        wkhtmltopdf_path_config = ""
        profiles: list[dict[str, str]] = []

        # 1. Load structured Wox 2.5.x settings (filePath / table)
        try:
            raw_nm = await self.api.get_setting(ctx, "notmuch_path")
            if isinstance(raw_nm, str):
                notmuch_path_config = raw_nm.strip()
        except Exception:
            pass

        try:
            raw_pdf = await self.api.get_setting(ctx, "wkhtmltopdf_path")
            if isinstance(raw_pdf, str):
                wkhtmltopdf_path_config = raw_pdf.strip()
        except Exception:
            pass

        try:
            raw_profiles = await self.api.get_setting(ctx, "profiles")
            if isinstance(raw_profiles, str) and raw_profiles.strip():
                parsed = json.loads(raw_profiles)
                if isinstance(parsed, list):
                    profiles = [p for p in parsed if isinstance(p, dict) and p.get("notmuch-config")]
        except Exception:
            pass

        # 2. Fallback to legacy single JSON `notmuch_config` setting if structured profiles are empty
        if not profiles:
            try:
                config_json = await self.api.get_setting(ctx, "notmuch_config")
                if isinstance(config_json, str) and config_json.strip():
                    config = json.loads(config_json)
                    if isinstance(config, dict):
                        notmuch_path_config = notmuch_path_config or str(config.get("notmuch-path", ""))
                        wkhtmltopdf_path_config = wkhtmltopdf_path_config or str(config.get("wkhtmltopdf-path", ""))
                        legacy_profiles = config.get("profiles", [])
                        if isinstance(legacy_profiles, list):
                            profiles = [p for p in legacy_profiles if isinstance(p, dict) and p.get("notmuch-config")]
            except Exception:
                pass

        self.notmuch_cmd = self._find_command(notmuch_path_config, "notmuch")
        self.wkhtmltopdf_cmd = (
            self._find_command(wkhtmltopdf_path_config, "weasyprint")
            or self._find_command(wkhtmltopdf_path_config, "wkhtmltopdf")
        )
        self.profiles = profiles

    def _find_command(self, config_path: str, command_name: str) -> str | None:
        """Find command using configured path or shutil.which

        Args:
            config_path: Path from configuration (can be empty)
            command_name: Command name to search for

        Returns:
            Full path to command or None if not found
        """
        # Expand path if provided; fall back to PATH / well-known locations on other OSes
        if config_path and config_path.strip():
            expanded_path = os.path.expanduser(os.path.expandvars(config_path))
            if os.path.isfile(expanded_path) and os.access(expanded_path, os.X_OK):
                return expanded_path

        found = shutil.which(command_name)
        if found:
            return found

        for candidate in (
            f"/home/linuxbrew/.linuxbrew/bin/{command_name}",
            f"/opt/homebrew/bin/{command_name}",
            f"/usr/bin/{command_name}",
            os.path.expanduser(f"~/.local/bin/{command_name}"),
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    def _expand_path(self, path: str) -> str:
        """Expand ~ and environment variables in path"""
        return os.path.expanduser(os.path.expandvars(path))

    def _has_notmuch_prefix(self, query: str) -> bool:
        """Check if query has notmuch search prefixes"""
        prefixes = ["subject:", "from:", "to:", "tag:", "date:", "id:", "thread:", "path:", "folder:", "mimetype:", "attachment:", "body:"]
        query_lower = query.lower()
        return any(prefix in query_lower for prefix in prefixes)

    def _format_query(self, query: str) -> str:
        """Format query with subject: and body: if no prefix is present"""
        if self._has_notmuch_prefix(query):
            return query

        # Add subject: and body: prefixes
        return f'subject:"{query}" or body:"{query}"'

    def _search_notmuch(self, profile: dict[str, str], query: str, limit: int) -> list[dict[str, Any]]:
        """Execute notmuch search for a single profile"""
        config_path = self._expand_path(profile["notmuch-config"])
        profile_name = profile.get("profile", "Default")

        # Check if notmuch command is available
        if not self.notmuch_cmd:
            return [{"error": True, "profile": profile_name, "message": "Notmuch command not found. Please install notmuch."}]

        # Check if config file exists
        if not os.path.exists(config_path):
            return [{"error": True, "profile": profile_name, "message": f"Config file not found: {config_path}"}]

        # Format the query
        formatted_query = self._format_query(query)

        # Build notmuch command (JSON avoids fragile column-offset parsing)
        cmd = [self.notmuch_cmd, "--config", config_path, "search", "--limit", str(limit), "--format=json", formatted_query]
        env = {**os.environ, "XAPIAN_CJK_NGRAM": "1"}

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0, env=env)

            if result.returncode != 0:
                return [{"error": True, "profile": profile_name, "message": f"Notmuch search failed: {result.stderr}"}]

            stdout = result.stdout.strip()
            if not stdout:
                return []

            # Primary: structured JSON output
            if stdout.startswith("["):
                try:
                    items = json.loads(stdout)
                    results = []
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        raw_tid = str(entry.get("thread", ""))
                        thread_id = raw_tid if raw_tid.startswith("thread:") else f"thread:{raw_tid}"
                        raw_tags = entry.get("tags", [])
                        tag_list = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else str(raw_tags).split()
                        matched = entry.get("matched", "")
                        total = entry.get("total", "")
                        count = f"{matched}/{total}" if matched != "" and total != "" else ""
                        raw_ts = entry.get("timestamp", 0)
                        try:
                            timestamp = int(raw_ts)
                        except (TypeError, ValueError):
                            timestamp = 0
                        results.append(
                            {
                                "error": False,
                                "profile": profile_name,
                                "config_path": config_path,
                                "thread_id": thread_id,
                                "date": str(entry.get("date_relative", "")),
                                "timestamp": timestamp,
                                "count": count,
                                "sender": str(entry.get("authors", "")),
                                "subject": str(entry.get("subject", "")) or "(No Subject)",
                                "tags": " ".join(tag_list),
                                "tag_list": tag_list,
                            }
                        )
                    return results
                except json.JSONDecodeError:
                    pass

            # Fallback: plain text output
            results = []
            for line in stdout.split("\n"):
                if not line.strip():
                    continue

                parsed = self._parse_notmuch_line(line, profile_name, config_path)
                if parsed:
                    results.append(parsed)

            return results

        except FileNotFoundError:
            return [{"error": True, "profile": profile_name, "message": "Notmuch command not found. Please install notmuch."}]
        except subprocess.TimeoutExpired:
            return [{"error": True, "profile": profile_name, "message": "Notmuch search timed out"}]
        except Exception as e:
            return [{"error": True, "profile": profile_name, "message": f"Error: {str(e)}"}]

    def _parse_notmuch_line(self, line: str, profile: str, config_path: str) -> dict[str, Any] | None:
        """Parse a single line from notmuch search output

        Format: thread:ID DATE [COUNT] SENDER; SUBJECT; (TAGS)
        Example: thread:0000000000000001   2024-01-01 [1/1] John Doe; Meeting tomorrow; (inbox unread)
        """
        if not line.startswith("thread:"):
            return None

        try:
            # Extract thread ID
            thread_id = line.split()[0]

            # Extract date (after thread ID, 13 characters starting from position 24)
            date = line[24:37].strip() if len(line) > 37 else ""

            # Find the rest after date
            rest = line[37:].strip() if len(line) > 37 else ""

            # Parse [count] sender; subject; (tags)
            # Find [count]
            count_match = re.search(r"\[([^\]]+)\]", rest)
            count = count_match.group(1) if count_match else ""

            # Find parts separated by semicolons
            parts = rest.split(";")

            # Extract sender (after count, before first semicolon)
            if count_match:
                sender_start = count_match.end()
                sender = parts[0][sender_start - rest.index(parts[0]) :].strip() if parts else ""
            else:
                sender = parts[0].strip() if parts else ""

            # Extract subject (between first and second semicolon)
            subject = parts[1].strip() if len(parts) > 1 else ""

            # Extract tags (after last semicolon, in parentheses)
            tags = ""
            if len(parts) > 2:
                tags_match = re.search(r"\(([^)]*)\)", parts[2])
                tags = tags_match.group(1) if tags_match else ""

            return {
                "error": False,
                "profile": profile,
                "config_path": config_path,
                "thread_id": thread_id,
                "date": date,
                "count": count,
                "sender": sender,
                "subject": subject,
                "tags": tags,
            }

        except Exception:
            return None

    def _html_to_text(self, html_content: str) -> str:
        """Convert HTML email body to clean readable plain text."""
        if not html_content:
            return ""
        # Strip HTML comments before parsing so Outlook/MSO conditional blocks vanish cleanly
        cleaned = re.sub(r"<!--.*?-->", "", html_content, flags=re.DOTALL)
        parser = _HTMLToTextParser()
        try:
            parser.feed(cleaned)
            parser.close()
            return parser.get_text()
        except Exception:
            text = re.sub(r"<(style|script|head)[^>]*>.*?</\1>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
            text = re.sub(r"<[^>]+>", " ", text)
            return re.sub(r"\s+", " ", html.unescape(text)).strip()

    def _filter_display_tags(self, raw_tags: str | list[str]) -> tuple[list[str], bool, bool]:
        """Filter noisy internal notmuch tags, returning (meaningful_tags, is_unread, has_attachment)."""
        tag_list = raw_tags if isinstance(raw_tags, list) else raw_tags.split()
        is_unread = "unread" in tag_list
        has_attachment = "attachment" in tag_list
        meaningful = [t for t in tag_list if t and t.lower() not in NOISY_NOTMUCH_TAGS]
        return meaningful[:4], is_unread, has_attachment

    def _collect_parts_from_notmuch_body(self, parts: Any, plain_out: list[str], html_out: list[str]) -> None:
        """Recursively collect text/plain and text/html bodies from notmuch show JSON."""
        if isinstance(parts, list):
            for part in parts:
                self._collect_parts_from_notmuch_body(part, plain_out, html_out)
        elif isinstance(parts, dict):
            ctype = str(parts.get("content-type", "")).lower()
            content = parts.get("content")
            if isinstance(content, list):
                self._collect_parts_from_notmuch_body(content, plain_out, html_out)
            elif isinstance(content, str) and content.strip():
                if ctype == "text/plain":
                    plain_out.append(content.strip())
                elif ctype == "text/html":
                    html_out.append(content)

    def _extract_messages_from_thread_json(self, node: Any, out: list[dict[str, Any]]) -> None:
        """Flatten nested notmuch show --format=json thread structure into message dicts."""
        if isinstance(node, list):
            for child in node:
                self._extract_messages_from_thread_json(child, out)
        elif isinstance(node, dict) and ("headers" in node or "body" in node):
            out.append(node)

    def _format_notmuch_json_preview(self, data: Any, max_chars: int = 4000) -> str:
        """Format clean readable text preview from notmuch show --format=json output."""
        messages: list[dict[str, Any]] = []
        self._extract_messages_from_thread_json(data, messages)
        if not messages:
            return "(Empty email)"

        # Pick the most relevant message (last matched message, or latest in thread)
        matched_msgs = [m for m in messages if m.get("match")]
        msg = matched_msgs[-1] if matched_msgs else messages[-1]

        headers = msg.get("headers") or {}
        header_lines: list[str] = []
        for label in ("From", "To", "Date", "Subject"):
            val = headers.get(label)
            if val:
                header_lines.append(f"{label}: {val}")

        plain_parts: list[str] = []
        html_parts: list[str] = []
        self._collect_parts_from_notmuch_body(msg.get("body"), plain_parts, html_parts)

        body_text = "\n\n".join(plain_parts).strip()
        if not body_text and html_parts:
            body_text = "\n\n".join(self._html_to_text(h) for h in html_parts).strip()
        elif body_text and ("<html" in body_text.lower() or "<div" in body_text.lower() or "<table" in body_text.lower()):
            body_text = self._html_to_text(body_text)

        body_text = re.sub(r"\n{3,}", "\n\n", body_text).strip()
        if not body_text:
            body_text = "(표시할 텍스트 본문이 없습니다)"

        preview = "\n".join(header_lines) + "\n" + ("─" * 32) + "\n" + body_text if header_lines else body_text
        if len(preview) > max_chars:
            return preview[:max_chars].rstrip() + "\n\n... (truncated)"
        return preview

    def _clean_text_show_fallback(self, raw: str, max_chars: int = 4000) -> str:
        """Clean legacy notmuch show --format=text output by stripping control markers and HTML."""
        # Remove notmuch \x0c control lines (message{, header{, body{, part{, etc.)
        cleaned_lines = [line for line in raw.splitlines() if not line.startswith("\x0c")]
        text = "\n".join(cleaned_lines)
        if "<html" in text.lower() or "<body" in text.lower() or "<div" in text.lower() or "<style" in text.lower():
            text = self._html_to_text(text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if len(text) > max_chars:
            return text[:max_chars].rstrip() + "\n\n... (truncated)"
        return text

    def _collect_attachments_from_parts(self, parts: Any, message_id: str, out: list[dict[str, Any]]) -> None:
        """Recursively collect attachment descriptors from notmuch show JSON parts."""
        if isinstance(parts, list):
            for part in parts:
                self._collect_attachments_from_parts(part, message_id, out)
        elif isinstance(parts, dict):
            filename = parts.get("filename")
            disposition = str(parts.get("content-disposition", "")).lower()
            ctype = str(parts.get("content-type", "")).lower()
            if filename or disposition == "attachment":
                out.append(
                    {
                        "id": parts.get("id"),
                        "filename": str(filename or f"attachment-{parts.get('id', len(out) + 1)}"),
                        "content_type": ctype,
                        "content_length": int(parts.get("content-length") or 0),
                        "message_id": message_id,
                    }
                )
            content = parts.get("content")
            if isinstance(content, list):
                self._collect_attachments_from_parts(content, message_id, out)

    def _get_email_details(self, config_path: str, thread_id: str) -> dict[str, Any]:
        """Get plain-text email preview body and attachment list from notmuch show JSON."""
        if not self.notmuch_cmd:
            return {"body": "Notmuch command not found", "attachments": []}
        try:
            cmd = [
                self.notmuch_cmd,
                "--config",
                config_path,
                "show",
                "--format=json",
                "--body=true",
                "--include-html",
                thread_id,
            ]
            env = {**os.environ, "XAPIAN_CJK_NGRAM": "1"}
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0, env=env)
            if result.returncode != 0:
                return {"body": f"Failed to fetch email: {result.stderr}", "attachments": []}
            stdout = result.stdout.strip()
            if stdout.startswith("["):
                data = json.loads(stdout)
                messages: list[dict[str, Any]] = []
                self._extract_messages_from_thread_json(data, messages)
                attachments: list[dict[str, Any]] = []
                seen_att: set[tuple[str, Any]] = set()
                for m in messages:
                    mid = str(m.get("id") or "")
                    found_local: list[dict[str, Any]] = []
                    self._collect_attachments_from_parts(m.get("body"), mid, found_local)
                    for att in found_local:
                        key = (att["message_id"], att["id"])
                        if key not in seen_att:
                            seen_att.add(key)
                            attachments.append(att)
                return {
                    "body": self._format_notmuch_json_preview(data),
                    "attachments": attachments,
                }
            return {"body": self._clean_text_show_fallback(stdout), "attachments": []}
        except Exception as e:
            return {"body": f"Error: {str(e)}", "attachments": []}

    def _render_email_pdf_cached(self, config_path: str, thread_id: str) -> str | None:
        """Render an email thread to a cached PDF file for Wox FILE preview."""
        if not self.wkhtmltopdf_cmd or not thread_id or not config_path:
            return None
        cache_dir = "/tmp/wox-notmuch-pdf-cache"
        os.makedirs(cache_dir, exist_ok=True)
        safe_id = re.sub(r"[^a-zA-Z0-9._-]", "_", thread_id)
        pdf_path = os.path.join(cache_dir, f"{safe_id}.pdf")
        if os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 512:
            return pdf_path

        email_data = self._extract_email_html(config_path, thread_id)
        if not email_data:
            return None
        html_content, _ = email_data
        temp_html = ""
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False, encoding="utf-8") as f:
                f.write(html_content)
                temp_html = f.name
            ok, _err = self._html2pdf(temp_html, pdf_path)
            return pdf_path if (ok and os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 0) else None
        except Exception:
            return None
        finally:
            if temp_html and os.path.exists(temp_html):
                try:
                    os.unlink(temp_html)
                except Exception:
                    pass

    async def open_attachment_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Extract and open a specific email attachment via notmuch show --part."""
        config_path = action_context.context_data.get("config_path", "")
        message_id = action_context.context_data.get("message_id", "")
        part_id = action_context.context_data.get("part_id")
        filename = action_context.context_data.get("filename", "attachment")
        if not self.notmuch_cmd or not config_path or not message_id or part_id is None:
            await self.api.notify(ctx, "Attachment metadata incomplete")
            return
        att_dir = "/tmp/wox-notmuch-attachments"
        os.makedirs(att_dir, exist_ok=True)
        safe_name = os.path.basename(filename).replace("/", "_")
        out_path = os.path.join(att_dir, f"{re.sub(r'[^a-zA-Z0-9._-]', '_', message_id[:16])}_{part_id}_{safe_name}")
        try:
            cmd = [
                self.notmuch_cmd,
                "--config",
                config_path,
                "show",
                "--format=raw",
                f"--part={part_id}",
                f"id:{message_id}",
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=15.0)
            if res.returncode != 0 or not res.stdout:
                await self.api.notify(ctx, f"Failed extracting attachment: {safe_name}")
                return
            with open(out_path, "wb") as f:
                f.write(res.stdout)
            system = platform.system()
            if system == "Darwin":
                subprocess.Popen(["open", out_path])
            elif system == "Linux":
                subprocess.Popen(["xdg-open", out_path])
            else:
                os.startfile(out_path)
        except Exception as e:
            await self.api.notify(ctx, f"Attachment open error: {str(e)}")

    def _get_email_body(self, config_path: str, thread_id: str) -> str:
        """Get clean plain-text email body for preview (HTML & control markers stripped)."""
        if not self.notmuch_cmd:
            return "Notmuch command not found"

        try:
            cmd = [
                self.notmuch_cmd,
                "--config",
                config_path,
                "show",
                "--format=json",
                "--body=true",
                "--include-html",
                thread_id,
            ]
            env = {**os.environ, "XAPIAN_CJK_NGRAM": "1"}
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0, env=env)

            if result.returncode != 0:
                return f"Failed to fetch email: {result.stderr}"

            stdout = result.stdout.strip()
            if stdout.startswith("["):
                try:
                    return self._format_notmuch_json_preview(json.loads(stdout))
                except json.JSONDecodeError:
                    pass

            return self._clean_text_show_fallback(result.stdout)
        except subprocess.TimeoutExpired:
            return "Email fetch timed out"
        except Exception as e:
            return f"Error fetching email: {str(e)}"

    def _search_contacts(self, profile: dict[str, str], query: str, limit: int) -> list[dict[str, Any]]:
        """Execute notmuch address search for a single profile"""
        config_path = self._expand_path(profile["notmuch-config"])
        profile_name = profile.get("profile", "Default")

        if not self.notmuch_cmd or not os.path.exists(config_path):
            return []
        if profile_name.lower() == "rss" or os.path.basename(config_path).startswith("feeds."):
            return []

        clean_query = query.strip()
        notmuch_query = f'from:"{clean_query}" or to:"{clean_query}"' if clean_query else "*"
        cmd = [
            self.notmuch_cmd,
            "--config",
            config_path,
            "address",
            "--output=sender",
            "--output=recipients",
            "--deduplicate=address",
            "--format=json",
            notmuch_query,
        ]
        env = {**os.environ, "XAPIAN_CJK_NGRAM": "1"}

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=6.0, env=env)
            if result.returncode != 0 or not result.stdout.strip():
                return []

            entries = json.loads(result.stdout)
            needle = clean_query.lower()
            contacts: list[dict[str, Any]] = []
            seen: set[str] = set()
            for entry in entries:
                addr = (entry.get("address") or "").strip()
                name = (entry.get("name") or "").strip()
                name_addr = (entry.get("name-addr") or addr).strip()
                if not addr:
                    continue
                if needle and needle not in addr.lower() and needle not in name.lower():
                    continue
                key = addr.lower()
                if key in seen:
                    continue
                seen.add(key)
                contacts.append(
                    {
                        "kind": "contact",
                        "profile": profile_name,
                        "name": name or addr,
                        "address": addr,
                        "name_addr": name_addr,
                    }
                )
                if len(contacts) >= limit:
                    break
            return contacts
        except Exception:
            return []

    async def copy_contact_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Copy contact email or name-addr to clipboard"""
        value = action_context.context_data.get("value", "")
        if not value:
            await self.api.notify(ctx, "No contact address to copy")
            return
        try:
            system = platform.system()
            if system == "Darwin":
                subprocess.run(["pbcopy"], input=value, text=True, check=True)
            elif system == "Windows":
                subprocess.run(["clip"], input=value, text=True, check=True)
            else:
                subprocess.run(["xclip", "-selection", "clipboard"], input=value, text=True, check=True)
            await self.api.notify(ctx, f"Copied: {value}")
        except Exception as e:
            await self.api.notify(ctx, f"Failed to copy contact: {str(e)}")

    async def open_path_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Open the email in notmuch show"""
        thread_id = action_context.context_data.get("thread_id", "")
        config_path = action_context.context_data.get("config_path", "")

        if not thread_id or not config_path:
            await self.api.notify(ctx, "Error: Missing thread ID or config path")
            return

        try:
            # Use notmuch show to display the email
            cmd = [self.notmuch_cmd or "notmuch", "--config", config_path, "show", "--format=text", thread_id]

            result = subprocess.run(cmd, capture_output=True, text=True)

            if result.returncode != 0:
                await self.api.notify(ctx, f"Failed to show email: {result.stderr}")
                return

            # Save to temporary file and open
            with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
                f.write(result.stdout)
                temp_path = f.name

            # Open with default text editor
            system = platform.system()
            if system == "Darwin":
                subprocess.Popen(["open", temp_path])
            elif system == "Linux":
                subprocess.Popen(["xdg-open", temp_path])
            elif system == "Windows":
                os.startfile(temp_path)  # type: ignore[attr-defined]

        except Exception as e:
            await self.api.notify(ctx, f"Error opening email: {str(e)}")

    async def copy_path_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Copy the thread ID to clipboard"""
        thread_id = action_context.context_data.get("thread_id", "")

        if not thread_id:
            await self.api.notify(ctx, "Error: Missing thread ID")
            return

        system = platform.system()

        try:
            if system == "Darwin":  # macOS
                subprocess.run(["pbcopy"], input=thread_id.encode(), check=True)
            elif system == "Linux":
                try:
                    subprocess.run(["xclip", "-selection", "clipboard"], input=thread_id.encode(), check=True)
                except FileNotFoundError:
                    subprocess.run(["xsel", "--clipboard", "--input"], input=thread_id.encode(), check=True)
            elif system == "Windows":
                subprocess.run(["clip"], input=thread_id.encode(), check=True)

            await self.api.notify(ctx, "Thread ID copied to clipboard")
        except Exception as e:
            await self.api.notify(ctx, f"Failed to copy thread ID: {str(e)}")

    def _clean_filename(self, filename: str) -> str:
        """Clean filename for use in file paths"""
        # Remove or replace invalid characters
        cleaned = re.sub(r"[:;\t\n\r /\\_]+", "-", filename)
        # Remove quotes and parentheses
        cleaned = re.sub(r"[\'\"()\[\]]+", "", cleaned)
        return cleaned

    def _html2pdf(self, infile: str, outfile: str) -> tuple[bool, str]:
        """Convert HTML file to PDF using weasyprint or wkhtmltopdf.

        Returns:
            Tuple of (success, error_message)
        """
        if not self.wkhtmltopdf_cmd:
            return False, "weasyprint/wkhtmltopdf command not found"

        tool_name = os.path.basename(self.wkhtmltopdf_cmd).lower()
        if tool_name.startswith("weasyprint"):
            cmd = [self.wkhtmltopdf_cmd, infile, outfile]
        else:
            cmd = [
                self.wkhtmltopdf_cmd,
                "--quiet",
                "--enable-local-file-access",
                "--encoding",
                "utf-8",
                infile,
                outfile,
            ]

        try:
            result = subprocess.run(cmd, capture_output=True, timeout=30.0)

            if result.returncode == 0:
                return True, ""
            else:
                error_msg = result.stderr.decode("utf-8", errors="ignore") if result.stderr else "Unknown error"
                return False, f"{tool_name} failed: {error_msg}"
        except subprocess.TimeoutExpired:
            return False, f"{tool_name} timed out after 30 seconds"
        except Exception as e:
            return False, f"{tool_name} error: {str(e)}"

    def _decode_header(self, header_value: str) -> str:
        """Decode email header that might be encoded"""
        if not header_value:
            return ""

        decoded_parts = []
        for part, encoding in decode_header(header_value):
            if isinstance(part, bytes):
                try:
                    decoded_parts.append(part.decode(encoding or "utf-8", errors="replace"))
                except Exception:
                    decoded_parts.append(part.decode("utf-8", errors="replace"))
            else:
                decoded_parts.append(part)
        return "".join(decoded_parts)

    def _extract_email_html(self, config_path: str, thread_id: str) -> tuple[str, str] | None:
        """Extract HTML content and subject from email"""
        try:
            # Get raw email
            cmd = [self.notmuch_cmd or "notmuch", "--config", config_path, "show", "--format=raw", thread_id]

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0)

            if result.returncode != 0:
                return None

            raw_email = result.stdout

            # Parse email using email library
            msg = message_from_string(raw_email)

            # Extract subject
            subject = self._decode_header(msg.get("Subject", "No Subject"))

            # Find HTML part
            html_content = None

            if msg.is_multipart():
                for part in msg.walk():
                    content_type = part.get_content_type()
                    if content_type == "text/html":
                        payload = part.get_payload(decode=True)
                        if payload and isinstance(payload, bytes):
                            charset = part.get_content_charset() or "utf-8"
                            try:
                                html_content = payload.decode(charset, errors="replace")
                            except Exception:
                                html_content = payload.decode("utf-8", errors="replace")
                        break
            else:
                # Single part message
                if msg.get_content_type() == "text/html":
                    payload = msg.get_payload(decode=True)
                    if payload and isinstance(payload, bytes):
                        charset = msg.get_content_charset() or "utf-8"
                        try:
                            html_content = payload.decode(charset, errors="replace")
                        except Exception:
                            html_content = payload.decode("utf-8", errors="replace")

            # If no HTML part found, convert text to HTML
            if not html_content:
                text_content = None
                if msg.is_multipart():
                    for part in msg.walk():
                        if part.get_content_type() == "text/plain":
                            payload = part.get_payload(decode=True)
                            if payload and isinstance(payload, bytes):
                                charset = part.get_content_charset() or "utf-8"
                                try:
                                    text_content = payload.decode(charset, errors="replace")
                                except Exception:
                                    text_content = payload.decode("utf-8", errors="replace")
                            break
                else:
                    payload = msg.get_payload(decode=True)
                    if payload and isinstance(payload, bytes):
                        charset = msg.get_content_charset() or "utf-8"
                        try:
                            text_content = payload.decode(charset, errors="replace")
                        except Exception:
                            text_content = payload.decode("utf-8", errors="replace")

                if text_content:
                    # Escape HTML characters
                    import html as html_module

                    escaped_text = html_module.escape(text_content)
                    html_content = f"<html><head><meta charset='utf-8'></head><body><pre>{escaped_text}</pre></body></html>"
                else:
                    # Last resort - use raw email
                    import html as html_module

                    escaped_text = html_module.escape(raw_email)
                    html_content = f"<html><head><meta charset='utf-8'></head><body><pre>{escaped_text}</pre></body></html>"

            return html_content, subject

        except Exception as e:
            # Return error as HTML
            return f"<html><body><pre>Error extracting email: {str(e)}</pre></body></html>", "Error"

    async def open_mail_as_pdf_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Convert email to PDF and open it"""
        thread_id = action_context.context_data.get("thread_id", "")
        config_path = action_context.context_data.get("config_path", "")
        date = action_context.context_data.get("date", "")
        subject = action_context.context_data.get("subject", "No Subject")

        if not thread_id or not config_path:
            await self.api.notify(ctx, "Error: Missing thread ID or config path")
            return

        try:
            # Check if wkhtmltopdf is available
            if not self.wkhtmltopdf_cmd:
                await self.api.notify(ctx, "wkhtmltopdf not found. Please set wkhtmltopdf-path in settings.")
                return

            # Extract email content
            email_data = self._extract_email_html(config_path, thread_id)

            if not email_data:
                await self.api.notify(ctx, "Failed to extract email content")
                return

            html_content, extracted_subject = email_data
            subject = extracted_subject or subject

            # Create temporary HTML file
            with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False, encoding="utf-8") as f:
                f.write(html_content)
                temp_html = f.name

            # Create PDF filename
            clean_subject = self._clean_filename(subject.lower())
            clean_date = self._clean_filename(date)
            pdf_filename = f"{clean_date}_{clean_subject}.pdf"

            # Create PDF in /tmp directory
            pdf_path = os.path.join("/tmp", pdf_filename)

            # Convert to PDF
            success, error_msg = self._html2pdf(temp_html, pdf_path)

            # Clean up HTML file
            os.unlink(temp_html)

            if not success:
                await self.api.notify(ctx, f"PDF conversion failed: {error_msg}")
                return

            # Open PDF
            system = platform.system()
            if system == "Darwin":
                subprocess.Popen(["open", pdf_path])
            elif system == "Linux":
                subprocess.Popen(["xdg-open", pdf_path])
            elif system == "Windows":
                os.startfile(pdf_path)  # type: ignore[attr-defined]

            await self.api.notify(ctx, f"PDF created: {pdf_path}")

        except Exception as e:
            await self.api.notify(ctx, f"Error creating PDF: {str(e)}")

    async def query(self, ctx: Context, query: Query) -> list[Result]:
        results: list[Result] = []
        search_term = query.search.strip() if query.search else ""

        # Return empty results if search term is empty
        if not search_term:
            return results

        # Check if notmuch is installed
        if not self.notmuch_cmd:
            results.append(
                Result(
                    title="Notmuch not found",
                    sub_title="Please set notmuch-path in plugin settings or install notmuch in PATH",
                    icon=WoxImage(
                        image_type=WoxImageType.RELATIVE,
                        image_data="image/app.png",
                    ),
                )
            )
            return results

        # Check if profiles are configured
        if not self.profiles:
            results.append(
                Result(
                    title="No profiles configured",
                    sub_title="Please configure notmuch profiles in plugin settings",
                    icon=WoxImage(
                        image_type=WoxImageType.RELATIVE,
                        image_data="image/app.png",
                    ),
                )
            )
            return results

        # Support addr:/contact: (contacts only) and rss: (RSS profile only) prefixes
        lowered = search_term.lower()
        contacts_only = False
        rss_only = False
        effective_query = search_term
        if lowered.startswith("addr:"):
            contacts_only = True
            effective_query = search_term[5:].strip()
        elif lowered.startswith("contact:"):
            contacts_only = True
            effective_query = search_term[8:].strip()
        elif lowered.startswith("rss:"):
            rss_only = True
            effective_query = search_term[4:].strip()

        target_profiles = self.profiles
        if rss_only:
            target_profiles = [
                p for p in self.profiles
                if p.get("profile", "").lower() == "rss"
                or os.path.basename(p.get("notmuch-config", "")).startswith("feeds.")
            ] or self.profiles

        # Search in parallel for all target profiles, then sort globally by rank (newest timestamp first)
        per_profile_limit = self.max_lines
        all_results: list[dict[str, Any]] = []
        contact_results = []

        with ThreadPoolExecutor(max_workers=max(1, len(target_profiles) * 2)) as executor:
            msg_futures = {}
            contact_futures = {}
            if not contacts_only and effective_query:
                msg_futures = {
                    executor.submit(self._search_notmuch, profile, effective_query, per_profile_limit): profile
                    for profile in target_profiles
                }
            if contacts_only or (not rss_only and not self._has_notmuch_prefix(effective_query)):
                contact_limit = self.max_lines if contacts_only else 3
                contact_futures = {
                    executor.submit(self._search_contacts, profile, effective_query, contact_limit): profile
                    for profile in target_profiles
                }

            for future in as_completed(msg_futures):
                all_results.extend(future.result())
            for future in as_completed(contact_futures):
                contact_results.extend(future.result())

        q_terms = [t.lower() for t in re.split(r"\s+", effective_query.strip()) if len(t) >= 2 and ":" not in t and not t.startswith("-")]

        def _msg_relevance(item: dict[str, Any]) -> int:
            if item.get("error") or not q_terms:
                return 0
            subj = str(item.get("subject", "")).lower()
            sndr = str(item.get("sender", "")).lower()
            if all(t in subj for t in q_terms):
                return 2
            if any(t in subj or t in sndr for t in q_terms):
                return 1
            return 0

        all_results.sort(
            key=lambda item: (
                1 if item.get("error") else 0,
                -_msg_relevance(item),
                -int(item.get("timestamp", 0)),
            )
        )

        dedup_contacts = []
        seen_addrs: set[str] = set()
        for c in contact_results:
            addr_key = c["address"].lower()
            if addr_key in seen_addrs:
                continue
            seen_addrs.add(addr_key)
            dedup_contacts.append(c)

        max_contacts = self.max_lines if contacts_only else 3
        contact_base_score = 1100.0 if contacts_only else 850.0
        for c_idx, contact in enumerate(dedup_contacts[:max_contacts]):
            results.append(
                Result(
                    title=f"[Contact · {contact['profile']}] {contact['name']}",
                    sub_title=contact["address"],
                    score=max(1.0, contact_base_score - c_idx * 5.0),
                    icon=WoxImage(
                        image_type=WoxImageType.RELATIVE,
                        image_data="image/app.png",
                    ),
                    actions=[
                        ResultAction(
                            name="Copy email address",
                            action=self.copy_contact_action,
                            is_default=True,
                            context_data={"value": contact["address"]},
                        ),
                        ResultAction(
                            name="Copy name & email",
                            action=self.copy_contact_action,
                            context_data={"value": contact["name_addr"]},
                        ),
                    ],
                )
            )

        if contacts_only:
            return results

        # Fetch email details (body + attachments) and cached PDF previews in parallel
        top_items = all_results[: self.max_lines]
        details_map: dict[int, dict[str, Any]] = {}
        pdf_map: dict[int, str | None] = {}
        body_targets = [(i, item) for i, item in enumerate(top_items) if not item.get("error")]
        if body_targets:
            with ThreadPoolExecutor(max_workers=min(8, len(body_targets) * 2)) as body_executor:
                detail_futures = {
                    body_executor.submit(self._get_email_details, item["config_path"], item["thread_id"]): i
                    for i, item in body_targets
                }
                pdf_futures = {
                    body_executor.submit(self._render_email_pdf_cached, item["config_path"], item["thread_id"]): i
                    for i, item in body_targets[:8]
                }
                for future in as_completed(detail_futures):
                    idx = detail_futures[future]
                    try:
                        details_map[idx] = future.result()
                    except Exception as e:
                        details_map[idx] = {"body": f"Error fetching email body: {str(e)}", "attachments": []}
                for future in as_completed(pdf_futures):
                    idx = pdf_futures[future]
                    try:
                        pdf_map[idx] = future.result()
                    except Exception:
                        pdf_map[idx] = None

        # Process message results
        for idx, item in enumerate(top_items):
            if item.get("error"):
                results.append(
                    Result(
                        title=f"[{item['profile']}] Error",
                        sub_title=item["message"],
                        icon=WoxImage(
                            image_type=WoxImageType.RELATIVE,
                            image_data="image/app.png",
                        ),
                    )
                )
            else:
                # Format result
                profile = item["profile"]
                subject = item["subject"]
                sender = item["sender"]
                date = item["date"]
                raw_tags = item.get("tag_list") or item.get("tags", "")
                meaningful_tags, is_unread, has_attachment = self._filter_display_tags(raw_tags)
                detail = details_map.get(idx, {"body": "", "attachments": []})
                attachments = detail.get("attachments") or []
                att_count = len(attachments)

                badges = []
                if is_unread:
                    badges.append("●")
                if att_count > 0:
                    badges.append(f"📎{att_count}")
                elif has_attachment:
                    badges.append("📎")
                badge_prefix = f"{''.join(badges)} " if badges else ""
                title = f"[{profile}] {badge_prefix}{subject}" if badges else f"[{profile}] {subject}"

                subtitle_parts = []
                if sender:
                    subtitle_parts.append(sender)
                if date:
                    subtitle_parts.append(date)
                if att_count > 0:
                    att_names = ", ".join(a["filename"] for a in attachments[:2])
                    if att_count > 2:
                        att_names += f" +{att_count - 2}"
                    subtitle_parts.append(f"첨부 {att_count}개 ({att_names})")
                if meaningful_tags:
                    subtitle_parts.append(" ".join(f"#{t}" for t in meaningful_tags))

                sub_title = " | ".join(subtitle_parts)

                # Build actions
                action_context_data = {
                    "thread_id": item["thread_id"],
                    "config_path": item["config_path"],
                    "subject": subject,
                    "date": date,
                }
                actions = [
                    ResultAction(
                        name="Open path",
                        action=self.open_path_action,
                        is_default=True,
                        context_data=action_context_data,
                    ),
                    ResultAction(
                        name="Open mail as PDF",
                        action=self.open_mail_as_pdf_action,
                        context_data=action_context_data,
                    ),
                    ResultAction(
                        name="Copy path",
                        action=self.copy_path_action,
                        context_data=action_context_data,
                    ),
                ]
                for att in attachments[:5]:
                    actions.append(
                        ResultAction(
                            name=f"Open attachment: {att['filename']}",
                            action=self.open_attachment_action,
                            context_data={
                                "config_path": item["config_path"],
                                "message_id": att["message_id"],
                                "part_id": att["id"],
                                "filename": att["filename"],
                            },
                        )
                    )

                email_body = detail.get("body", "")
                pdf_preview_path = pdf_map.get(idx)

                # Build preview properties
                preview_properties = {
                    "Profile": profile,
                    "Thread ID": item["thread_id"],
                }
                if sender:
                    preview_properties["From"] = sender
                if date:
                    preview_properties["Date"] = date
                if att_count > 0:
                    preview_properties["Attachments"] = f"{att_count}개: " + ", ".join(a["filename"] for a in attachments)
                if meaningful_tags:
                    preview_properties["Tags"] = ", ".join(meaningful_tags)

                # Prefer rendered PDF file preview when available, fallback to clean plain text
                if pdf_preview_path and os.path.isfile(pdf_preview_path):
                    preview = WoxPreview(
                        preview_type=WoxPreviewType.FILE,
                        preview_data=pdf_preview_path,
                        preview_properties=preview_properties,
                    )
                else:
                    preview = WoxPreview(
                        preview_type=WoxPreviewType.TEXT,
                        preview_data=email_body,
                        preview_properties=preview_properties,
                    )

                # Create result with explicit rank score so Wox preserves sorted order
                result = Result(
                    title=title,
                    sub_title=sub_title,
                    score=max(1.0, 1000.0 - idx * 5.0),
                    icon=WoxImage(
                        image_type=WoxImageType.RELATIVE,
                        image_data="image/app.png",
                    ),
                    preview=preview,
                    actions=actions,
                )

                results.append(result)

        # If no results found
        if not results:
            results.append(
                Result(
                    title="No emails found",
                    sub_title=f"No results for query: {search_term}",
                    icon=WoxImage(
                        image_type=WoxImageType.RELATIVE,
                        image_data="image/app.png",
                    ),
                )
            )

        return results


plugin = NotmuchSearchPlugin()
