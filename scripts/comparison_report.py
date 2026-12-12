"""Offline, bilingual presentation of a comparison. The engine owns every decision."""
from decimal import Decimal, localcontext
from html import escape


_STYLE = """
* { box-sizing:border-box }
html { color-scheme:dark; background:#0d1117; color:#e6edf3; font:16px/1.5 "Segoe UI",system-ui,sans-serif }
body { max-width:1100px; margin:auto; padding:clamp(16px,4vw,48px); overflow-wrap:anywhere; font-variant-numeric:tabular-nums }
header,.key { display:flex; flex-wrap:wrap; align-items:baseline; gap:.45rem 1.5rem; justify-content:space-between }
header strong { color:#ffaf60 }
h1,h2 { line-height:1.15; font-weight:600; letter-spacing:-.03em }
h1 { max-width:31ch; font-size:clamp(30px,4vw,48px); margin:.6em 0 .4em; text-wrap:balance }
h2 { font-size:clamp(21px,2.4vw,26px); margin:1.6em 0 .55em }
p,ul { margin:.5em 0; max-width:80ch }
small,footer,caption,.key { color:#b0bac5; font-size:14px }
small { display:block; font-weight:400 }
.unfavorable { color:#ff998b }
.favorable { color:#70dbb1 }
.indeterminate { color:#ffcf77 }
.math { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); margin-top:1.6rem; background:#161b22 }
.math div { padding:clamp(14px,2.4vw,26px); border-top:3px solid #79c0ff }
.math div+div { border-color:#ff9830 }
.math b { display:block; font-weight:600; font-size:clamp(24px,3vw,34px); letter-spacing:-.025em }
.math span { color:#c0ccda }
.parity { padding:1rem 0; border-bottom:1px solid #303946 }
.parity p { margin:0 }
.parity small+p { margin-top:.7rem }
.parity b { color:#ffcf77; display:inline-block; max-width:100% }
ul { padding-left:1.25rem }
li+li { margin-top:.5rem }
li::marker { color:#ff9830 }
table { width:100%; table-layout:fixed; border-collapse:collapse; text-align:right }
th,td { padding:.65rem .3rem; border-bottom:1px solid #303946; vertical-align:top }
th { font-weight:500; text-align:left }
thead th:first-child { width:36% }
thead th+th { text-align:right; color:#79c0ff }
thead th:last-child { color:#ffaf60 }
caption { text-align:left; caption-side:bottom; padding-top:.7rem }
.strip { display:flex; height:24px; background:#303946; margin:1rem 0 .6rem }
.key span::before { content:""; display:inline-block; width:.7em; height:.7em; margin-right:.4em }
.strip i,.key span::before { background:var(--ink) }
details { border-bottom:1px solid #303946; padding:.8rem 0 }
summary { color:#79c0ff; cursor:pointer }
summary:hover { color:white }
:focus-visible { outline:3px solid #ff9830; outline-offset:3px }
code { font:14px/1.5 Consolas,monospace }
footer { margin-top:2rem }
@media(max-width:620px) {
  .math { grid-template-columns:1fr }
  table,small { font-size:14px }
  .key { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)) }
}
"""


def _text(value):
    return escape(str(value))


def _number(value, fr, places=2, signed=False):
    """Keep tiny non-zero amounts visible. Mark rounded displays explicitly."""
    with localcontext() as ctx:
        # A near-free baseline can yield a percentage with 28 integer digits.
        ctx.prec = max(ctx.prec, value.adjusted() + places + 2)
        rounded = round(value, places)
    if value and not rounded:
        text = f"{value:.3E}"
    else:
        text = f"{rounded:.{places}f}"
        if places > 2:
            whole, fraction = text.split(".")
            text = whole + "." + fraction.rstrip("0").ljust(2, "0")
    if signed and value > 0:
        text = "+" + text
    return ("≈ " if rounded != value else "") + (text.replace(".", ",") if fr else text)


