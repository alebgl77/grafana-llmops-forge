"""Self-contained configuration review. No queries, links or Markdown are executed."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import json


_STYLE = """
* { box-sizing:border-box }
html { color-scheme:dark; background:#0d1117; color:#e6edf3; font:16px/1.5 "Segoe UI",system-ui,sans-serif }
body { max-width:1420px; margin:auto; padding:clamp(16px,4vw,60px); overflow-wrap:anywhere }
h1,h2,h3,p,dl,dd { margin:0 }
h1,h2,h3 { line-height:1.2; font-weight:600; letter-spacing:-.025em }
h1 { font-size:clamp(30px,4vw,48px); margin:.28em 0 }
h2 { font-size:clamp(22px,2.4vw,30px) }
h3 { font-size:18px; margin:.4rem 0 }
p,dt,small { color:#b0bac5 }
p { max-width:78ch }
a,summary { color:#79c0ff; cursor:pointer; text-underline-offset:.25em }
a:hover,summary:hover { color:white }
:focus-visible { outline:3px solid #ff9830; outline-offset:3px }
strong,.notice { color:#ffaf60 }
code,pre { font:14px/1.5 Consolas,monospace }
pre { white-space:pre-wrap; padding:12px; background:#0d1117; margin:.5em 0; color:#c8e5ff }
dl { display:flex; flex-wrap:wrap; gap:1rem 3rem; padding:1.2rem 0; margin-top:1.4rem; border-block:1px solid #303946 }
dt,summary,small { font-size:14px }
dd { margin-top:.3rem; font-weight:600 }
.notes { padding-top:1rem; font-size:15px }
.notes p+p { margin-top:.5em }
nav { display:flex; flex-wrap:wrap; gap:1rem 1.6rem; margin-top:1.7rem }
nav a { display:grid; gap:.45rem; color:#e6edf3; text-decoration:none; font-weight:600 }
svg { width:80px; height:40px; fill:#586e85 }
rect:first-child,nav a:hover rect,nav a:focus-visible rect { fill:#ff9830 }
section { margin-top:3rem; scroll-margin-top:1rem }
section:target h2 { color:#ffaf60 }
header { display:flex; align-items:baseline; flex-wrap:wrap; justify-content:space-between; gap:.5rem }
header a { font-size:14px }
section>details { margin:.6rem 0 }
details p { margin:.5rem 0; font-size:15px }
.grid { display:grid; grid-template-columns:repeat(24,minmax(0,1fr)); column-gap:10px; margin-top:1rem }
article { display:flex; flex-direction:column; min-width:0; background:#161b22; border:1px solid #303946;
          border-radius:6px; padding:1rem; margin-bottom:10px; grid-area:var(--area) }
article:has(details[open]) { border-color:#79c0ff }
article details { padding-top:.9rem }
article code { color:#b0bac5 }
pre { max-height:26rem; overflow:auto }
@media(max-width:850px) {
  .grid { display:block }
  nav { gap:.7rem 1rem }
  nav a { padding-block:.4rem }
  svg { width:64px; height:32px }
}
"""


def _text(value) -> str:
    return escape(str(value))


def _coords(panel):
    # Only integer coordinates enter style declarations and SVG attributes.
    pos = panel["gridPos"]
    return tuple(int(pos[k]) for k in ("x", "y", "w", "h"))


def _map(panels):
    """A small navigation map of the actual dashboard geometry."""
    boxes = [_coords(p) for p in panels]
    height = max((y + h for _, y, _, h in boxes), default=1)
    cells = "".join(f'<rect x="{4*x}" y="{4*y}" width="{4*w-2}" height="{4*h-2}" rx="1"/>'
                    for x, y, w, h in boxes)
    return (f'<svg aria-hidden="true" viewBox="0 0 96 {4*height}" preserveAspectRatio="none">'
            f'{cells}</svg>')


def _panel(panel, tr):
    x, y, w, h = _coords(panel)
    unit = panel["fieldConfig"]["defaults"].get("unit")
    source = panel.get("datasource") or {}
    metadata = " · ".join(_text(v) for v in (panel["type"], unit) if v)
    body = f'<p>{_text(panel["description"])}</p>' if panel.get("description") else ""
    for target in panel["targets"]:
        query = target.get("expr", target.get("query", ""))
        label = " · ".join(_text(v) for v in (target["refId"], target.get("legendFormat")) if v)
        body += f'<small>{label}</small><pre tabindex="0">{_text(query)}</pre>'
    if panel["targets"]:
        action = tr("Inspect queries", "Voir les requêtes")
    else:
        action = tr("Inspect content", "Voir le contenu")
        options = panel["options"]
        content = options.get("content") or json.dumps(options, indent=2, ensure_ascii=False)
        body += f'<pre tabindex="0">{_text(content)}</pre>'
    return (f'<article style="--area:{y+1}/{x+1}/span {h}/span {w}">'
            f'<small>#{_text(panel["id"])} · {metadata}</small>'
            f'<h3>{_text(panel["title"])}</h3>'
            f'<code>{_text(source.get("uid", ""))}</code>'
            f'<details><summary>{action}</summary>{body}</details></article>')


def _scope(manifest, skipped, tr):
    finance = manifest["financial_source"]
    coverage = finance.get("coverage") or {}
    budget = manifest["budget_alert"]
    action = budget["action"]
    amount = budget.get("daily_budget_usd")
    budget_text = {"not_requested": tr("Not requested", "Non demandée"),
                   "pause": tr("Would pause an existing alert", "Suspendrait l’alerte existante"),
                   "upsert": tr("Generated", "Générée")}.get(action, action)
    if amount is not None and action != "not_requested":
        budget_text += f" · {str(amount).removesuffix('.0')} USD"
    fields = [
        (tr("Organization", "Organisation"), manifest["org_id"]),
        (tr("Folder", "Dossier"), manifest["folder_title"]),
        (tr("Cost source", "Source des coûts"), finance.get("mode") or finance["status"]),
        (tr("Datasource UID", "UID de la source"), finance.get("datasource_uid") or tr("None", "Aucune")),
        (tr("Daily budget alert", "Alerte de budget journalier"), budget_text),
    ]
    if coverage.get("models_seen") is not None:
        fields.append((tr("Fully priced models", "Modèles avec tarifs complets"),
                       f'{coverage["priced_models"]} / {coverage["models_seen"]}'))
    result = "".join(f'<div><dt>{key}</dt><dd>{_text(value)}</dd></div>' for key, value in fields)
    notes = []
    if finance.get("mode") in ("native", "recorded"):
        notes.append(tr("Forge cannot verify that upstream costs include every charge.",
                        "Forge ne peut pas vérifier que la source couvre toutes les dépenses."))
    if finance.get("mode") == "inline":
        notes.append(tr("Estimates only cover listed models with known prices.",
                        "Les estimations couvrent les tarifs connus des modèles recensés."))
    registry = manifest.get("registry") or {}
    info = "".join(f'<p>{_text(note)}</p>' for note in notes)
    if registry and (finance.get("mode") == "inline" or manifest.get("recording_rules", {}).get("generated")):
        status = registry.get("status")
        status_label = {"stale": tr("Over 30 days old. Verify prices.", "Plus de 30 jours. Vérifiez les tarifs."),
                        "current": tr("Up to 30 days old", "30 jours ou moins"),
                        "future": tr("Future date", "Date future")}.get(status, tr("Unknown age", "Âge inconnu"))
        usage = tr("Price registry for estimates and recording rules",
                   "Registre des tarifs pour les estimations et règles d’enregistrement")
        emphasis = "" if status == "current" else ' class="notice"'
        info += f'<p{emphasis}>{usage} · {_text(registry.get("verified_at") or "?")} · {status_label}</p>'
    for reason in (finance.get("message"), budget.get("reason") or coverage.get("budget_omission_reason")):
        if reason:
            info += f'<p class="notice">{_text(reason)}</p>'
    omitted = tr("Skipped", "Ignoré")
    for name, why in skipped:
        info += f'<p class="notice">{omitted} · {_text(name)} · {_text(why)}</p>'
    return f'<dl>{result}</dl><div class="notes">{info}</div>'


def render_review(boards, manifest, skipped, locale) -> str:
    """Render the local generation in memory, without reading stale output files."""
    lang = "fr" if locale == "fr" else "en"

    def tr(en, fr):
        return fr if lang == "fr" else en

    title = tr("Dashboard review", "Revue des tableaux de bord")
    notice = tr("Offline configuration only. No live data or Grafana rendering checks.",
                "Configuration hors ligne. Aucune donnée en direct ni vérification du rendu Grafana.")
    stamp = datetime.fromisoformat(manifest["generated_at"].replace("Z", "+00:00"))
    generated = stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    index = tr("Dashboards", "Tableaux de bord")
    nav, sections = [], []
    for n, (name, board) in enumerate(boards):
        data = board.d
        panels = data["panels"]
        nav.append(f'<a href="#board-{n}">{_map(panels)}{_text(name)}</a>')
        content = "".join(_panel(panel, tr) for panel in panels)
        sections.append(
            f'<section id="board-{n}"><header><h2>{_text(data["title"])}</h2>'
            f'<a href="#index">{index} ↑</a></header>'
            f'<details><summary>UID · {_text(data["uid"])}</summary>'
            f'<p>{_text(data["description"])}</p></details>'
            f'<div class="grid">{content}</div></section>')
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Grafana LLMOps Forge</title><style>{_STYLE}</style></head>
<body><main id="index"><header><strong>Grafana LLMOps Forge</strong>
<small><time datetime="{_text(manifest["generated_at"])}">{_text(generated)}</time></small></header>
<h1>{title}</h1><p>{notice}</p>
{_scope(manifest, skipped, tr)}
<nav aria-label="{index}">{''.join(nav)}</nav>
{''.join(sections)}</main></body></html>"""
