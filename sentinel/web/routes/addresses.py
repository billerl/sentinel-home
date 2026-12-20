"""
The Addresses page: the family's address book (sentinel/engine/addresses.py).
"""

from __future__ import annotations

from flask import Flask, Response, jsonify, render_template, request

from sentinel.engine.addresses import PHOTO_MAX_BYTES, TEXT_MAX

from sentinel.web.context import WebContext


def register(app: Flask, ctx: WebContext) -> None:
    engine, _require_session, _config_guard, _result = ctx.engine, ctx.require_session, ctx.config_guard, ctx.result

    def _by() -> str:
        viewer = ctx.viewer()
        return viewer.person.name if viewer is not None and viewer.person is not None else "Household"

    @app.route("/addresses")
    def addresses_page():
        redir = _require_session()
        if redir:
            return redir
        return render_template("addresses.html")

    @app.route("/api/addresses")
    def api_addresses():
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        return jsonify({"contacts": engine.addresses.all(), "claude": engine.assistant.enabled()})

    @app.route("/api/addresses", methods=["POST"])
    def api_addresses_save():
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        contact_id = body.get("id") if isinstance(body.get("id"), int) else None
        return _result(*engine.addresses.save(body, _by(), contact_id=contact_id))

    @app.route("/api/addresses/<int:contact_id>/delete", methods=["POST"])
    def api_addresses_delete(contact_id: int):
        err = _config_guard()
        if err:
            return err
        return _result(*engine.addresses.forget(contact_id))

    # ---- from a photo or pasted text: read, then the person looks it over and keeps what's right ----
    @app.route("/api/addresses/read", methods=["POST"])
    def api_addresses_read():
        """A photo (the body is a JPEG the page already shrank) or pasted text (JSON {"text": ...})."""
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None or engine.address_scans is None or request.headers.get("X-Sentinel-Request") != "1":
            return jsonify({"error": "configuration unavailable"}), 503
        if (request.content_type or "").startswith("image/"):
            request.max_content_length = PHOTO_MAX_BYTES + 1024  # (the rest of Sentinel takes forms only: 256 KB)
            ok, said = engine.address_scans.start(picture=request.get_data(cache=False), by=_by())
        else:
            request.max_content_length = TEXT_MAX * 4 + 1024
            body = request.get_json(silent=True)
            text = body.get("text") if isinstance(body, dict) and isinstance(body.get("text"), str) else ""
            ok, said = engine.address_scans.start(text=text, by=_by())
        return jsonify({"ok": True, "id": said}) if ok else (jsonify({"error": said}), 400)

    @app.route("/api/addresses/read/<sid>")
    def api_addresses_read_state(sid: str):
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        scan = engine.address_scans.view(sid) if engine is not None and engine.address_scans is not None else None
        return jsonify(scan) if scan is not None else (jsonify({"error": "That has timed out. Send it again."}), 404)

    @app.route("/api/addresses/read/<sid>/keep", methods=["POST"])
    def api_addresses_read_keep(sid: str):
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True)
        if isinstance(body, dict) and body.get("cancel"):
            engine.address_scans.cancel(sid)
            return _result(True, "Okay, nothing kept.")
        return _result(*engine.address_scans.keep(sid, body.get("contacts") if isinstance(body, dict) else None))

    @app.route("/addresses/read/<sid>/photo")
    def addresses_read_photo(sid: str):
        redir = _require_session()
        if redir:
            return redir
        jpeg = engine.address_scans.photo(sid) if engine is not None and engine.address_scans is not None else None
        if jpeg is None:
            return "", 404
        return Response(jpeg, mimetype="image/jpeg", headers={"Cache-Control": "private, no-store"})

    @app.route("/addresses/contacts.vcf")
    def addresses_vcards():
        """Everyone, for a phone's contacts app (opening the file offers to import them)."""
        redir = _require_session()
        if redir:
            return redir
        return Response(engine.addresses.vcards(), mimetype="text/vcard",
                        headers={"Content-Disposition": 'attachment; filename="address-book.vcf"',
                                 "Cache-Control": "private, no-store"})
