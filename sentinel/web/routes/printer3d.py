"""
3D printer page: a Bambu printer's camera, progress, temperatures, filament and print diary
(sentinel/engine/printer3d.py). Kept off the security camera grid on purpose.
"""

from __future__ import annotations

import time

from flask import Flask, Response, jsonify, render_template, request, send_file

from sentinel.web.context import WebContext


def register(app: Flask, ctx: WebContext) -> None:
    engine, _require_session, _config_guard, _result = ctx.engine, ctx.require_session, ctx.config_guard, ctx.result

    @app.route("/3d")
    def printer3d_page():
        redir = _require_session()
        if redir:
            return redir
        viewer = ctx.viewer()
        return render_template("printer3d.html", tv=request.args.get("tv") == "1",
                               can_setup=viewer is not None and viewer.at_least("admin"))

    @app.route("/api/3d")
    def api_printer3d():
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        resp = jsonify(engine.printer3d.view())
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/3d/camera.jpg")
    def api_printer3d_camera():
        """The newest camera picture (asking for it keeps the camera open: the page asks a few times a second)."""
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        jpeg, at = engine.printer3d.camera.jpeg()
        if not jpeg or time.time() - at > 10:
            resp = Response(status=204)
        else:
            resp = Response(jpeg, mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/3d/action", methods=["POST"])
    def api_printer3d_action():
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        return _result(*engine.printer3d.command(str(body.get("action") or "")[:20], body.get("value")))

    @app.route("/api/3d/setup", methods=["POST"])
    def api_printer3d_setup():
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        return _result(*engine.printer3d.save_config(str(body.get("host") or "")[:64], str(body.get("code") or "")[:20],
                                                     str(body.get("name") or "")[:40]))

    @app.route("/api/3d/prints/<print_id>/<name>")
    def printer3d_print_file(print_id: str, name: str):
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        path = engine.printer3d.print_file(print_id, name)
        if path is None:
            return jsonify({"error": "not found"}), 404
        return send_file(path, mimetype="video/mp4" if name.endswith(".mp4") else "image/jpeg", conditional=True,
                         max_age=86400)