def _reasons(tr):
    return {
        "scope_mismatch": tr("Workloads or cohorts differ. Replay the same cohort on both variants.",
                             "Les charges ou cohortes diffèrent. Rejouez la même cohorte sur les deux variantes."),
        "window_mismatch": tr("Time windows differ. Align both UTC boundaries.",
                              "Les périodes diffèrent. Alignez les deux bornes UTC."),
        "evaluator_mismatch": tr("Judging criteria differ. Use one evaluator and success definition.",
                                 "Les critères diffèrent. Alignez l’évaluateur et la définition du succès."),
        "same_variant": tr("Variant IDs match. Identify the two configurations separately.",
                           "Les identifiants sont identiques. Distinguez les deux configurations."),
        "cost_scope": tr("Report native API spend in USD for every attempt, including failures and retries.",
                         "Renseignez le coût API natif en USD de chaque tentative, échecs et relances compris."),
        "unstable": tr("A run is unstable. Repeat both runs under stable conditions.",
                       "Une exécution est instable. Répétez les deux en conditions stables."),
        "task_mismatch": tr("Task IDs differ. Replay the missing tasks on each side.",
                            "Les identifiants diffèrent. Rejouez les tâches manquantes de chaque côté."),
        "insufficient_tasks": tr("The sample is too small. Collect more paired tasks.",
                                 "Échantillon insuffisant. Ajoutez des tâches appariées."),
        "missing_cost": tr("Recover missing costs from usage records. A missing cost cannot count as zero.",
                           "Retrouvez les coûts absents dans les relevés. Un coût manquant ne vaut pas zéro."),
        "missing_outcome": tr("Complete the missing quality or latency measurements.",
                              "Complétez les mesures de qualité ou de latence manquantes."),
        "no_success": tr("A run has no successes. Inspect its failed tasks before estimating unit cost.",
                         "Une exécution ne compte aucun succès. Examinez ses échecs avant d’estimer le coût unitaire."),
        "uncertain": tr("The success interval crosses the floor. Collect more paired tasks under the same policy.",
                        "L’intervalle de succès chevauche le seuil. Ajoutez des paires à critères inchangés."),
        "success_floor": tr("The entire success interval is below the floor. Review quality and deadline failures.",
                            "L’intervalle de succès est sous le seuil. Examinez qualité et dépassements de délai."),
        "latency": tr("The candidate p95 exceeds the deadline. Inspect the slowest tasks, including failures.",
                      "Le p95 candidat dépasse le délai. Inspectez les tâches les plus lentes, échecs inclus."),
        "regressions": tr("Too many successes were lost. Replay the regressions individually.",
                          "Trop de succès perdus. Rejouez chaque régression séparément."),
        "more_expensive": tr("The candidate costs more per success. Check retries and lost successes before rerunning.",
                             "Le coût par succès augmente. Examinez les relances et les succès perdus avant de rejouer."),
        "equal_cost": tr("Unit costs are equal. A new measurement must show a strict reduction.",
                         "Les coûts unitaires sont égaux. Une nouvelle mesure doit montrer une baisse stricte."),
        "lower_cost": tr("Unit cost fell and the checks passed. Confirm the result on a fresh paired cohort.",
                         "Le coût unitaire baisse et les critères sont satisfaits. Confirmez sur une nouvelle cohorte appariée."),
    }


def _paired(paired, limit, tr):
    title = tr("Paired tasks", "Tâches appariées")
    heading = f'<h2>{title}</h2><p>{tr("Maximum regressions", "Régressions autorisées")} · {int(limit)}</p>'
    if paired is None:
        return heading + f'<p>{tr("Pairing unavailable.", "Appariement indisponible.")}</p>'
    lost, gained = paired["regressions"], paired["recoveries"]
    groups = [(tr("Both succeeded", "Succès maintenus"), paired["retained"], "#70dbb1"),
              (tr("Regressions", "Régressions"), len(lost), "#ff998b"),
              (tr("Recoveries", "Nouveaux succès"), len(gained), "#79c0ff"),
              (tr("Both failed", "Échecs communs"), paired["failed_both"], "#8494a7")]
    strip, key = [], []
    for label, count, color in groups:
        if count:
            strip.append(f'<i style="--ink:{color};flex:{int(count)}"></i>')
        key.append(f'<span style="--ink:{color}">{label} <b>{int(count)}</b></span>')
    result = heading + f'<div class="strip" aria-hidden="true">{"".join(strip)}</div><div class="key">{"".join(key)}</div>'
    causes = {"quality": tr("Quality", "Qualité"), "latency": tr("Latency", "Latence"),
              "both": tr("Quality and latency", "Qualité et latence")}
    for tasks, label in ((lost, tr("Regressions by failed criterion", "Régressions et critères manqués")),
                         (gained, tr("Recoveries by restored criterion", "Nouveaux succès et critères rétablis"))):
        if tasks:
            items = "".join(f'<li><code>{_text(t["id"])}</code> · {causes[t["cause"]]}</li>' for t in tasks[:12])
            result += (f'<details><summary>{label} · {min(len(tasks), 12)} / {len(tasks)}</summary>'
                       f'<ul>{items}</ul></details>')
    return result


