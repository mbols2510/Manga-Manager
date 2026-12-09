"""Workflow tab: the pipeline drawn as nodes, with the real settings, the library folders and extra steps editable.

The core steps are fixed (pipeline.py). What is editable lives in workflow.py (kv namespace "workflow").
"""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request, session

from .. import __version__, workflow
from ..auth import UserStore

# (key, label, type, hint) per core node; "bool" fields render as switches.
FIELDS = {
    "schedule": [("interval_minutes", "Check for downloads every (minutes)", "int", "Applies after the current wait.")],
    "queue": [("settle_seconds", "Folder must be quiet for (seconds)", "int", ""),
              ("wait_for_whole_manga", "Move a manga only when all of it is done", "bool", ""),
              ("check_download_queue", "Wait while Suwayomi still has chapters queued", "bool", "")],
    "match": [("align_series_name", "Write Kavita's series name into new chapters", "bool", ""),
              ("src_enabled", "Official / uncensored replaces lower-ranked chapters", "bool", "")],
    "scan": [("scan_delay", "Seconds between scan requests", "int", ""),
             ("scan_bulk_enabled", "One library scan instead of many series scans", "bool", ""),
             ("scan_bulk_threshold", "…once more than this many series changed", "int", "")],
    "covers": [("covers_enabled", "Give every series its Suwayomi cover", "bool", "")],
    "notify": [("ntfy_enabled", "Send ntfy messages", "bool", "Saved in Settings: needs a restart."),
               ("discord_enabled", "Send Discord cards", "bool", "Saved in Settings: needs a restart.")],
}


def build_graph(cfg, steps: list[dict], last_run: dict | None, sched: dict | None) -> dict:
    """Nodes (with lane and order, the page places them), edges and the "+" spots for extra steps."""
    def node(id, label, kind, sub="", lane="top", **kw):
        fields = [{"key": k, "label": lbl, "type": t, "hint": h, "value": getattr(cfg, k)}
                  for k, lbl, t, h in FIELDS.get(id, [])]
        return {"id": id, "label": label, "kind": kind, "sub": sub, "lane": lane, "fields": fields, **kw}

    run_note = ""
    if last_run:
        run_note = f"last run: {last_run.get('moved') or 0} moved, {last_run.get('covers') or 0} covers"
    nodes = [
        node("schedule", "Schedule Trigger", "trigger", f"every {cfg.interval_minutes} min"
             + (f", next {sched['next_run'][11:16]} UTC" if sched and sched.get("next_run") else "")),
        node("read", "Read Suwayomi library", "source", "manga, categories, queue"),
        node("aliases", "Sync aliases", "logic", "official + no official yet"),
        node("queue", "Queue & settle check", "logic", f"quiet for {cfg.settle_seconds}s"),
        node("wait", "Wait for next run", "noop", "still downloading", lane="wait"),
        node("match", "Match Kavita series", "logic", "aliases + name match"),
        node("route", "Category → library", "logic", f"{len(cfg.libraries)} librar{'y' if len(cfg.libraries) == 1 else 'ies'}"),
    ]
    libs = [node(f"lib:{i}", lib.label, "library", str(lib.path), lane="libs", library={
        "category": lib.category, "kavita_library_id": lib.kavita_library_id, "path": str(lib.path), "label": lib.label})
        for i, lib in enumerate(cfg.libraries)]

    def extra(anchor):
        return [node(f"step:{s['id']}", workflow.STEP_TYPES[s["type"]]["label"], "step",
                     next(iter(s["params"].values()), ""), lane="bottom", step=s)
                for s in steps if s["anchor"] == anchor]

    bottom = [*extra("before_move"),
              node("move", "Move files", "action", cfg.dry_run and "DRY RUN" or "into the library folder", lane="bottom"),
              *extra("after_move"),
              node("scan", "Scan Kavita", "http", "bulk scan" if cfg.scan_bulk_enabled else "series scans", lane="bottom"),
              node("covers", "Sync covers", "action", "from Suwayomi thumbnails" if cfg.covers_enabled else "off", lane="bottom"),
              node("notify", "Notify", "notify", ", ".join(n for n, on in (("ntfy", cfg.ntfy_enabled),
                                                                          ("Discord", cfg.discord_enabled)) if on) or "off",
                   lane="bottom"),
              node("novels", "File novels", "action",
                   f"{len(cfg.novel_libraries)} librar{'y' if len(cfg.novel_libraries) == 1 else 'ies'}, own notifications"
                   if cfg.novels_enabled else "off (work in progress)", lane="bottom"),
              *extra("after_run")]
    for n in bottom:
        if n["id"] == "move" and run_note:
            n["badge"] = run_note

    # The novel libraries (config.yml, read only here): the "File novels" step fans out to each one
    nlibs = [node(f"nlib:{i}", lib.label, "library", f"{lib.input_dir} → {lib.path}", lane="novel", novel_library={
        "label": lib.label, "input": str(lib.input_dir), "path": str(lib.path), "kavita_library_id": lib.kavita_library_id,
        "enabled": cfg.novels_enabled}) for i, lib in enumerate(cfg.novel_libraries)]

    ids = [n["id"] for n in bottom]
    top = ["schedule", "read", "aliases", "queue", "match", "route"]
    edges = [{"from": a, "to": b} for a, b in zip(top, top[1:])]
    edges.append({"from": "queue", "to": "wait", "label": "busy"})
    edges += [{"from": "route", "to": lib["id"]} for lib in libs]
    edges += [{"from": lib["id"], "to": ids[0]} for lib in libs]
    edges += [{"from": a, "to": b} for a, b in zip(ids, ids[1:])]
    edges += [{"from": "novels", "to": lib["id"]} for lib in nlibs]
    # "+" buttons: an extra step goes right after this node, at that anchor
    adds = [{"anchor": "before_move", "after": libs[-1]["id"] if libs else "route"},
            {"anchor": "after_move", "after": "move"}, {"anchor": "after_run", "after": ids[-1]}]
    return {"nodes": nodes + libs + bottom + nlibs, "edges": edges, "adds": adds}


