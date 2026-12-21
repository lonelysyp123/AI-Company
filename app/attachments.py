"""M5.7 附件：类型/大小校验、落盘、文本抽取、消息引用。"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import store

MAX_FILE = 20 * 1024 * 1024
MAX_FILES = 5
MAX_TOTAL = 50 * 1024 * 1024
IMAGE_EXTS = ("png", "jpg", "jpeg", "webp", "gif")
DOC_EXTS = ("pdf", "docx", "xlsx", "pptx", "md", "txt", "csv")
ALLOWED = IMAGE_EXTS + DOC_EXTS
MIME = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp", "gif": "image/gif",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "md": "text/markdown", "txt": "text/plain", "csv": "text/csv",
}
ZIP_MARKERS = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}
ATTACH_DIRECTIVE = re.compile(r"^\s*(?:[-*]\s*)?ATTACH\s*[:：]\s*(.+?)\s*$", re.IGNORECASE)


def _ext(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def safe_name(filename: str) -> str:
    name = str(filename or "").replace("\\", "/").split("/")[-1]
    for ch in '<>:"/\\|?*\x00-\x1f':
        name = name.replace(ch, "_")
    name = name.strip().strip(".")
    if not name:
        raise store.StoreError("文件名不合法", 400, "ATTACHMENT_NAME_INVALID")
    if len(name) > 120:
        stem, _, ext = name.rpartition(".")
        name = (stem[: max(1, 120 - len(ext) - 1)] + "." + ext) if ext else name[:120]
    return name


def _check_magic(ext: str, data: bytes) -> None:
    if ext == "png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise store.StoreError("文件内容不是 PNG", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext in ("jpg", "jpeg") and not data.startswith(b"\xff\xd8\xff"):
        raise store.StoreError("文件内容不是 JPEG", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext == "gif" and not data.startswith((b"GIF87a", b"GIF89a")):
        raise store.StoreError("文件内容不是 GIF", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext == "webp" and not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        raise store.StoreError("文件内容不是 WebP", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext == "pdf" and not data.startswith(b"%PDF-"):
        raise store.StoreError("文件内容不是 PDF", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext in ZIP_MARKERS:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
        except zipfile.BadZipFile as exc:
            raise store.StoreError("Office 文件损坏", 400, "ATTACHMENT_TYPE_MISMATCH") from exc
        if ZIP_MARKERS[ext] not in names:
            raise store.StoreError(f"文件内容不是 {ext}", 400, "ATTACHMENT_TYPE_MISMATCH")
    if ext in ("md", "txt", "csv"):
        if b"\x00" in data[:4096]:
            raise store.StoreError("文本文件里有二进制内容", 400, "ATTACHMENT_TYPE_MISMATCH")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            try:
                data.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise store.StoreError("文本编码不是 UTF-8/GB18030", 400, "ATTACHMENT_ENCODING") from exc


def _text(value: str) -> str:
    return str(value or "").replace("\r\n", "\n").strip()


def extract_text(file_path: Path, ext: str) -> tuple[str, str | None]:
    """返回 (text, error)。PDF 没有解析器时给出明确说明。"""
    try:
        if ext in ("md", "txt", "csv"):
            raw = file_path.read_bytes()
            try:
                return raw.decode("utf-8"), None
            except UnicodeDecodeError:
                return raw.decode("gb18030", errors="replace"), None
        if ext == "docx":
            from docx import Document

            document = Document(str(file_path))
            lines = [para.text for para in document.paragraphs if para.text.strip()]
            for table in document.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
            return "\n".join(lines), None
        if ext == "xlsx":
            from openpyxl import load_workbook

            workbook = load_workbook(str(file_path), read_only=True, data_only=True)
            lines = []
            for sheet in workbook.worksheets[:5]:
                lines.append(f"# sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    values = ["" if cell is None else str(cell) for cell in row]
                    if any(value.strip() for value in values):
                        lines.append(" | ".join(values))
            return "\n".join(lines), None
        if ext == "pptx":
            from pptx import Presentation

            presentation = Presentation(str(file_path))
            lines = []
            for index, slide in enumerate(presentation.slides, 1):
                lines.append(f"# slide {index}")
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        lines.append(shape.text)
            return "\n".join(lines), None
        if ext == "pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                return "", "PDF 文本抽取器未安装（pypdf）；先按原文件归档，agent 暂不能读正文"
            reader = PdfReader(str(file_path))
            return "\n".join(page.extract_text() or "" for page in reader.pages), None
        return "", None
    except Exception as exc:  # noqa: BLE001 - 抽取失败不阻塞上传
        return "", f"文本抽取失败：{exc}"


def save_upload(
    path: str | str,
    group_id: str,
    filename: str,
    data: bytes,
) -> dict[str, Any]:
    if not data:
        raise store.StoreError("空文件", 400, "ATTACHMENT_EMPTY")
    if len(data) > MAX_FILE:
        raise store.StoreError(f"单文件不能超过 {MAX_FILE // 1024 // 1024}MB", 400, "ATTACHMENT_TOO_LARGE")
    name = safe_name(filename)
    ext = _ext(name)
    if ext not in ALLOWED:
        raise store.StoreError(f"不支持的文件类型：{ext or '（无扩展名）'}", 400, "ATTACHMENT_TYPE_INVALID")
    _check_magic(ext, data)

    def fn(doc: dict[str, Any]) -> dict[str, Any]:
        group = store.find_group(doc, group_id)
        workspace = Path(str(group.get("workspace") or ""))
        if not workspace.is_dir():
            raise store.StoreError("群聊没有可用的工作区", 400, "WORKSPACE_MISSING")
        used = {item.get("id") for item in doc.get("attachments", [])}
        n = 1
        while f"a-{n}" in used:
            n += 1
        attach_id = f"a-{n}"
        month = datetime.now().strftime("%Y-%m")
        folder = Path(path).parent / "attachments" / group_id / month
        folder.mkdir(parents=True, exist_ok=True)
        stored = folder / f"{attach_id}__{name}"
        stored.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        kind = "image" if ext in IMAGE_EXTS else "doc"
        text, error = (None, None) if kind == "image" else extract_text(stored, ext)
        text_path = None
        if text:
            text_file = folder / f"{attach_id}.txt"
            text_file.write_text(text[:500_000], encoding="utf-8")
            text_path = str(text_file)
        # 工作区可见副本，agent 才能读
        visible_dir = workspace / ".attachments"
        visible_dir.mkdir(parents=True, exist_ok=True)
        visible = visible_dir / f"{attach_id}__{name}"
        visible.write_bytes(data)
        visible_text = None
        if text_path:
            visible_text_file = visible_dir / f"{attach_id}.txt"
            visible_text_file.write_text(text[:500_000], encoding="utf-8")
            visible_text = str(visible_text_file)
        record = {
            "id": attach_id,
            "groupId": group_id,
            "name": name,
            "ext": ext,
            "mime": MIME.get(ext, "application/octet-stream"),
            "kind": kind,
            "size": len(data),
            "sha256": digest,
            "path": str(stored),
            "localPath": str(visible),
            "extractedPath": visible_text,
            "extractedChars": len(text or ""),
            "extractError": error,
            "createdAt": store.now_iso(),
            "messageId": None,
        }
        doc.setdefault("attachments", []).append(record)
        store.append_audit(path, {
            "event": "attachment.upload", "attachment": attach_id,
            "group": group_id, "kind": kind, "size": len(data),
        })
        return attachment_view(record)

    return store.mutate(path, fn)


def find_attachment(doc: dict[str, Any], attach_id: str | None) -> dict[str, Any]:
    if not attach_id:
        raise store.StoreError("缺少附件 id", 400, "ATTACHMENT_ID_REQUIRED")
    for item in doc.get("attachments", []):
        if item.get("id") == attach_id:
            return item
    raise store.StoreError(f"附件不存在：{attach_id}", 404, "ATTACHMENT_NOT_FOUND")


def attachment_view(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "name": record["name"],
        "mime": record["mime"],
        "kind": record.get("kind"),
        "size": record.get("size"),
        "url": f"/api/attachments/{record['id']}",
        "localPath": record.get("localPath"),
        "extractedPath": record.get("extractedPath"),
        "extractError": record.get("extractError"),
        "extractedChars": record.get("extractedChars"),
    }


def views_for(doc: dict[str, Any], attach_ids: list[str], group_id: str) -> list[dict[str, Any]]:
    if not isinstance(attach_ids, list):
        raise store.StoreError("attachments 必须是数组", 400, "ATTACHMENTS_INVALID")
    if len(attach_ids) > MAX_FILES:
        raise store.StoreError(f"一条消息最多 {MAX_FILES} 个附件", 400, "ATTACHMENT_COUNT_LIMIT")
    views = []
    for attach_id in attach_ids:
        record = find_attachment(doc, str(attach_id))
        if record.get("groupId") != group_id:
            raise store.StoreError("附件不属于这个群", 403, "ATTACHMENT_GROUP_MISMATCH")
        views.append(attachment_view(record))
    return views


def extract_attach_directives(text: str) -> tuple[str, list[str]]:
    """从角色输出里拆出 `ATTACH: 工作区相对路径` 行。

    只有整行以 ATTACH（可带列表符）开头的才当指令，正文中提到 ATTACH 不受影响。
    返回 (去掉指令行后的正文, 路径列表)。
    """
    kept: list[str] = []
    refs: list[str] = []
    for line in str(text or "").splitlines():
        found = ATTACH_DIRECTIVE.match(line)
        if not found:
            kept.append(line)
            continue
        raw = found.group(1).strip()
        while len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "`\"'":
            raw = raw[1:-1].strip()
        if raw:
            refs.append(raw)
    return "\n".join(kept).strip(), refs


def save_workspace_attachment(
    path: str | Path, group_id: str, workspace: str | Path, rel_path: str,
    by: str = "cto",
) -> dict[str, Any]:
    """把群工作区内的文件转成群附件（走与 BOSS 上传相同的类型/大小/内容校验）。"""
    raw = str(rel_path or "").strip()
    if not raw:
        raise store.StoreError("缺少附件路径", 400, "ATTACHMENT_PATH_REQUIRED")
    if not workspace or not Path(workspace).is_dir():
        raise store.StoreError("群聊没有可用的工作区", 400, "WORKSPACE_MISSING")
    root = Path(workspace).resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (root / raw).resolve()
    else:
        candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise store.StoreError(
            "只能发送当前群工作区内的文件", 403, "ATTACHMENT_OUTSIDE_WORKSPACE"
        ) from exc
    if not candidate.is_file():
        raise store.StoreError(f"文件不存在：{raw}", 404, "ATTACHMENT_FILE_MISSING")
    if candidate.stat().st_size > MAX_FILE:
        raise store.StoreError(
            f"文件超过 {MAX_FILE // 1024 // 1024}MB：{raw}", 400, "ATTACHMENT_TOO_LARGE"
        )
    view = save_upload(str(path), group_id, candidate.name, candidate.read_bytes())
    try:
        store.append_audit(path, {
            "event": "attachment.role_send", "attachment": view.get("id"),
            "group": group_id, "by": str(by or ""), "path": raw,
        })
    except Exception:
        pass
    return view


def prepare_role_attachments(
    path: str | Path, group: dict[str, Any], text: str, by: str,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """处理角色消息里的 ATTACH 行：保存附件并返回清理后的正文、views、失败说明。"""
    clean, refs = extract_attach_directives(text)
    if not refs:
        return text, [], []
    views: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    group_id = str(group.get("id") or "")
    workspace = str(group.get("workspace") or "")
    for index, ref in enumerate(refs):
        key = ref.replace("\\", "/").strip().lower()
        if key in seen:
            continue
        if len(views) >= MAX_FILES:
            errors.append(f"{ref}：一条消息最多 {MAX_FILES} 个附件，已忽略")
            continue
        seen.add(key)
        try:
            views.append(save_workspace_attachment(
                path, group_id, workspace, ref, by=by,
            ))
        except store.StoreError as exc:
            errors.append(f"{ref}：{exc.message}")
    return clean, views, errors


def link_message(path: str | str, message_id: str, attach_ids: list[str]) -> None:
    def fn(doc: dict[str, Any]) -> None:
        for item in doc.get("attachments", []):
            if item.get("id") in attach_ids and not item.get("messageId"):
                item["messageId"] = message_id
        return None

    store.mutate(path, fn)
