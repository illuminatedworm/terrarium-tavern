"""Worldbook library and shelf-card defaults for new conversations."""

import json
from urllib.parse import quote

from fastapi import File, UploadFile
from fastapi.responses import JSONResponse, Response

from tavern.application.settings_view import public_settings, settings_since
from tavern.character.cards import MAX_BYTES, append_lorebook, card_view, export_lorebook
from tavern.character.lore_purpose import upgrade_lore_purposes
from tavern.character.worldbooks import validate_book
from tavern.core.models import CardDefaultsEdit, WorldbookEdit
from tavern.storage import worldbooks


def read_upload(file: UploadFile) -> dict:
    # Both upload handlers run on FastAPI workers, including JSON decoding
    # and rendering the response for a potentially multi-MiB worldbook.
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("世界书超过 32 MiB")
    book = json.loads(data)
    upgrade_lore_purposes(book)
    return book


def register_worldbook_routes(app, store):
    @app.get("/api/worldbooks")
    def library():
        return worldbooks.summaries(store)

    @app.post("/api/worldbooks", status_code=201)
    def create(edit: WorldbookEdit):
        return JSONResponse(worldbooks.save(store, None, edit), status_code=201)

    @app.post("/api/worldbooks/prepare-import")
    def prepare_import(file: UploadFile = File(...)):
        book = read_upload(file)
        validate_book("导入的世界书", book)
        return JSONResponse(book)

    @app.post("/api/cards/{cid}/lorebook")
    def import_lore(cid: str, file: UploadFile = File(...)):
        card = store.card(cid)
        book = read_upload(file)
        data = card_view(card["document"])
        data["character_book"] = append_lorebook(data.get("character_book"), book)
        return JSONResponse(store.edit_card(cid, card["document"], card["revision"]))

    @app.get("/api/worldbooks/{wid}")
    def read(wid: str):
        return JSONResponse(worldbooks.worldbook(store, wid))

    @app.put("/api/worldbooks/{wid}")
    def update(wid: str, edit: WorldbookEdit):
        return JSONResponse(worldbooks.save(store, wid, edit))

    @app.delete("/api/worldbooks/{wid}")
    def delete(wid: str):
        worldbooks.delete(store, wid)
        return {"deleted": wid}

    @app.get("/api/worldbooks/{wid}/export")
    def export(wid: str):
        row = worldbooks.worldbook(store, wid)
        return Response(
            export_lorebook(row["book"]),
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="worldbook.json"; '
                f"filename*=UTF-8''{quote(row['name'] + '.json')}"
            },
        )

    @app.get("/api/cards/{cid}/defaults")
    def card_defaults(
        cid: str, setup: bool = False, story_revision: int | None = None, shared_revision: int | None = None
    ):
        if not setup:
            return worldbooks.card_defaults(store, cid)
        # The wizard already needs these defaults. Check its settings in the
        # same read snapshot, including when a second window changed channels.
        with store.connection() as db:
            db.execute("BEGIN")
            defaults = worldbooks.read_defaults(db, cid)
            settings = (
                settings_since(db, story_revision, shared_revision)
                if story_revision is not None and shared_revision is not None
                else public_settings(store.settings_document(db=db))
            )
        return {**defaults, "settings": settings}

    @app.put("/api/cards/{cid}/defaults")
    def save_card_defaults(cid: str, edit: CardDefaultsEdit):
        return worldbooks.save_defaults(store, cid, edit)
