"""Validated local images; durable editor messages carry references, never base64."""

import base64
import copy
import warnings
from io import BytesIO
from typing import TypedDict

from PIL import Image, ImageOps, UnidentifiedImageError

from tavern.character.cards import PNG, png_chunks, strip_card_png_data
from tavern.character.editor_files import MAX_FILE_BYTES
from tavern.core.tokens import IMAGE_REFS as IMAGE_REFS

IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}


class ImageMetadata(TypedDict):
    mime_type: str
    width: int
    height: int


def image_metadata(extension: str | None, data: bytes) -> ImageMetadata:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format not in MIME_TYPES or (
                    extension is not None and image.format != IMAGE_FORMATS.get(extension)
                ):
                    raise ValueError("图片实际格式与扩展名不符，请选择 PNG、JPEG 或静态 WebP。")
                if getattr(image, "n_frames", 1) != 1:
                    raise ValueError("暂不支持动图，请选择静态 PNG、JPEG 或 WebP 图片。")
                metadata = {
                    "mime_type": MIME_TYPES[image.format],
                    "width": image.width,
                    "height": image.height,
                }
                image.verify()
            # verify() alone does not decode JPEG pixels or detect all truncation.
            with Image.open(BytesIO(data)) as image:
                image.load()
            return metadata
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("图片像素过多，超过安全解码上限，请先缩小图片。") from None
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise ValueError("图片损坏或无法完整解码，请重新选择有效图片。") from None


def image_refs(files: list[dict]) -> list[str]:
    return [item["ref"] for item in files if item["extension"] in IMAGE_FORMATS]


def image_stats(messages: list[dict]) -> dict:
    count = sum(len(message.get(IMAGE_REFS, [])) for message in messages)
    return {"image_count": count}


def _attachment_bytes(store, wid: str, file: dict) -> bytes:
    from tavern.character.editor_attachments import attachment_path

    ref = file["ref"]
    try:
        with attachment_path(store, wid, file).open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise ValueError(f"图片附件 {ref} 无法读取，请恢复附件文件后重试。") from None
    if len(data) > MAX_FILE_BYTES or len(data) != file["size_bytes"]:
        raise ValueError(f"图片附件 {ref} 大小已改变或超过 32 MiB，请重新选择。")
    metadata = image_metadata(file["extension"], data)
    if any(file.get(key) != value for key, value in metadata.items()):
        raise ValueError(f"图片附件 {ref} 格式或尺寸已改变，请重新选择。")
    return data


def model_image(data: bytes, mime: str) -> bytes:
    """Sanitize only the outbound copy. Keep orientation and original dimensions."""
    if mime == "image/png" and b"eXIf" not in data:
        # Drop named text chunks (including embedded cards), private chunks and
        # trailing data without decoding or recompressing the pixel stream.
        keep = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB"}
        return PNG + b"".join(raw for kind, _, raw in png_chunks(data) if kind in keep)
    with Image.open(BytesIO(data)) as image:
        if (
            mime == "image/jpeg"
            and data.endswith(b"\xff\xd9")
            and all(
                key == "APP0" and value.startswith(b"JFIF\0") and len(value) == 14
                for key, value in image.applist
            )
        ):
            return data
        image.load()
        clean = ImageOps.exif_transpose(image)
        if clean.mode == "P" and "transparency" in clean.info:
            clean = clean.convert("RGBA")
        clean.info.clear()
        buffer = BytesIO()
        options = {"image/jpeg": {"quality": 95}, "image/webp": {"lossless": True}}
        clean.save(buffer, image.format, **options.get(mime, {}))
        if buffer.tell() > MAX_FILE_BYTES:
            raise ValueError("去除附带信息后的图片超过 32 MiB，请缩小后重新上传。")
        return buffer.getvalue()


def materialize_images(messages: list[dict], store, wid: str, files: list[dict]) -> list[dict]:
    """Hydrate a request copy only, scoped to the run's already-sent attachments."""
    attached = {item["ref"]: item for item in files if item.get("message_ref")}
    loaded = {}
    result = []
    for message in messages:
        item = message
        # Keep the immutable local identity through hydration for request
        # accounting. The protocol adapters allowlist the actual wire fields.
        refs = item.get(IMAGE_REFS, [])
        if refs:
            item = copy.deepcopy(message)
            if item["role"] != "user" or not isinstance(item.get("content"), str):
                raise ValueError("图片附件只能属于用户文本消息。")
            content = [{"type": "text", "text": item["content"]}]
            for ref in refs:
                file = attached.get(ref)
                if file is None or file["extension"] not in IMAGE_FORMATS:
                    raise ValueError(f"图片附件 {ref} 不存在或不属于当前已发送消息，请重新选择。")
                if ref not in loaded:
                    data = model_image(_attachment_bytes(store, wid, file), file["mime_type"])
                    loaded[ref] = (
                        "data:" + file["mime_type"] + ";base64," + base64.b64encode(data).decode("ascii")
                    )
                content.append({"type": "image_url", "image_url": {"url": loaded[ref]}})
            item["content"] = content
            if "runtime_content" in item:
                item["runtime_content"] = copy.deepcopy(content)
        result.append(item)
    return result


def portrait_png(store, wid: str, file: dict, *, db=None) -> str:
    """Store an attached image as a card portrait blob.

    Portraits use the standard PNG card container, so JPEG/WebP pixels are re-encoded
    as PNG once; export later embeds the card JSON into this image.
    """
    if file["extension"] not in IMAGE_FORMATS:
        raise ValueError("头像只能使用本对话中的 PNG、JPEG 或静态 WebP 图片附件。")
    data = _attachment_bytes(store, wid, file)
    if file["extension"] == ".png":
        data = strip_card_png_data(data)
    else:
        buffer = BytesIO()
        with Image.open(BytesIO(data)) as image:
            (image if image.mode in ("RGB", "RGBA", "L", "LA", "P") else image.convert("RGBA")).save(
                buffer, "PNG"
            )
        data = buffer.getvalue()
    return store.blob(data, db=db)


def portrait_digest(source: dict) -> str | None:
    """JSON originals are document blobs, not portraits; CHARX images cannot be edited here."""
    return source.get("original") if source.get("container") == "png" else None


def apply_portrait(item: dict, digest: str | None) -> None:
    """A draft portrait lives in its container source, exactly as saved library cards do."""
    source = item.get("source", {})
    if source.get("container", "json") == "charx":
        raise ValueError("CHARX 卡的头像来自卡内资源声明，暂不支持在制卡对话中更换。")
    item["source"] = {**source, "container": "png" if digest else "json", "original": digest}
    item["kind"] = "draft"
