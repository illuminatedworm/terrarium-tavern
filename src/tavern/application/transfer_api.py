"""Global-settings entry points for selective personal data transfer."""

import hashlib
import json
from datetime import datetime

from fastapi import BackgroundTasks, File, Form, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from tavern.storage import worldbooks
from tavern.storage.transfer import (
    MAX_UPLOAD,
    ExportSelection,
    export_package,
    import_package,
    preview,
    read_package,
)


def register_transfer_routes(app, store):
    @app.get("/api/data-transfer")
    def catalog():
        # Listing export choices needs neither entire documents and portraits
        # nor counts of all the entries in every worldbook.
        with store.connection() as db:
            db.execute("BEGIN")
            cards = db.execute("SELECT id,name FROM cards ORDER BY rowid DESC").fetchall()
            personas = db.execute("SELECT id,name FROM personas ORDER BY name").fetchall()
            books = db.execute("SELECT id,name FROM worldbooks ORDER BY rowid DESC").fetchall()
            sessions = db.execute(
                "SELECT s.id,coalesce(nullif(s.title,''),nullif(c.name,''),"
                "nullif(json_extract(s.card_data,'$.name'),''),'对话') AS name "
                "FROM sessions s LEFT JOIN cards c ON c.id=s.card ORDER BY s.created DESC,s.rowid DESC"
            ).fetchall()
            defaults = worldbooks.cards_defaults(store, [item["id"] for item in cards], db=db)
        return {
            "personas": [dict(item) for item in personas],
            "worldbooks": [dict(item) for item in books],
            # Defaults let the export page show which bindings stay behind.
            "cards": [
                {"id": item["id"], "name": item["name"], "defaults": defaults[item["id"]]} for item in cards
            ],
            "sessions": [dict(item) for item in sessions],
        }

    @app.post("/api/data-transfer/export")
    async def export(selection: ExportSelection):
        content = await run_in_threadpool(export_package, store, selection)
        filename = f"tavern-data-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
        return Response(
            content,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    async def read(file, *, preview_only=False, expected=None):
        content = await file.read(MAX_UPLOAD + 1)
        if len(content) > MAX_UPLOAD:
            raise ValueError("数据包超过 256 MiB，请分批导入")
        digest = (await run_in_threadpool(hashlib.sha256, content)).hexdigest()
        if not preview_only and expected != digest:
            raise ValueError("数据包已改变，请重新选择并预览")
        # import_package validates all records itself, including old-format
        # upgrades. A preview must perform those checks without importing.
        return digest, await run_in_threadpool(read_package, content, store if preview_only else None)

    @app.post("/api/data-transfer/preview")
    async def inspect(file: UploadFile = File(...)):
        digest, (package, _) = await read(file, preview_only=True)
        return {
            **preview(package),
            "sha256": digest,
            "settings_revisions": (await run_in_threadpool(store.settings_document)).revisions,
        }

    @app.post("/api/data-transfer/import")
    async def restore(
        background_tasks: BackgroundTasks, file: UploadFile = File(...), options: str = Form(...)
    ):
        try:
            config = json.loads(options)
        except json.JSONDecodeError:
            raise ValueError("导入选项无效") from None
        if not isinstance(config, dict) or type(config.get("restore_settings", False)) is not bool:
            raise ValueError("导入选项无效")
        _, (package, blobs) = await read(file, expected=config.get("sha256"))
        result = await run_in_threadpool(
            import_package,
            store,
            package,
            blobs,
            config.get("restore_settings", False),
            config.get("settings_revisions"),
        )
        background_tasks.add_task(store.checkpoint_wal)
        return result
