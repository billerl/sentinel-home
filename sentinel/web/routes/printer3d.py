"""
3D printer page: a Bambu printer's camera, progress, temperatures, filament and print diary
(sentinel/engine/printer3d.py). Kept off the security camera grid on purpose.
"""

from __future__ import annotations

import time
from urllib.parse import unquote

from flask import Flask, Response, jsonify, render_template, request, send_file

from sentinel.engine.slicer import MAX_MODEL_BYTES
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

    # ---- a model to print: sliced here (Bambu Studio), then sent to the printer's storage
    def _who() -> str:
        viewer = ctx.viewer()
        return viewer.person.name if viewer is not None and viewer.person is not None else "Household"

    @app.route("/api/3d/slicer")
    def api_printer3d_slicer():
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        return jsonify(engine.slicer.options())

    @app.route("/api/3d/model", methods=["POST"])
    def api_printer3d_model():
        """The model file itself is the request body (like the Print page's upload: the custom header still can't
        come from another site without a CORS preflight, which Sentinel never grants)."""
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        if request.headers.get("X-Sentinel-Request") != "1":
            return jsonify({"error": "bad request"}), 400
        request.max_content_length = MAX_MODEL_BYTES + 1024
        if (request.content_length or 0) > MAX_MODEL_BYTES:
            return _result(False, "That file is too big (200 MB at most).")
        ok, job_id = engine.slicer.new_job(request.get_data(cache=False),
                                           unquote(request.headers.get("X-File-Name", ""))[:200], _who())
        if not ok:
            return _result(False, job_id)
        args = request.args
        engine.slicer.slice(job_id, args.get("quality", "standard")[:10], args.get("supports") == "1",
                            args.get("slot", "")[:8], unquote(args.get("words", ""))[:300])
        return jsonify({"ok": True, "id": job_id})

    @app.route("/api/3d/models/<model_id>/job", methods=["POST"])
    def api_printer3d_model_job(model_id: str):
        """A model sent before (the library), sliced again."""
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        ok, job_id = engine.slicer.job_from_model(model_id[:60], _who())
        if not ok:
            return _result(False, job_id)
        engine.slicer.slice(job_id, str(body.get("quality") or "standard")[:10], body.get("supports") is True,
                            str(body.get("slot") or "")[:8], str(body.get("words") or "")[:300])
        return jsonify({"ok": True, "id": job_id})

    @app.route("/api/3d/jobs/<job_id>")
    def api_printer3d_job(job_id: str):
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        job = engine.slicer.job(job_id[:40])
        if job is None:
            return jsonify({"error": "That model has gone: choose it again."}), 404
        if job.get("result"):
            job["result"] = {k: v for k, v in job["result"].items() if k != "path"}
        resp = jsonify(job)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/3d/jobs/<job_id>/preview.png")
    def printer3d_job_preview(job_id: str):
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"error": "configuration unavailable"}), 503
        path = engine.slicer.preview_path(job_id[:40])
        if path is None:
            return jsonify({"error": "not found"}), 404
        resp = send_file(path, mimetype="image/png")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/3d/jobs/<job_id>/<action>", methods=["POST"])
    def api_printer3d_job_action(job_id: str, action: str):
        err = _config_guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        if action == "slice":
            return _result(*engine.slicer.slice(job_id[:40], str(body.get("quality") or "standard")[:10],
                                                body.get("supports") is True, str(body.get("slot") or "")[:8],
                                                str(body.get("words") or "")[:300]))
        if action == "send":
            return _result(*engine.slicer.send(job_id[:40]))
        if action == "start":  # (the page showed a fresh picture of the plate and asked first)
            return _result(*engine.slicer.start(job_id[:40]))
        return jsonify({"error": "not found"}), 404
