"""ARKダッシュボード(トレンド転換bot連携)。

Botが毎朝 trend_dashboard テーブルに保存した判定結果を表示する。
  /ark                : ページ
  /api/ark-dashboard  : 最新の判定結果(JSON)
"""
import os
import sys

from flask import Blueprint, jsonify, render_template
from supabase import create_client

ark_bp = Blueprint("ark", __name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        _client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_ANON_KEY"))
    return _client


@ark_bp.route("/ark")
def ark_dashboard():
    return render_template("ark_dashboard.html")


@ark_bp.route("/api/ark-dashboard")
def api_ark_dashboard():
    try:
        rows = _get_client().table("trend_dashboard").select("*").execute().data or []
        groups = {"up": [], "rev_up": [], "rev_down": []}
        for r in rows:
            if r.get("kind") in groups:
                groups[r["kind"]].append(r)

        # 上昇中: ゆっくり上昇している順 / 転換: ひげが新しい順
        groups["up"].sort(key=lambda r: r.get("slope50") or 0)
        groups["rev_up"].sort(key=lambda r: r.get("wick_date") or "", reverse=True)
        groups["rev_down"].sort(key=lambda r: r.get("wick_date") or "", reverse=True)

        screened_on = max((r["screened_on"] for r in rows), default=None)
        return jsonify({
            "success": True,
            "screened_on": screened_on,
            "counts": {k: len(v) for k, v in groups.items()},
            "groups": groups,
        })
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        return jsonify({"success": False, "error": str(e)}), 500
    