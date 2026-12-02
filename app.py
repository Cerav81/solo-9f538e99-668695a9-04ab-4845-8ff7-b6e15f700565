"""Flask 入口：磁盘余量告警演练页。

路由只做 HTTP 编解码与错误映射，全部业务语义在 ``drill.engine``。
Docker Compose 用 gunicorn 启动 ``app:app``（单 worker + 多线程，
SQLite 写事务由 DrillService 内的锁串行化）。
"""

from __future__ import annotations

import os
from typing import Any

from flask import Flask, jsonify, render_template, request

from drill.engine import DrillService, ServiceError


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.json.ensure_ascii = False
    app.config["JSON_SORT_KEYS"] = False

    service = DrillService(db_path or os.environ.get("DRILL_DB"))
    app.extensions["drill_service"] = service

    def svc() -> DrillService:
        return app.extensions["drill_service"]  # type: ignore[return-value]

    @app.errorhandler(ServiceError)
    def handle_service_error(err: ServiceError):
        return jsonify({"ok": False, "error": str(err)}), err.status

    @app.errorhandler(404)
    def handle_404(_err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "接口不存在"}), 404
        return render_template("index.html"), 404

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "app": "disk-alert-drill"})

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def api_state():
        return jsonify({"ok": True, "state": svc().snapshot()})

    @app.post("/api/samples")
    def api_add_sample():
        body: dict[str, Any] = request.get_json(silent=True) or {}
        failed = bool(body.get("failed", False))
        free_gb = body.get("free_gb")
        note = str(body.get("note", "") or "")
        result = svc().add_sample(failed=failed, free_gb=free_gb, note=note)
        return jsonify({"ok": True, "result": result, "state": svc().snapshot()})

    @app.post("/api/rule-switch/prepare")
    def api_switch_prepare():
        body: dict[str, Any] = request.get_json(silent=True) or {}
        draft = None
        if body.get("threshold_gb") is not None or body.get("wait_minutes") is not None:
            draft = {
                "threshold_gb": body.get("threshold_gb"),
                "wait_minutes": body.get("wait_minutes"),
            }
        state = svc().prepare_switch(draft)
        return jsonify({"ok": True, "state": state})

    @app.post("/api/rule-switch/apply")
    def api_switch_apply():
        body: dict[str, Any] = request.get_json(silent=True) or {}
        switch, state = svc().apply_switch(
            body.get("threshold_gb"), body.get("wait_minutes")
        )
        return jsonify({"ok": True, "switch": switch, "state": state})

    @app.post("/api/rule-switch/cancel")
    def api_switch_cancel():
        state = svc().cancel_switch()
        return jsonify({"ok": True, "state": state})

    @app.get("/api/backfill/preview")
    def api_backfill_preview():
        return jsonify({"ok": True, "preview": svc().preview_backfill()})

    @app.post("/api/backfill/run")
    def api_backfill_run():
        result = svc().run_backfill()
        return jsonify({"ok": True, "result": result, "state": svc().snapshot()})

    @app.post("/api/reset")
    def api_reset():
        state = svc().reset()
        return jsonify({"ok": True, "state": state})

    return app


app = create_app()


if __name__ == "__main__":
    # 本地开发/核对用；容器内走 gunicorn app:app
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