def _target(economics, candidate, usd, tr):
    """Cost-only threshold at fixed spend, never a forecast of the other checks."""
    minimum = economics["min_successes_to_beat"]
    if minimum is None:
        return tr("At this spend, even perfect success on this cohort cannot beat the baseline unit cost.",
                  "À dépense constante, réussir toutes les tâches ne suffirait pas à battre le coût unitaire de référence.")
    extra = int(minimum) - candidate["successes"]
    spend = usd(candidate["total_microusd"])
    noun = "success" if minimum == 1 else "successes"
    need = tr(f"At {spend}, beating baseline unit cost takes at least {int(minimum)} {noun}",
              f"À {spend}, il faut au moins {int(minimum)} succès pour battre le coût unitaire de référence")
    if extra > 0:
        need += tr(f", {extra} more than observed", f", soit {extra} de plus")
    return need + tr(". Other criteria still apply.", ". Les autres critères s’appliquent aussi.")


def render(report, locale) -> str:
    """Present validated aggregates and policy limits without inferring a verdict."""
    fr = locale == "fr"

    def tr(en, french):
        return french if fr else en

    na = tr("Unknown", "Inconnu")

    def usd(micro):
        if micro is None:
            return na
        amount = _number(Decimal(str(micro)) / 1_000_000, fr, 8)
        return amount + " USD"

    def percent(bps, signed=False):
        if bps is None:
            return na
        return _number(Decimal(str(bps)) / 100, fr, signed=signed) + tr("%", " %")

    base, candidate = report["baseline"], report["candidate"]
    runs = [base, candidate]
    policy, economics = report["policy"], report["economics"]
    verdict = report["verdict"]
    status = {"favorable": "Favorable", "unfavorable": tr("Unfavorable", "Défavorable"),
              "indeterminate": tr("Indeterminate", "Indéterminé")}[verdict]
    title = tr("Cost per successful task", "Coût par tâche réussie")
    if economics and "more_expensive" in report["reasons"] and candidate["total_microusd"] < base["total_microusd"]:
        title = tr("Lower spend, higher cost per success", "La dépense baisse, le coût par succès augmente")
    baseline_label, candidate_label = tr("Baseline", "Référence"), tr("Candidate", "Candidat")
    labels = [baseline_label, candidate_label]
    math = ""
    if economics:
        formulas = ""
        for label, run in zip(labels, runs):
            noun = tr("success" if run["successes"] == 1 else "successes", "succès")
            formulas += (f'<div>{label} · {_text(run["variant"])}<b>{usd(run["cost_per_success_microusd"])}</b>'
                         f'<span>{usd(run["total_microusd"])} ÷ {int(run["successes"])} {noun}</span></div>')
        delta = (percent(economics["delta_bps"], True) if economics["delta_bps"] is not None
                 else tr("Free baseline", "Référence gratuite"))
        parity = tr("Break-even spend", "Dépense à parité")
        margin = tr("Margin to parity", "Marge avant parité")
        rule = tr("For the same number of successes, candidate spend must be strictly below break-even.",
                  "Pour le même nombre de succès, le candidat doit dépenser strictement moins que ce seuil.")
        if not base["total_microusd"]:
            rule = tr("A free baseline cannot be beaten on cost.", "Impossible de battre un coût nul.")
        math = (f'<div class="math">{formulas}</div><div class="parity">'
                f'<p>{tr("Unit cost", "Coût unitaire")} <b>{delta}</b> · {parity} <b>{usd(economics["parity_microusd"])}</b> · '
                f'{margin} <b>{usd(economics["headroom_microusd"])}</b></p><small>{rule}</small>'
                f'<p>{_target(economics, candidate, usd, tr)}</p></div>')
    reasons = _reasons(tr)
    if policy["min_success_bps"] == 10_000:
        reasons["uncertain"] = tr(
            "A finite sample cannot establish a 100% Wilson lower bound. Review the requirement before a new evaluation.",
            "Aucun échantillon fini ne peut garantir une borne basse de Wilson à 100 %. Réexaminez ce critère avant une nouvelle évaluation.")
    actions = "".join(f'<li>{reasons[key]}</li>' for key in report["reasons"])
    missing = ""
    fields = {"task": tr("Missing task", "Tâche absente"), "quality": tr("Quality", "Qualité"),
              "latency_ms": tr("Latency", "Latence"), "cost_microusd": tr("Cost", "Coût")}
    for side, label in zip(("baseline", "candidate"), labels):
        for field_name in fields:
            ids = report["missing"][side].get(field_name)
            if not ids:
                continue
            preview = ", ".join(_text(task_id) for task_id in ids[:12])
            missing += (f'<details><summary>{label} · {fields[field_name]} · {min(len(ids), 12)} / {len(ids)}'
                        f'</summary><code>{preview}</code></details>')

    def row(label, values, hint=""):
        cells = "".join(f'<td>{_text(value) if value is not None else na}</td>' for value in values)
        return f'<tr><th scope="row">{label}<small>{hint}</small></th>{cells}</tr>'

    def field(name):
        return [r[name] for r in runs]

    def interval(run):
        if run["wilson_low_bps"] is None:
            return na
        return f'{percent(run["wilson_low_bps"])} – {percent(run["wilson_high_bps"])}'

    columns = (f'<thead><tr><th scope="col">{tr("Variant", "Variante")}</th>'
               f'<th scope="col">{baseline_label}</th><th scope="col">{candidate_label}</th></tr></thead>')
    rows = [
        row(tr("Task count", "Tâches"), field("task_count"), f'Minimum {int(policy["min_tasks"])}'),
        row(tr("Quality passed", "Qualité validée"), field("quality_passes")),
        row(tr("On time", "Dans le délai"), field("on_time")),
        row(tr("Successes", "Succès"), field("successes")),
        row(tr("Wilson 95% interval", "Intervalle de Wilson à 95 %"), [interval(r) for r in runs],
            f'{candidate_label} ≥ {percent(policy["min_success_bps"])}'),
        row(tr("p95 latency (ms)", "Latence p95 (ms)"), field("p95_ms"),
            f'{candidate_label} ≤ {int(policy["deadline_ms"])} ms'),
        row(tr("Tasks with cost", "Tâches avec coût"), field("cost_count")),
        row(tr("Incomplete tasks", "Tâches incomplètes"), field("missing_count")),
        row(tr("Total spend", "Dépense totale"), [usd(r["total_microusd"]) for r in runs]),
    ]
    metadata = [row(label, field(key)) for key, label in (
        ("variant", tr("Variant ID", "Identifiant")), ("workload", tr("Workload", "Charge")),
        ("cohort", tr("Cohort", "Cohorte")), ("window_start", tr("From (UTC)", "Début (UTC)")),
        ("window_end", tr("To (UTC)", "Fin (UTC)")), ("evaluator", tr("Evaluator", "Évaluateur")),
        ("definition", tr("Success definition", "Définition du succès")), ("cost_basis", tr("Cost basis", "Base de coût")))]
    for key, label in (("all_attempts", tr("All attempts", "Toutes les tentatives")), ("stable", "Stable")):
        metadata.append(row(label, [tr("Yes", "Oui") if v else tr("No", "Non") for v in field(key)]))
    caption = tr("Success requires quality and an on-time response. The p95 includes failures.",
                 "Un succès exige la qualité attendue dans le délai fixé. Le p95 inclut les échecs.")
    caption += tr(" Bounds round outwards. Decisions use the exact limits.",
                  " Les bornes sont arrondies vers l’extérieur. Le verdict utilise les valeurs exactes.")
    footer = tr("Observed differences do not establish cause. This report does not deploy changes.",
                "Les écarts observés ne démontrent aucun lien de causalité. Ce rapport ne déploie rien.")
    scope = f'{_text(base["workload"])} · {_text(base["cohort"])}'
    if "scope_mismatch" in report["reasons"]:
        scope += f' / {_text(candidate["workload"])} · {_text(candidate["cohort"])}'
    return f"""<!doctype html>
<html lang="{tr('en','fr')}"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{status} · {title}</title><style>{_STYLE}</style></head>
<body><main><header><strong>Grafana LLMOps Forge</strong><b class="{verdict}">{status}</b></header>
<small>{scope}</small>
<h1>{title}</h1>{math}
<h2>{tr("What to check next", "Prochaine vérification")}</h2><ul>{actions}</ul>{missing}
{_paired(report["paired"], policy["max_regressions"], tr)}
<h2>{tr("Evidence and thresholds", "Mesures et seuils")}</h2>
<table><caption>{caption}</caption>{columns}<tbody>{''.join(rows)}</tbody></table>
<details><summary>{tr("Run provenance", "Provenance des mesures")}</summary>
<table>{columns}<tbody>{''.join(metadata)}</tbody></table>
<p>{tr("Rule version", "Version de la règle")} · {_text(report["rule_version"])}</p>
<p>SHA-256 · <code>{_text(report["input_sha256"])}</code></p></details>
</main><footer>{footer}</footer></body></html>"""
