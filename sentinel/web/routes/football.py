"""
Football screen for a TV or projector: the followed teams' NFL games play by play on a drawn field
(sentinel/engine/football.py). ``/football?replay=<ESPN game id>`` steps through a finished game, to try it out.
"""

from __future__ import annotations

import time

from flask import Flask, Response, jsonify, render_template, request, send_file

from sentinel.web.context import WebContext
from sentinel.web.routes.live import BOOT_ID


def register(app: Flask, ctx: WebContext) -> None:
    engine, _require_session = ctx.engine, ctx.require_session

    @app.route("/football")
    def football_page():
        redir = _require_session()
        if redir:
            return redir
        return render_template("football.html", boot_id=BOOT_ID)

    @app.route("/api/football")
    def api_football():
        redir = _require_session()
        if redir:
            return jsonify({"error": "unauthorized"}), 401
        if engine is None:
            return jsonify({"state": "none", "followed": [], "others": [], "now": time.time()})
        step = request.args.get("step")
        try:
            view = engine.football.view(team=request.args.get("team", ""), event=request.args.get("replay", ""),
                                        step=int(step) if step not in (None, "") else None)
        except (OSError, ValueError) as e:
            return jsonify({"state": "error", "error": str(e)[:200], "now": time.time()})
        view["now"] = time.time()
        return jsonify(view)

    @app.route("/football/helmet/<abbr>.png")
    def football_helmet(abbr):
        redir = _require_session()
        if redir:
            return Response(status=401)
        path = engine.football.helmet(abbr.replace("_left", ""), abbr.endswith("_left")) if engine is not None else None
        if not path:
            return Response(status=404)
        return send_file(path, mimetype="image/png", max_age=86400)