def init(ctx) -> Blueprint:
    bp = Blueprint("workflow", __name__)
    cfg, db = ctx.cfg, ctx.db
    workflow.apply(db, cfg)       # saved libraries and settings win over config.yml from the first request on

    users = UserStore(db, cfg.auth_users)

    def can_edit() -> bool:       # the app guard already refuses the write endpoints to non-admins; this hides the UI
        return not cfg.auth_enabled or users.is_admin(session.get("user") or "")

    def snapshot() -> dict:
        with db.connect() as c:
            row = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        last = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(row).items()} if row else None
        scheduler = ctx.extras.get("scheduler")
        sched = scheduler.status() if scheduler else None
        graph = build_graph(cfg, workflow.load_steps(db), last, sched)
        return {"can_edit": can_edit(), **graph, "running": bool(sched and sched["running"]), "last_run": last,
                "anchors": workflow.ANCHORS, "step_types": {
                    k: {"label": v["label"], "anchors": list(v["anchors"]),
                        "fields": [{"name": n, "label": l, "required": r} for n, l, _k, r in v["fields"]]}
                    for k, v in workflow.STEP_TYPES.items()},
                "overridden": bool(workflow.load_overrides(db)) or workflow.load_libraries(db) is not None}

    @bp.get("/workflow")
    def page():
        return render_template("workflow.html", page_title="Workflow", active="workflow",
                               user=session.get("user") if cfg.auth_enabled else None, version=__version__)

    @bp.get("/api/workflow")
    def get():
        return jsonify(snapshot())

    @bp.put("/api/workflow/settings")
    def save_settings():
        values = (request.get_json(silent=True) or {}).get("values") or {}
        shared = {k: values.pop(k) for k in list(values) if k in workflow.SETTINGS_BACKED}
        try:
            saved = {**workflow.load_overrides(db), **workflow.clean_overrides(values)}
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        db.kv_set(workflow.NS, "overrides", saved)
        if shared:
            ctx.settings.set_many({workflow.SETTINGS_BACKED[k]: v for k, v in shared.items()})
            ctx.settings.apply_to_config(cfg)
        workflow.apply(db, cfg)
        if ctx.extras.get("scheduler"):
            ctx.extras["scheduler"].interval = cfg.interval_minutes * 60
        return jsonify({**snapshot(), "restart_needed": bool(shared)})

    @bp.put("/api/workflow/libraries")
    def save_libraries():
        raw = (request.get_json(silent=True) or {}).get("libraries")
        try:
            libs = workflow.parse_libraries(raw)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        db.kv_set(workflow.NS, "libraries", [
            {"category": l.category, "kavita_library_id": l.kavita_library_id, "path": str(l.path), "label": l.label}
            for l in libs])
        workflow.apply(db, cfg)
        return jsonify(snapshot())

    @bp.put("/api/workflow/steps")
    def save_steps():
        try:
            steps = workflow.clean_steps((request.get_json(silent=True) or {}).get("steps"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        db.kv_set(workflow.NS, "steps", steps)
        return jsonify(snapshot())

    @bp.post("/api/workflow/reset")
    def reset():
        workflow.reset(db)
        workflow.apply(db, cfg)
        if ctx.extras.get("scheduler"):
            ctx.extras["scheduler"].interval = cfg.interval_minutes * 60
        return jsonify(snapshot())

    return bp
